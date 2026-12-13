"""History, read-only previews, and optional validation evidence."""

import asyncio
import re
from pathlib import Path

import httpx
import pytest
from selftest_fakes import FakeBrowser
from test_harness_api import HEADERS, with_server
from test_harness_flow import LONG

from issue_brief.harness import api, artifacts, selftest
from issue_brief.harness.mission import Harness
from issue_brief.harness.models import ValidationResult
from issue_brief.harness.workspace import Workspace

PNG = b"\x89PNG\r\n\x1a\n"


def test_previews_and_history(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    opened: list[Path] = []
    monkeypatch.setattr(api, "open_folder", opened.append)
    monkeypatch.setattr(artifacts, "render", lambda data: (PNG, []))
    monkeypatch.setattr(selftest, "start_browser", FakeBrowser)

    async def scenario(c: httpx.AsyncClient, h: Harness) -> None:
        m = await h.create(LONG, "offline", None, None)
        url = f"/harness/missions/{m.id}"
        await h.idle()
        m = h.get(m.id)
        assert m.pending
        folder = h.workspace_dir(m)
        workspace = Workspace(folder)
        workspace.write("index.html", "<script>top.postMessage('hi','*')</script>")
        (folder / "asset.png").write_bytes(PNG)
        assert (await c.post(url + "/open-folder")).status_code == 403
        assert not opened
        assert (await c.post(url + "/open-folder", headers=HEADERS)).status_code == 200
        assert opened == [folder]
        assert (await c.get(url + "/preview-key")).status_code == 403
        key = (await c.get(url + "/preview-key", headers=HEADERS)).json()["key"]
        preview = url + "/preview/" + key + "/"
        assert (await c.get(preview + "index.html")).status_code == 409
        assert (await c.get(url + "/screenshot")).status_code == 404
        await h.approve(m.id, m.pending.id, m.pending.plan_hash)
        await h.idle()
        assert (await c.get(preview + "index.html")).status_code == 403
        frame = await c.get(preview + "index.html", headers={"sec-fetch-dest": "iframe"})
        assert frame.status_code == 200
        policy = frame.headers["content-security-policy"]
        assert "sandbox allow-scripts" in policy and "allow-same-origin" not in policy
        assert "default-src 'none'" in policy and "unsafe-eval" not in policy
        assert (await c.get(preview + "asset.png")).content == PNG
        assert (await c.get(preview + "..%2Fstate.json")).status_code == 404
        final = h.get(m.id)
        assert final.phase == "done" and len(final.validations) == 1
        assert final.delivery and "brief.md" in final.delivery.usage
        assert final.validations[0].screenshot == "index.html"
        assert (await c.get(url + "/screenshot")).content == PNG
        record = final.validations[0].selftest
        assert record and record.report and [s.shot for s in record.steps if s.shot] == [1]
        assert (await c.get(url + "/screenshot?attempt=1&view=shot-1")).content.startswith(PNG)
        for view in ("shot-2", "shot-0", "shot-1/../x", "shot-01", "before"):
            assert (await c.get(url + "/screenshot?attempt=1&view=" + view)).status_code == 404
        assert (await c.delete(url)).status_code == 403
        assert (await c.delete(url, headers=HEADERS)).status_code == 200
        assert (await c.delete(url, headers=HEADERS)).status_code == 404
        assert (await c.get(url)).status_code == 404
        assert (await c.get(url + "/screenshot")).status_code == 404
        assert not h.store.events(m.id)
        assert not await h.state.all_messages()
        assert not await h.state.inbox_rows()
        assert m.id not in h.memory.index_path.read_text()
        assert not folder.exists()  # deleting the mission deletes its folder and files

    with_server(tmp_path, scenario)


def test_deletion_respects_outstanding_work(tmp_path: Path) -> None:
    async def scenario(c: httpx.AsyncClient, h: Harness) -> None:
        m = await h.create("Brief me", "offline", None, None)
        url = f"/harness/missions/{m.id}"
        await h.idle()
        waiting = h.get(m.id)
        assert waiting.phase == "clarifying"
        h.store.save(m.model_copy(update={"phase": "executing"}))
        assert (await c.delete(url, headers=HEADERS)).status_code == 409
        h.store.save(waiting)
        assert (await c.delete(url, headers=HEADERS)).status_code == 200
        assert not h.store.all()

    with_server(tmp_path, scenario)


def test_unavailable_browser_cannot_pass_html(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    workspace = Workspace(tmp_path / "files")
    memory = tmp_path / "memory"
    verdict = ValidationResult(attempt=1, passed=True, results=[])
    asyncio.run(artifacts.capture(workspace, memory, verdict))
    assert verdict.passed and not verdict.results
    workspace.write("site/index.htm", "<h1>Example</h1>")

    def unavailable(data: bytes) -> tuple[bytes, list[str]]:
        raise OSError

    monkeypatch.setattr(artifacts, "render", unavailable)
    asyncio.run(artifacts.capture(workspace, memory, verdict))
    assert not verdict.passed and verdict.screenshot == ""
    assert not memory.exists()
    startup = verdict.results[-1]
    assert startup.kind == "browser_runtime" and startup.unverified and not startup.passed
    assert startup.detail == "Browser check unavailable"


def test_language_catalog_covers_controls() -> None:
    root = Path(api.__file__).parent / "static"
    page = (root / "index.html").read_text("utf-8")
    assert '<html lang="en">' in page
    catalog = (root / "i18n.js").read_text("utf-8")
    script = (root / "app.js").read_text("utf-8")
    keys = set(re.findall(r'^  "([^"]+)":', catalog, re.M))
    assert set(re.findall(r'\bT\("([^"]+)"\)', script)) <= keys
    assert set(re.findall(r'(?:aria-label|placeholder|title)="([^"]+)"', page)) <= keys | {
        "My Harness"
    }
    assert "innerHTML" not in catalog + script


def test_browser_multifile_game(tmp_path: Path) -> None:
    """Run with the visual extra and its installed browser."""
    pytest.importorskip("playwright.sync_api")
    workspace = Workspace(tmp_path / "game")
    memory = tmp_path / "memory"
    workspace.write("index.html", '<script src="game.js"></script><img src="missing.png">')
    workspace.write(
        "game.js",
        """import {player} from './player.js';
const map = await (await fetch('./map_data.json')).json();
if (map.name !== player) throw Error("wrong map");
document.body.textContent = player;""",
    )
    workspace.write("player.js", "export const player = 'Nova';")
    workspace.write("map_data.json", '{"name":"Nova"}')

    def check(attempt: int) -> ValidationResult:
        verdict = ValidationResult(attempt=attempt, passed=True, results=[])
        asyncio.run(artifacts.capture(workspace, memory, verdict))
        assert (memory / f"validation-{attempt}.png").read_bytes().startswith(PNG)
        return verdict

    bad = check(1)
    assert not bad.passed
    startup = next(r for r in bad.results if r.kind == "browser_runtime")
    assert "Cannot use import statement outside a module" in startup.detail
    assert "404 · missing.png" in startup.detail
    workspace.write("index.html", '<script type="module" src="game.js"></script>')
    good = check(2)
    assert good.passed, good.results
    workspace.write("game.js", 'console.error("startup failed");')
    third = check(3)
    assert "startup failed" in next(r for r in third.results if r.kind == "browser_runtime").detail


def test_static_game_checks(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from issue_brief.harness import checks

    workspace = Workspace(tmp_path / "game")
    workspace.write("index.html", '<script src="game.js"></script><link href="style.css">')
    workspace.write("game.js", "import {player} from './player.js';")
    workspace.write("player.js", "export const player = 1;")
    workspace.write("map_data.json", '{"broken":}')
    workspace.write("tool.py", "def invalid(:")

    def check() -> ValidationResult:
        result = ValidationResult(attempt=1, passed=True, results=[])
        checks.static_checks(workspace, result)
        return result

    bad = check()
    assert not bad.passed
    failures = {r.description: r.detail for r in bad.failures()}
    assert "404 · style.css" in failures["index.html"]
    assert "line 1" in failures["map_data.json"]
    assert "tool.py" in failures
    if checks.shutil.which("node"):
        assert 'type="module"' in failures["game.js"]
    workspace.write("index.html", '<script type="module" src="game.js?v=1"></script>')
    workspace.write("map_data.json", "{}")
    workspace.write("tool.py", "raise RuntimeError('never run me')")
    if checks.shutil.which("node"):
        assert check().passed
    monkeypatch.setattr(checks.shutil, "which", lambda _: None)
    skipped = check()
    assert not skipped.passed
    assert len(skipped.failures()) == 2 and all(r.unverified for r in skipped.failures())


def test_bad_json_blocks_the_mission(tmp_path: Path) -> None:
    async def scenario(c: httpx.AsyncClient, h: Harness) -> None:
        m = await h.create(LONG, "offline", None, None)
        await h.idle()
        m = h.get(m.id)
        assert m.pending
        Workspace(h.workspace_dir(m)).write("map.json", "not json")
        await h.approve(m.id, m.pending.id, m.pending.plan_hash)
        async with asyncio.timeout(15):
            while not h.get(m.id).repair:
                await asyncio.sleep(0.05)
        result = h.get(m.id)
        assert result.repair.description == "map.json"
        assert result.validations[-1].failures()[0].description == "map.json"
        await h.cancel(m.id)
        await h.idle()
        assert h.get(m.id).phase == "cancelled"

    with_server(tmp_path, scenario)
