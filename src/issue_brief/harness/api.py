"""Local web UI and JSON API for the harness. Loopback only; same FastAPI stack as triage."""

import asyncio
import hmac
import logging
import os
import re
import secrets
import socket
import subprocess
import sys
import threading
import time
import webbrowser
from collections.abc import Callable
from contextlib import asynccontextmanager
from importlib import resources
from pathlib import Path
from typing import Annotated
from urllib.parse import urlsplit

import uvicorn
from dotenv import load_dotenv
from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse, PlainTextResponse, Response
from pydantic import Field

from ..api import create_app, source_from_env
from ..domain import StrictModel
from .artifacts import HEADERS, POLICY, WEB_PAGE, artifact, open_file, open_folder
from .config import Backend, Effort, Settings
from .llm import BackendError, installed_models
from .mission import Harness, Rejected
from .prefs import PreferenceError
from .store import MISSION_ID
from .workspace import Workspace, WorkspaceError

log = logging.getLogger("issue_brief.harness.api")
LOCAL_HOSTS = {"127.0.0.1", "localhost", "::1"}
MAX_SCHEDULES = 20
# The page loads only its own files: no CDN, no inline script or style, nothing from other origins.
PAGE_POLICY = (
    "default-src 'none'; script-src 'self'; style-src 'self'; font-src 'self'; "
    "img-src 'self' data:; connect-src 'self'; base-uri 'none'; form-action 'none'; "
    "frame-src 'self'; frame-ancestors 'none'"
)


class OpenPage(StrictModel):
    name: Annotated[str, Field(min_length=1, max_length=200)]


class NewMission(StrictModel):
    mission: Annotated[str, Field(min_length=1, max_length=4000)]
    backend: Backend | None = None
    model: Annotated[str, Field(max_length=100)] = ""
    effort: Effort | None = None


class Answers(StrictModel):
    # One string per question; a multi-select question sends the list of what was chosen.
    answers: dict[
        str,
        Annotated[str, Field(max_length=500)]
        | Annotated[list[Annotated[str, Field(max_length=500)]], Field(max_length=8)],
    ]


class Approval(StrictModel):
    call_id: Annotated[str, Field(max_length=40)]
    plan_hash: Annotated[str, Field(max_length=40)]


class NewSchedule(StrictModel):
    mission: Annotated[str, Field(min_length=1, max_length=4000)]
    every_minutes: Annotated[int, Field(ge=1, le=7 * 24 * 60, strict=True)]
    start_in_minutes: Annotated[int, Field(ge=0, le=7 * 24 * 60, strict=True)] | None = None
    backend: Backend | None = None
    model: Annotated[str, Field(max_length=100)] = ""
    effort: Effort | None = None


class Instructions(StrictModel):
    text: Annotated[str, Field(max_length=4000)]


class WorkspaceBase(StrictModel):
    path: Annotated[str, Field(max_length=500)] | None = None  # None: back to the default folder


class Resume(StrictModel):
    pause_id: Annotated[str, Field(min_length=1, max_length=40)]


class ModelChoice(StrictModel):
    backend: Backend
    model: Annotated[str, Field(max_length=100)] = ""
    effort: Effort


class Revision(StrictModel):
    feedback: Annotated[str, Field(max_length=500)]


def mission_id(value: str) -> str:
    if not MISSION_ID.match(value):
        raise HTTPException(404, "Missão não encontrada.")
    return value


def add_harness(app: FastAPI, harness: Harness, token: str) -> FastAPI:
    """Attach the harness routes. Writes need the page's token; every request needs a local Host."""

    async def local_only(request: Request) -> None:
        # Refusing foreign Host headers blocks DNS-rebinding pages from reaching this server.
        host = urlsplit("//" + request.headers.get("host", "")).hostname
        if host not in LOCAL_HOSTS:
            raise HTTPException(403, "Local access only.")

    async def writer(request: Request) -> None:
        await local_only(request)
        supplied = request.headers.get("x-harness-token", "")
        if not secrets.compare_digest(supplied, token):
            raise HTTPException(403, "Missing or wrong token.")
        origin = request.headers.get("origin")
        if origin is not None and origin != f"{request.url.scheme}://{request.headers.get('host')}":
            raise HTTPException(403, "Cross-origin request refused.")

    read, write = [Depends(local_only)], [Depends(writer)]

    def guarded(error: Rejected) -> HTTPException:
        return HTTPException(error.status, str(error))

    @app.get("/", response_class=HTMLResponse, dependencies=read)
    @app.get("/ui", response_class=HTMLResponse, dependencies=read)
    async def index() -> HTMLResponse:
        page = resources.files(__package__).joinpath("static/index.html").read_text("utf-8")
        return HTMLResponse(
            page.replace("__HARNESS_TOKEN__", token),
            headers={"Cache-Control": "no-store", "Content-Security-Policy": PAGE_POLICY},
        )

    static = {
        "app.css": "text/css",
        "i18n.js": "text/javascript",
        "app.js": "text/javascript",
        "think.js": "text/javascript",
        "theme.js": "text/javascript",
        "icons.svg": "image/svg+xml",
        "inter.woff2": "font/woff2",
        "logo.svg": "image/svg+xml",
    }

    @app.get("/static/{name}", dependencies=read)
    async def asset(name: str) -> Response:
        kind = static.get(name)
        if kind is None:
            raise HTTPException(404, "Unknown asset.")
        data = resources.files(__package__).joinpath("static", name).read_bytes()
        return Response(data, media_type=kind, headers={"Cache-Control": "no-cache"})

    def workspace_info() -> dict[str, object]:
        prefs = harness.prefs
        return {
            "base": str(prefs.base),
            "default": str(prefs.default_base),
            "is_default": prefs.is_default,
            "layout": str(prefs.base / "<title>-<id>" / "workspace"),
        }

    @app.get("/harness/workspace", dependencies=read)
    async def workspace_base() -> dict[str, object]:
        return workspace_info()

    @app.put("/harness/workspace", dependencies=write)
    async def set_workspace_base(body: WorkspaceBase) -> dict[str, object]:
        try:
            harness.prefs.set_workspace_base(body.path)
        except PreferenceError as error:
            raise HTTPException(422, str(error)) from None
        return workspace_info()

    @app.get("/harness/config", dependencies=read)
    async def config() -> dict[str, object]:
        s = harness.settings
        return {
            "backend": s.backend,
            "effort": s.effort,
            "backends": ["offline", "ollama", "lmstudio"],
            "ollama_model": s.ollama_model,
            "lmstudio_model": s.lmstudio_model,
            "commands": list(s.allowed_commands),
            "issues": s.issues is not None,
            "state": s.state_backend,
            "worker": harness.has_lease,
            "notify": list(s.notify_kinds),
            "min_schedule_minutes": s.min_schedule_minutes,
            "workspace": workspace_info(),
        }

    @app.get("/harness/notifications", dependencies=read)
    async def notifications(after: int = 0, unseen: bool = False) -> dict[str, object]:
        items = await harness.state.feed(after, 50, unseen_only=unseen)
        return {
            "messages": [m.model_dump(mode="json") for m in items],
            "next": items[-1].id if items else after,
        }

    @app.post("/harness/notifications/{nid}/seen", dependencies=write, status_code=202)
    async def seen(nid: int) -> dict[str, str]:
        await harness.state.mark_seen(nid)
        return {"status": "accepted"}

    @app.get("/harness/schedules", dependencies=read)
    async def schedules() -> list[dict[str, object]]:
        return [s.model_dump(mode="json") for s in await harness.state.schedules()]

    @app.post("/harness/schedules", dependencies=write, status_code=201)
    async def add_schedule(body: NewSchedule) -> dict[str, object]:
        minimum = harness.settings.min_schedule_minutes
        if body.every_minutes < minimum:
            raise HTTPException(422, f"O intervalo mínimo é de {minimum} minutos.")
        if len(await harness.state.schedules()) >= MAX_SCHEDULES:
            raise HTTPException(409, f"No máximo {MAX_SCHEDULES} missões recorrentes ativas.")
        start = body.every_minutes if body.start_in_minutes is None else body.start_in_minutes
        schedule_id = secrets.token_hex(6)
        await harness.state.add_schedule(
            schedule_id,
            body.mission.strip(),
            body.backend or harness.settings.backend,
            body.model.strip(),
            body.effort or harness.settings.effort,
            body.every_minutes * 60,
            time.time() + start * 60,
        )
        created = await harness.state.schedule(schedule_id)
        assert created is not None
        return created.model_dump(mode="json")

    @app.delete("/harness/schedules/{sid}", dependencies=write)
    async def remove_schedule(sid: str) -> dict[str, str]:
        if not await harness.state.cancel_schedule(sid):
            raise HTTPException(404, "Essa missão recorrente não existe ou já foi cancelada.")
        return {"status": "cancelled"}

    @app.get("/harness/memory", dependencies=read)
    async def memory() -> dict[str, object]:
        m = harness.memory
        index = m.index_path.read_text("utf-8") if m.index_path.is_file() else ""
        return {
            "instructions": m.instructions(),
            "index": index,
            "notes": m.note_names(),
            "reported": m.reported_tail(),
        }

    @app.put("/harness/memory/instructions", dependencies=write)
    async def set_instructions(body: Instructions) -> dict[str, str]:
        harness.memory.set_instructions(body.text)
        return {"status": "saved"}

    @app.get("/harness/models/{backend}", dependencies=read)
    async def models(backend: Backend) -> dict[str, object]:
        try:
            return {"models": await installed_models(harness.settings, backend)}
        except (BackendError, ValueError) as error:
            return {"models": [], "error": str(error)}

    @app.get("/harness/missions", dependencies=read)
    async def missions() -> list[dict[str, object]]:
        return [
            {"id": m.id, "text": m.text[:120], "phase": m.phase, "created_at": m.created_at}
            for m in reversed(harness.store.all())
        ]

    @app.post("/harness/missions", dependencies=write, status_code=201)
    async def create(body: NewMission) -> dict[str, object]:
        try:
            mission = await harness.create(body.mission, body.backend, body.model, body.effort)
        except Rejected as error:
            raise guarded(error) from None
        return harness.view(mission)

    @app.delete("/harness/missions/{mid}", dependencies=write)
    async def delete_mission(mid: str) -> dict[str, str]:
        try:
            await harness.delete(mission_id(mid))
        except Rejected as error:
            raise guarded(error) from None
        return {"status": "deleted"}

    @app.get("/harness/missions/{mid}", dependencies=read)
    async def show(mid: str) -> dict[str, object]:
        try:
            return harness.view(harness.get(mission_id(mid)))
        except Rejected as error:
            raise guarded(error) from None

    @app.get("/harness/missions/{mid}/events", dependencies=read)
    async def events(mid: str, after: int = 0) -> dict[str, object]:
        mission_id(mid)
        items = harness.store.events(mid, after)
        return {
            "events": [e.model_dump(mode="json") for e in items],
            "next": items[-1].n if items else after,
        }

    async def act(coro: object) -> dict[str, str]:
        try:
            await coro  # type: ignore[misc]
        except Rejected as error:
            raise guarded(error) from None
        return {"status": "accepted"}

    @app.post("/harness/missions/{mid}/answers", dependencies=write, status_code=202)
    async def answers(mid: str, body: Answers) -> dict[str, str]:
        return await act(harness.answer(mission_id(mid), body.answers))

    @app.post("/harness/missions/{mid}/approve", dependencies=write, status_code=202)
    async def approve(mid: str, body: Approval) -> dict[str, str]:
        return await act(harness.approve(mission_id(mid), body.call_id, body.plan_hash))

    @app.post("/harness/missions/{mid}/revise", dependencies=write, status_code=202)
    async def revise(mid: str, body: Revision) -> dict[str, str]:
        return await act(harness.revise(mission_id(mid), body.feedback))

    @app.post("/harness/missions/{mid}/resume", dependencies=write, status_code=202)
    async def resume(mid: str, body: Resume) -> dict[str, str]:
        return await act(harness.resume(mission_id(mid), body.pause_id))

    @app.put("/harness/missions/{mid}/model", dependencies=write)
    async def change_model(mid: str, body: ModelChoice) -> dict[str, str]:
        return await act(harness.set_model(mission_id(mid), body.backend, body.model, body.effort))

    @app.post("/harness/missions/{mid}/cancel", dependencies=write, status_code=202)
    async def cancel(mid: str) -> dict[str, str]:
        return await act(harness.cancel(mission_id(mid)))

    def workspace_of(mid: str) -> Workspace:
        mission_id(mid)
        return Workspace(harness.workspace_dir(harness.get(mid)))

    @app.post("/harness/missions/{mid}/open-folder", dependencies=write)
    async def launch_folder(mid: str) -> dict[str, str]:
        try:
            folder = harness.workspace_dir(harness.get(mission_id(mid)))
            folder.mkdir(parents=True, exist_ok=True)  # before the first step it is still empty
            await asyncio.to_thread(open_folder, folder)
        except Rejected as error:
            raise guarded(error) from None
        except (OSError, subprocess.SubprocessError):
            raise HTTPException(409, "Não foi possível abrir a pasta.") from None
        return {"status": "opened"}

    @app.post("/harness/missions/{mid}/open-file", dependencies=write)
    async def launch_page(mid: str, body: OpenPage) -> dict[str, str]:
        try:
            target = workspace_of(mid).resolve(body.name)
            if target.suffix.lower() not in WEB_PAGE or not target.is_file():
                raise HTTPException(404, "Esse arquivo não é uma página que dê para abrir.")
            await asyncio.to_thread(open_file, target)
        except Rejected as error:
            raise guarded(error) from None
        except WorkspaceError as error:
            raise HTTPException(404, str(error)) from None
        except (OSError, subprocess.SubprocessError):
            raise HTTPException(409, "Não foi possível abrir a página.") from None
        return {"status": "opened"}

    def preview_key(mid: str) -> str:
        return hmac.digest(token.encode(), f"preview:{mission_id(mid)}".encode(), "sha256").hex()

    @app.get("/harness/missions/{mid}/preview-key", dependencies=write)
    async def issue_preview_key(mid: str) -> dict[str, str]:
        return {"key": preview_key(mid)}

    @app.get("/harness/missions/{mid}/preview/{key}/{path:path}", dependencies=read)
    async def preview(mid: str, key: str, path: str, request: Request) -> Response:
        # Opaque-origin frames need CORS for ES modules and JSON. Scope that access to a
        # single mission with a read-only capability, never the writer token.
        if not secrets.compare_digest(preview_key(mid).encode(), key.encode()):
            raise HTTPException(403)
        try:
            mission = harness.get(mid)
        except Rejected as error:
            raise guarded(error) from None
        if not mission.approved_hash or mission.phase not in {"done", "failed", "cancelled"}:
            raise HTTPException(409)
        try:
            data, mime = artifact(workspace_of(mid), path)
        except (Rejected, OSError, WorkspaceError):
            raise HTTPException(404, "Unavailable preview.") from None
        if mime == "text/html" and request.headers.get("sec-fetch-dest") != "iframe":
            raise HTTPException(403, "Frame required.")
        host = request.url.hostname
        authority = "[::1]" if host == "::1" else host
        port = f":{request.url.port}" if request.url.port else ""
        root = f"{request.url.scheme}://{authority}{port}/harness/missions/{mid}/preview/{key}/"
        headers = {**HEADERS, "Content-Security-Policy": POLICY.format(root=root)}
        return Response(data, media_type=mime, headers=headers)

    @app.get("/harness/missions/{mid}/screenshot", dependencies=read)
    async def screenshot(mid: str, attempt: int | None = None, view: str = "") -> Response:
        try:
            mission = harness.get(mission_id(mid))
            if not mission.validations:
                raise HTTPException(404)
            target = mission.validations[-1].attempt if attempt is None else attempt
            shot = re.fullmatch(r"shot-([1-9][0-9]{0,3})", view)
            if shot:
                # A capture of the executor's own self-test, recorded as evidence of the session.
                number = int(shot.group(1))
                if not any(
                    v.attempt == target
                    and v.selftest
                    and any(step.shot == number for step in v.selftest.steps)
                    for v in mission.validations
                ):
                    raise HTTPException(404)
                name = f"selftest-{target}-{number}.png"
            elif view in ("", "after"):
                if not any(
                    v.attempt == target and v.screenshot and (not view or v.after_screenshot)
                    for v in mission.validations
                ):
                    raise HTTPException(404)
                name = f"validation-{target}{'-after' if view else ''}.png"
            else:
                raise HTTPException(404)
            path = harness.store.memory_path(mid) / name
            if path.is_symlink():
                raise HTTPException(404)
            return Response(path.read_bytes(), media_type="image/png", headers=HEADERS)
        except (Rejected, OSError):
            raise HTTPException(404) from None

    @app.get("/harness/missions/{mid}/files", dependencies=read)
    async def files(mid: str) -> dict[str, object]:
        try:
            return {"files": [n for n in workspace_of(mid).listing() if not n.endswith("/")]}
        except Rejected as error:
            raise guarded(error) from None

    @app.get("/harness/missions/{mid}/files/{path:path}", dependencies=read)
    async def file(mid: str, path: str) -> PlainTextResponse:
        try:
            return PlainTextResponse(workspace_of(mid).read(path))
        except Rejected as error:
            raise guarded(error) from None
        except WorkspaceError as error:
            raise HTTPException(404, str(error)) from None

    return app


def create_harness_app(harness: Harness, token: str, source: Path | None = None) -> FastAPI:
    """The existing triage API plus the harness, in one local FastAPI app."""

    @asynccontextmanager
    async def lifespan(_: FastAPI):  # type: ignore[no-untyped-def]
        async with harness.running():
            yield

    app = create_app(source if source is not None else source_from_env())
    app.router.lifespan_context = lifespan
    return add_harness(app, harness, token)


def open_when_ready(
    host: str,
    port: int,
    opener: Callable[[str], object] = webbrowser.open,
    tries: int = 60,
    delay: float = 0.5,
) -> threading.Thread:
    """Open the UI in the default browser once the server accepts connections."""

    def run() -> None:
        for _ in range(tries):
            try:
                with socket.create_connection((host, port), timeout=1):
                    break
            except OSError:
                time.sleep(delay)
        else:
            return
        opener(f"http://{host}:{port}/")

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    return thread


def main() -> None:
    logging.basicConfig(level=logging.INFO)
    load_dotenv(Path.cwd() / ".env")
    settings = Settings.from_env()
    harness = Harness(settings)
    app = create_harness_app(harness, secrets.token_urlsafe(24), settings.issues)
    host = os.environ.get("ISSUE_BRIEF_HOST", "127.0.0.1")
    port = int(os.environ.get("ISSUE_BRIEF_PORT", "8000"))
    print(f"Harness UI: http://{host}:{port}/  (backend: {settings.backend}; stop with Ctrl+C)")
    if "--open" in sys.argv[1:] or os.environ.get("HARNESS_OPEN_BROWSER") == "1":
        open_when_ready(host, port)
    uvicorn.run(app, host=host, port=port)


if __name__ == "__main__":
    main()
