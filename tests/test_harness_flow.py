import asyncio
from collections.abc import Awaitable, Callable, Sequence
from contextlib import asynccontextmanager
from pathlib import Path

import pytest
from pydantic import BaseModel

from issue_brief.harness.config import Effort, Settings
from issue_brief.harness.llm import LLM, ChatMessage, Reply, ToolCall, Usage
from issue_brief.harness.mission import Harness, LLMFactory, Rejected
from issue_brief.harness.models import Mission
from issue_brief.harness.offline import OfflineLLM, in_self_test

EXAMPLE = Path(__file__).resolve().parents[1] / "examples" / "issues.json"
LONG = "Triage the open issues in the backlog and brief me on the most urgent ones"


def settings(tmp_path: Path, **changes: object) -> Settings:
    base = Settings(home=tmp_path / "home", issues=EXAMPLE, self_test=True)
    return Settings(**{**base.__dict__, **changes})  # type: ignore[arg-type]


def offline_factory(llm: LLM | None = None) -> LLMFactory:
    @asynccontextmanager
    async def open_(backend: str, model: str):  # type: ignore[no-untyped-def]
        yield llm or OfflineLLM()

    return open_


def drive(
    tmp_path: Path,
    scenario: Callable[[Harness], Awaitable[None]],
    *,
    llm: LLM | None = None,
    **changes: object,
) -> Harness:
    harness = Harness(settings(tmp_path, **changes), llm_factory=offline_factory(llm))

    async def main() -> None:
        async with harness.running():
            await scenario(harness)

    asyncio.run(main())
    return harness


async def open_mission(h: Harness, text: str = LONG) -> Mission:
    mission = await h.create(text, "offline", None, None)
    await h.idle()
    return h.get(mission.id)


async def approve(h: Harness, mission: Mission) -> Mission:
    assert mission.pending is not None and mission.plan_hash is not None
    await h.approve(mission.id, mission.pending.id, mission.plan_hash)
    await h.idle()
    return h.get(mission.id)


def test_closed_scope_goes_straight_to_a_plan_that_waits_for_approval(tmp_path: Path) -> None:
    seen: list[Mission] = []

    async def scenario(h: Harness) -> None:
        mission = await open_mission(h)
        seen.append(mission)
        assert not h.workspace_dir(mission).exists()  # nothing ran yet

    drive(tmp_path, scenario)
    mission = seen[0]
    assert mission.phase == "awaiting_approval"
    assert mission.pending is not None and mission.pending.kind == "approve_plan"
    plan = mission.plan
    assert plan is not None and plan.estimates.task_count == len(plan.tasks) == 3
    assert plan.estimates.seconds > 0 and plan.estimates.tokens > 0
    assert plan.limits is None  # there is no budget in a plan


def test_open_scope_asks_choice_questions_then_plans(tmp_path: Path) -> None:
    phases: list[str] = []

    async def scenario(h: Harness) -> None:
        mission = await open_mission(h, "Brief me")
        phases.append(mission.phase)
        assert [q.id for q in mission.questions] == ["deliverable"]
        assert len(mission.questions[0].options) >= 2
        with pytest.raises(Rejected):
            await h.answer(mission.id, {})  # every question must be answered
        await h.answer(mission.id, {"deliverable": "A prioritised brief of the open issues"})
        await h.idle()
        phases.append(h.get(mission.id).phase)

    drive(tmp_path, scenario)
    assert phases == ["clarifying", "awaiting_approval"]


def test_full_run_passes_the_single_validation_gate(tmp_path: Path) -> None:
    out: list[Mission] = []

    async def scenario(h: Harness) -> None:
        out.append(await approve(h, await open_mission(h)))

    harness = drive(tmp_path, scenario)
    mission = out[0]
    assert mission.phase == "done", mission.error
    assert len(mission.validations) == 1 and mission.validations[0].passed
    assert mission.usage["tool_calls"] > 0 and mission.usage["tokens"] > 0
    workspace = Path(mission.workspace)
    assert (workspace / "report.json").is_file() and (workspace / "brief.md").is_file()
    progress = harness.store.memory_path(mission.id) / "progress.md"
    assert progress.read_text().count("- task") == 3
    kinds = [e.kind for e in harness.store.events(mission.id)]
    assert kinds.count("validation") == 1  # validated once, at the end


def test_nothing_runs_without_a_matching_approval(tmp_path: Path) -> None:
    async def scenario(h: Harness) -> None:
        mission = await open_mission(h)
        assert mission.pending is not None and mission.plan_hash is not None
        with pytest.raises(Rejected):
            await h.approve(mission.id, mission.pending.id, "0" * 16)  # not the shown plan
        with pytest.raises(Rejected):
            await h.approve(mission.id, "nope", mission.plan_hash)
        await h.idle()
        assert h.get(mission.id).phase == "awaiting_approval"
        assert not h.workspace_dir(h.get(mission.id)).exists()
        with pytest.raises(RuntimeError):  # the code-level gate, even if an event slipped through
            await h.execute(h.get(mission.id))

    drive(tmp_path, scenario)


def test_revision_replaces_the_pending_approval(tmp_path: Path) -> None:
    async def scenario(h: Harness) -> None:
        first = await open_mission(h)
        await h.revise(first.id, "make it shorter")
        await h.idle()
        second = h.get(first.id)
        assert second.phase == "awaiting_approval" and second.pending is not None
        assert first.pending is not None and second.pending.id != first.pending.id
        assert second.revision_notes == ["make it shorter"]
        # the earlier approval request is stale and cannot start the run
        with pytest.raises(Rejected):
            await h.approve(first.id, first.pending.id, first.plan_hash or "")

    drive(tmp_path, scenario)


def test_duplicate_events_are_dropped(tmp_path: Path) -> None:
    async def scenario(h: Harness) -> None:
        mission = await open_mission(h)
        assert mission.pending is not None and mission.plan_hash is not None
        await h.approve(mission.id, mission.pending.id, mission.plan_hash)
        await h.approve(mission.id, mission.pending.id, mission.plan_hash)
        await h.idle()
        starts = [e for e in h.store.events(mission.id) if e.kind == "task_start"]
        assert len(starts) == 3  # one run, not two

    drive(tmp_path, scenario)


class Scripted:
    """Offline for scope and plan; the executor's behaviour is whatever a test scripts."""

    backend, model = "offline", "scripted"

    def __init__(
        self,
        act: Callable[[Sequence[ChatMessage]], ChatMessage],
        verify: Callable[[Sequence[ChatMessage]], ChatMessage] | None = None,
    ) -> None:
        # The self-test is the offline model's own unless a test scripts it too.
        self.act, self.offline = act, OfflineLLM()
        self.verify = verify or OfflineLLM.verify

    async def chat(
        self,
        messages: Sequence[ChatMessage],
        *,
        tools: list[dict[str, object]] | None = None,
        schema: type[BaseModel] | None = None,
        effort: Effort = "medium",
    ) -> Reply:
        if schema is not None:
            return await self.offline.chat(messages, schema=schema, effort=effort)
        act = self.verify if in_self_test(messages) else self.act
        return Reply(message=act(messages), usage=Usage(prompt_tokens=50, completion_tokens=10))


def call(name: str, /, **arguments: object) -> ChatMessage:
    return ChatMessage(
        role="assistant", tool_calls=[ToolCall(id="c", name=name, arguments=arguments)]
    )


def test_repairs_continue_and_switch_strategy_until_the_gate_passes(tmp_path: Path) -> None:
    prompts: list[str] = []

    def act(messages: Sequence[ChatMessage]) -> ChatMessage:
        prompt = messages[1].content
        if prompt.startswith("Task 3"):
            return ChatMessage(role="assistant", content="skipped the brief")
        if prompt.startswith("Task 0"):
            if len(messages) == 2 and "Focus on [c2]" in prompt:
                prompts.append(prompt)
                if len(prompts) == 5:
                    return call("write_file", path="brief.md", content="# Issue brief\n- fixed\n")
            return ChatMessage(role="assistant", content="attempted brief")
        return OfflineLLM.execute(messages)

    async def scenario(h: Harness) -> None:
        mission = await approve(h, await open_mission(h))
        assert mission.phase == "done"
        assert [v.passed for v in mission.validations] == [False] * 5 + [True]
        starts = [e.data for e in h.store.events(mission.id) if e.kind == "repair_start"]
        assert [s["plan"] for s in starts] == [1, 1, 2, 2, 3, 3, 4, 4, 5, 5]  # one step per failure
        repairs = [s for s in starts if s["criterion"] == "c2"]
        assert [r["attempt"] for r in repairs] == [2, 3, 4, 5, 6]
        assert [r["strategy"] for r in repairs[:4]] == ["direct", "isolate", "split", "replace"]
        assert repairs[-1]["repeated"] == 4
        assert all("brief.md was not created" in prompt for prompt in prompts)
        assert "Previous result" in prompts[1]

    drive(tmp_path, scenario, llm=Scripted(act))


def test_a_correction_plan_sends_back_the_failed_criteria_and_then_passes(tmp_path: Path) -> None:
    repairs: list[str] = []

    def act(messages: Sequence[ChatMessage]) -> ChatMessage:
        task = messages[1].content
        wrote = any(m.role == "tool" for m in messages)
        if task.startswith("Task 3 of 3"):
            return ChatMessage(role="assistant", content="skipped the brief")  # the planted flaw
        if task.startswith("Task 0 of 0"):
            if not wrote:
                repairs.append(task)
                return call("write_file", path="brief.md", content="# Issue brief\n- fixed\n")
            return ChatMessage(role="assistant", content="fixed")
        return OfflineLLM.execute(messages)

    out: list[Mission] = []

    async def scenario(h: Harness) -> None:
        out.append(await approve(h, await open_mission(h)))

    drive(tmp_path, scenario, llm=Scripted(act))
    mission = out[0]
    assert mission.phase == "done", mission.error
    first, second = mission.validations
    assert not first.passed and second.passed
    assert [r.id for r in first.failures()] == ["c2", "c3"]  # brief.md missing; c1 passed
    assert len(repairs) == 2  # one step per failed criterion, c2 then c3
    assert "Focus on [c2]" in repairs[0] and "Focus on [c3]" in repairs[1]
    assert "brief.md" in repairs[0] and "report.json" not in repairs[0].split("Workspace now")[0]
    assert len(mission.corrections) == 1 and mission.corrections[0].result == "passed"


def test_resource_signal_is_visible_to_the_agent(tmp_path: Path) -> None:
    seen: list[str] = []

    def act(messages: Sequence[ChatMessage]) -> ChatMessage:
        if messages[-1].role == "tool":
            seen.append(messages[-1].content)
            return ChatMessage(role="assistant", content="done")
        return call("list_files")

    async def scenario(h: Harness) -> None:
        mission = await open_mission(h)
        assert mission.pending is not None
        await h.approve(mission.id, mission.pending.id, mission.plan_hash or "")
        for _ in range(200):
            if seen:
                break
            await asyncio.sleep(0.05)
        await h.cancel(mission.id)  # this scripted model never fixes anything; the user stops it
        await h.idle()

    drive(tmp_path, scenario, llm=Scripted(act))
    assert seen and "[resources] time" in seen[0] and "no limit" in seen[0]
    assert "hard limit" not in seen[0]
    assert "tokens" in seen[0] and "tool calls" in seen[0]


def test_cancel_while_waiting(tmp_path: Path) -> None:
    async def scenario(h: Harness) -> None:
        mission = await open_mission(h)
        await h.cancel(mission.id)
        await h.idle()
        assert h.get(mission.id).phase == "cancelled"
        with pytest.raises(Rejected):
            await h.cancel(mission.id)

    drive(tmp_path, scenario)
