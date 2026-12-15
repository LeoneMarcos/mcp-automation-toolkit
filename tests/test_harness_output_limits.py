"""A reply cut off at the output limit must never write a half file (a real Groq run saved every
file at ~1,000 bytes and the harness took them as complete), and a failing call says why."""

import asyncio
import json
from collections.abc import Sequence
from pathlib import Path
from types import SimpleNamespace

import httpx

from issue_brief.harness.executor import CUT_OFF, converse
from issue_brief.harness.groq import GroqLLM
from issue_brief.harness.llm import (
    ChatMessage,
    Reply,
    ToolCall,
    Usage,
    collect_stream,
)
from issue_brief.harness.meter import Meter
from issue_brief.harness.models import Estimates
from issue_brief.harness.tools import Toolbox
from issue_brief.harness.workspace import Workspace

PLAN = SimpleNamespace(
    estimates=Estimates(
        task_count=1, tokens=100, seconds=10, per_task=[], tokens_per_second=50.0, basis="default"
    )
)


class Replies:
    """Answers in order: (tool calls, finish reason) pairs, then a plain closing reply."""

    backend, model = "offline", "scripted"

    def __init__(self, *steps: tuple[list[ToolCall], str]) -> None:
        self.steps = list(steps)

    async def chat(self, messages: Sequence[ChatMessage], **_: object) -> Reply:
        calls, finish = self.steps.pop(0) if self.steps else ([], "stop")
        message = ChatMessage(role="assistant", content="done", tool_calls=calls)
        return Reply(message=message, usage=Usage(), finish_reason=finish)


def run_converse(tmp_path: Path, llm: Replies) -> tuple[list[ChatMessage], list[dict[str, object]]]:
    box = Toolbox(workspace=Workspace(tmp_path / "ws", commands=("python",)))
    messages = [ChatMessage(role="user", content="go")]
    events: list[dict[str, object]] = []

    def emit(kind: str, data: dict[str, object]) -> None:
        events.append(data)

    asyncio.run(converse(llm, box, PLAN, messages, Meter(), "medium", emit, lambda: False))  # type: ignore[arg-type]
    return messages, events


def write(content: str) -> ToolCall:
    return ToolCall(id="c", name="write_file", arguments={"path": "a.txt", "content": content})


def test_a_call_cut_off_by_the_output_limit_never_runs(tmp_path: Path) -> None:
    messages, events = run_converse(tmp_path, Replies(([write("half a file")], "length")))
    assert not (tmp_path / "ws" / "a.txt").exists()
    tool_text = [m.content for m in messages if m.role == "tool"]
    assert tool_text and CUT_OFF in tool_text[0]
    assert events[0]["ok"] is False and events[0]["truncated"] is True


def test_a_complete_call_still_runs(tmp_path: Path) -> None:
    run_converse(tmp_path, Replies(([write("whole file")], "tool_calls")))
    assert (tmp_path / "ws" / "a.txt").read_text() == "whole file"


def test_a_failing_call_reports_why_and_the_third_identical_failure_gets_a_nudge(
    tmp_path: Path,
) -> None:
    missing = ToolCall(id="c", name="read_file", arguments={"path": "nope.txt"})
    steps = [([missing], "tool_calls")] * 3
    messages, events = run_converse(tmp_path, Replies(*steps))
    answers = [m.content for m in messages if m.role == "tool"]
    assert "No such file" in str(events[0]["error"])
    assert "in a row" not in answers[1]
    assert "failed 3 times in a row" in answers[2]


def test_the_streak_restarts_after_a_success(tmp_path: Path) -> None:
    bad = ToolCall(id="c", name="read_file", arguments={"path": "nope.txt"})
    steps = [([bad], "tool_calls")] * 2 + [([write("x")], "tool_calls")] + [([bad], "tool_calls")]
    messages, _ = run_converse(tmp_path, Replies(*steps))
    answers = [m.content for m in messages if m.role == "tool"]
    assert not any("in a row" in a for a in answers)


# -- reading the finish reason ------------------------------------------------------------------
def groq_reply(finish: str) -> Reply:
    def handler(request: httpx.Request) -> httpx.Response:
        body = {"choices": [{"finish_reason": finish, "message": {"content": "hi"}}]}
        return httpx.Response(200, json=body)

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    return asyncio.run(
        GroqLLM(client, "m").chat([ChatMessage(role="user", content="x")], tools=None)
    )


def test_the_finish_reason_is_read_from_the_reply(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    monkeypatch.setenv("GROQ_API_KEY", "gsk_test_key_123")
    assert groq_reply("length").finish_reason == "length"
    assert groq_reply("stop").finish_reason == "stop"


def test_a_streamed_reply_keeps_its_finish_reason() -> None:
    chunks = [
        {"choices": [{"delta": {"content": "hel"}, "finish_reason": None}]},
        {"choices": [{"delta": {"content": "lo"}, "finish_reason": "length"}]},
    ]
    sse = "".join(f"data: {json.dumps(c)}\n\n" for c in chunks) + "data: [DONE]\n\n"
    response = httpx.Response(200, content=sse.encode())
    document = asyncio.run(collect_stream(response, lambda _: None, ollama=False))
    assert document["choices"][0]["finish_reason"] == "length"  # type: ignore[index]


def test_groq_names_its_output_limit() -> None:
    sent: list[dict[str, object]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        sent.append(json.loads(request.content))
        return httpx.Response(200, json={"choices": [{"message": {"content": "hi"}}]})

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    llm = GroqLLM(client, "m", max_output=4096)
    llm.key = "k"
    llm.adjust(payload := {"model": "m"})
    assert payload["max_completion_tokens"] == 4096 and not sent
