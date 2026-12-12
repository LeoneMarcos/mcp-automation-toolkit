"""The flow test: interactive web deliveries must react to a first-time user before they pass."""

import asyncio
import base64
import os
from importlib import import_module
from pathlib import Path
from typing import Any

import httpx
import pytest
from test_harness_api import HEADERS, with_server
from test_harness_flow import LONG

from issue_brief.harness import artifacts
from issue_brief.harness.executor import correction_steps, repair_prompt
from issue_brief.harness.mission import Harness
from issue_brief.harness.models import ValidationResult
from issue_brief.harness.workspace import Workspace

PNG = b"\x89PNG\r\n\x1a\n"
AFTER = PNG + b"after"

# (a) The real failure: renders, no console error, but the click never starts the loop.
DEAD_TETRIS = """<!doctype html><title>Tetris</title>
<style>body{font-family:sans-serif;display:flex;gap:24px;padding:24px}
canvas{border:1px solid #333}</style>
<canvas id="board" width="240" height="480"></canvas>
<div><h1>Tetris</h1><p>Score: <span id="score">0</span></p><button id="play">Play</button></div>
<script>
const ctx = document.getElementById("board").getContext("2d");
let running = false, x = 4, y = 0;
function draw() {
  ctx.fillStyle = "#111"; ctx.fillRect(0, 0, 240, 480);
  ctx.fillStyle = "#e33"; ctx.fillRect(x * 24, y * 24, 48, 48);
}
function loop() {
  if (!running) return;  // never true: the click sets a misspelled variable
  y = (y + 1) % 18; draw(); setTimeout(loop, 120);
}
document.getElementById("play").addEventListener("click", () => { runing = true; loop(); });
document.addEventListener("keydown", (e) => {
  if (!running) return;
  if (e.key === "ArrowLeft") x--; if (e.key === "ArrowRight") x++; draw();
});
draw();
</script>"""

# (b) The same game with the bug fixed: the piece falls and the keys move it.
LIVE_TETRIS = DEAD_TETRIS.replace("runing = true", "running = true")

# (b) A non-game page: a counter that reacts to a click and to keys.
COUNTER = """<!doctype html><title>Counter</title>
<p>Count: <strong id="n">0</strong></p><button id="add">Add one</button>
<script>
let n = 0;
const show = () => { document.getElementById("n").textContent = n; };
document.getElementById("add").onclick = () => { n++; show(); };
addEventListener("keydown", () => { n++; show(); });
</script>"""

# (c) Genuinely static: nothing to click, nothing listening.
STATIC = """<!doctype html><title>About</title>
<h1>About us</h1><p>We build small tools.</p><a href="#team">Team</a><h2 id="team">Team</h2>"""

# (d) Loads cleanly; the error only happens once someone plays.
ERROR_ON_PLAY = """<!doctype html><title>Game</title>
<p>Score: <span id="score">0</span></p><button id="start">Start</button>
<script>
document.getElementById("start").addEventListener("click", () => {
  document.getElementById("score").textContent = "1";
  spawnPiece();  // never defined
});
</script>"""


def browser_check(tmp_path: Path, html: str, claim: str) -> tuple[ValidationResult, Path]:
    if os.environ.get("HARNESS_REQUIRE_BROWSER"):
        import_module("playwright.sync_api")  # the browser CI job must never skip these
    else:
        pytest.importorskip("playwright.sync_api")
    workspace = Workspace(tmp_path / "files")
    workspace.write("index.html", html)
    memory = tmp_path / "memory"
    verdict = ValidationResult(attempt=1, passed=True, results=[])
    asyncio.run(artifacts.capture(workspace, memory, verdict, "index.html", claim))
    return verdict, memory


def rows(verdict: ValidationResult) -> dict[str, Any]:
    return {r.kind: r for r in verdict.results}


def test_a_dead_game_loop_fails_the_flow_test(tmp_path: Path) -> None:
    """Run with the visual extra and its installed browser."""
    verdict, memory = browser_check(tmp_path, DEAD_TETRIS, "game")
    found = rows(verdict)
    assert found["browser_runtime"].passed  # it renders without a single console error
    flow = found["browser_flow"]
    assert not flow.passed and not flow.unverified, flow
    assert flow.detail.startswith("No observable change after the interaction")
    assert "clicked “Play”" in flow.detail and "Seen: nothing changed" in flow.detail
    assert not verdict.passed and verdict.after_screenshot
    assert (memory / "validation-1.png").read_bytes().startswith(PNG)
    assert (memory / "validation-1-after.png").read_bytes().startswith(PNG)


@pytest.mark.parametrize(("html", "claim"), [(LIVE_TETRIS, "game"), (COUNTER, "interactive")])
def test_b_a_working_page_passes_the_flow_test(tmp_path: Path, html: str, claim: str) -> None:
    """Run with the visual extra and its installed browser."""
    verdict, _ = browser_check(tmp_path, html, claim)
    flow = rows(verdict)["browser_flow"]
    assert flow.passed, flow
    assert flow.detail.startswith("Responded to the interaction")
    assert verdict.passed and verdict.after_screenshot


def test_c_a_static_page_is_not_applicable(tmp_path: Path) -> None:
    """Run with the visual extra and its installed browser."""
    verdict, memory = browser_check(tmp_path, STATIC, "")
    flow = rows(verdict)["browser_flow"]
    assert flow.passed and flow.detail.startswith("Not applicable"), flow
    assert verdict.passed and not verdict.after_screenshot
    assert not (memory / "validation-1-after.png").exists()


def test_d_an_error_during_the_interaction_fails(tmp_path: Path) -> None:
    """Run with the visual extra and its installed browser."""
    verdict, _ = browser_check(tmp_path, ERROR_ON_PLAY, "game")
    found = rows(verdict)
    assert found["browser_runtime"].passed  # nothing went wrong while loading
    flow = found["browser_flow"]
    assert not flow.passed and flow.detail.startswith("Errors during the interaction"), flow
    assert "spawnPiece is not defined" in flow.detail
    assert not verdict.passed


# --- The verdict itself, without a browser (always runs) ----------------------------------------
def flow(**changes: Any) -> dict[str, Any]:
    base = {
        "applicable": True,
        "actions": ["click:Play", "keys", "wait:2500"],
        "changed": [],
        "canvas_live": None,
        "errors": [],
        "after": base64.b64encode(AFTER).decode(),
    }
    return {**base, **changes}


def test_verdict_rules() -> None:
    dead = artifacts.flow_result(flow(), "game")
    assert not dead.passed and not dead.unverified
    assert dead.detail.splitlines()[:3] == [
        "No observable change after the interaction",
        "Did: clicked “Play” · pressed arrows, Space, WASD and Enter · waited 2.5 s",
        "Seen: nothing changed",
    ]
    alive = artifacts.flow_result(flow(changed=["canvas", "dom"], canvas_live=True), "game")
    assert alive.passed and "Seen: canvas, page text" in alive.detail
    # Hiding a start overlay is not enough for a game: the canvas must keep changing.
    stuck = artifacts.flow_result(flow(changed=["dom"], canvas_live=False), "game")
    assert not stuck.passed and stuck.detail.startswith("The game screen stopped changing")
    assert artifacts.flow_result(flow(changed=["dom"], canvas_live=False), "interactive").passed
    static = artifacts.flow_result({"applicable": False}, "")
    assert static.passed and static.detail.startswith("Not applicable")
    errors = artifacts.flow_result(flow(changed=["dom"], errors=["ReferenceError: x"]), "")
    assert not errors.passed and errors.detail.splitlines()[-1] == "ReferenceError: x"
    unavailable = artifacts.flow_result(None, "game")
    assert unavailable.unverified and not unavailable.passed
    assert artifacts.flow_result({"applicable": True, "incomplete": "Error"}, "").unverified


def test_mission_text_decides_what_is_claimed() -> None:
    assert artifacts.claims(["Crie um jogo Tetris em tetris-game.html"]) == "game"
    assert artifacts.claims(["A calculator that updates when I click the keys"]) == "interactive"
    assert artifacts.claims(["Página com o placar ao vivo"]) == "interactive"
    assert artifacts.claims(["A landing page with a display of our team"]) == ""
    assert artifacts.claims(["Uma página estática sobre a empresa"]) == ""


def test_dead_flow_blocks_approval_and_feeds_the_correction(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sent: list[bytes] = []

    def render(data: bytes) -> tuple[bytes, list[str], dict[str, Any]]:
        sent.append(data)
        return PNG, [], flow()

    monkeypatch.setattr(artifacts, "render", render)
    workspace = Workspace(tmp_path / "files")
    workspace.write("tetris-game.html", "<canvas></canvas><button>Play</button>")
    memory = tmp_path / "memory"
    verdict = ValidationResult(attempt=2, passed=True, results=[])
    asyncio.run(artifacts.capture(workspace, memory, verdict, "tetris-game.html", "game"))
    assert b'"claimed": true' in sent[0] and b'"flow": true' in sent[0]
    assert not verdict.passed and verdict.after_screenshot
    assert (memory / "validation-2-after.png").read_bytes() == AFTER
    steps = correction_steps([verdict])
    assert [s.criterion for s in steps] == ["browser_flow"]
    assert steps[0].evidence.startswith("No observable change after the interaction")
    prompt = repair_prompt(verdict, workspace.listing(), repair=steps[0])
    assert "[browser_flow] Interaction test" in prompt and "requestAnimationFrame" in prompt


def test_before_and_after_captures_are_served(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(artifacts, "render", lambda data: (PNG, [], flow(changed=["dom"])))

    async def scenario(c: httpx.AsyncClient, h: Harness) -> None:
        m = await h.create(LONG, "offline", None, None)
        await h.idle()
        m = h.get(m.id)
        assert m.pending
        Workspace(h.workspace_dir(m)).write("index.html", "<button>Play</button>")
        await h.approve(m.id, m.pending.id, m.pending.plan_hash)
        await h.idle()
        final = h.get(m.id)
        assert final.phase == "done", final.phase
        assert final.validations[0].after_screenshot
        url = f"/harness/missions/{m.id}/screenshot"
        assert (await c.get(url)).content == PNG
        assert (await c.get(url + "?view=after")).content == AFTER
        assert (await c.get(url + "?view=other")).status_code == 404
        assert (await c.delete(f"/harness/missions/{m.id}", headers=HEADERS)).status_code == 200
        assert not list(h.store.memory_path(m.id).glob("validation-*.png"))

    with_server(tmp_path, scenario)
