"""Replaceable model adapter: deterministic mock or Ollama's native chat API."""

import json
import os
from collections.abc import AsyncIterator, Callable, Sequence
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from typing import Literal, Protocol
from urllib.parse import urlsplit

import httpx
from pydantic import BaseModel, Field

from .domain import Issue, Report


class Function(BaseModel):
    name: str
    arguments: dict[str, object]


class ToolCall(BaseModel):
    function: Function


class Message(BaseModel):
    role: Literal["system", "user", "assistant", "tool"]
    content: str = ""
    tool_calls: list[ToolCall] = Field(default_factory=list)
    tool_name: str | None = None


class ChatModel(Protocol):
    async def next(
        self,
        messages: Sequence[Message],
        tools: list[dict[str, object]],
        *,
        final: bool,
    ) -> Message: ...


class OfflineModel:
    """Deterministic stand-in for model replies. It never opens a network connection."""

    async def next(
        self,
        messages: Sequence[Message],
        tools: list[dict[str, object]],
        *,
        final: bool,
    ) -> Message:
        if not final:
            responses = [msg for msg in messages if msg.role == "tool"]
            if not responses:
                calls = [ToolCall(function=Function(name="list_issues", arguments={}))]
            else:
                entries = json.loads(responses[0].content)["issues"]
                ranked = sorted(
                    entries, key=lambda entry: (self.rank(entry["labels"]), entry["id"])
                )
                ids = [entry["id"] for entry in ranked]
                calls = (
                    [
                        ToolCall(function=Function(name="get_issue", arguments={"issue_id": i}))
                        for i in ids[:9]
                    ]
                    if len(responses) == 1
                    else []
                )
            return Message(role="assistant", tool_calls=calls)
        issues = [
            Issue.model_validate_json(msg.content)
            for msg in messages
            if msg.tool_name == "get_issue"
        ]
        ranked = sorted(issues, key=lambda issue: (self.rank(issue.labels), issue.id))
        cards = []
        for issue in ranked[:3]:
            rank = self.rank(issue.labels)
            steps = (
                "Confirm impact and reproduce using a minimal local fixture.",
                "Verify the reported behavior and add a regression test.",
                "Clarify scope and expected behavior before implementation.",
            )
            cards.append(
                {
                    "issue_id": issue.id,
                    "priority": ("high", "normal", "low")[rank],
                    "summary": issue.title,
                    "evidence": issue.body[:180],
                    "next_step": steps[rank],
                }
            )
        return Message(
            role="assistant",
            content=Report.model_validate({"recommendations": cards}).model_dump_json(),
        )

    @staticmethod
    def rank(issue_labels: Sequence[str]) -> int:
        labels = {label.casefold() for label in issue_labels}
        return 0 if "blocking" in labels else 1 if "bug" in labels else 2


class OllamaModel:
    def __init__(self, client: httpx.AsyncClient, url: str, model: str) -> None:
        base = urlsplit(url)
        if (
            base.scheme != "http"
            or base.hostname not in {"127.0.0.1", "::1"}
            or base.username is not None
            or base.password is not None
            or base.path not in {"", "/"}
            or base.query
            or base.fragment
        ):
            raise ValueError("OLLAMA_URL must be an HTTP loopback origin (127.0.0.1 or [::1]).")
        if not model.strip() or model.lower().endswith("-cloud") or ":cloud" in model.lower():
            raise ValueError("Choose an installed local Ollama model, not a cloud model.")
        self.client = client
        self.endpoint = url.rstrip("/") + "/api/chat"
        self.model = model

    async def next(
        self,
        messages: Sequence[Message],
        tools: list[dict[str, object]],
        *,
        final: bool,
    ) -> Message:
        payload: dict[str, object] = {
            "model": self.model,
            "stream": False,
            "messages": [
                msg.model_dump(exclude_defaults=True, exclude_none=True) for msg in messages
            ],
            "options": {"temperature": 0},
        }
        if final:
            payload["format"] = Report.model_json_schema()
        else:
            payload["tools"] = tools
        response = await self.client.post(self.endpoint, json=payload)
        response.raise_for_status()
        document = response.json()
        if not isinstance(document, dict) or "message" not in document:
            raise ValueError("Invalid Ollama response: missing message.")
        result = Message.model_validate(document["message"])
        if result.role != "assistant":
            raise ValueError("Invalid Ollama response: expected assistant role.")
        return result


Backend = Literal["offline", "ollama"]
ModelFactory = Callable[[Backend], AbstractAsyncContextManager[ChatModel]]


@asynccontextmanager
async def open_model(backend: Backend) -> AsyncIterator[ChatModel]:
    """The single place that builds a model from the environment (CLI and API share it)."""
    if backend == "offline":
        yield OfflineModel()
        return
    async with httpx.AsyncClient(timeout=120, trust_env=False, follow_redirects=False) as http:
        yield OllamaModel(
            http,
            os.environ.get("OLLAMA_URL", "http://127.0.0.1:11434"),
            os.environ.get("OLLAMA_MODEL", "qwen3:4b"),
        )
