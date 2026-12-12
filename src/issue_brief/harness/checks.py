"""Static delivery checks. Never import a generated module or run a generated program."""

import json
import os
import re
import shutil
import subprocess
import time
from html.parser import HTMLParser
from urllib.parse import unquote, urlsplit

from .artifacts import HTML
from .models import CriterionResult, ValidationResult
from .workspace import MAX_WORKSPACE_BYTES, Workspace, WorkspaceError


class References(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.links: list[tuple[str, str]] = []
        self.inline: list[tuple[str, str]] = []
        self.mode = ""

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        fields = dict(attrs)
        mode = ""
        if tag == "script":
            kind = (fields.get("type") or "").lower().strip()
            if kind not in ("", "module", "application/javascript", "text/javascript"):
                return
            mode = "module" if kind == "module" else "commonjs"
            self.mode = "" if fields.get("src") else mode
        for key in ("src", "poster", "href", "data"):
            if key == "href" and tag not in {"link", "image", "use"}:
                continue
            if key == "data" and tag != "object":
                continue
            if value := fields.get(key):
                self.links.append((value, mode))
        srcset = fields.get("srcset") or ""
        if "data:" not in srcset:
            self.links.extend((v.split()[0], "") for v in srcset.split(",") if v.strip())

    def handle_data(self, data: str) -> None:
        if self.mode and data.strip():
            self.inline.append((data, self.mode))

    def handle_endtag(self, tag: str) -> None:
        if tag == "script":
            self.mode = ""


def javascript(text: str, mode: str, deadline: float) -> tuple[str, bool]:
    node = shutil.which("node")
    if not node:
        return "Node.js unavailable", True
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        return "Syntax check timed out", True
    try:
        check = subprocess.run(
            [node, "--check", "--input-type=" + mode],
            input=text.encode(),
            capture_output=True,
            timeout=min(4, remaining),
            env={
                k: v
                for k, v in os.environ.items()
                if k.upper() not in {"NODE_OPTIONS", "NODE_PATH"}
            },
        )
    except (OSError, subprocess.TimeoutExpired):
        return "Node.js unavailable", True
    if not check.returncode:
        return "", False
    stderr = check.stderr.decode(errors="replace")
    error = re.search(r"SyntaxError: .*", stderr)
    if not error:
        return "Node.js unavailable", True
    message = error[0]
    if mode == "commonjs" and ("import statement" in message or "token 'export'" in message):
        message += ' · type="module"'
    line = re.search(r"\[stdin\]:(\d+)", stderr)
    return (f"{line[1]} · " if line else "") + message[:300], False


def invalid_number(value: str) -> None:
    raise ValueError(f"Invalid JSON number {value}")


def static_checks(workspace: Workspace, verdict: ValidationResult) -> None:
    deadline = time.monotonic() + 20
    modes: dict[str, set[str]] = {}
    scripts: dict[str, str] = {}

    def add(name: str, detail: str = "", unavailable: bool = False) -> None:
        verdict.results.append(
            CriterionResult(
                id=f"static_{len(verdict.results)}",
                kind="static",
                description=name,
                passed=not detail,
                detail=detail[:1200] or "Checked",
                unverified=unavailable,
            )
        )
        if detail:
            verdict.passed = False

    def read(name: str) -> bytes:
        with workspace.resolve(name).open("rb") as stream:
            data = stream.read(MAX_WORKSPACE_BYTES + 1)
        if len(data) > MAX_WORKSPACE_BYTES:
            raise ValueError("File too large")
        return data

    for path in workspace.files_under(workspace.root):
        name = path.relative_to(workspace.root).as_posix()
        ext = path.suffix.lower()
        try:
            if ext == ".json":
                json.loads(read(name), parse_constant=invalid_number)
            elif ext == ".py":
                compile(read(name), name, "exec", dont_inherit=True)
            elif ext in {".js", ".mjs", ".cjs"}:
                scripts[name] = read(name).decode("utf-8-sig")
                continue
            elif ext in HTML:
                page = References()
                page.feed(read(name).decode("utf-8-sig"))
                page.close()
                missing = []
                for ref, mode in page.links:
                    url = urlsplit(ref)
                    if url.scheme or url.netloc or not url.path:
                        continue
                    decoded = unquote(url.path)
                    base = workspace.root if decoded.startswith("/") else path.parent
                    candidate = (base / decoded.lstrip("/")).resolve()
                    if not candidate.is_relative_to(workspace.root) or not candidate.is_file():
                        missing.append("404 · " + ref)
                    elif mode:
                        rel = candidate.relative_to(workspace.root).as_posix()
                        modes.setdefault(rel, set()).add(mode)
                for index, (code, mode) in enumerate(page.inline, 1):
                    add(f"{name} · script {index}", *javascript(code, mode, deadline))
                add(name, "\n".join(missing))
                continue
            else:
                continue
            add(name)
        except SyntaxError as error:
            add(name, f"{error.lineno} · {error.msg}")
        except (OSError, ValueError, RecursionError, WorkspaceError) as error:
            add(name, str(error))

    for name, text in scripts.items():
        default = "commonjs" if name.lower().endswith(".cjs") else "module"
        for mode in sorted(modes.get(name, {default})):
            detail, unavailable = javascript(text, mode, deadline)
            if detail and name not in modes and name.lower().endswith(".js") and not unavailable:
                # Plain Node scripts may be valid CommonJS but invalid ES modules.
                fallback = javascript(text, "commonjs", deadline)
                if not fallback[0]:
                    detail = ""
            add(name, detail, unavailable)
