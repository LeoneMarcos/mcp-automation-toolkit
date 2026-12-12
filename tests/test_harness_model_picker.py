"""The model picker lists every model the local server reports, in every state it opens in.

The real case: Ollama had gemma4:e4b and qwen3.5:9b installed, the picker said "2 installed
models", yet offered only gemma4:e4b. The options lived in a <datalist>, and browsers filter a
datalist's suggestions by what the field already holds; with the mission's model filled in (on a
new mission, and since PR #10 also on a paused or waiting mission) only that model matched. Now the
count and the options come from the same answer of the server and are plain radio choices.

Ollama is played by a small HTTP server that answers /api/tags like the real one does.
"""

import asyncio
import json
import os
import re
import socket
import threading
import time
import urllib.request
from collections.abc import Iterator, Sequence
from contextlib import asynccontextmanager, contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib import import_module
from pathlib import Path
from typing import Any

import httpx
import pytest
import uvicorn
from test_harness_api import HEADERS, TOKEN
from test_harness_flow import EXAMPLE, LONG

from issue_brief.harness import api
from issue_brief.harness.api import create_harness_app
from issue_brief.harness.config import Settings
from issue_brief.harness.llm import BackendError, ChatMessage, installed_models
from issue_brief.harness.mission import Harness
from issue_brief.harness.offline import OfflineLLM

STATIC = Path(api.__file__).parent / "static"
GEMMA, QWEN = "gemma4:e4b", "qwen3.5:9b"
BOTH = [GEMMA, QWEN]


# --- a stand-in for Ollama ---------------------------------------------------------------------
@contextmanager
def fake_ollama(models: Sequence[str]) -> Iterator[str]:
    """Answers GET /api/tags with the given models, in the shape Ollama uses."""
    body = json.dumps(
        {"models": [{"name": m, "model": m, "size": 1, "details": {}} for m in models]}
    ).encode()

    class Tags(BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802 (http.server naming)
            if self.path != "/api/tags":
                self.send_error(404)
                return
            self.send_response(200)
            self.send_header("content-type", "application/json")
            self.send_header("content-length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args: object) -> None:
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Tags)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        yield f"http://127.0.0.1:{server.server_address[1]}"
    finally:
        server.shutdown()
        server.server_close()


class FailsOn(OfflineLLM):
    """Works for planning, but the steps fail as if the server went away: the mission pauses."""

    async def chat(self, messages: Sequence[ChatMessage], **kwargs: Any) -> Any:
        if kwargs.get("schema") is None:
            raise BackendError("Cannot reach Ollama at http://127.0.0.1:11434.")
        return await super().chat(messages, **kwargs)


def recording_factory(opened: list[tuple[str, str]], failing: str = ""):  # type: ignore[no-untyped-def]
    """Every model the harness opens is recorded; `failing` stands for a model that drops out."""

    @asynccontextmanager
    async def open_(backend: str, model: str):  # type: ignore[no-untyped-def]
        opened.append((backend, model))
        yield FailsOn() if failing and model == failing else OfflineLLM()

    return open_


def settings(home: Path, ollama: str, model: str = GEMMA) -> Settings:
    return Settings(
        home=home, issues=EXAMPLE, backend="ollama", ollama_url=ollama, ollama_model=model
    )


# --- the list the picker is built from ---------------------------------------------------------
@pytest.mark.parametrize("models", [BOTH, [GEMMA], [GEMMA, QWEN, "llama3.2:3b"]])
def test_the_server_reports_every_installed_model(tmp_path: Path, models: list[str]) -> None:
    with fake_ollama(models) as ollama:
        found = asyncio.run(installed_models(settings(tmp_path, ollama), "ollama"))
    assert found == models  # all of them, in Ollama's order, nothing filtered or merged


def test_a_switched_model_is_kept_and_used_by_the_next_steps(tmp_path: Path) -> None:
    """Without a browser: the endpoint lists both, the switch is saved and the steps use it."""
    opened: list[tuple[str, str]] = []

    async def main(ollama: str) -> None:
        h = Harness(settings(tmp_path, ollama), llm_factory=recording_factory(opened, GEMMA))
        app = create_harness_app(h, TOKEN, EXAMPLE)
        transport = httpx.ASGITransport(app=app)
        async with (
            h.running(),
            httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1") as c,
        ):
            assert (await c.get("/harness/models/ollama", headers=HEADERS)).json() == {
                "models": BOTH
            }
            mission = await h.create(LONG, "ollama", GEMMA, "low")
            await h.idle()
            mission = h.get(mission.id)
            await h.approve(mission.id, mission.pending.id, mission.plan_hash or "")  # type: ignore[union-attr]
            await h.idle()
            paused = h.get(mission.id)
            assert paused.phase == "paused" and paused.model == GEMMA
            url = f"/harness/missions/{paused.id}"
            body = {"backend": "ollama", "model": QWEN, "effort": "low"}
            assert (await c.put(url + "/model", headers=HEADERS, json=body)).status_code == 200
            assert (await c.get(url, headers=HEADERS)).json()["model"] == QWEN  # saved
            switched = len(opened)
            await h.resume(paused.id, paused.pause_id)
            await h.idle()
            assert h.get(paused.id).phase == "done"
        assert opened[switched:] and set(opened[switched:]) == {("ollama", QWEN)}

    with fake_ollama(BOTH) as ollama:
        asyncio.run(main(ollama))


def test_the_options_are_not_a_datalist_that_the_browser_filters() -> None:
    page = (STATIC / "index.html").read_text("utf-8")
    code = (STATIC / "app.js").read_text("utf-8")
    catalog = (STATIC / "i18n.js").read_text("utf-8")
    assert "<datalist" not in page and 'list="models"' not in page
    assert 'id="models"' in page and 'role="radiogroup"' in page
    # one request at a time owns the list, and the count is the length of what was listed
    assert "showModels(r.models)" in code and "plural(r.models.length" in code
    assert "asked !== modelsAsked" in code
    assert '"Model name": "Nome do modelo"' in catalog


# --- the picker in a real browser --------------------------------------------------------------
@contextmanager
def server(harness: Harness) -> Iterator[str]:
    app = create_harness_app(harness, TOKEN, EXAMPLE)
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    srv = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning"))

    async def main() -> None:
        async with harness.running():
            await srv.serve()

    thread = threading.Thread(target=lambda: asyncio.run(main()), daemon=True)
    thread.start()
    base = f"http://127.0.0.1:{port}"
    for _ in range(100):
        try:
            urllib.request.urlopen(base + "/health", timeout=1).read()
            break
        except OSError:
            time.sleep(0.1)
    try:
        yield base
    finally:
        srv.should_exit = True
        thread.join(10)


def call(base: str, method: str, path: str, body: object = None) -> Any:
    request = urllib.request.Request(
        base + path,
        method=method,
        data=None if body is None else json.dumps(body).encode(),
        headers={"content-type": "application/json", **HEADERS},
    )
    return json.loads(urllib.request.urlopen(request).read() or b"null")


def wait_for(get: Any, what: str, seconds: float = 60) -> Any:
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        found = get()
        if found:
            return found
        time.sleep(0.2)
    raise TimeoutError(what)


@contextmanager
def browser() -> Iterator[Any]:
    if os.environ.get("HARNESS_REQUIRE_BROWSER"):
        sync_api = import_module("playwright.sync_api")  # the browser CI job must never skip
    else:
        sync_api = pytest.importorskip("playwright.sync_api")
    with sync_api.sync_playwright() as pw:
        try:
            chromium = pw.chromium.launch()
        except sync_api.Error:
            found = sorted(
                Path(os.environ.get("PLAYWRIGHT_BROWSERS_PATH", "/opt/pw-browsers")).glob(
                    "chromium-*/chrome-linux64/chrome"
                )
            )
            if not found and not os.environ.get("HARNESS_REQUIRE_BROWSER"):
                pytest.skip("Chromium is not installed")
            chromium = pw.chromium.launch(executable_path=str(found[-1]))
        try:
            yield chromium
        finally:
            chromium.close()


def open_page(chromium: Any, url: str, language: str = "en") -> Any:
    page = chromium.new_page(viewport={"width": 1000, "height": 900})
    page.add_init_script(f"localStorage.setItem('harness-language', '{language}')")
    page.goto(url)
    return page


# The list is ready once it holds `n` options and the note under it no longer says it is looking.
LISTED = """n => !document.getElementById('modelPop').hidden
  && document.querySelectorAll('#models input[type=radio]').length === n
  && /\\d/.test(document.getElementById('backendNote').textContent)"""


def open_picker(page: Any, count: int) -> Any:
    chip = page.locator("#modelChip")
    chip.wait_for()
    page.wait_for_function("() => !document.getElementById('modelChip').disabled")
    chip.click()
    page.wait_for_function(LISTED, arg=count)
    return page.locator("#models input[type=radio]")


def labels(page: Any) -> list[str]:
    return [t.strip() for t in page.locator("#models label").all_inner_texts()]


def test_a_new_mission_offers_every_installed_model(tmp_path: Path) -> None:
    with fake_ollama(BOTH) as ollama, browser() as chromium:
        harness = Harness(settings(tmp_path / "home", ollama), llm_factory=recording_factory([]))
        with server(harness) as base:
            page = open_page(chromium, base + "/")
            options = open_picker(page, 2)
            assert labels(page) == BOTH  # counted 2, listed 2
            assert page.locator("#backendNote").inner_text().startswith("2 installed models")
            assert page.locator("#model").input_value() == GEMMA  # the default is filled in
            assert options.nth(0).is_checked() and not options.nth(1).is_checked()
            assert options.nth(1).is_enabled()
            page.get_by_label(QWEN, exact=True).check()
            assert page.locator("#model").input_value() == QWEN
            assert page.locator("#modelLabel").inner_text() == QWEN
            # typing narrows nothing: every option stays, only the matching one is marked
            page.locator("#model").fill("qwen")
            assert labels(page) == BOTH and not any(o.is_checked() for o in options.all())
            page.locator("#model").fill(GEMMA)
            assert options.nth(0).is_checked()
            # switching servers back and forth, or reopening, never doubles or drops the list
            page.locator("#backend label").filter(has_text="LM Studio").click()
            page.locator("#backend label").filter(has_text="Ollama").click()
            page.locator("#backend label").filter(has_text="LM Studio").click()
            page.locator("#backend label").filter(has_text="Ollama").click()
            page.wait_for_function(LISTED, arg=2)
            assert labels(page) == BOTH


@pytest.mark.parametrize("state", ["awaiting_approval", "paused"])
def test_a_waiting_or_paused_mission_offers_every_model_and_keeps_the_switch(
    tmp_path: Path, state: str
) -> None:
    opened: list[tuple[str, str]] = []
    failing = GEMMA if state == "paused" else ""
    with fake_ollama(BOTH) as ollama, browser() as chromium:
        harness = Harness(
            settings(tmp_path / "home", ollama), llm_factory=recording_factory(opened, failing)
        )
        with server(harness) as base:
            mid = call(
                base,
                "POST",
                "/harness/missions",
                {"mission": LONG, "backend": "ollama", "model": GEMMA, "effort": "low"},
            )["id"]
            mission = wait_for(
                lambda: (m := call(base, "GET", f"/harness/missions/{mid}"))["pending"] and m,
                "plan",
            )
            if state == "paused":
                pending = mission["pending"]
                call(
                    base,
                    "POST",
                    f"/harness/missions/{mid}/approve",
                    {"call_id": pending["id"], "plan_hash": pending["plan_hash"]},
                )
                mission = wait_for(
                    lambda: (
                        (m := call(base, "GET", f"/harness/missions/{mid}"))["phase"] == "paused"
                        and m
                    ),
                    "pause",
                )
            assert mission["phase"] == state and mission["model"] == GEMMA

            page = open_page(chromium, f"{base}/?mission={mid}")
            options = open_picker(page, 2)
            assert labels(page) == BOTH
            assert options.nth(0).is_checked()  # the mission's current model
            page.get_by_label(QWEN, exact=True).check()
            with page.expect_request(re.compile(r"/model$")) as sent:
                page.get_by_role("button", name="Use for the next steps").click()
            assert sent.value.method == "PUT"
            assert sent.value.post_data_json["model"] == QWEN
            wait_for(lambda: call(base, "GET", f"/harness/missions/{mid}")["model"] == QWEN, "save")

            # reopened after the page refreshed its mission: the switch stuck, the list is whole
            page.wait_for_function(
                "m => document.getElementById('modelLabel').textContent === m", arg=QWEN
            )
            options = open_picker(page, 2)
            assert labels(page) == BOTH and options.nth(1).is_checked()

            # the next steps run on the chosen model
            switched = len(opened)
            mission = call(base, "GET", f"/harness/missions/{mid}")
            if state == "paused":
                call(
                    base,
                    "POST",
                    f"/harness/missions/{mid}/resume",
                    {"pause_id": mission["pause_id"]},
                )
            else:
                pending = mission["pending"]
                call(
                    base,
                    "POST",
                    f"/harness/missions/{mid}/approve",
                    {"call_id": pending["id"], "plan_hash": pending["plan_hash"]},
                )
            wait_for(
                lambda: call(base, "GET", f"/harness/missions/{mid}")["phase"] == "done",
                "done",
                120,
            )
            assert opened[switched:] and set(opened[switched:]) == {("ollama", QWEN)}


def test_one_installed_model_lists_one(tmp_path: Path) -> None:
    with fake_ollama([GEMMA]) as ollama, browser() as chromium:
        harness = Harness(settings(tmp_path / "home", ollama), llm_factory=recording_factory([]))
        with server(harness) as base:
            page = open_page(chromium, base + "/", "pt-BR")
            options = open_picker(page, 1)
            assert labels(page) == [GEMMA] and options.nth(0).is_checked()
            assert page.locator("#backendNote").inner_text().startswith("1 modelo instalado")
            assert page.locator("label[for=model]").inner_text() == "Nome do modelo"
