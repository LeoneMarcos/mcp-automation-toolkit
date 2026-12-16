"""Regression coverage for the approved launcher and persistent repair lifecycle."""

import asyncio
from collections.abc import Sequence
from pathlib import Path

import httpx
import pytest
from test_harness_api import HEADERS, with_server
from test_harness_flow import approve, call, drive, open_mission

from issue_brief.harness.contract import entry_contract, reconcile_entry
from issue_brief.harness.llm import BackendError, ChatMessage, Reply
from issue_brief.harness.mission import Harness, Rejected
from issue_brief.harness.models import CommandSucceeds, FileExists, PlanDraft
from issue_brief.harness.offline import OfflineLLM
from issue_brief.harness.workspace import Workspace

NAME = "game_prototype_executable.py"


def prototype() -> PlanDraft:
    return PlanDraft.model_validate(
        {
            "goal": "Build a game prototype",
            "tasks": [{"title": "Implement the game loop"}],
            "extra_criteria": [
                {
                    "kind": "file_exists",
                    "path": "game_prototype_executable",
                    "description": "Launcher",
                },
                {"kind": "command_succeeds", "command": "python " + NAME, "description": "Starts"},
                {
                    "kind": "file_contains",
                    "path": NAME,
                    "text": "game_loop",
                    "description": "Main loop",
                },
            ],
        }
    )


class Prototype(OfflineLLM):
    @staticmethod
    def plan() -> PlanDraft:
        return prototype()

    @staticmethod
    def execute(messages: Sequence[ChatMessage]) -> ChatMessage:
        prompt = messages[1].content
        if len(messages) > 2:
            return ChatMessage(role="assistant", content="Done")
        if prompt.startswith("Task 1"):
            assert NAME in messages[0].content and NAME in prompt
            assert "python " + NAME in messages[0].content
            return call("write_file", path="main.py", content="print(1)")
        if prompt.startswith("Task 0"):
            assert f"Expected {NAME}" in prompt and "main.py" in prompt
            assert "does not contain" in prompt
            return call(
                "write_file",
                path=NAME,
                content="def game_loop(): pass\ngame_loop()",
            )
        return ChatMessage(role="assistant", content="Done")


def test_contract_reconciles_main_before_launch(tmp_path: Path) -> None:
    async def scenario(h: Harness) -> None:
        queued = await open_mission(h)
        assert queued.plan and queued.plan.entry_point == NAME
        assert (
            queued.plan.digest()
            != queued.plan.model_copy(update={"entry_point": "main.py"}).digest()
        )
        assert not h.workspace_dir(queued).exists()
        done = await approve(h, queued)
        assert done.phase == "done"
        assert h.workspace_files(done) == [NAME]
        first, second = done.validations
        assert [r.id for r in first.failures()] == ["c3"] and second.passed
        assert first.results[1].detail == "exit code 0"
        log = h.store.events(done.id)
        assert next(e.data for e in log if e.kind == "entry_contract") == {
            "expected": NAME,
            "found": ["main.py"],
            "fixed": True,
        }

    drive(tmp_path, scenario, llm=Prototype(), issues=None)


def test_unsafe_entry_point_rejected() -> None:
    with pytest.raises(ValueError):
        entry_contract("../escape.py", [])


def test_cancel_during_blocked_repair(tmp_path: Path) -> None:
    started = asyncio.Event()

    class Blocked(Prototype):
        async def chat(self, messages: Sequence[ChatMessage], **kwargs) -> Reply:
            if messages[1].content.startswith("Task 0"):
                started.set()
                await asyncio.Event().wait()
            return await super().chat(messages, **kwargs)

    async def scenario(h: Harness) -> None:
        m = await open_mission(h)
        assert m.pending
        await h.approve(m.id, m.pending.id, m.pending.plan_hash)
        await asyncio.wait_for(started.wait(), 5)
        assert h.get(m.id).repair.attempt == 2
        await h.cancel(m.id)
        await asyncio.wait_for(h.idle(), 3)
        done = h.get(m.id)
        assert done.phase == "cancelled" and not done.error and not done.repair
        assert "mission_failed" not in [m.kind for m in await h.state.all_messages()]
        assert h.workspace_files(done) == [NAME]

    drive(tmp_path, scenario, llm=Blocked(), issues=None)


def test_pause_resume_keeps_approval_and_workspace(tmp_path: Path) -> None:
    down = {"on": True}

    class Flaky(OfflineLLM):
        async def chat(self, messages: Sequence[ChatMessage], **kwargs) -> Reply:
            if down["on"] and kwargs.get("schema") is None:
                raise BackendError("Cannot reach Ollama at http://127.0.0.1:11434.")
            return await super().chat(messages, **kwargs)

    async def scenario(c: httpx.AsyncClient, h: Harness) -> None:
        m = await approve(h, await open_mission(h))
        assert m.phase == "paused" and m.pause_id and m.approved_hash
        url = f"/harness/missions/{m.id}/resume"
        assert (await c.post(url, json={"pause_id": m.pause_id})).status_code == 403
        with pytest.raises(Rejected):
            await h.resume(m.id, "stale")
        down["on"] = False  # the model server is back
        assert (
            await c.post(url, headers=HEADERS, json={"pause_id": m.pause_id})
        ).status_code == 202
        await h.idle()
        second = h.get(m.id)
        assert second.phase == "done" and second.approved_hash == m.approved_hash

    with_server(tmp_path, scenario, llm=Flaky())


def test_launch_command_and_plan_must_agree() -> None:
    command = CommandSucceeds(id="c1", description="Start", command="python -u ./main.py --test")
    with pytest.raises(ValueError, match="conflicts"):
        entry_contract(NAME, [command])
    checks = [command]
    assert entry_contract("main", checks) == "main.py"
    assert isinstance(checks[-1], FileExists) and checks[-1].path == "main.py"


def test_no_guessing_between_helpers_or_preexisting_launchers(tmp_path: Path) -> None:
    async def scenario(h: Harness) -> None:
        mission = await open_mission(h)
        assert mission.plan
        folder = tmp_path / "fixture"
        workspace = Workspace(folder)
        workspace.write("main.py", "print(1)")
        # A new run cannot move a file that already existed at startup.
        assert not reconcile_entry(mission.plan, Workspace(folder))["fixed"]
        workspace.write("player.py", "class Player: pass")
        conflict = reconcile_entry(mission.plan, workspace)
        assert conflict == {"expected": NAME, "found": ["main.py", "player.py"], "fixed": False}
        assert workspace.listing() == ["main.py", "player.py"]
        workspace.write(NAME, "print(2)")
        assert reconcile_entry(mission.plan, workspace) == {}
        assert workspace.read(NAME) == "print(2)"
        assert workspace.read("main.py") == "print(1)"

    drive(tmp_path, scenario, llm=Prototype(), issues=None)
