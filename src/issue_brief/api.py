"""HTTP API for the triage agent. Same agent, same MCP tools; FastAPI only adds transport."""

import asyncio
import logging
import os
from collections.abc import Callable
from contextlib import AbstractAsyncContextManager, AsyncExitStack
from pathlib import Path
from typing import Literal

import httpx
import uvicorn
from fastapi import FastAPI, HTTPException

from .agent import leaf_errors, triage
from .domain import Report, StrictModel, load_snapshot
from .model import Backend, ChatModel, open_model
from .store import DATABASE_ENV, PostgresSource, Source

log = logging.getLogger("issue_brief.api")

ModelFactory = Callable[[Backend], AbstractAsyncContextManager[ChatModel]]


class TriageRequest(StrictModel):
    backend: Backend = "offline"


class TriageResponse(Report):
    backend: Backend
    source: Literal["snapshot", "postgres"]


class Health(StrictModel):
    status: Literal["ok"]
    source: Literal["snapshot", "postgres"]


def create_app(
    source: Source,
    *,
    models: ModelFactory = open_model,
    max_concurrency: int = 4,
    timeout_seconds: float = 60.0,
) -> FastAPI:
    app = FastAPI(title="Issue Brief API", version="0.1.0")
    kind: Literal["snapshot", "postgres"] = (
        "postgres" if isinstance(source, PostgresSource) else "snapshot"
    )
    slots = asyncio.Semaphore(max_concurrency)

    @app.get("/health")
    async def health() -> Health:
        return Health(status="ok", source=kind)

    @app.post("/v1/triage", responses={429: {}, 502: {}, 503: {}, 504: {}})
    async def run_triage(request: TriageRequest | None = None) -> TriageResponse:
        backend = (request or TriageRequest()).backend
        # Each run spawns an MCP subprocess, so cap concurrency and shed load instead of queueing.
        if slots.locked():
            raise HTTPException(429, "Too many triage runs in progress; retry shortly.")
        async with slots, AsyncExitStack() as stack:
            try:
                model = await stack.enter_async_context(models(backend))
            except ValueError as error:
                log.warning("backend %s is not usable: %s", backend, error)
                raise HTTPException(503, f"Backend '{backend}' is not available.") from None
            try:
                async with asyncio.timeout(timeout_seconds):
                    report = await triage(source, model)
            except TimeoutError:
                raise HTTPException(504, "Triage timed out.") from None
            except Exception as error:
                leaves = leaf_errors(error)
                log.warning("triage failed: %s", "; ".join(map(repr, leaves)))
                if any(isinstance(leaf, httpx.HTTPError) for leaf in leaves):
                    raise HTTPException(502, "The model backend did not respond.") from None
                if all(isinstance(leaf, ValueError) for leaf in leaves):
                    raise HTTPException(502, "The agent's report failed validation.") from None
                raise HTTPException(500, "Triage failed.") from None
        return TriageResponse(recommendations=report.recommendations, backend=backend, source=kind)

    return app


def source_from_env() -> Source:
    url = os.environ.get(DATABASE_ENV, "").strip()
    if url:
        return PostgresSource(url)
    snapshot = Path(os.environ.get("ISSUE_BRIEF_SNAPSHOT", "examples/issues.json"))
    load_snapshot(snapshot)  # fail at startup, not on the first request
    return snapshot


def main() -> None:
    logging.basicConfig(level=logging.INFO)
    uvicorn.run(
        create_app(source_from_env()),
        host=os.environ.get("ISSUE_BRIEF_HOST", "127.0.0.1"),
        port=int(os.environ.get("ISSUE_BRIEF_PORT", "8000")),
    )


if __name__ == "__main__":
    main()
