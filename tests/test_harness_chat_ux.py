"""My Harness chat UX: weak-model plans, friendly errors, live status, and the page itself."""

import json
import logging
import re
from collections.abc import Sequence
from pathlib import Path

import httpx
import pytest
from pydantic import BaseModel, ValidationError
from test_harness_api import with_server
from test_harness_flow import approve, drive, open_mission

from issue_brief.harness.config import Effort
from issue_brief.harness.llm import ChatMessage, Reply, Usage, describe_problem, thinking_of
from issue_brief.harness.mission import Harness
from issue_brief.harness.models import Mission, PlanDraft, ScopeAssessment, short_title
from issue_brief.harness.offline import OfflineLLM

STATIC = Path(__file__).parent.parent / "src" / "issue_brief" / "harness" / "static"


def untitled_plan() -> dict[str, object]:
    """What gemma4:e4b sent back live: tasks with an objective and nothing else to name them."""
    plan = json.loads(OfflineLLM.plan().model_dump_json())
    for task in plan["tasks"]:
        del task["title"], task["why"]
    return plan


class Weak:
    """Offline everywhere, except that the plan arrives the way a small local model wrote it."""

    backend, model = "offline", "weak"

    def __init__(self, plan: str, thinking: str = "") -> None:
        self.plan, self.thinking, self.offline = plan, thinking, OfflineLLM()
        self.plan_calls = 0

    async def chat(
        self,
        messages: Sequence[ChatMessage],
        *,
        tools: list[dict[str, object]] | None = None,
        schema: type[BaseModel] | None = None,
        effort: Effort = "medium",
    ) -> Reply:
        if schema is PlanDraft:
            self.plan_calls += 1
            reply = ChatMessage(role="assistant", content=self.plan)
            return Reply(message=reply, usage=Usage(prompt_tokens=100, completion_tokens=40))
        out = await self.offline.chat(messages, tools=tools, schema=schema, effort=effort)
        if schema is ScopeAssessment and self.thinking:
            return out.model_copy(update={"thinking": self.thinking})
        return out


def kinds(h: Harness, mission: Mission) -> list[str]:
    return [e.kind for e in h.store.events(mission.id, 0)]


# -- weak models: a plan without titles is accepted, not dumped on the screen --------------------
def test_tasks_without_a_title_get_one_from_their_objective() -> None:
    draft = PlanDraft.model_validate(untitled_plan())
    assert [t.title for t in draft.tasks] == [short_title(t.objective) for t in draft.tasks]
    assert all(t.title and len(t.title.split()) <= 8 for t in draft.tasks)
    assert all(t.why == "" for t in draft.tasks)


def test_short_title_takes_the_first_clause() -> None:
    assert short_title("Read the open issues so recommendations rest on their text.") == (
        "Read the open issues"
    )
    assert short_title("listar os arquivos para que o resumo cite cada um") == "Listar os arquivos"
    assert short_title("   ") == "Task"


def test_a_plan_from_a_weak_model_reaches_approval_with_titles(tmp_path: Path) -> None:
    out: list[Mission] = []

    async def scenario(h: Harness) -> None:
        out.append(await open_mission(h))

    llm = Weak(json.dumps(untitled_plan()))
    drive(tmp_path, scenario, llm=llm)
    mission = out[0]
    assert mission.phase == "awaiting_approval" and mission.error is None
    assert mission.plan is not None and all(t.title for t in mission.plan.tasks)
    assert llm.plan_calls == 1  # accepted at the first answer, no retry needed


def test_a_plan_that_never_fits_pauses_with_a_friendly_message(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    out: list[Mission] = []
    seen: list[list[str]] = []

    async def scenario(h: Harness) -> None:
        mission = await open_mission(h)
        out.append(mission)
        seen.append(kinds(h, mission))

    llm = Weak('{"tasks": [{"done_when": "x"}]}')  # no goal, no objective, no criteria
    with caplog.at_level(logging.INFO, logger="issue_brief.harness"):
        drive(tmp_path, scenario, llm=llm)
    mission = out[0]
    assert mission.phase == "paused" and mission.error is not None
    assert llm.plan_calls == 2  # one retry with the specific errors, then it gives up
    assert "plano" in mission.error and "Tente de novo" in mission.error
    for raw in ("validation error", "Field required", "pydantic", "PlanDraft", "{"):
        assert raw not in mission.error
    assert "retry" in seen[0]  # the person sees that the model was asked again
    log = caplog.text
    assert "PlanDraft" in log and "Field required" in log  # the detail is for the server log


# -- live status and totals ---------------------------------------------------------------------
def test_view_has_activity_and_totals_and_totals_are_saved(tmp_path: Path) -> None:
    out: list[dict[str, object]] = []

    async def scenario(h: Harness) -> None:
        planned = await open_mission(h)
        out.append(h.view(planned))
        done = await approve(h, planned)
        out.append(h.view(done))
        out.append(h.view(h.store.load(done.id)))  # from disk, as after a restart

    harness = drive(tmp_path, scenario)
    planned, done, reloaded = out
    assert planned["activity"] is None  # stopped: waiting for the person
    first = planned["totals"]
    assert isinstance(first, dict) and first["running"] is False
    assert first["tokens"] > 0 and first["calls"] >= 2  # scope and plan
    final = done["totals"]
    assert isinstance(final, dict) and final["tokens"] > first["tokens"]
    assert final["calls"] > first["calls"] and final["seconds"] >= first["seconds"]
    assert reloaded["totals"] == final
    assert not harness.activity


def test_the_conversation_is_in_the_event_log(tmp_path: Path) -> None:
    seen: list[list[str]] = []

    async def scenario(h: Harness) -> None:
        mission = await approve(h, await open_mission(h))
        seen.append(kinds(h, mission))

    drive(tmp_path, scenario)
    log = seen[0]
    order = ["scope", "plan", "approved", "task_start", "tool", "task_end", "validation"]
    positions = [log.index(kind) for kind in order]
    assert positions == sorted(positions), log


def test_reasoning_the_model_returns_is_logged_with_what_it_was_doing(tmp_path: Path) -> None:
    found: list[dict[str, object]] = []

    async def scenario(h: Harness) -> None:
        mission = await open_mission(h)
        found.extend(e.data for e in h.store.events(mission.id, 0) if e.kind == "thinking")

    plan = OfflineLLM.plan().model_dump_json()
    drive(tmp_path, scenario, llm=Weak(plan, thinking="The mission names the backlog."))
    assert found == [
        {"text": "The mission names the backlog.", "during": "Lendo a missão e avaliando o escopo"}
    ]


def test_thinking_comes_from_its_field_or_from_think_tags() -> None:
    assert thinking_of({"thinking": " plan first "}, "thinking") == "plan first"
    tagged = {"content": "<think>check the files</think>{}", "reasoning_content": "a"}
    assert thinking_of(tagged, "reasoning_content") == "a\ncheck the files"
    assert thinking_of({"content": "{}"}, "thinking") == ""
    assert len(thinking_of({"thinking": "x" * 9000}, "thinking")) == 2000


def test_schema_problems_are_one_short_line_each() -> None:
    with pytest.raises(ValidationError) as caught:
        PlanDraft.model_validate({"goal": "g", "tasks": [{"done_when": ["x"]}], "criteria": []})
    lines = describe_problem(caught.value).splitlines()
    assert lines and all(line.startswith("- ") for line in lines)
    assert any("tasks.0" in line for line in lines)
    assert "https://" not in describe_problem(caught.value)  # no pydantic links


# -- the page -----------------------------------------------------------------------------------
def test_page_is_my_harness_and_keeps_technical_detail_out_of_the_main_view() -> None:
    page = (STATIC / "index.html").read_text(encoding="utf-8")
    assert "<title>My Harness</title>" in page
    assert 'rel="icon" type="image/svg+xml" href="/static/logo.svg"' in page
    for gone in ("Mini harness", "Worker ativo", "Sem worker", "sqlite", 'id="engine"'):
        assert gone not in page, gone
    assert 'id="paneDiag"' in page  # technical state lives in the settings sheet
    composer = page[page.index('<form id="composer"') : page.index("</form>")]
    for control in ('id="input"', 'id="modelChip"', 'id="folderChip"', 'id="base"', 'id="send"'):
        assert control in composer, control
    for live in ('id="countTime"', 'id="countTokens"', 'id="statusDoing"'):
        assert live in page, live
    script = (STATIC / "app.js").read_text(encoding="utf-8")
    assert "JSON.stringify(d)" not in script  # server validation details are never shown raw


def test_logo_is_served_and_monochrome() -> None:
    logo = (STATIC / "logo.svg").read_text(encoding="utf-8")
    colors = set(re.findall(r"#[0-9a-fA-F]{3,6}\b", logo))
    assert colors <= {"#fff", "#000", "#171717", "#f5f5f5"}, colors
    css = (STATIC / "app.css").read_text(encoding="utf-8")
    tokens = re.findall(r"--([a-z-]+):\s*oklch\(([^)]*)\)", css)
    assert any(name == "primary" for name, _ in tokens)
    for name, value in tokens:  # every token is a neutral grey, except the error color
        if name != "destructive" and not name.startswith("color-"):
            assert value.split()[1] == "0", (name, value)


def test_logo_route_and_portuguese_api_errors(tmp_path: Path) -> None:
    async def scenario(c: httpx.AsyncClient, h: Harness) -> None:
        r = await c.get("/static/logo.svg")
        assert r.status_code == 200 and r.headers["content-type"].startswith("image/svg+xml")
        missing = await c.get("/harness/missions/abcdef123456")
        assert missing.status_code == 404 and missing.json()["detail"] == "Missão não encontrada."

    with_server(tmp_path, scenario)
