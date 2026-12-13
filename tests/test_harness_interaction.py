"""The executor's self-test tools in a real Chromium: what the model sees when it tests its work.

The harness no longer drives the page itself: these tests check that the tools report facts
(changes between screenshots, console errors, a virtual gamepad the page can read), and that a
whole mission concludes through the model's own self-test. The browser CI job runs them with
HARNESS_REQUIRE_BROWSER=1, so they never skip there.
"""

import asyncio
import os
from importlib import import_module
from pathlib import Path

import pytest
from test_harness_flow import approve, drive, open_mission
from test_harness_selftest import GAME, MISSION, Executor, report, scripted, session

from issue_brief.harness import selftest
from issue_brief.harness.mission import Harness
from issue_brief.harness.models import Mission
from issue_brief.harness.workspace import Workspace

PNG = b"\x89PNG\r\n\x1a\n"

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


# (e) A gamepad game: the square moves with the left stick, A turns it red.
GAMEPAD_GAME = """<!doctype html><title>Pad</title>
<p id="status">Conecte um controle</p><canvas id="c" width="320" height="200"></canvas>
<script>
const g = document.getElementById("c").getContext("2d");
let x = 20, color = "#3a3";
addEventListener("gamepadconnected", (e) => {
  document.getElementById("status").textContent = "Controle conectado: " + e.gamepad.id;
});
function frame() {
  const pad = navigator.getGamepads()[0];
  if (pad) { x += pad.axes[0] * 6; if (pad.buttons[0].pressed) color = "#e33"; }
  g.fillStyle = "#111"; g.fillRect(0, 0, 320, 200);
  g.fillStyle = color; g.fillRect(x, 80, 40, 40);
  requestAnimationFrame(frame);
}
frame();
</script>"""


def need_browser() -> None:
    if os.environ.get("HARNESS_REQUIRE_BROWSER"):
        import_module("playwright.sync_api")  # the browser CI job must never skip these
    else:
        pytest.importorskip("playwright.sync_api")


def play(tmp_path: Path, html: str, steps: list[tuple[str, dict[str, object]]]) -> list[str]:
    """Run tool calls as the executor would, through the real browser process."""
    need_browser()
    workspace = Workspace(tmp_path / "files")
    workspace.write("index.html", html)
    tester = selftest.SelfTest(workspace, tmp_path / "memory", 1, "index.html", [])

    async def go() -> list[str]:
        out = []
        try:
            for name, args in steps:
                try:
                    out.append(await tester.call(name, args))
                except Exception as error:
                    out.append(f"Error: {error}")
        finally:
            await tester.close()
        return out

    texts = asyncio.run(go())
    assert tester.record.browser == "used", texts
    return texts


START = [("browser_open", {"path": "index.html"}), ("browser_screenshot", {})]
PLAY = [
    ("browser_click", {"target": "Play"}),
    ("browser_keys", {"keys": "ArrowLeft ArrowLeft"}),
    ("browser_wait", {"ms": 700}),
    ("browser_screenshot", {}),
]


def test_a_dead_game_shows_no_change_to_the_model(tmp_path: Path) -> None:
    opened, first, clicked, *_, last = play(tmp_path, DEAD_TETRIS, START + PLAY)
    assert "Buttons: Play." in opened and "Main canvas: 240x480" in opened
    assert "Listens to keys: yes" in opened and "Console: no new errors." in opened
    assert first.startswith("Screenshot 1 saved as evidence. First screenshot")
    assert clicked.startswith("Clicked Play.")
    assert "0% of the page changed (0% of the main canvas)" in last, last
    assert (tmp_path / "memory" / "selftest-1-2.png").read_bytes().startswith(PNG)


@pytest.mark.parametrize("html", [LIVE_TETRIS, COUNTER])
def test_a_working_page_shows_the_change(tmp_path: Path, html: str) -> None:
    steps = START + ([("browser_click", {"target": "Add one"})] if html == COUNTER else PLAY[:1])
    *_, last = play(tmp_path, html, [*steps, ("browser_wait", {"ms": 700}), *PLAY[3:]])
    assert "of the page changed" in last and "\n" in last
    assert " 0% of the page changed" not in last, last


def test_an_error_while_playing_reaches_the_model(tmp_path: Path) -> None:
    texts = play(tmp_path, ERROR_ON_PLAY, [*START, ("browser_click", {"target": "Start"})])
    assert "Console: no new errors." in texts[0]  # loading was clean
    assert "spawnPiece is not defined" in texts[-1], texts[-1]


def test_the_virtual_gamepad_drives_a_gamepad_game(tmp_path: Path) -> None:
    steps = [
        *START,
        ("gamepad_input", {"buttons": "a"}),
        ("gamepad_connect", {}),
        ("gamepad_input", {"buttons": "a", "axes": {"left_x": 1}, "hold_ms": 400}),
        ("browser_screenshot", {}),
        ("browser_dom", {"selector": "#status"}),
    ]
    opened, _, early, connected, held, shot, dom = play(tmp_path, GAMEPAD_GAME, steps)
    assert "Uses the Gamepad API: yes" in opened
    assert "not connected" in early
    assert connected.startswith("The virtual gamepad is connected.")
    assert "The page read the gamepad." in held
    assert " 0% of the page changed" not in shot and "of the page changed" in shot, shot
    assert "Controle conectado" in dom


def test_a_static_page_and_dom_inspection(tmp_path: Path) -> None:
    opened, shot, dom = play(tmp_path, STATIC, [*START, ("browser_dom", {"selector": "h1"})])
    assert "Buttons: none." in opened and "Main canvas: none." in opened
    assert "Listens to keys: no" in opened and "Uses the Gamepad API: no" in opened
    assert '"count": 1' in dom and "About us" in dom


def test_a_mission_concludes_through_the_models_own_test_in_chromium(tmp_path: Path) -> None:
    """End to end in a real browser: startup gate, then the executor's recorded self-test."""
    need_browser()
    llm = Executor(scripted(session(), report(True)))
    out: list[Mission] = []

    async def scenario(h: Harness) -> None:
        out.append(await approve(h, await open_mission(h, MISSION)))

    h = drive(tmp_path, scenario, llm=llm, issues=None)
    mission = out[0]
    assert mission.phase == "done", (mission.error, mission.validations)
    [verdict] = mission.validations
    startup = next(r for r in verdict.results if r.kind == "browser_runtime")
    assert startup.passed and verdict.screenshot == "index.html"
    record = verdict.selftest
    assert record and record.browser == "used" and all(s.ok for s in record.steps), record
    assert [s.tool for s in record.steps] == [name for name, _ in session()]
    folder = h.store.memory_path(mission.id)
    assert (folder / "selftest-1-2.png").read_bytes().startswith(PNG)
    assert GAME in Workspace(h.workspace_dir(mission)).read("index.html")
