"""Development only: screenshots of the verification report card, in PT and EN.

Needs the visual extra and its Chromium:
    uv run --locked --extra visual python scripts/selftest_prints.py [output folder]

Runs the harness offline on a temporary home, twice: once with a game whose loop is dead (the
executor's own self-test concludes it does not work) and once with a gamepad game that works.
Each time it plants the fixture from the tests, approves the plan, waits for the validation and
photographs the card with the executor's report and captures. Nothing else on the machine is
touched.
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
from test_harness_interaction import DEAD_TETRIS, GAMEPAD_GAME  # noqa: E402

from issue_brief.harness.api import create_harness_app  # noqa: E402
from issue_brief.harness.config import Settings  # noqa: E402
from issue_brief.harness.mission import Harness  # noqa: E402

TOKEN = "prints"
MISSION = (
    "Crie um jogo de sobrevivência infinita em pixel art em index.html, jogável com gamepad, "
    "com início por clique."
)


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
    harness = Harness(Settings(home=home, issues=ROOT / "examples" / "issues.json", self_test=True))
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

    def run(html: str, passes: bool) -> str:
        mid = str(
            api.post("/harness/missions", json={"mission": MISSION, "backend": "offline"}).json()[
                "id"
            ]
        )
        mission = wait(
            lambda: (m := api.get(f"/harness/missions/{mid}").json())["pending"] and m, "plan"
        )
        workspace = Path(str(mission["workspace"]))
        workspace.mkdir(parents=True, exist_ok=True)
        (workspace / "index.html").write_text(html, "utf-8")
        pending = mission["pending"]
        assert isinstance(pending, dict)
        api.post(
            f"/harness/missions/{mid}/approve",
            json={"call_id": pending["id"], "plan_hash": pending["plan_hash"]},
        )
        if passes:
            wait(
                lambda: api.get(f"/harness/missions/{mid}").json()["phase"] == "done",
                "done",
                300,
            )
        else:
            wait(
                lambda: any(
                    v.get("selftest")
                    for v in api.get(f"/harness/missions/{mid}").json()["validations"]
                ),
                "validation",
                300,
            )
            api.post(f"/harness/missions/{mid}/cancel")  # the offline model cannot fix the game
            wait(
                lambda: (
                    api.get(f"/harness/missions/{mid}").json()["phase"] in {"cancelled", "failed"}
                ),
                "cancel",
            )
        return mid

    missions = (
        ("8-relatorio-de-verificacao-nao-funciona", run(DEAD_TETRIS, passes=False)),
        ("9-relatorio-de-verificacao-funciona", run(GAMEPAD_GAME, passes=True)),
    )
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        for lang, suffix, title in (
            ("pt-BR", "pt", "Relatório de verificação"),
            ("en", "en", "Verification report"),
        ):
            for name, mid in missions:
                page = browser.new_page(viewport={"width": 1100, "height": 1600})
                page.add_init_script(f"localStorage.setItem('harness-language', '{lang}')")
                page.goto(f"{base}/?mission={mid}")
                # The report section of the validation card: tested, observed, conclusion and
                # the captures of the executor's session.
                report = (
                    page.locator("section")
                    .filter(has=page.get_by_role("heading", name=title, exact=True))
                    .first
                )
                report.wait_for(timeout=30000)
                page.wait_for_function(
                    "() => [...document.images].every((i) => i.complete && i.naturalWidth > 0)"
                )
                report.evaluate("(e) => e.scrollIntoView({ block: 'center' })")
                report.screenshot(path=str(out / f"{name}-{suffix}.png"))
                page.close()
        browser.close()
    server.should_exit = True
    print("Prints saved in", out)


if __name__ == "__main__":
    main()
