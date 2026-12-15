"""Chat backends: Ollama, LM Studio (OpenAI-compatible), a deterministic offline model and, opt-in,
Groq (groq.py).

Ollama and LM Studio are loopback-only: no proxy, no redirects, no cloud model names. Groq is the
single cloud backend, on a fixed host, and needs a key saved in the vault.
"""

import json
import re
from collections.abc import AsyncIterator, Callable, Sequence
from contextlib import asynccontextmanager
from time import perf_counter
from typing import Literal, Protocol, TypeVar
from urllib.parse import urlsplit

import httpx
from pydantic import BaseModel, Field, ValidationError

from .config import Effort, Settings

LOOPBACK = {"127.0.0.1", "::1", "localhost"}
THINK = re.compile(r"<think>.*?</think>", re.DOTALL)


class ToolCall(BaseModel):
    id: str
    name: str
    arguments: dict[str, object]


class ChatMessage(BaseModel):
    role: Literal["system", "user", "assistant", "tool"]
    content: str = ""
    tool_calls: list[ToolCall] = Field(default_factory=list)
    tool_call_id: str | None = None
    name: str | None = None


class Usage(BaseModel):
    prompt_tokens: int = 0
    completion_tokens: int = 0
    seconds: float = 0.0


class Reply(BaseModel):
    message: ChatMessage
    usage: Usage
    thinking: str = ""  # the model's own reasoning, when the server returns it
    finish_reason: str = ""  # "stop", "tool_calls", or "length" when the reply was cut off


MAX_THINKING_CHARS = 2000


class BackendError(Exception):
    """A readable message about the local model server, safe to show in the UI."""


class SchemaError(BackendError):
    """The model kept replying in the wrong shape. `detail` is for the server log, not the UI."""

    def __init__(self, schema: str, detail: str) -> None:
        super().__init__(f"The model did not produce a valid {schema}.")
        self.schema, self.detail = schema, detail


class LLM(Protocol):
    backend: str
    model: str

    async def chat(
        self,
        messages: Sequence[ChatMessage],
        *,
        tools: list[dict[str, object]] | None = None,
        schema: type[BaseModel] | None = None,
        effort: Effort = "medium",
    ) -> Reply: ...


def loopback_origin(url: str, label: str) -> str:
    base = urlsplit(url)
    if (
        base.scheme != "http"
        or base.hostname not in LOOPBACK
        or base.username is not None
        or base.password is not None
        or base.path not in {"", "/"}
        or base.query
        or base.fragment
    ):
        raise ValueError(f"{label} must be an HTTP loopback origin (127.0.0.1, [::1], localhost).")
    return url.rstrip("/")


def strip_thinking(text: str) -> str:
    return THINK.sub("", text).strip()


def thinking_of(message: dict[str, object], *fields: str) -> str:
    """Reasoning the server returned in a field of its own, or inline as <think> tags."""
    parts = [str(message.get(f) or "") for f in fields]
    parts += [m.group(0) for m in THINK.finditer(str(message.get("content") or ""))]
    text = "\n".join(p for p in parts if p.strip())
    text = re.sub(r"</?think>", "", text).strip()
    return text[:MAX_THINKING_CHARS]


def inline_schema(model: type[BaseModel]) -> dict[str, object]:
    """JSON schema with $ref resolved, which both local servers' grammar builders accept."""
    schema = model.model_json_schema()
    defs = schema.pop("$defs", {})

    def walk(node: object) -> object:
        if isinstance(node, dict):
            if "$ref" in node:
                return walk(defs[node["$ref"].rsplit("/", 1)[-1]])
            return {k: walk(v) for k, v in node.items() if k != "title"}
        if isinstance(node, list):
            return [walk(item) for item in node]
        return node

    result = walk(schema)
    assert isinstance(result, dict)
    return result


def parse_arguments(raw: object) -> dict[str, object]:
    if isinstance(raw, dict):
        return {str(k): v for k, v in raw.items()}
    if isinstance(raw, str):
        try:
            value = json.loads(raw or "{}")
        except json.JSONDecodeError:
            return {"__invalid_json__": raw[:200]}
        if isinstance(value, dict):
            return {str(k): v for k, v in value.items()}
    return {"__invalid_json__": str(raw)[:200]}


async def chat_request(
    client: httpx.AsyncClient,
    url: str,
    payload: dict[str, object],
    preview: Callable[[str], None] | None,
    *,
    ollama: bool,
) -> httpx.Response:
    """Stream only for a live observer. Never hand a partial tool call to the executor."""
    if preview is None:
        return await client.post(url, json=payload)
    wire = {**payload, "stream": True}
    if not ollama:
        wire["stream_options"] = {"include_usage": True}
    async with client.stream("POST", url, json=wire) as response:
        if response.is_error:
            await response.aread()
            # Older servers may reject streaming or usage options before generation.
            if response.status_code in (400, 422) and "stream" in response.text.lower():
                return await client.post(url, json=payload)
            return response
        try:
            document = await collect_stream(response, preview, ollama=ollama)
        except (ValueError, KeyError, TypeError, AttributeError, IndexError):
            raise BackendError("Malformed model stream.") from None
        return httpx.Response(200, json=document, request=response.request)


async def collect_stream(
    response: httpx.Response, preview: Callable[[str], None], *, ollama: bool
) -> dict[str, object]:
    content: list[str] = []
    reasoning = ""
    calls: list[dict[str, object]] = []
    fragments: dict[int, dict[str, str]] = {}
    usage: dict[str, int] = {}
    finish = ""
    async for line in response.aiter_lines():
        line = line.strip()
        if not line or line.startswith((":", "event:")):
            continue
        if line.startswith("data:"):
            line = line[5:].strip()
        if not ollama and line == "[DONE]":
            if not content:
                break
            for index in sorted(fragments):
                part = fragments[index]
                calls.append(
                    {
                        "id": part["id"],
                        "function": {"name": part["name"], "arguments": part["arguments"]},
                    }
                )
            return {
                "choices": [
                    {
                        "finish_reason": finish,
                        "message": {
                            "content": "".join(content),
                            "reasoning_content": reasoning,
                            "tool_calls": calls,
                        },
                    }
                ],
                "usage": usage,
            }
        chunk = json.loads(line)
        if "error" in chunk:
            raise BackendError("Local server failed during generation.")
        if ollama:
            delta = chunk.get("message", {})
            if "done" not in chunk and "message" in chunk:
                return dict(chunk)  # server ignored stream
            calls.extend(delta.get("tool_calls") or [])
        else:
            usage = chunk.get("usage") or usage
            if not chunk.get("choices"):
                continue
            choice = chunk["choices"][0]
            if "message" in choice:
                return dict(chunk)
            finish = choice.get("finish_reason") or finish
            delta = choice["delta"]
            for call in delta.get("tool_calls") or []:
                part = fragments.setdefault(call["index"], {"id": "", "name": "", "arguments": ""})
                part["id"] += call.get("id") or ""
                for key in ("name", "arguments"):
                    part[key] += (call.get("function") or {}).get(key) or ""
        content.append(delta.get("content") or "")
        piece = (
            delta.get("thinking")
            if ollama
            else (delta.get("reasoning_content") or delta.get("reasoning"))
        )
        if piece and len(reasoning) < MAX_THINKING_CHARS:
            reasoning = (reasoning + piece)[:MAX_THINKING_CHARS]
            preview(reasoning)
        if ollama and chunk["done"]:
            return {
                **chunk,
                "message": {
                    "content": "".join(content),
                    "thinking": reasoning,
                    "tool_calls": calls,
                },
            }
    raise BackendError("Incomplete model stream.")


class OllamaLLM:
    preview: Callable[[str], None] | None = None
    backend = "ollama"

    def __init__(
        self, client: httpx.AsyncClient, url: str, model: str, *, num_ctx: int = 16384
    ) -> None:
        self.endpoint = loopback_origin(url, "OLLAMA_URL") + "/api/chat"
        if not model.strip() or model.lower().endswith("-cloud") or ":cloud" in model.lower():
            raise ValueError("Choose an installed local Ollama model, not a cloud model.")
        self.client, self.model, self.num_ctx = client, model, num_ctx
        self.think_supported = True

    async def chat(
        self,
        messages: Sequence[ChatMessage],
        *,
        tools: list[dict[str, object]] | None = None,
        schema: type[BaseModel] | None = None,
        effort: Effort = "medium",
    ) -> Reply:
        payload: dict[str, object] = {
            "model": self.model,
            "stream": False,
            "messages": [self.wire(m) for m in messages],
            "options": {"temperature": 0, "num_ctx": self.num_ctx},
        }
        if schema is not None:
            payload["format"] = inline_schema(schema)
        elif tools:
            payload["tools"] = tools
        if self.think_supported:
            payload["think"] = effort != "low"
        started = perf_counter()
        try:
            response = await chat_request(
                self.client, self.endpoint, payload, self.preview, ollama=True
            )
            if response.status_code == 400 and "think" in response.text.lower():
                self.think_supported = False  # model has no thinking switch; do not ask again
                payload.pop("think", None)
                response = await chat_request(
                    self.client, self.endpoint, payload, self.preview, ollama=True
                )
            if response.status_code == 404:
                raise BackendError(
                    f"Ollama does not have the model '{self.model}'. Run: ollama pull {self.model}"
                )
            response.raise_for_status()
        except httpx.ConnectError:
            raise BackendError(
                "Cannot reach Ollama. Is it running at the configured URL?"
            ) from None
        except httpx.HTTPError as error:
            raise BackendError(f"Ollama request failed: {type(error).__name__}.") from None
        document = response.json()
        message = document.get("message") if isinstance(document, dict) else None
        if not isinstance(message, dict):
            raise BackendError("Invalid Ollama response: missing message.")
        calls = [
            ToolCall(
                id=f"call_{index}",
                name=str(item["function"]["name"]),
                arguments=parse_arguments(item["function"].get("arguments")),
            )
            for index, item in enumerate(message.get("tool_calls") or [])
        ]
        reply = ChatMessage(
            role="assistant", content=strip_thinking(message.get("content") or ""), tool_calls=calls
        )
        usage = Usage(
            prompt_tokens=int(document.get("prompt_eval_count") or 0),
            completion_tokens=int(document.get("eval_count") or 0),
            seconds=perf_counter() - started,
        )
        return Reply(
            message=reply,
            usage=usage,
            thinking=thinking_of(message, "thinking"),
            finish_reason=str(document.get("done_reason") or ""),
        )

    @staticmethod
    def wire(message: ChatMessage) -> dict[str, object]:
        data: dict[str, object] = {"role": message.role, "content": message.content}
        if message.tool_calls:
            data["tool_calls"] = [
                {"function": {"name": c.name, "arguments": c.arguments}} for c in message.tool_calls
            ]
        if message.role == "tool" and message.name:
            data["tool_name"] = message.name
        return data


class LMStudioLLM:
    """An OpenAI-compatible chat server. `GroqLLM` reuses `chat` and overrides the small hooks
    (`label`, `chat_path`, `adjust`, `reject`)."""

    preview: Callable[[str], None] | None = None
    backend = "lmstudio"
    label = "LM Studio"
    chat_path = "/v1/chat/completions"

    def __init__(self, client: httpx.AsyncClient, url: str, model: str) -> None:
        self.base = loopback_origin(url, "LMSTUDIO_URL")
        self.client, self.model = client, model.strip()

    def adjust(self, payload: dict[str, object]) -> None:
        """Last chance to fit the payload to this server. LM Studio takes it as built."""

    def reject(self, error: httpx.HTTPStatusError) -> BackendError:
        detail = error.response.text[:200].replace("\n", " ")
        return BackendError(
            f"{self.label} rejected the request ({error.response.status_code}): {detail}"
        )

    async def resolve_model(self) -> str:
        if not self.model:
            models = await list_lmstudio_models(self.client, self.base)
            if not models:
                raise BackendError("LM Studio reports no model. Load one in the app first.")
            self.model = models[0]
        return self.model

    async def chat(
        self,
        messages: Sequence[ChatMessage],
        *,
        tools: list[dict[str, object]] | None = None,
        schema: type[BaseModel] | None = None,
        effort: Effort = "medium",
    ) -> Reply:
        payload: dict[str, object] = {
            "model": await self.resolve_model(),
            "stream": False,
            "temperature": 0,
            "reasoning_effort": effort,
            "messages": [self.wire(m) for m in messages],
        }
        if schema is not None:
            payload["response_format"] = {
                "type": "json_schema",
                "json_schema": {
                    "name": schema.__name__,
                    "strict": True,
                    "schema": inline_schema(schema),
                },
            }
        elif tools:
            payload["tools"] = tools
        self.adjust(payload)
        started = perf_counter()
        try:
            response = await chat_request(
                self.client, self.base + self.chat_path, payload, self.preview, ollama=False
            )
            response.raise_for_status()
        except httpx.ConnectError:
            raise BackendError(
                "Cannot reach LM Studio. Start its local server (Developer tab)."
                if self.backend == "lmstudio"
                else f"Cannot reach {self.label}. Check the internet connection."
            ) from None
        except httpx.HTTPStatusError as error:
            raise self.reject(error) from None
        except httpx.HTTPError as error:
            raise BackendError(f"{self.label} request failed: {type(error).__name__}.") from None
        document = response.json()
        try:
            message = document["choices"][0]["message"]
        except (KeyError, IndexError, TypeError):
            raise BackendError(f"Invalid {self.label} response: missing message.") from None
        calls = [
            ToolCall(
                id=str(item.get("id") or f"call_{index}"),
                name=str(item["function"]["name"]),
                arguments=parse_arguments(item["function"].get("arguments")),
            )
            for index, item in enumerate(message.get("tool_calls") or [])
        ]
        reply = ChatMessage(
            role="assistant", content=strip_thinking(message.get("content") or ""), tool_calls=calls
        )
        raw_usage = document.get("usage") or {}
        usage = Usage(
            prompt_tokens=int(raw_usage.get("prompt_tokens") or 0),
            completion_tokens=int(raw_usage.get("completion_tokens") or 0),
            seconds=perf_counter() - started,
        )
        thinking = thinking_of(message, "reasoning_content", "reasoning")
        finish = str(document["choices"][0].get("finish_reason") or "")
        return Reply(message=reply, usage=usage, thinking=thinking, finish_reason=finish)

    @staticmethod
    def wire(message: ChatMessage) -> dict[str, object]:
        data: dict[str, object] = {"role": message.role, "content": message.content}
        if message.tool_calls:
            data["tool_calls"] = [
                {
                    "id": c.id,
                    "type": "function",
                    "function": {"name": c.name, "arguments": json.dumps(c.arguments)},
                }
                for c in message.tool_calls
            ]
        if message.role == "tool":
            data["tool_call_id"] = message.tool_call_id or ""
        return data


async def list_lmstudio_models(client: httpx.AsyncClient, base: str) -> list[str]:
    try:
        response = await client.get(base + "/v1/models")
        response.raise_for_status()
        return [str(item["id"]) for item in response.json()["data"]]
    except httpx.ConnectError:
        raise BackendError(
            "Cannot reach LM Studio. Start its local server (Developer tab)."
        ) from None
    except (httpx.HTTPError, KeyError, TypeError, ValueError):
        raise BackendError("LM Studio returned an unreadable model list.") from None


async def list_ollama_models(client: httpx.AsyncClient, base: str) -> list[str]:
    try:
        response = await client.get(base + "/api/tags")
        response.raise_for_status()
        return [str(item["name"]) for item in response.json()["models"]]
    except httpx.ConnectError:
        raise BackendError("Cannot reach Ollama. Is it running at the configured URL?") from None
    except (httpx.HTTPError, KeyError, TypeError, ValueError):
        raise BackendError("Ollama returned an unreadable model list.") from None


@asynccontextmanager
async def local_client(settings: Settings) -> AsyncIterator[httpx.AsyncClient]:
    timeout = httpx.Timeout(settings.request_timeout, connect=5)
    async with httpx.AsyncClient(timeout=timeout, trust_env=False, follow_redirects=False) as c:
        yield c


async def installed_models(settings: Settings, backend: str) -> list[str]:
    """What the chosen local server offers; used by the UI to fill the model picker."""
    if backend == "offline":
        return ["deterministic"]
    async with local_client(settings) as client:
        if backend == "groq":
            from .groq import list_groq_models

            return await list_groq_models(client)
        if backend == "ollama":
            return await list_ollama_models(
                client, loopback_origin(settings.ollama_url, "OLLAMA_URL")
            )
        return await list_lmstudio_models(
            client, loopback_origin(settings.lmstudio_url, "LMSTUDIO_URL")
        )


@asynccontextmanager
async def open_llm(
    settings: Settings, backend: str | None = None, model: str | None = None
) -> AsyncIterator[LLM]:
    """The one place that builds a local model. Cloud endpoints cannot pass `loopback_origin`."""
    choice = backend or settings.backend
    if choice == "offline":
        from .offline import OfflineLLM

        yield OfflineLLM()
        return
    async with local_client(settings) as client:
        if choice == "ollama":
            yield OllamaLLM(
                client,
                settings.ollama_url,
                (model or settings.ollama_model),
                num_ctx=settings.ollama_num_ctx,
            )
        elif choice == "lmstudio":
            yield LMStudioLLM(client, settings.lmstudio_url, model or settings.lmstudio_model)
        elif choice == "groq":
            from .groq import GroqLLM

            yield GroqLLM(client, model or settings.groq_model, settings.max_output_tokens)
        else:
            raise ValueError(f"Unknown backend: {choice}")


T = TypeVar("T", bound=BaseModel)


async def structured(
    llm: LLM,
    messages: Sequence[ChatMessage],
    schema: type[T],
    *,
    effort: Effort,
    attempts: int = 2,
    check: Callable[[T], None] | None = None,
    on_retry: Callable[[str], None] | None = None,
) -> tuple[T, list[Usage]]:
    """Ask for schema-shaped JSON. A bad reply goes back once with the specific validation errors.
    Drafts the model writes normalise what a small model commonly leaves out (see models.py)."""
    history = list(messages)
    usages: list[Usage] = []
    problem = ""
    for _ in range(attempts):
        reply = await llm.chat(history, schema=schema, effort=effort)
        usages.append(reply.usage)
        text = reply.message.content
        try:
            value = schema.model_validate_json(extract_json(text))
            if check is not None:
                check(value)
            return value, usages
        except (ValidationError, ValueError) as error:
            problem = describe_problem(error)
            if on_retry is not None:
                on_retry(problem)
            history = [
                *history,
                reply.message,
                ChatMessage(
                    role="user",
                    content=(
                        f"That reply did not match the schema:\n{problem}\n"
                        "Reply again with the complete JSON."
                    ),
                ),
            ]
    raise SchemaError(schema.__name__, problem)


def describe_problem(error: Exception) -> str:
    """One short line per problem (`tasks.0.done_when: Field required`), which a small model can
    act on better than pydantic's full report."""
    if isinstance(error, ValidationError):
        lines = []
        for item in error.errors()[:12]:
            where = ".".join(str(part) for part in item["loc"]) or "(top level)"
            lines.append(f"- {where}: {item['msg']}")
        return "\n".join(lines)
    return str(error)[:600]


def extract_json(text: str) -> str:
    text = text.strip()
    if text.startswith("```"):
        text = re.sub(r"^```[a-zA-Z]*\n|\n?```$", "", text).strip()
    if text.startswith("{"):
        return text
    start, end = text.find("{"), text.rfind("}")
    return text[start : end + 1] if 0 <= start < end else text
