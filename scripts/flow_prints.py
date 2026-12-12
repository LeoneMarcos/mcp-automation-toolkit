"""Development only: screenshots of the validation card failing a dead game, in PT and EN.

Needs the visual extra and its Chromium:
    uv run --locked --extra visual python scripts/flow_prints.py [output folder]

Runs the harness offline on a temporary home, plants the dead-loop fixture from the tests,
approves the plan, waits for the first validation and photographs the card. Nothing else on
the machine is touched.
"""

import socket
import sys
import tempfile
import threading
import time
from pathlib import Path

import httpx
import uvicorn
from playwright.sync_api import sync_playwright

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tests"))
from test_harness_interaction import DEAD_TETRIS  # noqa: E402

from issue_brief.harness.api import create_harness_app  # noqa: E402
from issue_brief.harness.config import Settings  # noqa: E402
from issue_brief.harness.mission import Harness  # noqa: E402

TOKEN = "prints"
MISSION = "Crie um jogo Tetris jogável em index.html, com início por clique e controles no teclado."


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port: int = s.getsockname()[1]
        return port


def wait(get: object, what: str, seconds: float = 120) -> dict[str, object]:
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        found = get()  # type: ignore[operator]
        if found:
            return found  # type: ignore[no-any-return]
        time.sleep(0.5)
    raise TimeoutError(what)


def main() -> None:
    out = Path(sys.argv[1]) if len(sys.argv) > 1 else ROOT / "docs" / "prints"
    out.mkdir(parents=True, exist_ok=True)
    home = Path(tempfile.mkdtemp(prefix="harness-prints-"))
    harness = Harness(Settings(home=home, issues=ROOT / "examples" / "issues.json"))
    port = free_port()
    server = uvicorn.Server(
        uvicorn.Config(create_harness_app(harness, TOKEN), port=port, log_level="warning")
    )
    threading.Thread(target=server.run, daemon=True).start()
    base = f"http://127.0.0.1:{port}"

    def up() -> bool:
        try:
            return httpx.get(base + "/health").status_code == 200
        except httpx.TransportError:  # still starting
            return False

    wait(up, "server")
    api = httpx.Client(base_url=base, headers={"x-harness-token": TOKEN}, timeout=30)
    mid = api.post("/harness/missions", json={"mission": MISSION, "backend": "offline"}).json()[
        "id"
    ]
    mission = wait(
        lambda: (m := api.get(f"/harness/missions/{mid}").json())["pending"] and m, "plan"
    )
    workspace = Path(str(mission["workspace"]))
    workspace.mkdir(parents=True, exist_ok=True)
    (workspace / "index.html").write_text(DEAD_TETRIS, "utf-8")
    pending = mission["pending"]
    assert isinstance(pending, dict)
    api.post(
        f"/harness/missions/{mid}/approve",
        json={"call_id": pending["id"], "plan_hash": pending["plan_hash"]},
    )
    wait(lambda: api.get(f"/harness/missions/{mid}").json()["validations"], "validation", 300)
    api.post(f"/harness/missions/{mid}/cancel")  # the offline model cannot fix the game
    wait(
        lambda: api.get(f"/harness/missions/{mid}").json()["phase"] in {"cancelled", "failed"},
        "cancel",
    )
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        for lang, suffix, before in (
            ("pt-BR", "pt", "Antes da interação"),
            ("en", "en", "Before the interaction"),
        ):
            page = browser.new_page(viewport={"width": 1100, "height": 1400})
            page.add_init_script(f"localStorage.setItem('harness-language', '{lang}')")
            page.goto(f"{base}/?mission={mid}")
            shot = page.locator(f'img[alt="{before}"]')
            card = page.locator(".chat-card").filter(has=shot).first
            card.wait_for(timeout=30000)
            page.wait_for_function(
                "() => [...document.images].every((i) => i.complete && i.naturalWidth > 0)"
            )
            card.scroll_into_view_if_needed()
            card.screenshot(path=str(out / f"6-teste-de-fluxo-reprova-{suffix}.png"))
            page.close()
        browser.close()
    server.should_exit = True
    print("Prints saved in", out)


if __name__ == "__main__":
    main()
