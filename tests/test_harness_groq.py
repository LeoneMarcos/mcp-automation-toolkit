"""The Groq backend (the one cloud backend) and the vault that holds its key."""

import asyncio
import json
from pathlib import Path

import httpx
import pytest
from test_harness_api import HEADERS, with_server

from issue_brief.harness import vault
from issue_brief.harness.config import Settings
from issue_brief.harness.groq import DEFAULT_MODEL, GROQ_BASE, GroqLLM, list_groq_models
from issue_brief.harness.llm import BackendError, ChatMessage, open_llm
from issue_brief.harness.mission import Harness
from issue_brief.harness.models import ScopeAssessment

KEY = "gsk_test_key_123"
MODELS = ["whisper-large-v3", "qwen/qwen3.8-27b", "openai/gpt-oss-20b", "llama-guard-4"]


def run(coro):  # type: ignore[no-untyped-def]
    return asyncio.run(coro)


def groq(handler, model: str = "") -> GroqLLM:  # type: ignore[no-untyped-def]
    return GroqLLM(httpx.AsyncClient(transport=httpx.MockTransport(handler)), model)


def answer(request: httpx.Request, sent: list[httpx.Request]) -> httpx.Response:
    if request.url.path.endswith("/models"):
        return httpx.Response(200, json={"data": [{"id": m} for m in MODELS]})
    sent.append(request)
    content = json.dumps({"closed": True, "summary": "ok"})
    return httpx.Response(200, json={"choices": [{"message": {"content": content}}]})


def ask(llm: GroqLLM, effort: str = "high"):  # type: ignore[no-untyped-def]
    messages = [ChatMessage(role="user", content="x")]
    return run(llm.chat(messages, schema=ScopeAssessment, effort=effort))  # type: ignore[arg-type]


# -- the chat request -----------------------------------------------------------------------------
def test_the_default_model_is_qwen_and_the_payload_fits_groq() -> None:
    vault.set_key(KEY)
    sent: list[httpx.Request] = []
    llm = groq(lambda r: answer(r, sent))
    ask(llm)
    request, body = sent[0], json.loads(sent[0].content)
    assert str(request.url) == GROQ_BASE + "/chat/completions"
    assert request.headers["authorization"] == f"Bearer {KEY}"
    assert body["model"] == DEFAULT_MODEL == "qwen/qwen3.8-27b"
    assert "reasoning_effort" not in body  # Groq answers 400 for it on this model
    assert body["response_format"]["json_schema"]["strict"] is False


def test_reasoning_effort_goes_only_to_gpt_oss() -> None:
    vault.set_key(KEY)
    sent: list[httpx.Request] = []
    ask(groq(lambda r: answer(r, sent), "openai/gpt-oss-20b"), "high")
    assert json.loads(sent[0].content)["reasoning_effort"] == "high"


def test_the_model_list_leaves_out_audio_and_safety_models() -> None:
    sent: list[httpx.Request] = []
    client = httpx.AsyncClient(transport=httpx.MockTransport(lambda r: answer(r, sent)))
    assert run(list_groq_models(client, KEY)) == ["openai/gpt-oss-20b", "qwen/qwen3.8-27b"]


def test_without_a_key_the_error_says_where_to_add_it() -> None:
    with pytest.raises(BackendError, match="Add your Groq API key in Settings"):
        ask(groq(lambda r: answer(r, [])))


def test_errors_are_readable_and_never_carry_the_key() -> None:
    vault.set_key(KEY)

    def status(code: int, text: str = "", headers: dict[str, str] | None = None):  # type: ignore[no-untyped-def]
        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.path.endswith("/models"):
                return httpx.Response(200, json={"data": [{"id": "m"}]})
            return httpx.Response(code, text=text, headers=headers)

        return handler

    with pytest.raises(BackendError, match="rejected the API key"):
        ask(groq(status(401, "bad key " + KEY)))
    with pytest.raises(BackendError, match="rate limit.*7s"):
        ask(groq(status(429, "", {"retry-after": "7"})))
    with pytest.raises(BackendError) as other:
        ask(groq(status(500, f"upstream echoed {KEY}")))
    assert KEY not in str(other.value) and "***" in str(other.value)


def test_groq_is_built_on_the_fixed_host() -> None:
    async def build() -> str:
        async with open_llm(Settings(groq_model="m"), "groq") as llm:
            assert isinstance(llm, GroqLLM) and llm.model == "m"
            return llm.base

    assert run(build()) == GROQ_BASE


# -- the vault ------------------------------------------------------------------------------------
def test_the_vault_saves_removes_and_prefers_itself_over_the_environment(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert vault.get_key() == "" and not vault.has_stored_key()
    monkeypatch.setenv("GROQ_API_KEY", "gsk_from_env")
    assert vault.get_key() == "gsk_from_env" and not vault.has_stored_key()
    vault.set_key("  " + KEY + " ")
    assert vault.get_key() == KEY and vault.has_stored_key()
    vault.delete_key()
    vault.delete_key()  # nothing left: not an error
    assert vault.get_key() == "gsk_from_env"


@pytest.mark.parametrize("bad", ["", "   ", "two words", "x" * 400])
def test_the_vault_refuses_what_is_not_a_key(bad: str) -> None:
    with pytest.raises(vault.VaultError):
        vault.set_key(bad)


# -- the routes -----------------------------------------------------------------------------------
def test_saving_the_key_tests_it_keeps_it_in_the_vault_and_never_echoes_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def fake_list(client: httpx.AsyncClient, key: str | None = None) -> list[str]:
        if key != KEY:
            raise BackendError("Groq rejected the API key.")
        return ["a", "b"]

    monkeypatch.setattr("issue_brief.harness.api.list_groq_models", fake_list)

    async def scenario(c: httpx.AsyncClient, h: Harness) -> None:
        assert (await c.put("/harness/groq-key", json={"key": KEY})).status_code == 403  # no token
        wrong = await c.put("/harness/groq-key", json={"key": "gsk_wrong"}, headers=HEADERS)
        assert wrong.status_code == 422 and not vault.has_stored_key()  # a refused key is not saved
        saved = await c.put("/harness/groq-key", json={"key": KEY}, headers=HEADERS)
        assert saved.json() == {"configured": True, "models": 2}
        config = await c.get("/harness/config")
        assert config.json()["groq_configured"] and config.json()["groq_stored"]
        assert "groq" in config.json()["backends"]
        assert KEY not in config.text and KEY not in saved.text and KEY not in wrong.text
        assert vault.get_key() == KEY
        gone = await c.delete("/harness/groq-key", headers=HEADERS)
        assert gone.json() == {"configured": False} and not vault.has_stored_key()

    with_server(tmp_path, scenario)
    for path in tmp_path.rglob("*"):  # nothing on disk holds the key
        if path.is_file():
            assert KEY.encode() not in path.read_bytes(), path
