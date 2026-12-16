"""Opening a page the model made straight from disk, and starting the harness with the UI open."""

import socket
from pathlib import Path

import httpx
import pytest
from test_harness_api import HEADERS, with_server
from test_harness_flow import LONG

from issue_brief.harness import api, artifacts
from issue_brief.harness.mission import Harness
from issue_brief.harness.workspace import Workspace


def test_only_a_web_page_inside_the_workspace_can_be_opened(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    launched: list[Path] = []
    monkeypatch.setattr(api, "open_file", launched.append)

    async def scenario(c: httpx.AsyncClient, h: Harness) -> None:
        m = await h.create(LONG, "offline", None, None)
        await h.idle()
        folder = h.workspace_dir(h.get(m.id))
        workspace = Workspace(folder)
        workspace.write("index.html", "<h1>hi</h1>")
        workspace.write("game.js", "alert(1)")
        workspace.write("run.bat", "echo hi")
        url = f"/harness/missions/{m.id}/open-file"

        assert (await c.post(url, json={"name": "index.html"})).status_code == 403  # no token
        ok = await c.post(url, json={"name": "index.html"}, headers=HEADERS)
        assert ok.status_code == 200 and launched == [folder.resolve() / "index.html"]
        for name in ("game.js", "run.bat", "missing.html", "../state.json", "C:/Windows/x.html"):
            refused = await c.post(url, json={"name": name}, headers=HEADERS)
            assert refused.status_code in {404, 422}, name
        assert len(launched) == 1  # nothing else was ever launched

    with_server(tmp_path, scenario)


def test_open_file_refuses_anything_that_is_not_a_web_page(tmp_path: Path) -> None:
    exe = tmp_path / "tool.exe"
    exe.write_bytes(b"MZ")
    page = tmp_path / "page.html"
    page.write_text("<p>x</p>", encoding="utf-8")
    for bad in (exe, tmp_path / "missing.html", Path("page.html")):
        with pytest.raises(OSError):
            artifacts.open_file(bad)


def test_the_ui_opens_once_the_server_accepts_connections() -> None:
    server = socket.socket()
    server.bind(("127.0.0.1", 0))
    server.listen()
    port = server.getsockname()[1]
    opened: list[str] = []
    try:
        thread = api.open_when_ready("127.0.0.1", port, opened.append, tries=5, delay=0.01)
        thread.join(5)
    finally:
        server.close()
    assert opened == [f"http://127.0.0.1:{port}/"]


def test_it_gives_up_quietly_when_the_server_never_comes_up() -> None:
    free = socket.socket()
    free.bind(("127.0.0.1", 0))
    port = free.getsockname()[1]
    free.close()  # nothing listens here now
    opened: list[str] = []
    thread = api.open_when_ready("127.0.0.1", port, opened.append, tries=2, delay=0.01)
    thread.join(5)
    assert not opened
