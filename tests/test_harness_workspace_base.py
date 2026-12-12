"""The base folder for mission workspaces: visible, settable, persistent, and still contained."""

import re
from pathlib import Path

import httpx
import pytest
from test_harness_api import HEADERS, with_server
from test_harness_flow import LONG, approve, drive, open_mission

from issue_brief.harness.config import Settings
from issue_brief.harness.mission import Harness
from issue_brief.harness.prefs import PreferenceError, Preferences
from issue_brief.harness.store import folder_name

STATIC = Path(__file__).parent.parent / "src" / "issue_brief" / "harness" / "static"


def prefs(tmp_path: Path) -> Preferences:
    return Preferences(tmp_path / "home", tmp_path / "home" / "missions")


def test_default_is_inside_the_harness_home_and_nothing_is_saved(tmp_path: Path) -> None:
    p = prefs(tmp_path)
    assert p.is_default and p.base == (tmp_path / "home" / "missions").resolve()
    assert not p.file.exists()


def test_a_chosen_folder_is_created_remembered_and_survives_a_restart(tmp_path: Path) -> None:
    chosen = tmp_path / "projetos" / "missoes"
    p = prefs(tmp_path)
    assert p.set_workspace_base(str(chosen)) == chosen.resolve()
    assert chosen.is_dir() and not p.is_default
    assert prefs(tmp_path).base == chosen.resolve()  # a new object reads the saved file
    p.set_workspace_base(None)  # back to the default
    assert prefs(tmp_path).is_default


@pytest.mark.parametrize("raw", ["relativo/pasta", "bad\x00path", "x" * 600])
def test_unusable_paths_are_refused_with_a_reason(tmp_path: Path, raw: str) -> None:
    with pytest.raises(PreferenceError):
        prefs(tmp_path).check(raw)


def test_root_files_and_the_harness_own_state_are_refused(tmp_path: Path) -> None:
    p = prefs(tmp_path)
    with pytest.raises(PreferenceError, match="raiz"):
        p.check(str(Path(tmp_path.anchor)))
    file = tmp_path / "arquivo.txt"
    file.write_text("x", encoding="utf-8")
    with pytest.raises(PreferenceError, match="arquivo"):
        p.check(str(file))
    with pytest.raises(PreferenceError, match="dentro da pasta interna"):
        p.check(str(tmp_path / "home" / "memory"))
    assert not p.file.exists()  # nothing refused was saved


def test_a_corrupt_preferences_file_falls_back_to_the_default(tmp_path: Path) -> None:
    home = tmp_path / "home"
    home.mkdir()
    (home / "preferences.json").write_text("{not json", encoding="utf-8")
    assert prefs(tmp_path).is_default


def test_unwritable_folder_is_refused(tmp_path: Path) -> None:
    blocker = tmp_path / "ocupado"
    blocker.write_text("x", encoding="utf-8")
    with pytest.raises(PreferenceError):  # cannot create a folder beneath a file
        prefs(tmp_path).check(str(blocker / "filha"))


def test_env_sets_the_default_and_a_saved_choice_wins(tmp_path: Path) -> None:
    from_env = tmp_path / "do-env"
    env = {"HARNESS_HOME": str(tmp_path / "home"), "HARNESS_WORKSPACES": str(from_env)}
    s = Settings.from_env(env)
    assert s.workspaces == from_env
    p = Preferences(s.home, s.workspaces or s.home / "missions")
    assert p.base == from_env.resolve()
    chosen = tmp_path / "escolhida"
    p.set_workspace_base(str(chosen))
    assert Preferences(s.home, from_env).base == chosen.resolve()


def test_missions_record_their_own_workspace_and_keep_it_when_the_base_changes(
    tmp_path: Path,
) -> None:
    first_base, second_base = tmp_path / "a", tmp_path / "b"

    async def scenario(h: Harness) -> None:
        h.prefs.set_workspace_base(str(first_base))
        one = await approve(h, await open_mission(h))
        h.prefs.set_workspace_base(str(second_base))
        two = await open_mission(h)
        name = folder_name  # readable, per mission: <title>-<short id>
        assert one.workspace == str((first_base / name(one.text, one.id) / "workspace").resolve())
        assert two.workspace == str((second_base / name(two.text, two.id) / "workspace").resolve())
        assert one.phase == "done" and (Path(one.workspace) / "brief.md").is_file()
        assert h.workspace_files(one) == ["brief.md", "report.json"]  # still found after the change
        assert not Path(two.workspace).exists()  # not approved, so nothing ran yet

    drive(tmp_path, scenario)


def test_missions_from_before_the_setting_still_resolve(tmp_path: Path) -> None:
    async def scenario(h: Harness) -> None:
        mission = await open_mission(h)
        legacy = mission.model_copy(update={"workspace": ""})
        h.store.save(legacy)
        assert h.workspace_dir(h.get(mission.id)) == h.store.workspace_path(mission.id)
        assert h.view(h.get(mission.id))["workspace"] == str(h.store.workspace_path(mission.id))

    drive(tmp_path, scenario)


def test_tools_stay_inside_the_mission_folder_not_the_whole_base(tmp_path: Path) -> None:
    from issue_brief.harness.workspace import Workspace, WorkspaceError

    base = tmp_path / "base"
    p = prefs(tmp_path)
    p.set_workspace_base(str(base))
    mine = Workspace(base / "aaaaaaaaaaaa" / "workspace")
    (base / "outra.txt").write_text("segredo", encoding="utf-8")
    for escape in ("../../outra.txt", "../../../outra.txt", str(base / "outra.txt")):
        with pytest.raises(WorkspaceError):
            mine.read(escape)


def test_api_shows_sets_and_resets_the_folder(tmp_path: Path) -> None:
    chosen = tmp_path / "escolhida"

    async def scenario(c: httpx.AsyncClient, h: Harness) -> None:
        shown = (await c.get("/harness/workspace")).json()
        assert shown["is_default"] and shown["base"] == shown["default"]
        assert "<id>" in shown["layout"] and shown["layout"].endswith("workspace")
        assert (await c.get("/harness/config")).json()["workspace"]["base"] == shown["base"]
        # writes need the page token like every other write
        assert (await c.put("/harness/workspace", json={"path": str(chosen)})).status_code == 403
        ok = await c.put("/harness/workspace", json={"path": str(chosen)}, headers=HEADERS)
        assert ok.status_code == 200 and ok.json()["base"] == str(chosen.resolve())
        assert not ok.json()["is_default"] and chosen.is_dir()
        bad = await c.put("/harness/workspace", json={"path": "relativo"}, headers=HEADERS)
        assert bad.status_code == 422 and "caminho completo" in bad.json()["detail"]
        assert (await c.get("/harness/workspace")).json()["base"] == str(chosen.resolve())
        reset = await c.put("/harness/workspace", json={"path": None}, headers=HEADERS)
        assert reset.json()["is_default"]

    with_server(tmp_path, scenario)


def test_mission_view_and_files_use_the_chosen_folder(tmp_path: Path) -> None:
    chosen = tmp_path / "escolhida"

    async def scenario(c: httpx.AsyncClient, h: Harness) -> None:
        await c.put("/harness/workspace", json={"path": str(chosen)}, headers=HEADERS)
        made = await c.post(
            "/harness/missions", json={"mission": LONG, "backend": "offline"}, headers=HEADERS
        )
        mid = made.json()["id"]
        folder = folder_name(LONG, mid)  # readable name: <title>-<short id>
        assert made.json()["workspace"] == str((chosen / folder / "workspace").resolve())
        await h.idle()
        view = (await c.get(f"/harness/missions/{mid}")).json()
        await h.approve(mid, view["pending"]["id"], view["plan_digest"])
        await h.idle()
        shown = (await c.get(f"/harness/missions/{mid}")).json()
        assert shown["phase"] == "done" and shown["workspace"] == made.json()["workspace"]
        files = (await c.get(f"/harness/missions/{mid}/files")).json()["files"]
        assert files == ["brief.md", "report.json"]
        assert (chosen / folder / "workspace" / "brief.md").is_file()

    with_server(tmp_path, scenario)


def test_page_is_local_first_and_ships_its_own_assets(tmp_path: Path) -> None:
    async def scenario(c: httpx.AsyncClient, h: Harness) -> None:
        page = await c.get("/")
        policy = page.headers["content-security-policy"]
        assert "default-src 'none'" in policy and "script-src 'self'" in policy
        assert "unsafe-inline" not in policy and "http" not in policy
        for name, kind in [
            ("app.css", "text/css"),
            ("app.js", "text/javascript"),
            ("theme.js", "text/javascript"),
            ("icons.svg", "image/svg+xml"),
            ("inter.woff2", "font/woff2"),
        ]:
            r = await c.get(f"/static/{name}")
            assert r.status_code == 200 and r.headers["content-type"].startswith(kind), name
        assert (await c.get("/static/secret.txt")).status_code == 404
        assert (await c.get("/static/..%2Fapi.py")).status_code == 404
        assert (await c.get("/static/app.css", headers={"host": "evil.example"})).status_code == 403

    with_server(tmp_path, scenario)


def test_static_files_load_nothing_from_the_network_and_render_no_html_from_data() -> None:
    for name in ("index.html", "app.js", "theme.js", "app.css"):
        text = (STATIC / name).read_text(encoding="utf-8")
        hosts = re.findall(r"""(?:src|href|url\()\s*=?\s*["']?(https?:)?//[\w.-]+""", text)
        assert not hosts, f"{name} reaches for a remote host"
    script = (STATIC / "app.js").read_text(encoding="utf-8")
    assert "innerHTML" not in script and "insertAdjacentHTML" not in script
    assert "eval(" not in script
    page = (STATIC / "index.html").read_text(encoding="utf-8")
    assert "<style" not in page and " style=" not in page  # the CSP forbids both
    assert "cdn.tailwindcss.com" not in page


def test_compiled_css_has_the_lume_design_tokens_and_both_themes() -> None:
    css = (STATIC / "app.css").read_text(encoding="utf-8")
    for token in ("--primary", "--primary-foreground", "--radius", "--background", "--ring"):
        assert token + ":" in css, token
    assert ".dark" in css and "prefers-color-scheme:dark" in css
    assert "prefers-reduced-motion" in css  # motion-reduce variants were compiled
    assert "font-face" in css and "/static/inter.woff2" in css
