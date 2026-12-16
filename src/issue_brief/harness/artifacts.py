"""Read-only artifact previews and the browser startup gate of the final validation."""

import asyncio
import base64
import json
import logging
import os
import re
import subprocess
import sys
from pathlib import Path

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
    "style-src 'unsafe-inline' {root} https:; img-src data: {root} https:; "
    "font-src data: {root} https:; "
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


WEB_PAGE = frozenset({".html", ".htm"})


def open_file(path: Path) -> None:
    """Open a web page of the workspace in the default browser, straight from disk (no server).
    Only .html/.htm, so this can never launch a program."""
    if (
        not path.is_absolute()
        or path.suffix.lower() not in WEB_PAGE
        or not path.is_file()
        or path.resolve() != path
    ):
        raise OSError("Unavailable page.")
    if sys.platform == "win32":
        os.startfile(path)  # type: ignore[attr-defined]
    else:
        command = "open" if sys.platform == "darwin" else "xdg-open"
        subprocess.run([command, str(path)], check=True, timeout=8, capture_output=True)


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


def claims(texts: list[str]) -> str:
    """What the mission promises: "game", "interactive" or nothing. It decides which inputs the
    executor's self-test must cover; the page itself may add more (its controls, keys, gamepad)."""
    text = "\n".join(texts)
    if GAME.search(text):
        return "game"
    return "interactive" if INTERACTIVE.search(text) else ""


def mission_texts(mission_text: str, plan: Plan) -> list[str]:
    texts = [mission_text, plan.goal, *(c.description for c in plan.criteria)]
    for task in plan.tasks:
        texts += [task.title, task.objective, *task.done_when]
    return texts


def mission_claims(mission_text: str, plan: Plan) -> str:
    return claims(mission_texts(mission_text, plan))


def web_page(workspace: Workspace, entry: str = "") -> str:
    """The page to check: the approved entry when it is HTML, else the index nearest the root."""
    pages = [
        p.relative_to(workspace.root).as_posix()
        for p in workspace.files_under(workspace.root)
        if p.suffix.lower() in HTML
    ]
    if not pages:
        return ""
    if entry in pages:
        return entry
    return min(pages, key=lambda p: (Path(p).name.lower() != "index.html", p.count("/"), p))


async def capture(
    workspace: Workspace, memory: Path, verdict: ValidationResult, entry: str = ""
) -> None:
    """Mechanical gate: the web entry point loads and prints no errors while loading.

    The feedback is literal (the console or script error, a missing file). Whether the page works
    when used is not judged here: the executor tests that itself, with the browser tools.
    """
    try:
        name = web_page(workspace, entry)
        if not name:
            return
        bundle = {"entry": name, "files": snapshot(workspace, name)}
        png, errors = await asyncio.to_thread(render, json.dumps(bundle).encode())
        memory.mkdir(parents=True, exist_ok=True)
        (memory / f"validation-{verdict.attempt}.png").write_bytes(png)
        verdict.screenshot = name
    except (OSError, WorkspaceError, subprocess.SubprocessError, ValueError, KeyError) as error:
        stderr = getattr(error, "stderr", b"") or b""
        log.warning(
            "Browser check unavailable. Check the visual extra and Chromium installation. %s",
            stderr.decode(errors="replace")[-600:].strip() if isinstance(stderr, bytes) else "",
        )
        verdict.screenshot = ""
        errors = ["Browser check unavailable"]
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
    verdict.passed = verdict.passed and not errors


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


def render(data: bytes) -> tuple[bytes, list[str]]:
    # Run separately for Windows event-loop compatibility and a hard wall-clock limit.
    result = subprocess.run(
        [sys.executable, "-I", str(Path(__file__).with_name("render.py")), POLICY],
        input=data,
        capture_output=True,
        timeout=40,
        check=True,
    )
    output = json.loads(result.stdout)
    png = base64.b64decode(output["image"], validate=True)
    if not png.startswith(PNG):
        raise ValueError("Invalid screenshot.")
    return png, [str(e) for e in output["errors"]]
