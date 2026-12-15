"""No budgets, living correction plans, continuing after a crash, controls and mission folders."""

import asyncio
import re
from collections.abc import Sequence
from pathlib import Path

import httpx
import pytest
from test_harness_api import HEADERS, with_server
from test_harness_flow import (
    LONG,
    Scripted,
    approve,
    call,
    drive,
    offline_factory,
    open_mission,
    settings,
)

from issue_brief.harness import api as harness_api
from issue_brief.harness.config import Settings
from issue_brief.harness.llm import ChatMessage, Reply, Usage
from issue_brief.harness.meter import Meter
from issue_brief.harness.mission import Harness, Rejected
from issue_brief.harness.offline import OfflineLLM
from issue_brief.harness.store import folder_name

SRC = Path(__file__).resolve().parents[1] / "src" / "issue_brief" / "harness"
OLD_TOKEN_CEILING = 291_250  # the limit that paused the real Tetris mission


def skipping_the_brief(messages: Sequence[ChatMessage]) -> ChatMessage:
    """Task 3 never writes brief.md, so the first validation fails c2 and c3."""
    task = messages[1].content
    if task.startswith("Task 3 of 3"):
        return ChatMessage(role="assistant", content="skipped the brief")
    return OfflineLLM.execute(messages)


# -- 1. no budget ---------------------------------------------------------------------------------
class Heavy(Scripted):
    """Every model call reports 300k tokens: a few calls pass the old ceiling many times over."""

    async def chat(self, messages, **kwargs) -> Reply:  # type: ignore[no-untyped-def]
        reply = await super().chat(messages, **kwargs)
        if kwargs.get("schema") is None:
            reply.usage = Usage(prompt_tokens=300_000, completion_tokens=5_000, seconds=1.0)
        return reply


def test_a_long_mission_far_above_the_old_token_ceiling_completes_without_pausing(
    tmp_path: Path,
) -> None:
    def act(messages: Sequence[ChatMessage]) -> ChatMessage:
        task = messages[1].content
        spent = sum(1 for m in messages if m.role == "tool")
        if task.startswith("Task 1 of 3") and 1 <= spent < 150:  # far past the old 12-round cap
            return call("list_files")
        return OfflineLLM.execute(messages)

    out: list[Harness] = []

    async def scenario(h: Harness) -> None:
        out.append(h)
        mission = await approve(h, await open_mission(h))
        assert mission.phase == "done", mission.error
        assert mission.usage["tokens"] > 5 * OLD_TOKEN_CEILING
        assert mission.usage["tool_calls"] > 150  # far past the old 60-call floor
        assert mission.stopped_by is None and mission.error is None
        assert mission.validations[-1].passed
        events = [e.kind for e in h.store.events(mission.id)]
        assert "paused" not in events
        sent = [m.kind for m in await h.state.all_messages()]
        assert "mission_paused" not in sent

    drive(tmp_path, scenario, llm=Heavy(act))


def test_no_code_path_can_pause_a_mission_for_budget() -> None:
    meter = Meter()
    meter.prompt_tokens = 10**12
    meter.tool_calls = 10**9
    assert not hasattr(meter, "exceeded") and not hasattr(meter, "limits")
    assert "no limit" in meter.signal(OfflineLLM_estimates())
    for name in ("max_seconds", "max_tokens", "max_tool_calls", "max_rounds_per_task"):
        assert not hasattr(Settings(), name)
    env = {"HARNESS_MAX_TOKENS": "5", "HARNESS_MAX_TOOL_CALLS": "1", "HARNESS_MAX_SECONDS": "1"}
    Settings.from_env(env)  # the old variables are simply ignored
    forbidden = re.compile(
        r"exceeded\(|Safety stop|limite de segurança|token limit|round limit|tool-call limit"
        r"|derive_limits|fresh budget",
        re.IGNORECASE,
    )
    for path in [*SRC.glob("*.py"), *(SRC / "static").glob("*.js"), SRC / "static" / "index.html"]:
        assert not forbidden.search(path.read_text(encoding="utf-8")), path.name


def OfflineLLM_estimates():  # type: ignore[no-untyped-def]
    from issue_brief.harness.models import Estimates

    return Estimates(
        task_count=1, tokens=1, seconds=1, per_task=[], tokens_per_second=1, basis="default"
    )


def test_a_new_plan_has_no_limits_and_an_old_approval_still_matches(tmp_path: Path) -> None:
    async def scenario(h: Harness) -> None:
        mission = await open_mission(h)
        plan = mission.plan
        assert plan is not None and plan.limits is None
        legacy = plan.model_copy(
            update={"limits": {"seconds": 1, "tokens": 2, "tool_calls": 3, "rounds_per_task": 4}}
        )
        assert legacy.digest() != plan.digest()  # an approval given with limits keeps its own hash
        from issue_brief.harness.models import Plan

        assert Plan.model_validate_json(legacy.model_dump_json()).digest() == legacy.digest()

    drive(tmp_path, scenario)


# -- 2. living plan: every failed validation writes the next correction plan ---------------------
def test_two_failed_validations_write_two_correction_plans_each_shown_and_run(
    tmp_path: Path,
) -> None:
    seen: list[dict[str, object]] = []
    box: dict[str, Harness] = {}

    def act(messages: Sequence[ChatMessage]) -> ChatMessage:
        task = messages[1].content
        if task.startswith("Task 0 of 0"):
            h = box["h"]
            mission = h.get(h.store.all()[0].id)
            seen.append(
                {
                    "attempt": re.search(r"Attempt (\d+)", task).group(1),  # type: ignore[union-attr]
                    "plans": [(p.n, p.result) for p in mission.corrections],
                    "states": [s.state for s in mission.corrections[-1].steps],
                    "repair": mission.repair.criterion if mission.repair else None,
                }
            )
            if "Attempt 3" in task and not any(m.role == "tool" for m in messages):
                return call("write_file", path="brief.md", content="# Issue brief\n- fixed\n")
            return ChatMessage(role="assistant", content="tried")
        return skipping_the_brief(messages)

    async def scenario(h: Harness) -> None:
        box["h"] = h
        mission = await approve(h, await open_mission(h))
        assert mission.phase == "done", mission.error
        assert [v.passed for v in mission.validations] == [False, False, True]
        first, second = mission.corrections
        assert (first.n, second.n) == (1, 2)
        assert (first.attempt, second.attempt) == (1, 2)  # each written from a rejected validation
        assert [first.result, second.result] == ["failed", "passed"]
        assert [s.criterion for s in first.steps] == ["c2", "c3"]  # one step per failed criterion
        assert all(s.state == "done" for p in mission.corrections for s in p.steps)
        assert first.steps[0].strategy == "direct" and second.steps[0].strategy == "isolate"
        events = h.store.events(mission.id)
        plans = [e.data for e in events if e.kind == "correction_plan"]
        assert [p["n"] for p in plans] == [1, 2]
        starts = [e.data for e in events if e.kind == "repair_start"]
        assert [(s["plan"], s["criterion"]) for s in starts] == [
            (1, "c2"),
            (1, "c3"),
            (2, "c2"),
            (2, "c3"),
        ]
        # While it ran, the plan on the mission was the active one, with live step states.
        assert seen[0]["plans"] == [(1, "running")] and seen[0]["states"] == ["current", "pending"]
        assert seen[1]["states"] == ["done", "current"] and seen[1]["repair"] == "c3"
        assert seen[2]["plans"] == [(1, "failed"), (2, "running")]  # the earlier plan is history
        assert seen[2]["states"] == ["current", "pending"]
        shown = h.view(mission)["corrections"]
        assert len(shown) == 2  # the API exposes the active plan and every earlier one

    drive(tmp_path, scenario, llm=Scripted(act))


# -- 4. stopping is still a cancellation ----------------------------------------------------------
def test_the_user_stop_cancels_a_correction_in_progress_and_never_pauses(tmp_path: Path) -> None:
    started = asyncio.Event()

    class Blocked(Scripted):
        async def chat(self, messages, **kwargs) -> Reply:  # type: ignore[no-untyped-def]
            if messages[1].content.startswith("Task 0") and kwargs.get("schema") is None:
                started.set()
                await asyncio.Event().wait()
            return await super().chat(messages, **kwargs)

    async def scenario(h: Harness) -> None:
        m = await open_mission(h)
        assert m.pending
        await h.approve(m.id, m.pending.id, m.pending.plan_hash or "")
        await asyncio.wait_for(started.wait(), 10)
        assert h.get(m.id).corrections[-1].steps[0].state == "current"
        await h.cancel(m.id)
        await asyncio.wait_for(h.idle(), 5)
        done = h.get(m.id)
        assert done.phase == "cancelled" and not done.error and not done.repair
        assert done.corrections[-1].steps[0].state == "stopped"
        assert "mission_paused" not in [x.kind for x in await h.state.all_messages()]
        assert "mission_failed" not in [x.kind for x in await h.state.all_messages()]

    drive(tmp_path, scenario, llm=Blocked(skipping_the_brief))


# -- 3. continuing after the process died ---------------------------------------------------------
class Gate(Scripted):
    """Blocks the first call whose task prompt starts with `prefix` while `armed`, like a crash."""

    def __init__(self, act, prefix: str) -> None:  # type: ignore[no-untyped-def]
        super().__init__(act)
        self.prefix, self.armed, self.reached = prefix, True, asyncio.Event()

    async def chat(self, messages, **kwargs) -> Reply:  # type: ignore[no-untyped-def]
        if self.armed and kwargs.get("schema") is None and self.prefix in messages[1].content:
            self.reached.set()
            await asyncio.Event().wait()
        return await super().chat(messages, **kwargs)


async def crash_and_come_back(tmp_path: Path, gate: Gate, later: Gate | None = None):  # type: ignore[no-untyped-def]
    """Run until the gate holds the model, kill the process (leave the context), start another."""
    first = Harness(settings(tmp_path), llm_factory=offline_factory(gate))
    async with first.running():
        mission = await open_mission(first)
        assert mission.pending
        await first.approve(mission.id, mission.pending.id, mission.plan_hash or "")
        await asyncio.wait_for(gate.reached.wait(), 10)
        before = first.get(mission.id)
    assert before.phase in {"executing", "validating"}  # nothing recorded the stop
    gate.armed = False
    second = Harness(settings(tmp_path), llm_factory=offline_factory(gate))
    return before, second


def kinds_of(h: Harness, mission_id: str) -> list[tuple[str, dict[str, object]]]:
    return [(e.kind, e.data) for e in h.store.events(mission_id)]


def test_a_crash_mid_execution_comes_back_interrupted_and_continues_at_that_step(
    tmp_path: Path,
) -> None:
    async def main() -> None:
        gate = Gate(OfflineLLM.execute, "Task 2 of 3")
        before, second = await crash_and_come_back(tmp_path, gate)
        assert before.completed_tasks == 1 and before.task_notes
        async with second.running():
            await second.idle()
            back = second.get(before.id)
            # interrupted, never back to plan approval; Continue is the way out
            assert back.phase == "paused" and back.pause_id and back.error
            assert back.approved_hash == before.approved_hash == back.plan_hash
            assert back.pending is None and back.plan == before.plan
            assert back.completed_tasks == 1
            await second.resume(back.id, back.pause_id)
            await second.idle()
            done = second.get(before.id)
        assert done.phase == "done", done.error
        assert done.plan_hash == before.plan_hash and done.plan == before.plan
        log = kinds_of(second, before.id)
        starts = [d["task"] for k, d in log if k == "task_start"]
        assert starts == [1, 2, 2, 3]  # task 1 is not redone; task 2 resumes where it stopped
        assert [k for k, _ in log].count("plan") == 1  # resuming never writes a plan
        assert "approved" in [k for k, _ in log] and [k for k, _ in log].count("approved") == 1
        assert "recovered" in [k for k, _ in log]
        assert not any(k == "correction_plan" for k, _ in log)

    asyncio.run(main())


def test_a_crash_inside_a_correction_plan_resumes_that_plan_at_its_step(tmp_path: Path) -> None:
    prompts: list[str] = []

    def act(messages: Sequence[ChatMessage]) -> ChatMessage:
        task = messages[1].content
        if task.startswith("Task 0 of 0"):
            if len(messages) == 2:
                prompts.append(task)
            if "[c3]" in task and not any(m.role == "tool" for m in messages):
                return call("write_file", path="brief.md", content="# Issue brief\n- fixed\n")
            return ChatMessage(role="assistant", content="step done")
        return skipping_the_brief(messages)

    async def main() -> None:
        gate = Gate(act, "Focus on [c3]")  # step 2 of correction plan 1
        before, second = await crash_and_come_back(tmp_path, gate)
        plan = before.corrections[-1]
        assert [s.state for s in plan.steps] == ["done", "current"]  # saved as it stood
        assert before.repair and before.repair.criterion == "c3"
        async with second.running():
            await second.idle()
            back = second.get(before.id)
            assert back.phase == "paused" and back.approved_hash == before.approved_hash
            assert back.corrections == before.corrections  # same plan, same steps, same states
            assert back.validations == before.validations and back.attempt == before.attempt
            await second.resume(back.id, back.pause_id)
            await second.idle()
            done = second.get(before.id)
        assert done.phase == "done", done.error
        assert [p.n for p in done.corrections] == [1]  # no new correction plan was written
        assert done.corrections[0].result == "passed"
        assert all(s.state == "done" for s in done.corrections[0].steps)
        assert [v.passed for v in done.validations] == [False, True]  # one failure, one pass
        log = kinds_of(second, before.id)
        names = [k for k, _ in log]
        assert names.count("correction_plan") == 1 and "correction_resumed" in names
        steps = [d["criterion"] for k, d in log if k == "repair_start"]
        assert steps == ["c2", "c3", "c3"]  # step 1 not repeated; step 2 picked up again
        assert [p for p in prompts if "[c2]" in p.split("\n")[1]].__len__() == 1
        assert names.count("plan") == 1 and names.count("approved") == 1

    asyncio.run(main())


def test_the_interrupted_mission_is_served_with_the_data_the_continue_button_needs(
    tmp_path: Path,
) -> None:
    async def main() -> None:
        gate = Gate(OfflineLLM.execute, "Task 2 of 3")
        before, second = await crash_and_come_back(tmp_path, gate)
        async with second.running():
            await second.idle()
            view = second.view(second.get(before.id))
            assert view["phase"] == "paused" and view["pause_id"] and view["approved_hash"]
            assert view["pending"] is None  # nothing waits for approval

    asyncio.run(main())


# -- frozen controls ------------------------------------------------------------------------------
def test_the_model_can_be_changed_while_paused_and_the_next_steps_use_it(tmp_path: Path) -> None:
    opened: list[tuple[str, str]] = []

    class Broken(OfflineLLM):
        async def chat(self, messages, **kwargs):  # type: ignore[no-untyped-def]
            if kwargs.get("schema") is None:
                from issue_brief.harness.llm import BackendError

                raise BackendError("Cannot reach Ollama at http://127.0.0.1:11434.")
            return await super().chat(messages, **kwargs)

    from contextlib import asynccontextmanager

    @asynccontextmanager
    async def factory(backend: str, model: str):  # type: ignore[no-untyped-def]
        opened.append((backend, model))
        yield Broken() if model == "broken" else OfflineLLM()

    async def main() -> None:
        h = Harness(settings(tmp_path), llm_factory=factory)
        async with h.running():
            mission = await h.create(LONG, "offline", "broken", "low")
            await h.idle()
            mission = h.get(mission.id)
            await h.approve(mission.id, mission.pending.id, mission.plan_hash or "")  # type: ignore[union-attr]
            await h.idle()
            paused = h.get(mission.id)
            assert paused.phase == "paused" and paused.model == "broken"
            await h.set_model(paused.id, "offline", "works", "high")
            changed = h.get(paused.id)
            assert (changed.model, changed.effort) == ("works", "high")
            await h.resume(paused.id, paused.pause_id)
            await h.idle()
            assert h.get(paused.id).phase == "done"
        assert opened[-1] == ("offline", "works")  # the continued steps used the new model
        # not while something is running or finished
        with pytest.raises(Rejected):
            await h.set_model(paused.id, "offline", "", "low")

    asyncio.run(main())


def test_model_endpoint_and_open_folder_work_in_every_state(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    opened: list[Path] = []
    monkeypatch.setattr(harness_api, "open_folder", lambda folder: opened.append(folder))

    async def scenario(c: httpx.AsyncClient, h: Harness) -> None:
        m = await open_mission(h)
        assert m.phase == "awaiting_approval"  # waiting for approval, before any file exists
        url = f"/harness/missions/{m.id}"
        assert (await c.post(url + "/open-folder", headers=HEADERS)).status_code == 200
        assert opened[-1] == h.workspace_dir(m) and h.workspace_dir(m).is_dir()
        body = {"backend": "offline", "model": "x", "effort": "low"}
        assert (await c.put(url + "/model", json=body)).status_code == 403
        assert (await c.put(url + "/model", headers=HEADERS, json=body)).status_code == 200
        assert h.get(m.id).model == "x"
        assert (await c.get(url)).json()["workspace"] == str(h.workspace_dir(m))
        done = await approve(h, m)
        assert done.phase == "done"
        assert (await c.post(url + "/open-folder", headers=HEADERS)).status_code == 200
        late = await c.put(url + "/model", headers=HEADERS, json=body)
        assert late.status_code == 409  # a finished mission has no next steps

    with_server(tmp_path, scenario)


def test_the_mission_screen_always_shows_the_folder_and_keeps_the_model_chip_live() -> None:
    page = (SRC / "static" / "index.html").read_text(encoding="utf-8")
    code = (SRC / "static" / "app.js").read_text(encoding="utf-8")
    assert 'id="folderOpen"' in page  # one button in the header; the path bar and Copy are gone
    for gone in ('id="folderBar"', 'id="folderPath"', 'id="folderCopy"'):
        assert gone not in page
    # the button depends only on there being a mission and a path, never on its phase
    button = code[code.index("function renderFolderButton") : code.index('$("folderOpen").onclick')]
    assert "phase" not in button and "b.hidden = !m || !m.workspace" in button
    assert 'const IDLE = ["paused", "awaiting_approval", "clarifying"]' in code
    assert '$("modelChip").disabled = !(fresh || switchable)' in code
    assert "Continue" in code and "fresh budget" not in code


# -- mission folders ------------------------------------------------------------------------------
def test_mission_folders_are_named_after_the_title_with_a_short_id() -> None:
    assert folder_name("Jogo Tetris em JavaScript", "65e569f70754") == (
        "jogo-tetris-em-javascript-65e569f7"
    )
    assert folder_name("Criação de relatório – ação!\nsegunda linha", "28c4287d5d48") == (
        "criacao-de-relatorio-acao-28c4287d"
    )
    assert folder_name("???", "28c4287d5d48") == "missao-28c4287d"
    assert folder_name("x" * 300, "28c4287d5d48").endswith("-28c4287d")
    assert len(folder_name("x" * 300, "28c4287d5d48")) <= 50


def test_a_new_mission_gets_a_readable_folder_and_old_ones_still_resolve(tmp_path: Path) -> None:
    async def scenario(h: Harness) -> None:
        mission = await open_mission(h, "Jogo Tetris em JavaScript\n" + LONG)
        folder = Path(mission.workspace)
        assert folder.parent.name == f"jogo-tetris-em-javascript-{mission.id[:8]}"
        assert folder.name == "workspace" and h.workspace_dir(mission) == folder
        # a mission saved before this change has no workspace path: its id-named folder is found
        legacy = mission.model_copy(update={"workspace": ""})
        assert h.workspace_dir(legacy) == h.store.workspace_path(mission.id)
        done = await approve(h, mission)
        assert done.phase == "done" and (folder / "brief.md").is_file()

    drive(tmp_path, scenario)


def test_deleting_a_mission_deletes_its_folder_and_only_its_folder(tmp_path: Path) -> None:
    async def scenario(h: Harness) -> None:
        first = await approve(h, await open_mission(h, "Relatório de issues\n" + LONG))
        second = await approve(h, await open_mission(h, "Outra missão\n" + LONG))
        folder, other = Path(first.workspace), Path(second.workspace)
        assert (folder / "brief.md").is_file() and folder.parent.is_dir()
        base = folder.parent.parent
        await h.delete(first.id)
        assert not folder.exists() and not folder.parent.exists()  # files and folder are gone
        assert other.is_dir() and (other / "brief.md").is_file()  # nothing else was touched
        assert base.is_dir()
        with pytest.raises(Rejected):
            h.get(first.id)

    drive(tmp_path, scenario)


def test_deleting_covers_old_id_named_folders_and_never_unowned_paths(tmp_path: Path) -> None:
    async def scenario(h: Harness) -> None:
        legacy = await approve(h, await open_mission(h, "Antiga\n" + LONG))
        old_dir = h.store.workspace_path(legacy.id)  # <home>/missions/<id>/workspace
        old_dir.mkdir(parents=True, exist_ok=True)
        (old_dir / "file.txt").write_text("x", encoding="utf-8")
        legacy = legacy.model_copy(update={"workspace": ""})
        h.store.save(legacy)
        await h.delete(legacy.id)
        assert not old_dir.exists()

        foreign = tmp_path / "important" / "workspace"  # not named after this mission
        foreign.mkdir(parents=True)
        (foreign / "keep.txt").write_text("keep", encoding="utf-8")
        victim = await approve(h, await open_mission(h, "Alvo\n" + LONG))
        h.store.save(victim.model_copy(update={"workspace": str(foreign)}))
        await h.delete(victim.id)
        assert (foreign / "keep.txt").read_text() == "keep"

    drive(tmp_path, scenario)


def test_the_delete_dialog_says_the_folder_and_files_are_erased() -> None:
    page = (SRC / "static" / "index.html").read_text(encoding="utf-8")
    pt = (SRC / "static" / "i18n.js").read_text(encoding="utf-8")
    assert "deletes the mission folder with every file produced there" in page
    assert "a pasta da missão será apagada com todos os arquivos produzidos nela" in pt
    assert "Workspace files and schedules are kept" not in page
