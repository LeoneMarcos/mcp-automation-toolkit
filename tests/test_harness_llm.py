import asyncio
import json

import httpx
import pytest

from issue_brief.harness.config import Settings
from issue_brief.harness.llm import (
    BackendError,
    ChatMessage,
    LMStudioLLM,
    OllamaLLM,
    ToolCall,
    inline_schema,
    loopback_origin,
    open_llm,
    structured,
)
from issue_brief.harness.meter import Calibration, estimate
from issue_brief.harness.models import PlanDraft, ScopeAssessment, Task

TOOLS: list[dict[str, object]] = [{"type": "function", "function": {"name": "t"}}]


def client(handler: httpx.MockTransport) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=handler)


def run(coro):  # type: ignore[no-untyped-def]
    return asyncio.run(coro)


@pytest.mark.parametrize(
    "url",
    [
        "https://127.0.0.1:1",
        "http://example.com:1234",
        "http://10.0.0.5:11434",
        "http://user:pw@127.0.0.1:1",
        "http://127.0.0.1:1/v1",
        "http://api.openai.com",
    ],
)
def test_only_loopback_http_origins_are_accepted(url: str) -> None:
    with pytest.raises(ValueError):
        loopback_origin(url, "X")


@pytest.mark.parametrize(
    "url", ["http://127.0.0.1:1234", "http://localhost:1234/", "http://[::1]:1"]
)
def test_loopback_origins_pass(url: str) -> None:
    assert loopback_origin(url, "X").startswith("http://")


def test_cloud_ollama_models_are_refused() -> None:
    http = httpx.AsyncClient()
    for name in ("qwen3:cloud", "gpt-oss:120b-cloud", " "):
        with pytest.raises(ValueError):
            OllamaLLM(http, "http://127.0.0.1:11434", name)


def test_ollama_payload_effort_tools_and_usage() -> None:
    sent: list[dict[str, object]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        sent.append(json.loads(request.content))
        return httpx.Response(
            200,
            json={
                "message": {
                    "role": "assistant",
                    "content": "<think>x</think>hi",
                    "tool_calls": [{"function": {"name": "t", "arguments": {"a": 1}}}],
                },
                "prompt_eval_count": 12,
                "eval_count": 5,
            },
        )

    llm = OllamaLLM(client(httpx.MockTransport(handler)), "http://127.0.0.1:11434", "qwen3:4b")
    messages = [
        ChatMessage(role="user", content="go"),
        ChatMessage(role="assistant", tool_calls=[ToolCall(id="1", name="t", arguments={})]),
        ChatMessage(role="tool", content="r", tool_call_id="1", name="t"),
    ]
    reply = run(llm.chat(messages, tools=TOOLS, effort="low"))
    assert sent[0]["think"] is False and sent[0]["tools"] == TOOLS and sent[0]["stream"] is False
    assert sent[0]["options"] == {"temperature": 0, "num_ctx": 16384}
    assert sent[0]["messages"][2] == {"role": "tool", "content": "r", "tool_name": "t"}  # type: ignore[index]
    assert reply.message.content == "hi"
    assert reply.message.tool_calls[0].arguments == {"a": 1}
    assert (reply.usage.prompt_tokens, reply.usage.completion_tokens) == (12, 5)
    run(llm.chat(messages, effort="high"))
    assert sent[1]["think"] is True and "tools" not in sent[1]


def test_ollama_models_without_thinking_are_retried_once_without_it() -> None:
    bodies: list[dict[str, object]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        bodies.append(body)
        if "think" in body:
            return httpx.Response(400, json={"error": "model does not support thinking"})
        return httpx.Response(200, json={"message": {"role": "assistant", "content": "ok"}})

    llm = OllamaLLM(client(httpx.MockTransport(handler)), "http://127.0.0.1:11434", "llama3.2")
    run(llm.chat([ChatMessage(role="user", content="x")]))
    run(llm.chat([ChatMessage(role="user", content="x")]))
    assert ["think" in b for b in bodies] == [True, False, False]


def test_ollama_errors_are_readable() -> None:
    def refuse(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("boom")

    llm = OllamaLLM(client(httpx.MockTransport(refuse)), "http://127.0.0.1:11434", "qwen3:4b")
    with pytest.raises(BackendError, match="Is it running"):
        run(llm.chat([ChatMessage(role="user", content="x")]))
    missing = OllamaLLM(
        client(httpx.MockTransport(lambda r: httpx.Response(404, json={}))),
        "http://127.0.0.1:11434",
        "nope:1b",
    )
    with pytest.raises(BackendError, match="ollama pull nope:1b"):
        run(missing.chat([ChatMessage(role="user", content="x")]))


def test_lmstudio_openai_payload_and_tool_calls() -> None:
    sent: list[dict[str, object]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/models":
            return httpx.Response(200, json={"data": [{"id": "qwen/qwen3-4b"}]})
        sent.append(json.loads(request.content))
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "message": {
                            "content": None,
                            "tool_calls": [
                                {
                                    "id": "abc",
                                    "type": "function",
                                    "function": {"name": "t", "arguments": '{"a": 2}'},
                                },
                                {
                                    "id": "bad",
                                    "type": "function",
                                    "function": {"name": "t", "arguments": "{oops"},
                                },
                            ],
                        }
                    }
                ],
                "usage": {"prompt_tokens": 30, "completion_tokens": 7},
            },
        )

    llm = LMStudioLLM(client(httpx.MockTransport(handler)), "http://127.0.0.1:1234", "")
    messages = [
        ChatMessage(
            role="assistant", tool_calls=[ToolCall(id="abc", name="t", arguments={"a": 2})]
        ),
        ChatMessage(role="tool", content="r", tool_call_id="abc", name="t"),
    ]
    reply = run(llm.chat(messages, tools=TOOLS, effort="high"))
    body = sent[0]
    assert body["model"] == "qwen/qwen3-4b" and body["reasoning_effort"] == "high"
    assert body["messages"][0]["tool_calls"][0]["function"]["arguments"] == '{"a": 2}'  # type: ignore[index]
    assert body["messages"][1] == {"role": "tool", "content": "r", "tool_call_id": "abc"}  # type: ignore[index]
    assert reply.message.tool_calls[0].arguments == {"a": 2}
    assert "__invalid_json__" in reply.message.tool_calls[1].arguments
    assert reply.usage.completion_tokens == 7


def test_lmstudio_structured_output_uses_an_inlined_json_schema() -> None:
    sent: list[dict[str, object]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        sent.append(json.loads(request.content))
        content = json.dumps({"closed": True, "summary": "ok"})
        return httpx.Response(200, json={"choices": [{"message": {"content": content}}]})

    llm = LMStudioLLM(client(httpx.MockTransport(handler)), "http://127.0.0.1:1234", "m")
    value, _ = run(
        structured(llm, [ChatMessage(role="user", content="x")], ScopeAssessment, effort="medium")
    )
    assert value.closed
    format_ = sent[0]["response_format"]
    assert format_["type"] == "json_schema" and "$ref" not in json.dumps(format_)  # type: ignore[index]


def test_inline_schema_has_no_references() -> None:
    assert "$ref" not in json.dumps(inline_schema(PlanDraft)) and "$defs" not in inline_schema(
        PlanDraft
    )


def test_bad_structured_replies_get_one_specific_retry() -> None:
    replies = iter(['{"closed": "maybe"}', '```json\n{"closed": false, "summary": "s"}\n```'])
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(json.loads(request.content)["messages"][-1]["content"])
        return httpx.Response(200, json={"choices": [{"message": {"content": next(replies)}}]})

    llm = LMStudioLLM(client(httpx.MockTransport(handler)), "http://127.0.0.1:1234", "m")
    value, _ = run(
        structured(llm, [ChatMessage(role="user", content="x")], ScopeAssessment, effort="low")
    )
    assert not value.closed and "did not match the schema" in seen[1]


def test_cloud_urls_cannot_be_configured_for_either_backend() -> None:
    async def build(backend: str, **changes: str) -> None:
        async with open_llm(Settings(**changes), backend):  # type: ignore[arg-type]
            pass

    with pytest.raises(ValueError):
        run(build("lmstudio", lmstudio_url="https://api.openai.com"))
    with pytest.raises(ValueError):
        run(build("ollama", ollama_url="http://example.com:11434"))


def test_estimates_use_measured_speed(tmp_path) -> None:  # type: ignore[no-untyped-def]
    tasks = [
        Task(
            id=1,
            title="t",
            objective="o",
            why="w",
            subtasks=[],
            done_when=["d"],
            expected_tool_calls=4,
        )
    ]
    slow, fast = Calibration(), Calibration()
    slow.tps, fast.tps = 5.0, 100.0
    a, b = estimate(tasks, 1500, slow), estimate(tasks, 1500, fast)
    assert a.seconds > b.seconds and a.tokens == b.tokens and a.basis == "default"
    store = Calibration(tmp_path / "c.json")
    from issue_brief.harness.llm import Usage

    store.observe([Usage(prompt_tokens=100, completion_tokens=200, seconds=4.0)])
    assert Calibration(tmp_path / "c.json").tps == pytest.approx(50.0, rel=0.01)
    assert estimate(tasks, 1500, Calibration(tmp_path / "c.json")).basis == "measured"


@pytest.mark.parametrize("ollama", [True, False])
def test_live_reasoning_and_complete_tool_calls(ollama: bool) -> None:
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        assert json.loads(request.content)["stream"]
        if ollama:
            rows = [
                {"message": {"thinking": "one"}, "done": False},
                {"message": {"thinking": " two"}, "done": False},
                {
                    "message": {"tool_calls": [{"function": {"name": "t", "arguments": {"x": 1}}}]},
                    "done": False,
                },
                {"done": True, "eval_count": 7},
            ]
            return httpx.Response(200, text="\n".join(map(json.dumps, rows)))
        chunks = [
            {"reasoning_content": "one"},
            {"reasoning": " two"},
            {
                "tool_calls": [
                    {"index": 0, "id": "abc", "function": {"name": "t", "arguments": '{"x":'}}
                ]
            },
            {"tool_calls": [{"index": 0, "function": {"arguments": "1}"}}]},
        ]
        stream = ["data: " + json.dumps({"choices": [{"delta": d}]}) for d in chunks]
        stream += ['data: {"choices":[], "usage":{"completion_tokens":7}}', "data: [DONE]"]
        return httpx.Response(200, text="\n\n".join(stream))

    llm = (OllamaLLM if ollama else LMStudioLLM)(
        client(httpx.MockTransport(handler)), "http://localhost:8080", "local"
    )
    llm.preview = seen.append
    reply = run(llm.chat([], tools=TOOLS))
    assert seen == ["one", "one two"] and reply.thinking == "one two"
    assert reply.usage.completion_tokens == 7
    assert reply.message.tool_calls[0].arguments == {"x": 1}


def test_truncated_stream_never_releases_a_tool_call() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, text='{"message":{"content":"partial"},"done":false}')

    llm = OllamaLLM(client(httpx.MockTransport(handler)), "http://localhost:8080", "local")
    llm.preview = lambda text: None
    with pytest.raises(BackendError, match="Incomplete"):
        run(llm.chat([]))
