import asyncio
import json
from collections.abc import AsyncIterator, Sequence
from contextlib import asynccontextmanager
from pathlib import Path

import httpx
import pytest
from fastapi import FastAPI

from issue_brief.api import create_app
from issue_brief.db import seed
from issue_brief.model import Backend, ChatModel, Message, ModelFactory, OllamaModel
from issue_brief.store import PostgresSource

EXAMPLE = Path(__file__).resolve().parents[1] / "examples" / "issues.json"
EXPECTED = [(12, "high"), (17, "normal"), (22, "low")]


def call(app: FastAPI, method: str, path: str, **kwargs: object) -> httpx.Response:
    async def run() -> httpx.Response:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            return await client.request(method, path, **kwargs)  # type: ignore[arg-type]

    return asyncio.run(run())


def factory(model: ChatModel) -> ModelFactory:
    @asynccontextmanager
    async def open_(backend: Backend) -> AsyncIterator[ChatModel]:
        yield model

    return open_


class Scripted:
    """Never asks for tools; the final reply is whatever the test needs."""

    def __init__(self, final: str = '{"recommendations":[]}', delay: float = 0) -> None:
        self.final, self.delay = final, delay

    async def next(
        self, messages: Sequence[Message], tools: list[dict[str, object]], *, final: bool
    ) -> Message:
        await asyncio.sleep(self.delay)
        return Message(role="assistant", content=self.final if final else "")


def cards(response: httpx.Response) -> list[tuple[int, str]]:
    return [(c["issue_id"], c["priority"]) for c in response.json()["recommendations"]]


def test_health() -> None:
    response = call(create_app(EXAMPLE), "GET", "/health")
    assert response.status_code == 200
    assert response.json() == {"status": "ok", "source": "snapshot"}


@pytest.mark.parametrize("kwargs", [{}, {"json": {}}, {"json": {"backend": "offline"}}])
def test_triage_runs_the_real_agent_and_mcp_tools(kwargs: dict[str, object]) -> None:
    response = call(create_app(EXAMPLE), "POST", "/v1/triage", **kwargs)
    assert response.status_code == 200, response.text
    body = response.json()
    assert (body["backend"], body["source"]) == ("offline", "snapshot")
    assert cards(response) == EXPECTED
    # Evidence is the verbatim, validated text from the issue body.
    assert body["recommendations"][0]["evidence"].startswith("The export button returns")


@pytest.mark.parametrize(
    "payload", [{"backend": "gpt"}, {"backend": "offline", "extra": 1}, {"backend": 1}]
)
def test_request_schema_is_strict(payload: dict[str, object]) -> None:
    response = call(create_app(EXAMPLE), "POST", "/v1/triage", json=payload)
    assert response.status_code == 422


def test_api_exposes_no_write_endpoints() -> None:
    app = create_app(EXAMPLE)
    routes = {
        (method, route.path)  # type: ignore[attr-defined]
        for route in app.routes
        for method in getattr(route, "methods", set())
        if route.path in {"/health", "/v1/triage"}  # type: ignore[attr-defined]
    }
    assert routes == {("GET", "/health"), ("POST", "/v1/triage")}
    paths = call(app, "GET", "/openapi.json").json()["paths"]
    assert {path: sorted(item) for path, item in paths.items()} == {
        "/health": ["get"],
        "/v1/triage": ["post"],
    }


def test_invalid_agent_report_is_a_502_without_leaking_details() -> None:
    bad = {"recommendations": [{"issue_id": 12, "priority": "high", "summary": "s",
                                "evidence": "never read", "next_step": "n"}]}  # fmt: skip
    app = create_app(EXAMPLE, models=factory(Scripted(json.dumps(bad))))
    response = call(app, "POST", "/v1/triage")
    assert response.status_code == 502
    assert response.json() == {"detail": "The agent's report failed validation."}


def test_model_backend_failure_is_a_502() -> None:
    @asynccontextmanager
    async def broken(backend: Backend) -> AsyncIterator[ChatModel]:
        transport = httpx.MockTransport(lambda request: httpx.Response(500))
        async with httpx.AsyncClient(transport=transport) as client:
            yield OllamaModel(client, "http://127.0.0.1:11434", "local-test")

    response = call(create_app(EXAMPLE, models=broken), "POST", "/v1/triage")
    assert response.status_code == 502
    assert response.json() == {"detail": "The model backend did not respond."}


def test_unusable_backend_is_a_503() -> None:
    @asynccontextmanager
    async def refuse(backend: Backend) -> AsyncIterator[ChatModel]:
        raise ValueError("OLLAMA_URL must be an HTTP loopback origin")
        yield  # pragma: no cover

    response = call(create_app(EXAMPLE, models=refuse), "POST", "/v1/triage")
    assert response.status_code == 503
    assert "loopback" not in response.text


def test_ollama_backend_rejects_non_loopback_url(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OLLAMA_URL", "https://example.com")
    response = call(create_app(EXAMPLE), "POST", "/v1/triage", json={"backend": "ollama"})
    assert response.status_code == 503


def test_slow_run_times_out_with_504() -> None:
    app = create_app(EXAMPLE, models=factory(Scripted(delay=30)), timeout_seconds=1.5)
    response = call(app, "POST", "/v1/triage")
    assert response.status_code == 504


def test_excess_concurrency_is_shed_with_429() -> None:
    app = create_app(EXAMPLE, models=factory(Scripted(delay=1.5)), max_concurrency=1)

    async def run() -> list[int]:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            first = asyncio.create_task(client.post("/v1/triage"))
            await asyncio.sleep(0.5)  # the first run now holds the only slot
            second = await client.post("/v1/triage")
            return [second.status_code, (await first).status_code]

    assert asyncio.run(run()) == [429, 200]


def test_triage_over_postgres(database_url: str) -> None:
    seed(database_url, EXAMPLE)
    response = call(create_app(PostgresSource(database_url)), "POST", "/v1/triage")
    assert response.status_code == 200, response.text
    assert response.json()["source"] == "postgres"
    assert cards(response) == EXPECTED
