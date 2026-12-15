"""Groq (groq.com), the one cloud backend and an opt-in one. Same OpenAI-compatible chat as LM
Studio, with a fixed host, a key read from the vault on every call and set only on this backend's
own client (no redirects, no proxy), and models listed by the API instead of named in code."""

import httpx

from . import vault
from .llm import BackendError, LMStudioLLM

GROQ_BASE = "https://api.groq.com/openai/v1"
DEFAULT_MODEL = "qwen/qwen3.8-27b"
FALLBACK_MODELS = ("openai/gpt-oss-120b", "openai/gpt-oss-20b")
NOT_CHAT = ("whisper", "guard", "tts", "orpheus", "playai")  # audio and safety classifiers
NO_KEY = "Add your Groq API key in Settings."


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

    def __init__(self, client: httpx.AsyncClient, model: str) -> None:
        self.base = GROQ_BASE
        self.client, self.model = client, model.strip()
        self.key = ""

    async def resolve_model(self) -> str:
        self.key = authorize(self.client)
        if not self.model:
            self.model = pick_model(await list_groq_models(self.client, self.key))
            if not self.model:
                raise BackendError("Groq lists no chat model for this key.")
        return self.model

    def adjust(self, payload: dict[str, object]) -> None:
        # Groq takes `reasoning_effort` only on some models (gpt-oss) and answers 400 elsewhere.
        if "gpt-oss" not in self.model:
            payload.pop("reasoning_effort", None)
        # Strict mode wants every property required; the harness schemas have optional ones.
        response_format = payload.get("response_format")
        if isinstance(response_format, dict):
            response_format["json_schema"]["strict"] = False

    def reject(self, error: httpx.HTTPStatusError) -> BackendError:
        status = error.response.status_code
        if status in (401, 403):
            return BackendError("Groq rejected the API key. Save a valid key in Settings.")
        if status == 429:
            wait = error.response.headers.get("retry-after", "")
            return BackendError(
                "Groq rate limit reached." + (f" Try again in {wait[:6]}s." if wait else "")
            )
        if status == 413:
            return BackendError("The request is too large for this Groq model.")
        detail = error.response.text[:200].replace("\n", " ")
        if self.key:
            detail = detail.replace(self.key, "***")
        return BackendError(f"Groq rejected the request ({status}): {detail}")
