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
from pathlib import Path

from mcp import Client

from ..agent import server_parameters
from .config import BACKENDS, EFFORTS, Backend, Effort, Settings
from .durable import Db, DurableState, Message
from .executor import repair_prompt, run_task, system_prompt, task_prompt
from .inbox import InboxEvent
from .llm import LLM, BackendError, Usage, open_llm
from .memory import Memory
from .meter import Calibration, Meter
from .models import TERMINAL, DeferredCall, Mission, Phase
from .outbox import FINAL, Dispatcher, Policy
from .planner import assess_scope, exchanges_from, make_plan
from .prefs import Preferences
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


PRECONDITIONS: dict[str, frozenset[str]] = {
    # A phase an event can find after a crash is accepted too, so re-delivery resumes the work.
    "mission.created": frozenset({"scoping", "planning"}),
    "answers.submitted": frozenset({"clarifying", "scoping", "planning"}),
    "plan.revision_requested": frozenset({"awaiting_approval", "planning"}),
    "approval.granted": frozenset({"awaiting_approval"}),
}


def open_state(settings: Settings) -> DurableState:
    if settings.state_backend == "postgres":
        return DurableState(Db("postgres", settings.database_url))
    return DurableState(Db("sqlite", settings.home / "harness.db"))


class Harness:
    def __init__(
        self,
        settings: Settings,
        *,
        store: MissionStore | None = None,
        state: DurableState | None = None,
        llm_factory: LLMFactory | None = None,
    ) -> None:
        self.settings = settings
        self.store = store or FileMissionStore(settings.home)
        self.state = state or open_state(settings)
        self.memory = Memory(settings.home / "memory")
        self.prefs = Preferences(settings.home, settings.workspaces or settings.home / "missions")
        self.llm_factory = llm_factory or (lambda b, m: open_llm(settings, b, m or None))
        self.calibration = Calibration(settings.home / "calibration.json")
        self.cancel_flags: set[str] = set()
        self.present: set[str] = set()  # the person is on screen: do not notify what they asked for
        self.live: dict[str, Meter] = {}
        self.tasks: list[asyncio.Task[None]] = []
        self.owner = secrets.token_hex(8)
        self.has_lease = False

    # -- lifecycle ----------------------------------------------------------------------------
    @contextlib.asynccontextmanager
    async def running(self):  # type: ignore[no-untyped-def]
        """Start the always-on pieces. Only the process holding the lease runs them."""
        await self.state.init()
        self.has_lease = await self.state.acquire_lease(self.owner, self.settings.lease_ttl)
        if self.has_lease:
            await self.state.recover()
            await self.recover_missions()
            self.refresh_index()
            loops = (self.work(), self.schedule_loop(), self.dispatch_loop(), self.lease_loop())
            self.tasks = [asyncio.create_task(loop) for loop in loops]
        else:
            log.warning("Another process holds the worker lease; this one only accepts events.")
        try:
            yield self
        finally:
            for task in self.tasks:
                task.cancel()
            await asyncio.gather(*self.tasks, return_exceptions=True)
            self.tasks = []
            if self.has_lease:
                await self.state.release_lease(self.owner)
            await self.state.close()

    async def recover_missions(self) -> None:
        """After a restart. Scoping and planning re-run from their re-delivered events. A run that
        was executing is not replayed on its own: it asks for approval again, same plan."""
        for mission in self.store.all():
            if mission.phase not in {"executing", "validating"}:
                continue
            if mission.plan is None:
                mission.phase, mission.error = "failed", "Interrupted by a restart."
                self.store.save(mission)
                continue
            mission.approved_hash = None
            mission.phase = "awaiting_approval"
            mission.pending = self.new_pending(mission)
            self.store.save(mission)
            self.log(mission, "recovered", {"reason": "restart", "phase": mission.phase})
            await self.announce(mission, "awaiting_approval", interrupted=True)

    async def lease_loop(self) -> None:
        while True:
            await asyncio.sleep(self.settings.lease_ttl / 3)
            if not await self.state.acquire_lease(self.owner, self.settings.lease_ttl):
                log.error("Lost the worker lease; stopping the worker.")
                self.has_lease = False
                for task in self.tasks:
                    if task is not asyncio.current_task():
                        task.cancel()
                return

    async def schedule_loop(self) -> None:
        while True:
            try:
                await self.state.fire_due()
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("scheduler tick failed")
            await asyncio.sleep(self.settings.scheduler_tick)

    async def dispatch_loop(self) -> None:
        policy = Policy(
            kinds=frozenset(self.settings.notify_kinds),
            max_per_hour=self.settings.notify_max_per_hour,
        )
        dispatcher = Dispatcher(self.state, policy, on_delivered=self.delivered)
        await dispatcher.run(self.settings.dispatch_tick)

    def delivered(self, message: Message) -> None:
        if message.kind in FINAL:
            self.memory.record_reported(message.mission_id, message.kind, message.title)
        self.refresh_index()

    def refresh_index(self) -> None:
        self.memory.rebuild_index(self.store.all())

    async def work(self) -> None:
        while True:  # the single worker: one event at a time, in order
            event = await self.state.get()
            try:
                await self.handle(event)
            except asyncio.CancelledError:
                raise
            except Exception as error:
                log.exception("event %s failed", event.type)
                await self.state.fail(event, f"{type(error).__name__}: {error}")
            else:
                await self.state.done(event)

    async def idle(self) -> None:
        await self.state.idle()

    @staticmethod
    def new_pending(mission: Mission) -> DeferredCall:
        assert mission.plan is not None
        return DeferredCall(
            id=secrets.token_hex(6),
            kind="approve_plan",
            plan_hash=mission.plan.digest(),
            requested_at=time.time(),
        )

    # -- requests (validated now, executed by the worker) ------------------------------------------
    def get(self, mission_id: str) -> Mission:
        mission = self.store.load(mission_id)
        if mission is None:
            raise Rejected("Unknown mission.", 404)
        return mission

    async def create(
        self,
        text: str,
        backend: Backend | None,
        model: str | None,
        effort: Effort | None,
        schedule_id: str | None = None,
    ) -> Mission:
        text = text.strip()
        if not text or len(text) > MAX_MISSION_CHARS:
            raise Rejected(f"Describe the mission in 1-{MAX_MISSION_CHARS} characters.", 422)
        mission_id = self.store.new_id()
        mission = Mission(
            id=mission_id,
            text=text,
            created_at=time.time(),
            backend=backend or self.settings.backend,
            model=(model or "").strip()[:100],
            effort=effort or self.settings.effort,
            schedule_id=schedule_id,
            workspace=str(self.prefs.base.resolve() / mission_id / "workspace"),
        )
        self.store.save(mission)
        self.log(mission, "phase", {"phase": "scoping", "schedule": schedule_id})
        await self.state.put(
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
        await self.state.put(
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
        await self.state.put(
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
        await self.state.put(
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
        await self.state.put(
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

    async def move(self, mission: Mission, phase: Phase) -> None:
        previous = mission.phase
        mission.phase = phase
        self.store.save(mission)
        self.log(mission, "phase", {"phase": phase})
        if previous == "awaiting_approval" and phase != "awaiting_approval":
            await self.state.cancel_followups(mission.id)
        await self.announce(mission, phase)

    async def announce(self, mission: Mission, phase: Phase, interrupted: bool = False) -> None:
        """Queue what a person needs to see. Quiet by default: a decision, or a final result."""
        link = f"?mission={mission.id}"
        topic = mission.text[:100]
        if phase == "awaiting_approval" and mission.pending and mission.plan:
            est, key = mission.plan.estimates, mission.pending.id
            summary = f"{est.task_count} tarefas, ~{est.seconds // 60} min, ~{est.tokens:,} tokens"
            body = f"{topic}\n{summary}. {link}"
            if interrupted:
                body = (
                    "A execução foi interrompida por um reinício; aprove de novo para refazer.\n"
                    + body
                )
            if mission.id not in self.present:
                await self.state.emit(
                    mission.id,
                    "approval_needed",
                    "Plano aguardando sua aprovação",
                    body,
                    f"approval-{key}",
                )
            minutes = self.settings.approval_reminder_minutes
            if minutes:
                await self.state.add_followup(
                    f"reminder-{key}", mission.id, time.time() + minutes * 60, {"call_id": key}
                )
        elif phase == "clarifying":
            await self.state.emit(
                mission.id,
                "input_needed",
                "A missão precisa de respostas",
                f"{topic}\n{link}",
                f"clarify-{mission.clarification_rounds}",
            )
        elif phase == "done":
            files = ", ".join(self.workspace_files(mission)[:6]) or "sem arquivos"
            await self.state.emit(
                mission.id,
                "mission_done",
                "Missão concluída",
                f"{topic}\nValidação aprovada. Arquivos: {files}. {link}",
                "final",
            )
        elif phase == "failed":
            await self.state.emit(
                mission.id,
                "mission_failed",
                "Missão não concluída",
                f"{topic}\n{mission.error or 'Falhou.'} {link}",
                "final",
            )

    def workspace_dir(self, mission: Mission) -> Path:
        """Where this mission's files are. Fixed at creation, so changing the base folder later
        never moves or hides the work of earlier missions."""
        return (
            Path(mission.workspace) if mission.workspace else self.store.workspace_path(mission.id)
        )

    def workspace_files(self, mission: Mission) -> list[str]:
        folder = self.workspace_dir(mission)
        if not folder.is_dir():
            return []
        return [p.relative_to(folder).as_posix() for p in sorted(folder.rglob("*")) if p.is_file()]

    async def handle(self, event: InboxEvent) -> None:
        if event.type == "timer.schedule":
            await self.run_schedule(event.payload)
            return
        mission = self.store.load(event.mission_id)
        if mission is None or mission.phase in TERMINAL:
            return
        try:
            allowed = PRECONDITIONS.get(event.type)
            if event.type == "mission.cancelled":
                await self.finish(mission, "cancelled")
            elif event.type == "timer.followup":
                await self.remind(mission, event.payload)
            elif allowed is None or mission.phase not in allowed:
                self.log(mission, "ignored", {"event": event.type, "phase": mission.phase})
            elif event.type == "mission.created":
                await self.scope(mission)
            elif event.type == "answers.submitted":
                await self.take_answers(mission, event.payload)
            elif event.type == "plan.revision_requested":
                note = str(event.payload.get("feedback", ""))[:500]
                if not mission.revision_notes or mission.revision_notes[-1] != note:
                    mission.revision_notes.append(note)
                mission.pending = mission.approved_hash = None
                self.present.add(mission.id)  # they asked for this plan; they are looking at it
                await self.plan(mission)
            else:
                await self.start_execution(mission, event.payload)
        except Cancelled:
            await self.finish(mission, "cancelled")
        except BackendError as error:
            await self.finish(mission, "failed", str(error))
        except Exception as error:
            log.exception("mission %s failed", mission.id)
            await self.finish(mission, "failed", f"Unexpected error ({type(error).__name__}).")
        finally:
            self.cancel_flags.discard(mission.id)
            self.present.discard(mission.id)
            self.live.pop(mission.id, None)

    async def finish(self, mission: Mission, phase: Phase, error: str | None = None) -> None:
        mission.error = error
        mission.pending = None
        await self.move(mission, phase)
        if error:
            self.log(mission, "error", {"message": error})
        self.refresh_index()

    def observe(self, usages: list[Usage]) -> None:
        self.calibration.observe(usages)

    # timers: follow-ups and schedules arrive here as ordinary inbox events
    async def remind(self, mission: Mission, payload: dict[str, object]) -> None:
        pending = mission.pending
        if (
            mission.phase != "awaiting_approval"
            or pending is None
            or pending.id != payload.get("call_id")
        ):
            return  # answered in the meantime
        waited = int((time.time() - pending.requested_at) // 60)
        await self.state.emit(
            mission.id,
            "approval_reminder",
            "Plano ainda aguardando aprovação",
            f"{mission.text[:100]}\nEsperando há {waited} min. ?mission={mission.id}",
            f"reminder-{pending.id}",
        )

    async def run_schedule(self, payload: dict[str, object]) -> None:
        schedule = await self.state.schedule(str(payload.get("timer_id", "")))
        if schedule is None or schedule.status != "active":
            return
        if schedule.last_mission_id:
            previous = self.store.load(schedule.last_mission_id)
            if previous is not None and previous.phase not in TERMINAL:
                return  # the last run still waits on a person or is running: do not pile up
        backend = schedule.backend if schedule.backend in BACKENDS else "offline"
        effort = schedule.effort if schedule.effort in EFFORTS else self.settings.effort
        mission = await self.create(
            schedule.mission,
            backend,  # type: ignore[arg-type]
            schedule.model,
            effort,  # type: ignore[arg-type]
            schedule_id=schedule.id,
        )
        await self.state.note_schedule_run(schedule.id, mission.id)

    # phase 1
    async def scope(self, mission: Mission) -> None:
        async with self.llm_factory(mission.backend, mission.model) as llm:
            assessment, usages = await assess_scope(llm, mission, self.memory.context())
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
            await self.move(mission, "clarifying")
            return
        mission.questions = []
        await self.plan(mission)

    async def take_answers(self, mission: Mission, payload: dict[str, object]) -> None:
        answers = payload.get("answers")
        assert isinstance(answers, dict)
        if mission.questions:  # an answer redelivered after a crash is already applied
            mission.exchanges += exchanges_from(
                mission, {str(k): str(v) for k, v in answers.items()}
            )
        mission.questions = []
        await self.move(mission, "scoping")
        await self.scope(mission)

    # phase 2
    async def plan(self, mission: Mission) -> None:
        await self.move(mission, "planning")
        async with self.llm_factory(mission.backend, mission.model) as llm:
            plan, usages = await make_plan(
                llm, mission, self.settings, self.calibration, self.memory.context()
            )
        self.observe(usages)
        mission.plan, mission.plan_hash = plan, plan.digest()
        mission.pending = self.new_pending(mission)  # the run ends; only an approval resumes it
        await self.move(mission, "awaiting_approval")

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
        await self.move(mission, "executing")
        settings = self.settings
        workspace = Workspace(
            self.workspace_dir(mission),
            commands=settings.allowed_commands,
            command_timeout=settings.command_timeout,
        )
        meter = Meter(plan.limits)
        self.live[mission.id] = meter
        toolbox = Toolbox(
            workspace,
            commands_enabled=bool(settings.allowed_commands),
            memory=self.memory,
            on_memory_change=self.refresh_index,
        )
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
            system = system_prompt(mission, plan, self.memory.context())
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
            await self.move(mission, "validating")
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
                await self.move(mission, "executing")  # specific failures go back, once per retry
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
                await self.move(mission, "validating")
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
        await self.finish(mission, "done" if final.passed else "failed", reason)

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
        data["workspace"] = str(self.workspace_dir(mission))
        data["meter"] = meter.snapshot() if meter else mission.usage
        data["queued"] = mission.phase in {"scoping", "planning"} and self.busy_with_other(mission)
        return data

    def busy_with_other(self, mission: Mission) -> bool:
        return any(other != mission.id for other in self.live)
