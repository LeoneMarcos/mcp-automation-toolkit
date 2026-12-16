"""Self-validation: the executor tests its own work with tools the harness provides.

The harness does not judge abstract criteria from outside. It hands the executor a browser
(sandboxed Chromium with screenshots, clicks, keys, a virtual gamepad, the console and the DOM),
records what the executor does with it, and requires evidence that the test happened and covered
the artifact's main inputs. The conclusion (works or not, and why) is the executor's own; a
failure it diagnoses becomes the next correction plan, in its words.
"""

import asyncio
import base64
import contextlib
import json
import logging
import queue
import re
import subprocess
import sys
import tempfile
import threading
from collections.abc import Callable
from pathlib import Path
from typing import IO, Any, Protocol

from pydantic import ValidationError

from .artifacts import HTML, PNG, POLICY, snapshot
from .llm import extract_json
from .models import (
    CriterionResult,
    Judged,
    Plan,
    SelfTestRecord,
    SessionStep,
    VerificationReport,
)
from .workspace import Workspace, WorkspaceError

log = logging.getLogger(__name__)
STRING = {"type": "string"}
NUMBER = {"type": "number"}
SCRIPT = Path(__file__).with_name("browser_session.py")
GAMEPAD_WORDS = re.compile(
    r"\b(gamepads?|joysticks?|joypads?|controle de (?:v[ií]deo ?game|xbox|playstation|jogo)|"
    r"(?:game|xbox|playstation) controllers?|controle (?:xbox|playstation|ps[45]))\b",
    re.I,
)
BUTTON_NAMES = (
    "a b x y lb rb lt rt select back start ls rs up down left right home".split()
)  # standard mapping
AXIS_NAMES = ("left_x", "left_y", "right_x", "right_y")
SELF_TEST = "Self-test of the delivered work"
INTERACTIONS = {"browser_click", "browser_keys", "browser_type", "gamepad_input"}
MAX_WAIT_MS = 30_000  # per call; call again to wait longer
MAX_HOLD_MS = 5_000


def function(
    name: str, description: str, properties: dict[str, object], required: list[str]
) -> dict[str, object]:
    return {
        "type": "function",
        "function": {
            "name": name,
            "description": description,
            "parameters": {"type": "object", "properties": properties, "required": required},
        },
    }


BROWSER_TOOLS: list[dict[str, object]] = [
    function(
        "browser_open",
        "Serve a workspace HTML page in a sandboxed Chromium (1280x720, offline) and open it. "
        "Reports its controls, whether it listens to keys or the Gamepad API, and its text.",
        {"path": STRING},
        [],
    ),
    function(
        "browser_screenshot",
        "Save a screenshot as evidence. Tells you how much of the page and of the main canvas "
        "changed since the previous screenshot, and the visible text.",
        {},
        [],
    ),
    function(
        "browser_click",
        "Click an element: a CSS selector, its visible text, 'canvas', 'page' or 'x,y' pixels.",
        {"target": STRING},
        ["target"],
    ),
    function(
        "browser_keys",
        "Press keys one after another, e.g. 'ArrowLeft ArrowLeft Space Enter KeyW'. "
        "hold_ms is how long each key stays down (default 80).",
        {"keys": STRING, "hold_ms": NUMBER},
        ["keys"],
    ),
    function("browser_type", "Type text into the focused element.", {"text": STRING}, ["text"]),
    function(
        "gamepad_connect",
        "Connect a virtual standard gamepad. The page receives 'gamepadconnected' and sees it in "
        "navigator.getGamepads().",
        {},
        [],
    ),
    function(
        "gamepad_input",
        "Hold gamepad buttons and/or axes for hold_ms (default 200), then release them. Buttons: "
        + ", ".join(BUTTON_NAMES)
        + ". Axes (-1 to 1): "
        + ", ".join(AXIS_NAMES)
        + '. Example: buttons "a start", axes {"left_x": 1}.',
        {"buttons": STRING, "axes": {"type": "object"}, "hold_ms": NUMBER},
        [],
    ),
    function(
        "browser_wait", "Let the page run in real time (ms, default 500).", {"ms": NUMBER}, []
    ),
    function("browser_console", "Read console and script errors not yet reported.", {}, []),
    function(
        "browser_dom",
        "Inspect the DOM: elements matching a CSS selector (tag, id, text, value, visibility, box)."
        " Without a selector, a summary of the page's controls.",
        {"selector": STRING},
        [],
    ),
]


class BrowserUnavailable(Exception):
    """Playwright or Chromium cannot run here. The self-test cannot happen: not verified."""


class Browser(Protocol):
    def request(self, command: dict[str, Any], timeout: float) -> dict[str, Any]: ...

    def close(self) -> None: ...


class BrowserProcess:
    """The browser_session.py subprocess, one JSON line per command. Windows-safe: plain pipes,
    a reader thread and per-command timeouts instead of asyncio subprocesses."""

    def __init__(self) -> None:
        self.errors: IO[bytes] = tempfile.TemporaryFile()
        try:
            self.proc = subprocess.Popen(
                [sys.executable, "-I", str(SCRIPT), POLICY],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=self.errors,
            )
        except OSError as error:
            self.errors.close()
            raise BrowserUnavailable(str(error)) from None
        self.lines: queue.Queue[bytes] = queue.Queue()
        threading.Thread(target=self.read, daemon=True).start()
        ready = self.answer(60)
        if not ready.get("ok"):
            self.close()
            raise BrowserUnavailable(str(ready.get("error", "the browser did not start")))

    def read(self) -> None:
        assert self.proc.stdout is not None
        for line in self.proc.stdout:
            self.lines.put(line)
        self.lines.put(b"")

    def stderr_tail(self) -> str:
        with contextlib.suppress(OSError, ValueError):
            self.errors.seek(0)
            return self.errors.read().decode(errors="replace")[-600:].strip()
        return ""

    def answer(self, timeout: float) -> dict[str, Any]:
        try:
            line = self.lines.get(timeout=timeout)
        except queue.Empty:
            self.close()
            raise BrowserUnavailable("the browser stopped responding") from None
        if not line:
            tail = self.stderr_tail()
            self.close()
            raise BrowserUnavailable("the browser process ended" + (f": {tail}" if tail else ""))
        data: dict[str, Any] = json.loads(line)
        return data

    def request(self, command: dict[str, Any], timeout: float) -> dict[str, Any]:
        assert self.proc.stdin is not None
        try:
            self.proc.stdin.write(json.dumps(command).encode() + b"\n")
            self.proc.stdin.flush()
        except OSError:
            self.close()
            raise BrowserUnavailable("the browser process ended") from None
        return self.answer(timeout)

    def close(self) -> None:
        with contextlib.suppress(OSError, ValueError):
            if self.proc.poll() is None and self.proc.stdin is not None:
                self.proc.stdin.write(b'{"op": "close"}\n')
                self.proc.stdin.flush()
        with contextlib.suppress(subprocess.TimeoutExpired):
            self.proc.wait(timeout=10)
        if self.proc.poll() is None:
            self.proc.kill()
            self.proc.wait()
        with contextlib.suppress(OSError):
            self.errors.close()


def start_browser() -> Browser:
    return BrowserProcess()


def pages_of(workspace: Workspace) -> list[str]:
    return [
        p.relative_to(workspace.root).as_posix()
        for p in workspace.files_under(workspace.root)
        if p.suffix.lower() in HTML
    ]


def wants_gamepad(texts: list[str]) -> bool:
    return bool(GAMEPAD_WORDS.search("\n".join(texts)))


# Evidence gaps. The codes are stored (and translated by the UI); the model gets the sentence.
GAPS = {
    "not_opened": "you never opened {entry} with browser_open",
    "no_screenshot": "you took no screenshot of {entry} with browser_screenshot",
    "no_interaction": "you did not use its controls (browser_click, browser_keys or browser_type)",
    "no_screenshot_after_interaction": "you took no screenshot after using its controls",
    "no_gamepad": "it is meant for a gamepad, and you did not drive it with gamepad_connect and "
    "gamepad_input",
    "no_tools": "you did not read or run what you delivered (read_file, run_command)",
    "no_report": 'your last reply was not the JSON report {"tested": [...], "observed": [...], '
    '"works": true or false, "diagnosis": "..."}',
}


def short(value: object, width: int = 80) -> str:
    text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
    return text if len(text) <= width else text[: width - 1] + "…"


class SelfTest:
    """The executor's self-test tools for one validation attempt, and the session record."""

    def __init__(
        self,
        workspace: Workspace,
        memory: Path,
        attempt: int,
        entry: str,
        needs: list[str],
        starter: Callable[[], Browser] | None = None,
    ) -> None:
        self.workspace, self.memory, self.attempt = workspace, memory, attempt
        self.starter = starter or start_browser
        self.browser: Browser | None = None
        self.record = SelfTestRecord(
            entry=entry, browser="used" if entry else "not_needed", needs=list(needs)
        )
        self.tool_calls = 0
        self.unavailable = ""

    @property
    def web(self) -> bool:
        return bool(self.record.entry)

    def schemas(self) -> list[dict[str, object]]:
        return BROWSER_TOOLS if self.web else []

    def handles(self, name: str) -> bool:
        return self.web and any(name == s["function"]["name"] for s in BROWSER_TOOLS)  # type: ignore[index]

    def counted(self) -> None:
        """Any tool use during the self-test (also read_file or run_command)."""
        self.tool_calls += 1

    async def call(self, name: str, args: dict[str, object]) -> str:
        step = SessionStep(n=len(self.record.steps) + 1, tool=name, args=self.args_text(args))
        self.record.steps.append(step)
        try:
            text = await self.dispatch(name, args, step)
        except (ValueError, KeyError, WorkspaceError) as error:
            step.ok, step.result = False, short(str(error), 200)
            raise WorkspaceError(str(error)) from None
        except BrowserUnavailable as error:
            self.unavailable = str(error)
            self.record.browser = "unavailable"
            self.browser = None
            step.ok, step.result = False, "browser unavailable"
            log.warning("Self-test browser unavailable: %s", error)
            raise WorkspaceError(
                "The browser is unavailable on this machine, so this test cannot run here. "
                "Report what you could check."
            ) from None
        step.result = short(text.split("\n")[0], 200)
        return text

    @staticmethod
    def args_text(args: dict[str, object]) -> str:
        return " ".join(f"{k}={short(v, 60)}" for k, v in args.items())[:200]

    async def send(self, command: dict[str, Any], timeout: float) -> dict[str, Any]:
        if self.unavailable:
            raise BrowserUnavailable(self.unavailable)
        if self.browser is None:
            self.browser = await asyncio.to_thread(self.starter)
        data = await asyncio.to_thread(self.browser.request, command, timeout)
        if not data.get("ok"):
            raise ValueError(str(data.get("error", "the browser refused the command")))
        return data

    @staticmethod
    def console(data: dict[str, Any]) -> str:
        errors = [str(e) for e in data.get("console", [])]
        if not errors:
            return "Console: no new errors."
        return "Console errors since the last action:\n" + "\n".join(f"- {e}" for e in errors)

    async def dispatch(self, name: str, args: dict[str, object], step: SessionStep) -> str:
        def text(key: str, default: str = "") -> str:
            value = args.get(key, default)
            if not isinstance(value, str):
                raise ValueError(f"Argument '{key}' must be a string.")
            return value

        def number(key: str, default: int, top: int) -> int:
            value = args.get(key, default)
            if isinstance(value, str) and value.strip().isdigit():
                value = int(value)
            if isinstance(value, bool) or not isinstance(value, int | float):
                raise ValueError(f"Argument '{key}' must be a number.")
            return max(0, min(top, int(value)))

        if name == "browser_open":
            path = text("path") or self.record.entry
            pages = pages_of(self.workspace)
            if path not in pages:
                raise ValueError(f"{path} is not an HTML page of the workspace: {pages[:12]}")
            files = {k: list(v) for k, v in snapshot(self.workspace, path).items()}
            data = await self.send({"op": "open", "entry": path, "files": files}, 60)
            survey = data["survey"]
            if survey.get("buttons") or survey.get("inputs") or survey.get("canvas"):
                self.need("interaction")
            if survey.get("keys"):
                self.need("interaction")
            if survey.get("gamepad"):
                self.need("gamepad")
            step.args = path
            canvas = survey.get("canvas") or []
            lines = [
                f"Opened {path}. Title: {survey.get('title') or '(none)'}.",
                "Buttons: " + (", ".join(survey.get("buttons") or []) or "none") + ".",
                f"Inputs: {survey.get('inputs', 0)}.",
                "Main canvas: "
                + (f"{canvas[2]}x{canvas[3]} at ({canvas[0]}, {canvas[1]})" if canvas else "none")
                + ".",
                "Listens to keys: " + ("yes" if survey.get("keys") else "no") + ".",
                "Uses the Gamepad API: " + ("yes" if survey.get("gamepad") else "no") + ".",
                "Visible text: " + (str(data.get("text")) or "(none)"),
                self.console(data),
            ]
            return "\n".join(lines)
        if name == "browser_screenshot":
            data = await self.send({"op": "screenshot"}, 40)
            png = base64.b64decode(str(data["image"]), validate=True)
            if not png.startswith(PNG):
                raise ValueError("The browser returned an invalid screenshot.")
            number_ = 1 + sum(1 for s in self.record.steps if s.shot)
            self.memory.mkdir(parents=True, exist_ok=True)
            (self.memory / f"selftest-{self.attempt}-{number_}.png").write_bytes(png)
            step.shot = number_
            change = data.get("change")
            if change is None:
                compared = "First screenshot of this page."
            else:
                canvas = change.get("canvas")
                compared = (
                    f"Compared with the previous screenshot: {percent(change['page'])} of the "
                    "page changed"
                    + (f" ({percent(canvas)} of the main canvas)." if canvas is not None else ".")
                )
            return (
                f"Screenshot {number_} saved as evidence. {compared}\n"
                f"Visible text: {data.get('text') or '(none)'}\n{self.console(data)}"
            )
        if name == "browser_click":
            data = await self.send({"op": "click", "target": text("target")}, 20)
            return f"Clicked {data.get('clicked')}.\n{self.console(data)}"
        if name == "browser_keys":
            keys = [k for k in re.split(r"[\s,]+", text("keys")) if k]
            if not keys:
                raise ValueError("Name at least one key.")
            hold = number("hold_ms", 80, MAX_HOLD_MS)
            data = await self.send(
                {"op": "keys", "keys": keys, "hold_ms": hold}, 20 + len(keys) * (hold + 50) / 1000
            )
            return f"Pressed {' '.join(keys)}.\n{self.console(data)}"
        if name == "browser_type":
            data = await self.send({"op": "type", "text": text("text")}, 20)
            return f"Typed {data.get('typed')} characters.\n{self.console(data)}"
        if name == "gamepad_connect":
            data = await self.send({"op": "gamepad_connect"}, 20)
            state = "was already connected" if data.get("already") else "is connected"
            return f"The virtual gamepad {state}.\n{self.console(data)}"
        if name == "gamepad_input":
            raw = args.get("buttons", "")
            names = raw if isinstance(raw, list) else re.split(r"[\s,]+", str(raw))
            buttons = [str(b).strip().lower() for b in names if str(b).strip()]
            unknown = [b for b in buttons if b not in BUTTON_NAMES]
            axes = args.get("axes") or {}
            if not isinstance(axes, dict):
                raise ValueError('axes must be an object such as {"left_x": 1}.')
            unknown += [a for a in axes if a not in AXIS_NAMES]
            if unknown:
                raise ValueError(
                    f"Unknown gamepad input {unknown}. Buttons: {', '.join(BUTTON_NAMES)}; "
                    f"axes: {', '.join(AXIS_NAMES)}."
                )
            if not buttons and not axes:
                raise ValueError("Name at least one button or axis.")
            hold = number("hold_ms", 200, MAX_HOLD_MS)
            values = {str(k): float(v) for k, v in axes.items()}
            command = {"op": "gamepad", "buttons": buttons, "axes": values, "hold_ms": hold}
            data = await self.send(command, 20 + hold / 1000)
            polled = (
                "The page read the gamepad."
                if data.get("polled")
                else ("The page has not read navigator.getGamepads() yet.")
            )
            what = " ".join(buttons) + (f" axes {values}" if values else "")
            return f"Held {what.strip()} for {hold} ms, then released. {polled}\n" + self.console(
                data
            )
        if name == "browser_wait":
            ms = number("ms", 500, MAX_WAIT_MS)
            data = await self.send({"op": "wait", "ms": ms}, 20 + ms / 1000)
            return f"Waited {ms} ms.\n{self.console(data)}"
        if name == "browser_console":
            data = await self.send({"op": "console"}, 20)
            return self.console(data)
        if name == "browser_dom":
            data = await self.send({"op": "dom", "selector": text("selector")}, 20)
            data.pop("ok", None)
            data.pop("console", None)
            return json.dumps(data, ensure_ascii=False)[:6000]
        raise ValueError(f"Unknown tool: {name}")

    def need(self, what: str) -> None:
        if what not in self.record.needs:
            self.record.needs.append(what)

    def gaps(self, report: VerificationReport | None) -> list[str]:
        """What is missing before the executor's conclusion can be accepted. Mechanical only:
        whether things happened, never whether the work is good."""
        steps = [s for s in self.record.steps if s.ok]
        found: list[str] = []
        if self.web:
            opened = [
                s.n for s in steps if s.tool == "browser_open" and s.args == self.record.entry
            ]
            shots = [s.n for s in steps if s.shot and opened and s.n > opened[0]]
            acted = [s.n for s in steps if s.tool in INTERACTIONS and opened and s.n > opened[0]]
            if not opened:
                found.append("not_opened")
            elif not shots:
                found.append("no_screenshot")
            if opened and "interaction" in self.record.needs:
                if not acted:
                    found.append("no_interaction")
                elif not any(n > acted[0] for n in shots):
                    found.append("no_screenshot_after_interaction")
            if opened and "gamepad" in self.record.needs:
                if not any(s.tool == "gamepad_input" for s in steps):
                    found.append("no_gamepad")
        elif not self.tool_calls:
            found.append("no_tools")
        if report is None:
            found.append("no_report")
        return found

    def gap_message(self, codes: list[str]) -> str:
        reasons = [GAPS[c].replace("{entry}", self.record.entry) for c in codes]
        return (
            "The harness cannot accept your conclusion yet, because "
            + "; ".join(reasons)
            + ". Continue the self-test with the tools, then reply without tools with the JSON "
            "report."
        )

    async def close(self) -> None:
        if self.browser is not None:
            browser, self.browser = self.browser, None
            await asyncio.to_thread(browser.close)


def percent(value: float) -> str:
    return f"{value * 100:.1f}%" if value else "0%"


def parse_report(text: str) -> VerificationReport | None:
    try:
        return VerificationReport.model_validate_json(extract_json(text))
    except (ValueError, ValidationError):
        return None


NEEDS = {
    "page": "open {entry} with browser_open and look at it with browser_screenshot",
    "interaction": "use its controls (browser_click, browser_keys or browser_type) and take a "
    "screenshot afterwards",
    "gamepad": "drive it with the virtual gamepad (gamepad_connect, then gamepad_input)",
}


def self_test_prompt(tester: SelfTest, checklist: list[str], files: list[str], attempt: int) -> str:
    record = tester.record
    if tester.web:
        cover = [NEEDS[n].format(entry=record.entry) for n in ("page", *record.needs) if n in NEEDS]
        cover.append(
            "and also use any other control it offers once you open it (the harness adds what "
            "the page shows: buttons, keys, gamepad)"
        )
        tools = (
            "Tools for this test: browser_open serves the page in a sandboxed Chromium; "
            "browser_screenshot saves a capture as evidence and tells you what changed since "
            "the previous one; browser_click, browser_keys and browser_type act like a person; "
            "gamepad_connect and gamepad_input drive a virtual standard gamepad through the "
            "Gamepad API; browser_wait lets it run; browser_console and browser_dom show errors "
            "and page state. read_file, list_files and run_command also work."
        )
    else:
        cover = ["read or run what you delivered (read_file, run_command) before reporting"]
        tools = "Tools for this test: read_file, list_files and run_command."
    lines = [
        f"{SELF_TEST} (attempt {attempt})",
        "The work is built and passed the mechanical checks (required files, syntax, the page "
        "loads without console errors). Now test it yourself, the way a person would use it, "
        "and decide whether it works. Nobody grades it from outside: your conclusion and your "
        "diagnosis are what count.",
        "Checklist from the approved plan (it guides what you test):",
        *[f"- {item}" for item in checklist],
        tools,
        "You cannot change files during the test. If something is wrong, say exactly what in "
        "the diagnosis: you fix it right after.",
        "The harness records this session as evidence. It must at least: " + "; ".join(cover) + ".",
        'When you are done, reply without tools with JSON: {"tested": ["what you did"], '
        '"observed": ["what you saw"], "works": true or false, "diagnosis": "..."}. If works '
        "is false, the diagnosis names the specific problem you found and where to fix it "
        "(file, function, what to change). Use the mission's language.",
        "Workspace now: " + (", ".join(files[:40]) if files else "(empty)"),
    ]
    return "\n".join(lines)


def result_row(record: SelfTestRecord, unavailable: str = "") -> CriterionResult:
    """The self-test line of the validation card: the executor's own conclusion."""
    report = record.report
    if unavailable or record.browser == "unavailable":
        return CriterionResult(
            id="self_test",
            kind="self_test",
            description="Self-test",
            passed=False,
            unverified=True,
            detail="Self-test could not run: browser unavailable",
        )
    if report is None:
        return CriterionResult(
            id="self_test",
            kind="self_test",
            description="Self-test",
            passed=False,
            detail="No self-test report",
        )
    detail = report.diagnosis.strip() or (
        "Works, by the executor's own test" if report.works else "Does not work"
    )
    return CriterionResult(
        id="self_test",
        kind="self_test",
        description="Self-test",
        passed=report.works,
        detail=detail,
    )


def not_tested(plan: Plan) -> list[CriterionResult]:
    """With the self-test off, a judged criterion is listed as not tested, never as passed by a
    check that did not happen. It does not block the mission."""
    return [
        CriterionResult(
            id=c.id,
            kind="judged",
            description=c.description,
            passed=True,
            detail="Not tested automatically.",
            unverified=True,
        )
        for c in plan.criteria
        if isinstance(c, Judged)
    ]
