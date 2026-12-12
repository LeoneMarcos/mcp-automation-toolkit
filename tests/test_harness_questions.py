"""The scope question card: one "Another answer" mechanism, typed text is the answer, and
multi-select questions that send a list."""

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
from pathlib import Path

import httpx
import pytest
import uvicorn
from test_harness_api import HEADERS, TOKEN
from test_harness_flow import EXAMPLE, drive, open_mission

from issue_brief.harness import api
from issue_brief.harness.api import create_harness_app
from issue_brief.harness.config import Settings
from issue_brief.harness.llm import ChatMessage
from issue_brief.harness.mission import Harness, Rejected
from issue_brief.harness.models import Question, ScopeAssessment
from issue_brief.harness.offline import OfflineLLM

STATIC = Path(api.__file__).parent / "static"
FEATURES = ["Search", "Filters", "Export"]


class AsksTwo(OfflineLLM):
    """Scope asks a single-choice and a multi-select question until it is answered."""

    @staticmethod
    def scope(messages: Sequence[ChatMessage]) -> ScopeAssessment:
        if "Clarifications:" in messages[-1].content:
            return OfflineLLM.scope(messages)
        return ScopeAssessment.model_validate(
            {
                "closed": False,
                "summary": "Two details are missing.",
                "questions": [
                    {
                        "id": "format",
                        "text": "Which format?",
                        "options": ["Markdown", "HTML"],
                    },
                    {
                        "id": "features",
                        "text": "Which features should be included?",
                        "options": FEATURES,
                        "allow_multiple": True,
                    },
                ],
            }
        )


# --- schema -----------------------------------------------------------------------------------
def test_question_is_single_choice_unless_marked_multiple() -> None:
    plain = Question.model_validate({"id": "a", "text": "Pick", "options": ["x", "y"]})
    assert plain.multiple is False
    for alias in ("multiple", "allow_multiple", "multi_select", "multiselect"):
        marked = Question.model_validate({"id": "a", "text": "Pick", "options": ["x"], alias: True})
        assert marked.multiple is True, alias
    assert Question.model_validate(
        {"id": "a", "text": "Pick", "options": ["x"], "multiple": "true"}
    ).multiple
    # Free text has nothing to select several of.
    assert not Question.model_validate({"id": "a", "text": "Say", "multiple": True}).multiple


# --- submission -------------------------------------------------------------------------------
def test_multi_select_answers_are_a_list_and_reach_the_model_as_one_line(tmp_path: Path) -> None:
    async def scenario(h: Harness) -> None:
        mission = await open_mission(h, "Brief me")
        assert [q.multiple for q in mission.questions] == [False, True]
        with pytest.raises(Rejected):  # a single-choice answer is one string, not a list
            await h.answer(mission.id, {"format": ["Markdown"], "features": ["Search"]})
        with pytest.raises(Rejected):  # a multi-select needs at least one pick
            await h.answer(mission.id, {"format": "HTML", "features": [" "]})
        await h.answer(
            mission.id, {"format": "HTML", "features": ["Search", "Export", "Search", "my own"]}
        )
        await h.idle()
        pairs = {e.question: e.answer for e in h.get(mission.id).exchanges}
        assert pairs["Which format?"] == "HTML"
        assert pairs["Which features should be included?"] == "Search; Export; my own"

    drive(tmp_path, scenario, llm=AsksTwo())


def test_api_accepts_lists_and_keeps_single_choice_strings(tmp_path: Path) -> None:
    async def scenario(c: httpx.AsyncClient, h: Harness) -> None:
        mid = (
            await c.post(
                "/harness/missions",
                json={"mission": "Brief me", "backend": "offline"},
                headers=HEADERS,
            )
        ).json()["id"]
        await h.idle()
        body = {"answers": {"format": "Markdown", "features": ["Filters", "Export"]}}
        posted = await c.post(f"/harness/missions/{mid}/answers", json=body, headers=HEADERS)
        assert posted.status_code == 202
        await h.idle()
        view = (await c.get(f"/harness/missions/{mid}")).json()
        assert view["phase"] == "awaiting_approval"
        answered = [e.answer for e in h.get(mid).exchanges]
        assert answered == ["Markdown", "Filters; Export"]

    harness = Harness(
        Settings(home=tmp_path / "home", issues=EXAMPLE), llm_factory=_factory(AsksTwo())
    )
    app = create_harness_app(harness, TOKEN, EXAMPLE)

    async def main() -> None:
        async with harness.running():
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1") as c:
                await scenario(c, harness)

    asyncio.run(main())


# --- i18n -------------------------------------------------------------------------------------
def test_question_strings_exist_in_both_languages() -> None:
    catalog = (STATIC / "i18n.js").read_text("utf-8")
    script = (STATIC / "app.js").read_text("utf-8")
    for key in ("Another answer (specify)", "Select all that apply", "Your answer"):
        assert f'T("{key}")' in script
        assert re.search(rf'^  "{re.escape(key)}": "[^"]+",$', catalog, re.M), key
    assert '"Another answer (specify)": "Outra resposta (especificar)"' in catalog
    assert 'T("Another answer")' not in script  # the old always-visible second field is gone


# --- the card in a real browser ---------------------------------------------------------------
@contextmanager
def server(tmp_path: Path) -> Iterator[str]:
    llm = AsksTwo()
    holder = Harness(Settings(home=tmp_path / "home", issues=EXAMPLE), llm_factory=_factory(llm))
    app = create_harness_app(holder, TOKEN, EXAMPLE)
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    config = uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning")
    srv = uvicorn.Server(config)

    async def main() -> None:
        async with holder.running():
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


def _factory(llm: OfflineLLM):  # type: ignore[no-untyped-def]
    @asynccontextmanager
    async def open_(backend: str, model: str):  # type: ignore[no-untyped-def]
        yield llm

    return open_


def new_mission(base: str) -> str:
    request = urllib.request.Request(
        base + "/harness/missions",
        data=json.dumps({"mission": "Brief me", "backend": "offline"}).encode(),
        headers={"content-type": "application/json", **HEADERS},
    )
    return str(json.loads(urllib.request.urlopen(request).read())["id"])


@contextmanager
def card(tmp_path: Path, language: str = "en"):  # type: ignore[no-untyped-def]
    sync_api = pytest.importorskip("playwright.sync_api")
    with server(tmp_path) as base, sync_api.sync_playwright() as pw:
        try:
            browser = pw.chromium.launch(args=["--no-sandbox"])
        except sync_api.Error:
            found = sorted(
                Path(os.environ.get("PLAYWRIGHT_BROWSERS_PATH", "/opt/pw-browsers")).glob(
                    "chromium-*/chrome-linux64/chrome"
                )
            )
            if not found:
                pytest.skip("Chromium is not installed")
            browser = pw.chromium.launch(executable_path=str(found[-1]), args=["--no-sandbox"])
        try:
            page = browser.new_page(viewport={"width": 900, "height": 900})
            page.add_init_script(f"localStorage.setItem('harness-language', '{language}')")
            page.goto(f"{base}/?mission={new_mission(base)}")
            page.wait_for_selector("fieldset[data-id=features]")
            yield page
        finally:
            browser.close()


def submitted(page) -> dict:  # type: ignore[no-untyped-def]
    with page.expect_request(re.compile(r"/answers$")) as sent:
        page.get_by_role("button", name=re.compile("Submit answers|Enviar respostas")).click()
    return sent.value.post_data_json["answers"]


def test_card_renders_radios_checkboxes_and_one_other_mechanism(tmp_path: Path) -> None:
    with card(tmp_path) as page:
        single = page.locator("fieldset[data-id=format]")
        multi = page.locator("fieldset[data-id=features]")
        assert single.locator("input[type=radio]").count() == 3  # 2 options + Another answer
        assert single.locator("input[type=checkbox]").count() == 0
        assert multi.locator("input[type=checkbox]").count() == 4  # 3 options + Another answer
        assert multi.locator("input[type=radio]").count() == 0
        for group in (single, multi):
            assert group.locator("input[type=text]").count() == 1  # the only free-text field
            assert group.locator("input[type=text]").is_hidden()  # until "Another answer"
        page.get_by_text("Select all that apply").wait_for()
        single.get_by_label("Another answer (specify)").check()
        assert single.locator("input[type=text]").is_visible()
        assert single.locator("input[type=text]").evaluate("e => e === document.activeElement")
        single.get_by_label("Markdown").check()  # leaving "Another answer" hides it again
        assert single.locator("input[type=text]").is_hidden()


def test_typed_text_is_the_answer_even_over_a_selected_option(tmp_path: Path) -> None:
    with card(tmp_path) as page:
        single = page.locator("fieldset[data-id=format]")
        single.get_by_label("Markdown").check()
        free = single.locator("input[type=text]")
        free.evaluate(
            "e => { e.hidden = false; e.value = 'A PDF, please'; "
            "e.dispatchEvent(new Event('input', {bubbles: true})); }"
        )
        assert single.get_by_label("Another answer (specify)").is_checked()
        assert not single.get_by_label("Markdown").is_checked()
        page.locator("fieldset[data-id=features]").get_by_label("Search").check()
        assert submitted(page) == {"format": "A PDF, please", "features": ["Search"]}


def test_typing_without_selecting_anything_is_an_answer(tmp_path: Path) -> None:
    with card(tmp_path) as page:
        single = page.locator("fieldset[data-id=format]")
        single.get_by_label("Another answer (specify)").check()
        single.locator("input[type=text]").fill("  Slides  ")
        multi = page.locator("fieldset[data-id=features]")
        multi.get_by_label("Another answer (specify)").check()
        multi.locator("input[type=text]").fill("Dark mode")
        assert submitted(page) == {"format": "Slides", "features": ["Dark mode"]}


def test_multi_select_collects_a_list_and_single_choice_stays_a_string(tmp_path: Path) -> None:
    with card(tmp_path) as page:
        page.locator("fieldset[data-id=format]").get_by_label("HTML").check()
        multi = page.locator("fieldset[data-id=features]")
        multi.get_by_label("Search").check()
        multi.get_by_label("Export").check()
        multi.get_by_label("Filters").check()
        multi.get_by_label("Filters").uncheck()
        multi.get_by_label("Another answer (specify)").check()
        multi.locator("input[type=text]").fill("Dark mode")
        assert submitted(page) == {
            "format": "HTML",
            "features": ["Search", "Export", "Dark mode"],
        }


def test_unanswered_question_blocks_submission(tmp_path: Path) -> None:
    with card(tmp_path) as page:
        page.locator("fieldset[data-id=format]").get_by_label("HTML").check()
        page.get_by_role("button", name="Submit answers").click()
        page.get_by_role("alert").filter(has_text="Answer every question.").wait_for()


def test_keyboard_reaches_every_choice_and_the_text_field(tmp_path: Path) -> None:
    with card(tmp_path) as page:
        single = page.locator("fieldset[data-id=format]")
        single.get_by_label("Markdown").focus()
        page.keyboard.press("ArrowDown")  # arrows move through the radios
        page.keyboard.press("ArrowDown")  # ... onto "Another answer"
        other = single.get_by_label("Another answer (specify)")
        assert other.is_checked() and other.evaluate("e => e === document.activeElement")
        page.keyboard.press("ArrowUp")  # focus did not jump to the field, so arrows still work
        assert single.get_by_label("HTML").is_checked()
        page.keyboard.press("ArrowDown")
        page.keyboard.press("Tab")  # Tab leaves the radio group for the revealed field
        assert single.locator("input[type=text]").evaluate("e => e === document.activeElement")
        page.keyboard.type("Plain text")
        multi = page.locator("fieldset[data-id=features]")
        multi.get_by_label("Search").focus()
        page.keyboard.press("Space")
        multi.get_by_label("Filters").focus()
        page.keyboard.press("Enter")  # Enter picks the focused option as well
        assert (
            multi.get_by_label("Search").is_checked() and multi.get_by_label("Filters").is_checked()
        )
        with page.expect_request(re.compile(r"/answers$")) as sent:
            single.locator("input[type=text]").focus()
            page.keyboard.press("Enter")  # Enter in the field submits
        assert sent.value.post_data_json["answers"] == {
            "format": "Plain text",
            "features": ["Search", "Filters"],
        }


def test_card_is_translated_in_portuguese(tmp_path: Path) -> None:
    with card(tmp_path, "pt-BR") as page:
        page.get_by_text("Selecione todas que se aplicam").wait_for()
        assert page.get_by_label("Outra resposta (especificar)").count() == 2
        page.locator("fieldset[data-id=format]").get_by_label(
            "Outra resposta (especificar)"
        ).check()
        placeholder = page.locator("fieldset[data-id=format] input[type=text]").get_attribute(
            "placeholder"
        )
        assert placeholder == "Sua resposta"
        assert "Another answer" not in page.locator("fieldset").first.inner_text()
