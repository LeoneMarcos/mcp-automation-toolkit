import asyncio
import os
import re
from pathlib import Path

import pytest
from test_harness_always_on import _has, approve, harness_for, kinds, run, to_approval, until

from issue_brief.harness.config import DEFAULT_COMMANDS, Settings
from issue_brief.harness.durable import Db, DurableState, Message
from issue_brief.harness.executor import SPENDING, repair_prompt, system_prompt, task_prompt
from issue_brief.harness.memory import Memory
from issue_brief.harness.models import Mission, ValidationResult
from issue_brief.harness.outbox import Dispatcher, Policy, coalesce
from issue_brief.harness.skills import load_skills
from issue_brief.harness.tools import GENERAL, MEMORY
from issue_brief.harness.workspace import WorkspaceError, safe_relative, split_command


def msg(kind: str, mission: str = "m1", n: int = 1) -> Message:
    return Message(
        id=n, mission_id=mission, kind=kind, title="t", body="b", status="pending", created_at=0.0
    )


# -- the outbox starts quiet ---------------------------------------------------------------------
def test_a_final_result_makes_earlier_asks_for_that_mission_stale() -> None:
    policy = Policy()
    pending = [
        msg("approval_needed", n=1),
        msg("approval_reminder", n=2),
        msg("mission_done", n=3),
        msg("approval_needed", mission="m2", n=4),
    ]
    send, drop = coalesce(pending, policy)
    assert [m.id for m in send] == [3, 4] and [m.id for m in drop] == [1, 2]


def test_kinds_outside_the_policy_are_never_delivered() -> None:
    send, drop = coalesce([msg("task_progress"), msg("mission_done", n=2)], Policy())
    assert [m.kind for m in send] == ["mission_done"] and [m.kind for m in drop] == [
        "task_progress"
    ]


def test_dispatcher_paces_and_retries(tmp_path: Path) -> None:
    class Clock:
        now = 5_000_000.0

        def __call__(self) -> float:
            return self.now

    class Flaky:
        def __init__(self) -> None:
            self.fail, self.seen = True, []  # type: ignore[var-annotated]

        async def deliver(self, message: Message) -> None:
            if self.fail:
                raise RuntimeError("sink down")
            self.seen.append(message.id)

    async def scenario() -> None:
        clock, sink = Clock(), Flaky()
        state = DurableState(Db("sqlite", tmp_path / "o.db"), clock)
        await state.init()
        for n in range(4):
            await state.emit(f"m{n}", "mission_done", "t", "b", f"k{n}")
        dispatcher = Dispatcher(state, Policy(max_per_hour=2, retry_seconds=30), [sink])
        assert await dispatcher.tick() == 0  # the sink is down: nothing delivered, nothing lost
        assert len(await state.pending_messages()) == 0  # all four are backing off
        clock.now += 31
        sink.fail = False
        assert await dispatcher.tick() == 2  # the hourly budget caps it
        clock.now += 31
        assert await dispatcher.tick() == 0  # still inside the hour
        clock.now += 3600
        assert await dispatcher.tick() == 2
        assert len(sink.seen) == 4
        await state.close()

    asyncio.run(scenario())


def test_noise_budget_for_a_typical_session(tmp_path: Path) -> None:
    """The volume eval: a mission the person revises twice still sends one ask and one result."""

    async def scenario() -> None:
        h = harness_for(tmp_path, approval_reminder_minutes=30)
        async with h.running():
            mission = await to_approval(h)
            for note in ("shorter", "fewer tasks"):
                await h.revise(mission.id, note)
                await h.idle()
            current = h.get(mission.id)
            assert current.phase == "awaiting_approval" and len(current.revision_notes) == 2
            await approve(h, current)
            await until(lambda: h.get(mission.id).phase == "done")
            await until(_has(h, "mission_done"))
            await asyncio.sleep(0.3)
            sent = await kinds(h)
            assert sent == ["approval_needed", "mission_done"]  # revisions are not announced
            assert len(sent) <= 3  # per-mission budget: ask, optional reminder, result

    run(scenario)


# -- prompt rules from the design articles ---------------------------------------------------------
def all_prompts() -> list[str]:
    mission = Mission.model_validate(
        {
            "id": "a" * 12,
            "text": "do it",
            "created_at": 0,
            "backend": "offline",
            "model": "",
            "effort": "medium",
        }
    )
    from issue_brief.harness.meter import Calibration
    from issue_brief.harness.offline import OfflineLLM
    from issue_brief.harness.planner import build_plan

    plan = build_plan(OfflineLLM.plan(), mission, Settings(), Calibration())
    failed = ValidationResult.model_validate(
        {
            "attempt": 1,
            "passed": False,
            "results": [
                {
                    "id": "c1",
                    "kind": "file_exists",
                    "description": "d",
                    "passed": False,
                    "detail": "x",
                }
            ],
        }
    )
    prompts = [s.body for s in load_skills().values()]
    prompts += [
        system_prompt(mission, plan, "ctx"),
        task_prompt(plan, plan.tasks[0], [], ["n"]),
        repair_prompt(failed, []),
        SPENDING,
    ]
    for tool in (*GENERAL, *MEMORY):
        prompts.append(str(tool["function"]))
    return prompts


def test_prompts_have_no_boosters_and_no_scripted_reasoning() -> None:
    boosters = re.compile(r"\b(IMPORTANT|MUST|CRITICAL|NEVER|ALWAYS|ESSENTIAL|MANDATORY|VERY)\b")
    scripted = re.compile(
        r"step[- ]by[- ]step|think (carefully|hard)|let'?s think|first, .*then", re.I
    )
    for prompt in all_prompts():
        assert not boosters.search(prompt), prompt[:120]
        assert not scripted.search(prompt), prompt[:120]


def test_resource_guidance_says_how_to_spend_and_names_the_early_stops() -> None:
    assert (
        "not a deadline" in SPENDING and "complete result is worth more than a fast one" in SPENDING
    )
    assert "unused budget has no value" in SPENDING
    for early_stop in (
        "without writing the file it names",
        "criterion unmet",
        "what remains instead of doing it",
        "partial or placeholder result",
        "first error",
    ):
        assert early_stop in SPENDING


def test_memory_tools_say_when_to_save_and_why() -> None:
    text = str(next(t for t in MEMORY if "save_note" in str(t)))
    assert "cannot be looked up again" in text and "where to find it" in text


# -- windows awareness ---------------------------------------------------------------------------
def test_default_commands_are_cross_platform() -> None:
    names = set(DEFAULT_COMMANDS.split(","))
    assert names == {"python", "python3", "py", "pytest"}  # no ls/cat/grep: file tools cover those


def test_windows_command_lines_keep_their_backslashes() -> None:
    assert split_command(r'python sub\run.py "two words" --out=out\r.txt', windows=True) == [
        "python",
        r"sub\run.py",
        "two words",
        r"--out=out\r.txt",
    ]
    assert split_command(r"python sub\run.py", windows=False) == [
        "python",
        "subrun.py",
    ]  # POSIX rules


@pytest.mark.parametrize(
    "path",
    [
        "..\\x.txt",
        "a\\..\\..\\x",
        "C:\\Users\\x",
        "con.txt",
        "NUL",
        "dir/aux.log",
        "name.",
        "name ",
    ],
)
def test_paths_that_are_unsafe_on_windows_are_refused_everywhere(path: str) -> None:
    with pytest.raises(WorkspaceError):
        safe_relative(path)


def test_nested_relative_paths_still_work() -> None:
    assert safe_relative("reports/2026/brief.md") == "reports/2026/brief.md"
    assert safe_relative("notes\\a.txt") == "notes\\a.txt"


def test_memory_index_lists_notes_and_pointers(tmp_path: Path) -> None:
    memory = Memory(tmp_path / "m")
    memory.write_note("where", "Backlog is in examples/issues.json")
    mission = Mission.model_validate(
        {
            "id": "b" * 12,
            "text": "Brief me",
            "created_at": 0,
            "backend": "offline",
            "model": "",
            "effort": "medium",
            "phase": "done",
        }
    )
    memory.rebuild_index([mission])
    index = memory.index_path.read_text()
    assert (
        "- where: Backlog is in examples/issues.json" in index and f"- {'b' * 12} [done]" in index
    )
    assert os.path.getsize(memory.index_path) < 2_000
