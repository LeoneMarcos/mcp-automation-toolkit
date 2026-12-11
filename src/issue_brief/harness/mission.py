"""Mission lifecycle: one worker turns inbox events into scope, plan, execution and validation.

Human approval is a deferred tool call: planning ends the run with a pending `approve_plan`
request, and execution starts only when an `approval.granted` event for that exact plan hash
arrives. Nothing else can start it.
"""

import asyncio
import contextlib
import logging
import secrets
import time
from collections.abc import Callable
from contextlib import AbstractAsyncContextManager, AsyncExitStack

from mcp import Client

from ..agent import server_parameters
from .config import Backend, Effort, Settings
from .executor import repair_prompt, run_task, system_prompt, task_prompt
from .inbox import Inbox, InboxEvent, MemoryInbox
from .llm import LLM, BackendError, Usage, open_llm
from .meter import Calibration, Meter
from .models import ACTIVE, TERMINAL, DeferredCall, Mission, Phase
from .planner import assess_scope, exchanges_from, make_plan
from .store import FileMissionStore, LogEvent, MissionStore
from .tools import Toolbox
from .validator import validate
from .workspace import Workspace

log = logging.getLogger("issue_brief.harness")
LLMFactory = Callable[[str, str], AbstractAsyncContextManager[LLM]]
MAX_MISSION_CHARS = 4000
MAX_ANSWER_CHARS = 500


class Rejected(Exception):
    """The request does not fit the mission's current phase or content (HTTP 409/422)."""

    def __init__(self, message: str, status: int = 409) -> None:
        super().__init__(message)
        self.status = status


class Cancelled(Exception):
    pass


class Harness:
    def __init__(
        self,
        settings: Settings,
        *,
        store: MissionStore | None = None,
        inbox: Inbox | None = None,
        llm_factory: LLMFactory | None = None,
    ) -> None:
        self.settings = settings
        self.store = store or FileMissionStore(settings.home)
        self.inbox = inbox or MemoryInbox()
        self.llm_factory = llm_factory or (lambda b, m: open_llm(settings, b, m or None))
        self.calibration = Calibration(settings.home / "calibration.json")
        self.cancel_flags: set[str] = set()
        self.live: dict[str, Meter] = {}
        self.worker: asyncio.Task[None] | None = None
        self.recover()

    # -- lifecycle ----------------------------------------------------------------------------
    def recover(self) -> None:
        """A restart ends any run that was in flight. Waiting missions keep waiting."""
        for mission in self.store.all():
            if mission.phase in ACTIVE:
                mission.phase, mission.error = "failed", "Interrupted by a restart."
                self.store.save(mission)

    @contextlib.asynccontextmanager
    async def running(self):  # type: ignore[no-untyped-def]
        self.worker = asyncio.create_task(self.work(), name="harness-worker")
        try:
            yield self
        finally:
            self.worker.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self.worker

    async def work(self) -> None:
        while True:  # the single worker: one event at a time, in order
            event = await self.inbox.get()
            try:
                await self.handle(event)
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("event %s failed", event.type)
            finally:
                await self.inbox.done(event)

    async def idle(self) -> None:
        await self.inbox.idle()

    # -- requests (validated now, executed by the worker) ------------------------------------------
    def get(self, mission_id: str) -> Mission:
        mission = self.store.load(mission_id)
        if mission is None:
            raise Rejected("Unknown mission.", 404)
        return mission

    async def create(
        self, text: str, backend: Backend | None, model: str | None, effort: Effort | None
    ) -> Mission:
        text = text.strip()
        if not text or len(text) > MAX_MISSION_CHARS:
            raise Rejected(f"Describe the mission in 1-{MAX_MISSION_CHARS} characters.", 422)
        mission = Mission(
            id=self.store.new_id(),
            text=text,
            created_at=time.time(),
            backend=backend or self.settings.backend,
            model=(model or "").strip()[:100],
            effort=effort or self.settings.effort,
        )
        self.store.save(mission)
        self.log(mission, "phase", {"phase": "scoping"})
        await self.inbox.put(
            InboxEvent(type="mission.created", mission_id=mission.id, dedupe_key="created")
        )
        return mission

    async def answer(
        self, mission_id: str, answers: dict[str, str], key: str | None = None
    ) -> None:
        mission = self.require(mission_id, "clarifying")
        wanted = {q.id for q in mission.questions}
        if set(answers) != wanted:
            raise Rejected("Answer every question.", 422)
        if any(not a.strip() or len(a) > MAX_ANSWER_CHARS for a in answers.values()):
            raise Rejected("Answers must be 1-500 characters.", 422)
        clean = {k: v.strip() for k, v in answers.items()}
        await self.inbox.put(
            InboxEvent(
                type="answers.submitted",
                mission_id=mission_id,
                dedupe_key=key or f"answers-{mission.clarification_rounds}",
                payload={"answers": clean},
            )
        )

    async def approve(self, mission_id: str, call_id: str, plan_hash: str) -> None:
        mission = self.require(mission_id, "awaiting_approval")
        pending = mission.pending
        if pending is None or pending.id != call_id or pending.plan_hash != plan_hash:
            raise Rejected("That approval is not for the plan currently waiting.")
        await self.inbox.put(
            InboxEvent(
                type="approval.granted",
                mission_id=mission_id,
                dedupe_key=f"approve-{call_id}",
                payload={"call_id": call_id, "plan_hash": plan_hash},
            )
        )

    async def revise(self, mission_id: str, feedback: str) -> None:
        self.require(mission_id, "awaiting_approval")
        feedback = feedback.strip()
        if not feedback or len(feedback) > MAX_ANSWER_CHARS:
            raise Rejected("Describe the change in 1-500 characters.", 422)
        await self.inbox.put(
            InboxEvent(
                type="plan.revision_requested",
                mission_id=mission_id,
                dedupe_key=f"revise-{secrets.token_hex(4)}",
                payload={"feedback": feedback},
            )
        )

    async def cancel(self, mission_id: str) -> None:
        mission = self.get(mission_id)
        if mission.phase in TERMINAL:
            raise Rejected("The mission already finished.")
        self.cancel_flags.add(mission_id)  # interrupt policy: a running run notices at once
        await self.inbox.put(
            InboxEvent(type="mission.cancelled", mission_id=mission_id, dedupe_key="cancelled")
        )

    def require(self, mission_id: str, phase: Phase) -> Mission:
        mission = self.get(mission_id)
        if mission.phase != phase:
            raise Rejected(f"The mission is '{mission.phase}', not '{phase}'.")
        return mission

    # -- worker -------------------------------------------------------------------------------
    def log(self, mission: Mission, kind: str, data: dict[str, object]) -> LogEvent:
        return self.store.append(mission.id, kind, data)

    def move(self, mission: Mission, phase: Phase) -> None:
        mission.phase = phase
        self.store.save(mission)
        self.log(mission, "phase", {"phase": phase})

    async def handle(self, event: InboxEvent) -> None:
        mission = self.store.load(event.mission_id)
        if mission is None or mission.phase in TERMINAL:
            return
        try:
            if event.type == "mission.cancelled":
                self.finish(mission, "cancelled")
            elif event.type == "mission.created" and mission.phase == "scoping":
                await self.scope(mission)
            elif event.type == "answers.submitted" and mission.phase == "clarifying":
                await self.take_answers(mission, event.payload)
            elif event.type == "plan.revision_requested" and mission.phase == "awaiting_approval":
                mission.revision_notes.append(str(event.payload.get("feedback", ""))[:500])
                mission.pending = mission.approved_hash = None
                await self.plan(mission)
            elif event.type == "approval.granted" and mission.phase == "awaiting_approval":
                await self.start_execution(mission, event.payload)
            else:
                self.log(mission, "ignored", {"event": event.type, "phase": mission.phase})
        except Cancelled:
            self.finish(mission, "cancelled")
        except BackendError as error:
            self.finish(mission, "failed", str(error))
        except Exception as error:
            log.exception("mission %s failed", mission.id)
            self.finish(mission, "failed", f"Unexpected error ({type(error).__name__}).")
        finally:
            self.cancel_flags.discard(mission.id)
            self.live.pop(mission.id, None)

    def finish(self, mission: Mission, phase: Phase, error: str | None = None) -> None:
        mission.error = error
        mission.pending = None
        self.move(mission, phase)
        if error:
            self.log(mission, "error", {"message": error})

    def observe(self, usages: list[Usage]) -> None:
        self.calibration.observe(usages)

    # phase 1
    async def scope(self, mission: Mission) -> None:
        async with self.llm_factory(mission.backend, mission.model) as llm:
            assessment, usages = await assess_scope(llm, mission)
        self.observe(usages)
        mission.scope_summary = assessment.summary
        mission.assumptions = assessment.assumptions
        asking = (
            not assessment.closed
            and assessment.questions
            and mission.clarification_rounds < self.settings.max_clarification_rounds
        )
        if asking:
            mission.questions = assessment.questions
            mission.clarification_rounds += 1
            self.move(mission, "clarifying")
            return
        mission.questions = []
        await self.plan(mission)

    async def take_answers(self, mission: Mission, payload: dict[str, object]) -> None:
        answers = payload.get("answers")
        assert isinstance(answers, dict)
        mission.exchanges += exchanges_from(mission, {str(k): str(v) for k, v in answers.items()})
        mission.questions = []
        self.move(mission, "scoping")
        await self.scope(mission)

    # phase 2
    async def plan(self, mission: Mission) -> None:
        self.move(mission, "planning")
        async with self.llm_factory(mission.backend, mission.model) as llm:
            plan, usages = await make_plan(llm, mission, self.settings, self.calibration)
        self.observe(usages)
        mission.plan, mission.plan_hash = plan, plan.digest()
        mission.pending = DeferredCall(  # the run ends here; only an approval event resumes it
            id=secrets.token_hex(6),
            kind="approve_plan",
            plan_hash=mission.plan_hash,
            requested_at=time.time(),
        )
        self.move(mission, "awaiting_approval")

    # phase 3 and 4
    async def start_execution(self, mission: Mission, payload: dict[str, object]) -> None:
        plan, pending = mission.plan, mission.pending
        if (
            plan is None
            or pending is None
            or payload.get("call_id") != pending.id
            or payload.get("plan_hash") != pending.plan_hash
            or plan.digest() != pending.plan_hash
        ):
            self.log(mission, "ignored", {"event": "approval.granted", "reason": "stale"})
            return
        mission.approved_hash, mission.pending = pending.plan_hash, None
        await self.execute(mission)

    async def execute(self, mission: Mission) -> None:
        plan = mission.plan
        if plan is None or mission.approved_hash != plan.digest():
            raise RuntimeError("Refusing to run a plan that was not approved.")
        self.move(mission, "executing")
        settings = self.settings
        workspace = Workspace(
            self.store.workspace_path(mission.id),
            commands=settings.allowed_commands,
            command_timeout=settings.command_timeout,
        )
        meter = Meter(plan.limits)
        self.live[mission.id] = meter
        toolbox = Toolbox(workspace, commands_enabled=bool(settings.allowed_commands))
        cancelled = lambda: mission.id in self.cancel_flags  # noqa: E731

        def emit(kind: str, data: dict[str, object]) -> None:
            self.log(mission, kind, data)

        async with AsyncExitStack() as stack:
            llm = await stack.enter_async_context(self.llm_factory(mission.backend, mission.model))
            if settings.issues is not None:
                session = await stack.enter_async_context(
                    Client(server_parameters(settings.issues))
                )
                await toolbox.attach(session)
            system = system_prompt(mission, plan)
            notes: list[str] = []
            stopped: str | None = None
            for task in plan.tasks:
                emit("task_start", {"task": task.id, "title": task.title})
                prompt = task_prompt(plan, task, workspace.listing(), notes)
                outcome = await run_task(
                    llm, toolbox, plan, system, prompt, meter, mission.effort, emit, cancelled
                )
                emit(
                    "task_end",
                    {
                        "task": task.id,
                        "summary": outcome.summary,
                        "stopped": outcome.stopped,
                        "meter": meter.snapshot(),
                    },
                )
                self.write_progress(mission, task.id, task.title, outcome.summary)
                if outcome.stopped == "cancelled":
                    raise Cancelled
                if outcome.stopped:
                    stopped = outcome.stopped
                    break
                notes.append(f"{task.title}: {outcome.summary}")
            mission.stopped_by = stopped
            self.move(mission, "validating")
            for attempt in range(1, settings.validation_retries + 2):
                if mission.id in self.cancel_flags:
                    raise Cancelled
                mission.attempt = attempt
                verdict = await validate(
                    plan, workspace, toolbox.inspected, llm, mission.effort, attempt
                )
                mission.validations.append(verdict)
                mission.usage = meter.snapshot()
                self.store.save(mission)
                emit("validation", verdict.model_dump(mode="json"))
                if verdict.passed:
                    break
                if stopped or attempt > settings.validation_retries:
                    break
                self.move(mission, "executing")  # specific failures go back, once per retry
                outcome = await run_task(
                    llm,
                    toolbox,
                    plan,
                    system,
                    repair_prompt(verdict, workspace.listing()),
                    meter,
                    mission.effort,
                    emit,
                    cancelled,
                )
                emit(
                    "task_end",
                    {
                        "task": 0,
                        "summary": outcome.summary,
                        "stopped": outcome.stopped,
                        "meter": meter.snapshot(),
                    },
                )
                if outcome.stopped == "cancelled":
                    raise Cancelled
                stopped = mission.stopped_by = outcome.stopped
                self.move(mission, "validating")
        mission.usage = meter.snapshot()
        self.observe_run(meter)
        final = mission.validations[-1]
        reason = (
            None
            if final.passed
            else (
                f"Stopped by the {mission.stopped_by}."
                if mission.stopped_by
                else "Completion criteria were still unmet after the retries."
            )
        )
        self.finish(mission, "done" if final.passed else "failed", reason)

    def observe_run(self, meter: Meter) -> None:
        pass  # speed is learned from planning calls; per-round timing is not split out yet

    def write_progress(self, mission: Mission, task_id: int, title: str, summary: str) -> None:
        folder = self.store.memory_path(mission.id)
        folder.mkdir(parents=True, exist_ok=True)
        with (folder / "progress.md").open("a", encoding="utf-8", newline="\n") as stream:
            stream.write(f"- task {task_id} ({title}): {' '.join(summary.split())[:300]}\n")

    # -- read side ----------------------------------------------------------------------------
    def view(self, mission: Mission) -> dict[str, object]:
        meter = self.live.get(mission.id)
        data = mission.model_dump(mode="json")
        data["plan_digest"] = mission.plan_hash
        data["meter"] = meter.snapshot() if meter else mission.usage
        data["queued"] = mission.phase in {"scoping", "planning"} and self.busy_with_other(mission)
        return data

    def busy_with_other(self, mission: Mission) -> bool:
        return any(other != mission.id for other in self.live)
