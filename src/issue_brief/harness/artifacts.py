"""Read-only artifact previews and optional visual evidence for the final validation."""

import asyncio
import base64
import json
import logging
import os
import re
import subprocess
import sys
from pathlib import Path
from typing import Any

from .models import CriterionResult, Plan, ValidationResult
from .workspace import MAX_FILE_BYTES, MAX_WORKSPACE_BYTES, Workspace, WorkspaceError

HTML = {".htm", ".html"}
PNG = b"\x89PNG\r\n\x1a\n"
IMAGES = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".gif": "image/gif",
    ".webp": "image/webp",
    ".avif": "image/avif",
}
RESOURCES = {
    **IMAGES,
    ".js": "text/javascript",
    ".mjs": "text/javascript",
    ".css": "text/css",
    ".json": "application/json",
    ".woff2": "font/woff2",
    ".mp3": "audio/mpeg",
    ".wav": "audio/wav",
    ".ogg": "audio/ogg",
}
# Even if opened outside the iframe, untrusted HTML has an opaque origin and no API access.
POLICY = (
    "sandbox allow-scripts; default-src 'none'; script-src 'unsafe-inline' {root}; "
    "style-src 'unsafe-inline' {root}; img-src data: {root}; font-src data: {root}; "
    "media-src data: {root}; connect-src {root}; "
    "base-uri 'none'; form-action 'none'; frame-ancestors 'self'"
)
HEADERS = {
    "Access-Control-Allow-Origin": "null",
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
    "Cache-Control": "no-store",
    "X-DNS-Prefetch-Control": "off",
}
log = logging.getLogger(__name__)


def artifact(workspace: Workspace, name: str) -> tuple[bytes, str]:
    path = workspace.resolve(name)
    suffix = path.suffix.lower()
    mime = "text/html" if suffix in HTML else RESOURCES.get(suffix)
    if not mime or not path.is_file():
        raise WorkspaceError("Not a previewable file.")
    limit = MAX_FILE_BYTES if suffix in HTML else MAX_WORKSPACE_BYTES
    with path.open("rb") as stream:
        data = stream.read(limit + 1)
    if len(data) > limit:
        raise WorkspaceError("File too large.")
    return data, mime


def open_folder(folder: Path) -> None:
    if not folder.is_absolute() or not folder.is_dir() or folder.resolve() != folder:
        raise OSError("Unavailable workspace.")
    if sys.platform == "win32":
        os.startfile(folder, "explore")  # type: ignore[attr-defined]
    else:
        command = "open" if sys.platform == "darwin" else "xdg-open"
        subprocess.run([command, str(folder)], check=True, timeout=8, capture_output=True)


GAME = re.compile(
    r"\b(games?|jogos?|jogar|jog[aá]vel|playable|tetris|snake|pong|breakout|arcade)\b", re.I
)
INTERACTIVE = re.compile(
    r"\b(interactive|interativ\w*|click\w*|cli(?:que|car|ca)\w*|keyboard|teclado|teclas?|"
    r"arrow keys|setas|score|placar|pontua\w*|controls|controles|play)\b",
    re.I,
)
SEEN = {
    "canvas": "canvas",
    "pixels": "screen",
    "dom": "page text",
    "input": "field content",
    "navigation": "navigation",
}
HINT_STILL = (
    "The page renders but does not react. Check that the start handler runs and that the "
    "loop (requestAnimationFrame or setInterval) updates and redraws the state."
)
HINT_GAME = (
    "The canvas did not redraw after the start and the keys. Check that the game loop keeps "
    "running and that the keys change the game state."
)


def claims(texts: list[str]) -> str:
    """What the mission promises: "game", "interactive" or nothing. Silence never passes."""
    text = "\n".join(texts)
    if GAME.search(text):
        return "game"
    return "interactive" if INTERACTIVE.search(text) else ""


def mission_claims(mission_text: str, plan: Plan) -> str:
    texts = [mission_text, plan.goal, *(c.description for c in plan.criteria)]
    for task in plan.tasks:
        texts += [task.title, task.objective, *task.done_when]
    return claims(texts)


def did(actions: list[str]) -> str:
    parts = []
    for action in actions:
        kind, _, value = action.partition(":")
        if kind == "type":
            parts.append("typed in a field")
        elif kind == "click":
            parts.append(
                {"canvas": "clicked the canvas", "page": "clicked the page"}.get(
                    value, f"clicked “{value}”"
                )
            )
        elif kind == "keys":
            parts.append("pressed arrows, Space, WASD and Enter")
        elif kind == "wait":
            parts.append(f"waited {int(value) / 1000:g} s")
    return "Did: " + " · ".join(parts)


def flow_result(flow: dict[str, Any] | None, claim: str) -> CriterionResult:
    """The verdict of the interaction test, from the facts the renderer observed."""

    def row(passed: bool, lines: list[str], unverified: bool = False) -> CriterionResult:
        return CriterionResult(
            id="browser_flow",
            kind="browser_flow",
            description="Interaction test",
            passed=passed,
            unverified=unverified,
            detail="\n".join(lines)[:1200],
        )

    if flow is None:
        return row(False, ["Browser check unavailable"], unverified=True)
    if not flow.get("applicable"):
        return row(True, ["Not applicable: static page with no controls to test"])
    if flow.get("incomplete"):
        return row(False, ["Interaction test could not finish"], unverified=True)
    changed = [SEEN[c] for c in flow.get("changed", []) if c in SEEN]
    seen = "Seen: " + (", ".join(changed) if changed else "nothing changed")
    errors = [str(e) for e in flow.get("errors", [])][:8]
    lines = [did(flow.get("actions", [])), seen]
    if errors:
        return row(False, ["Errors during the interaction", *lines, *errors])
    if not changed:
        return row(False, ["No observable change after the interaction", *lines, HINT_STILL])
    if claim == "game" and flow.get("canvas_live") is False:
        return row(False, ["The game screen stopped changing after the start", *lines, HINT_GAME])
    return row(True, ["Responded to the interaction", *lines])


async def capture(
    workspace: Workspace,
    memory: Path,
    verdict: ValidationResult,
    entry: str = "",
    claim: str = "",
) -> None:
    """Run the web entry point inside the existing gate. Missing evidence cannot pass.

    An interactive page is also played with: its start control is clicked, keys are pressed and
    the result is compared with the startup capture. A page that cannot prove it reacts fails.
    """
    flow: dict[str, Any] | None = None
    try:
        pages = [
            p.relative_to(workspace.root).as_posix()
            for p in workspace.files_under(workspace.root)
            if p.suffix.lower() in HTML
        ]
        if not pages:
            return
        name = (
            entry
            if entry in pages
            else min(pages, key=lambda p: (Path(p).name.lower() != "index.html", p.count("/"), p))
        )
        bundle = {
            "entry": name,
            "files": snapshot(workspace, name),
            "flow": True,
            "claimed": bool(claim),
        }
        png, errors, flow = await asyncio.to_thread(render, json.dumps(bundle).encode())
        memory.mkdir(parents=True, exist_ok=True)
        (memory / f"validation-{verdict.attempt}.png").write_bytes(png)
        verdict.screenshot = name
        after = base64.b64decode((flow or {}).get("after") or "", validate=True)
        if after.startswith(PNG):
            (memory / f"validation-{verdict.attempt}-after.png").write_bytes(after)
            verdict.after_screenshot = True
    except (OSError, WorkspaceError, subprocess.SubprocessError, ValueError, KeyError) as error:
        stderr = getattr(error, "stderr", b"") or b""
        log.warning(
            "Browser check unavailable. Check the visual extra and Chromium installation. %s",
            stderr.decode(errors="replace")[-600:].strip() if isinstance(stderr, bytes) else "",
        )
        verdict.screenshot = ""
        verdict.after_screenshot = False
        errors = ["Browser check unavailable"]
        flow = None
    verdict.results.append(
        CriterionResult(
            id="browser_runtime",
            kind="browser_runtime",
            description="Browser startup",
            passed=not errors,
            unverified=verdict.screenshot == "",
            detail="\n".join(errors) or "No startup errors detected",
        )
    )
    interaction = flow_result(flow, claim)
    verdict.results.append(interaction)
    verdict.passed = verdict.passed and not errors and interaction.passed


def snapshot(workspace: Workspace, name: str) -> dict[str, tuple[str, str]]:
    """Send the renderer a bounded snapshot, never a filesystem path or a real origin."""
    files = {}
    remaining = MAX_WORKSPACE_BYTES
    for path in [name, *workspace.listing()]:
        if path != name and Path(path).suffix.lower() not in RESOURCES:
            continue
        if path in files or path.endswith("/"):
            continue
        data, mime = artifact(workspace, path)
        remaining -= len(data)
        if remaining < 0:
            raise ValueError("Preview exceeds workspace limit.")
        files[path] = (mime, base64.b64encode(data).decode("ascii"))
    return files


def render(data: bytes) -> tuple[bytes, list[str], dict[str, Any] | None]:
    # Run separately for Windows event-loop compatibility and a hard wall-clock limit.
    result = subprocess.run(
        [sys.executable, "-I", str(Path(__file__).with_name("render.py")), POLICY],
        input=data,
        capture_output=True,
        timeout=40,  # startup, interaction (about 4 s) and the pixel comparison
        check=True,
    )
    output = json.loads(result.stdout)
    png = base64.b64decode(output["image"], validate=True)
    if not png.startswith(PNG):
        raise ValueError("Invalid screenshot.")
    flow = output.get("flow")
    return png, output["errors"], flow if isinstance(flow, dict) else None
