"""Groq (groq.com), the one cloud backend and an opt-in one. Same OpenAI-compatible chat as LM
Studio, with a fixed host, a key read from the vault on every call and set only on this backend's
own client (no redirects, no proxy), and models listed by the API instead of named in code."""

import asyncio
import re
from collections.abc import Sequence

import httpx
from pydantic import BaseModel

from . import vault
from .config import Effort
from .llm import BackendError, ChatMessage, LMStudioLLM, Reply

RETRIES = 3  # calls per request when Groq says "slow down"
DEFAULT_WAIT = 5.0
MAX_WAIT = 60.0  # a longer wait means a quota that will not clear soon
UNITS = {"ms": 0.001, "s": 1.0, "m": 60.0, "h": 3600.0}
LIMITS = re.compile(r"Limit (\d+), Used (\d+), Requested (\d+)")
GROQ_BASE = "https://api.groq.com/openai/v1"
DEFAULT_MODEL = "qwen/qwen3.8-27b"
FALLBACK_MODELS = ("openai/gpt-oss-120b", "openai/gpt-oss-20b")
NOT_CHAT = ("whisper", "guard", "tts", "orpheus", "playai")  # audio and safety classifiers
NO_KEY = "Add your Groq API key in Settings."


class RateLimited(BackendError):
    """Groq's 429. `wait` is how long it asked for; `hard` means waiting will not help (the request
    is bigger than the model's limit, or the quota resets much later)."""

    def __init__(self, message: str, wait: float | None, hard: bool) -> None:
        super().__init__(message)
        self.wait, self.hard = wait, hard


async def pause(seconds: float) -> None:
    await asyncio.sleep(seconds)


def parse_wait(text: str) -> float | None:
    """`try again in 2m3.5s`, `in 320ms`, `in 1.2s` -> seconds."""
    found = re.search(r"try again in (\S+)", text, re.IGNORECASE)
    if not found:
        return None
    parts = re.findall(r"(\d+(?:\.\d+)?)(ms|h|m|s)", found.group(1))
    return sum(float(number) * UNITS[unit] for number, unit in parts) if parts else None


def chat_models(ids: list[str]) -> list[str]:
    return sorted(i for i in ids if not any(word in i.lower() for word in NOT_CHAT))


def pick_model(ids: list[str], wanted: str = "") -> str:
    """The model to use when none was chosen: the wanted one, the default, a known good one, else
    the first the API lists."""
    for name in (wanted, DEFAULT_MODEL, *FALLBACK_MODELS):
        if name and name in ids:
            return name
    return ids[0] if ids else ""


def authorize(client: httpx.AsyncClient, key: str | None = None) -> str:
    key = vault.get_key() if key is None else key
    if not key:
        raise BackendError(NO_KEY)
    client.headers["Authorization"] = f"Bearer {key}"
    return key


async def list_groq_models(client: httpx.AsyncClient, key: str | None = None) -> list[str]:
    authorize(client, key)
    try:
        response = await client.get(GROQ_BASE + "/models")
        response.raise_for_status()
        return chat_models([str(item["id"]) for item in response.json()["data"]])
    except httpx.ConnectError:
        raise BackendError("Cannot reach Groq. Check the internet connection.") from None
    except httpx.HTTPStatusError as error:
        if error.response.status_code in (401, 403):
            raise BackendError("Groq rejected the API key.") from None
        raise BackendError(f"Groq returned an error ({error.response.status_code}).") from None
    except (httpx.HTTPError, KeyError, TypeError, ValueError):
        raise BackendError("Groq returned an unreadable model list.") from None


class GroqLLM(LMStudioLLM):
    backend = "groq"
    label = "Groq"
    chat_path = "/chat/completions"

    def __init__(self, client: httpx.AsyncClient, model: str, max_output: int = 8192) -> None:
        self.base = GROQ_BASE
        self.client, self.model = client, model.strip()
        self.max_output = max_output
        self.key = ""

    async def resolve_model(self) -> str:
        self.key = authorize(self.client)
        if not self.model:
            self.model = pick_model(await list_groq_models(self.client, self.key))
            if not self.model:
                raise BackendError("Groq lists no chat model for this key.")
        return self.model

    def adjust(self, payload: dict[str, object]) -> None:
        # Name the output limit instead of living with the model's default, which cut files short.
        payload["max_completion_tokens"] = self.max_output
        # Groq takes `reasoning_effort` only on some models (gpt-oss) and answers 400 elsewhere.
        if "gpt-oss" not in self.model:
            payload.pop("reasoning_effort", None)
        # Strict mode wants every property required; the harness schemas have optional ones.
        response_format = payload.get("response_format")
        if isinstance(response_format, dict):
            response_format["json_schema"]["strict"] = False

    async def chat(
        self,
        messages: Sequence[ChatMessage],
        *,
        tools: list[dict[str, object]] | None = None,
        schema: type[BaseModel] | None = None,
        effort: Effort = "medium",
    ) -> Reply:
        """A passing 429 waits and tries again; one that cannot clear (see RateLimited) stops."""
        for attempt in range(1, RETRIES + 1):
            try:
                return await super().chat(messages, tools=tools, schema=schema, effort=effort)
            except RateLimited as error:
                if error.hard or attempt == RETRIES:
                    raise
                await pause(min(error.wait or DEFAULT_WAIT, MAX_WAIT))
        raise AssertionError("unreachable")

    def message_of(self, response: httpx.Response) -> str:
        """What Groq says went wrong, short and without the key."""
        try:
            text = str(response.json()["error"]["message"])
        except (KeyError, TypeError, ValueError):
            text = response.text
        text = " ".join(text.split())[:200]
        return text.replace(self.key, "***") if self.key else text

    def reject(self, error: httpx.HTTPStatusError) -> BackendError:
        status = error.response.status_code
        if status in (401, 403):
            return BackendError("Groq rejected the API key. Save a valid key in Settings.")
        if status == 429:
            return self.rate_limited(error.response)
        if status == 413:
            return BackendError("The request is too large for this Groq model.")
        return BackendError(
            f"Groq rejected the request ({status}): {self.message_of(error.response)}"
        )

    def rate_limited(self, response: httpx.Response) -> RateLimited:
        said = self.message_of(response)
        header = response.headers.get("retry-after", "")
        try:
            wait: float | None = float(header)
        except ValueError:
            wait = parse_wait(said)
        numbers = LIMITS.search(said)
        too_big = numbers is not None and int(numbers.group(3)) > int(numbers.group(1))
        hard = too_big or (wait is not None and wait > MAX_WAIT)
        text = said or "Groq rate limit reached."
        if wait is not None and "try again" not in text.lower():
            text += f" Try again in {wait:g}s."
        return RateLimited(f"Groq rate limit: {text}" if said else text, wait, hard)
