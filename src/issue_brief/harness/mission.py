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
from collections.abc import AsyncIterator, Callable, Sequence
from contextlib import AbstractAsyncContextManager, AsyncExitStack
from dataclasses import dataclass
from pathlib import Path

from mcp import Client
from pydantic import BaseModel

from ..agent import server_parameters
from .artifacts import capture, claims, mission_texts, web_page
from .checks import static_checks
from .config import BACKENDS, EFFORTS, Backend, Effort, Settings
from .contract import reconcile_entry
from .durable import Db, DurableState, Message
from .executor import (
    CLOSING,
    TaskOutcome,
    correction_steps,
    parse_delivery,
    repair_prompt,
    run_self_test,
    run_task,
    system_prompt,
    task_prompt,
)
from .inbox import InboxEvent
from .llm import (
    LLM,
    BackendError,
    ChatMessage,
    LMStudioLLM,
    OllamaLLM,
    Reply,
    SchemaError,
    Usage,
    open_llm,
)
from .memory import Memory
from .meter import Calibration, Meter
from .models import (
    TERMINAL,
    CorrectionPlan,
    CorrectionStep,
    DeferredCall,
    Delivery,
    Mission,
    Phase,
    Plan,
    SelfTestRecord,
)
from .outbox import FINAL, Dispatcher, Policy
from .planner import assess_scope, exchanges_from, make_plan
from .prefs import Preferences
from .selftest import SelfTest, not_tested, result_row, self_test_prompt, wants_gamepad
from .store import (
    FileMissionStore,
    LogEvent,
    MissionStore,
    folder_name,
    owns_folder,
    remove_tree,
)
from .tools import Toolbox
from .validator import checklist, validate
from .workspace import Workspace

log = logging.getLogger("issue_brief.harness")
LLMFactory = Callable[[str, str], AbstractAsyncContextManager[LLM]]
INTERRUPTED = "Interrompida por um reinício do harness."
MAX_MISSION_CHARS = 4000
MAX_ANSWER_CHARS = 500


class Rejected(Exception):
    """The request does not fit the mission's current phase or content (HTTP 409/422)."""

    def __init__(self, message: str, status: int = 409) -> None:
        super().__init__(message)
        self.status = status


@dataclass
class Activity:
    """What the agent is doing right now, for the person watching. In memory only: it describes
    the run in progress, and the totals it gathers are saved on the mission when the run ends."""

    doing: str
    started: float
    detail: str = ""
    thinking: str = ""

    model_since: float | None = None
    tokens: int = 0
    calls: int = 0

    def preview(self, text: str) -> None:
        self.thinking = text

    def view(self, now: float) -> dict[str, object]:
        return {
            "doing": self.doing,
            "thinking": self.thinking,
            "detail": self.detail,
            "model_seconds": round(now - self.model_since, 1) if self.model_since else None,
        }


class Observed:
    """The mission's model, watched: each call updates the live status and counters, and any
    reasoning the server returns is logged for the person to read."""

    def __init__(self, inner: LLM, harness: "Harness", mission: Mission) -> None:
        self.inner, self.harness, self.mission = inner, harness, mission
        self.backend, self.model = inner.backend, inner.model

    async def chat(
        self,
        messages: Sequence[ChatMessage],
        *,
        tools: list[dict[str, object]] | None = None,
        schema: type[BaseModel] | None = None,
        effort: Effort = "medium",
    ) -> Reply:
        activity = self.harness.activity.get(self.mission.id)
        if activity is not None:
            activity.model_since = time.time()
            if isinstance(self.inner, (OllamaLLM, LMStudioLLM)):
                self.inner.preview = activity.preview
        try:
            reply = await self.inner.chat(messages, tools=tools, schema=schema, effort=effort)
        finally:
            if activity is not None:
                activity.model_since = None
                activity.thinking = ""
                if isinstance(self.inner, (OllamaLLM, LMStudioLLM)):
                    self.inner.preview = None
        if activity is not None:
            activity.tokens += reply.usage.prompt_tokens + reply.usage.completion_tokens
            activity.calls += 1
        if reply.thinking:
            doing = activity.doing if activity is not None else ""
            self.harness.log(self.mission, "thinking", {"text": reply.thinking, "during": doing})
        return reply


# Shown to the person instead of the technical error (which goes to the server log).
SCHEMA_FAILURES = {
    "ScopeAssessment": "avaliar o escopo da missão",
    "PlanDraft": "montar um plano completo",
}


def friendly(error: BackendError) -> str:
    if isinstance(error, SchemaError):
        what = SCHEMA_FAILURES.get(error.schema, "responder no formato esperado")
        return (
            f"O modelo local não conseguiu {what}, mesmo depois de receber os erros de volta. "
            "Tente de novo; um esforço maior ou um modelo maior costuma resolver."
        )
    text = str(error)
    if text.startswith("Cannot reach Ollama"):
        return "Não consegui falar com o Ollama. Ele está aberto neste computador?"
    if text.startswith("Ollama does not have the model"):
        model = text.split("'")[1] if text.count("'") >= 2 else ""
        return f"O Ollama não tem o modelo {model}. Baixe com: ollama pull {model}"
    if text.startswith("Cannot reach LM Studio"):
        return "Não consegui falar com o LM Studio. Ligue o servidor local dele (aba Developer)."
    if text.startswith("LM Studio reports no model"):
        return "O LM Studio não tem nenhum modelo carregado. Carregue um no aplicativo."
    return "O servidor do modelo local respondeu com um erro. O detalhe está no log do harness."


class Cancelled(Exception):
    pass


# What the person sees while the worker handles each kind of request.
STARTING = {
    "mission.resumed": "Retomando a missão",
    "mission.created": "Lendo a missão e avaliando o escopo",
    "answers.submitted": "Relendo a missão com as suas respostas",
    "plan.revision_requested": "Refazendo o plano com o seu pedido",
    "approval.granted": "Preparando a execução do plano aprovado",
}

PRECONDITIONS: dict[str, frozenset[str]] = {
    # A phase an event can find after a crash is accepted too, so re-delivery resumes the work.
    "mission.resumed": frozenset({"paused"}),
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
        self.activity: dict[str, Activity] = {}
        self.tasks: list[asyncio.Task[None]] = []
        self.standby: asyncio.Task[None] | None = None  # waits for the lease, see standby_loop
        self.owner = secrets.token_hex(8)
        self.has_lease = False

    # -- lifecycle ----------------------------------------------------------------------------
    @contextlib.asynccontextmanager
    async def running(self):  # type: ignore[no-untyped-def]
        """Start the always-on pieces. Only the process holding the lease runs them."""
        await self.state.init()
        if await self.state.acquire_lease(self.owner, self.settings.lease_ttl):
            await self.start_worker()
        else:
            log.warning(
                "Another process holds the worker lease; this one accepts events now and takes "
                "over when the lease expires."
            )
            self.standby = asyncio.create_task(self.standby_loop())
        try:
            yield self
        finally:
            if self.standby is not None:
                self.standby.cancel()
                await asyncio.gather(self.standby, return_exceptions=True)
                self.standby = None
            for task in self.tasks:
                task.cancel()
            await asyncio.gather(*self.tasks, return_exceptions=True)
            self.tasks = []
            if self.has_lease:
                await self.state.release_lease(self.owner)
            await self.state.close()

    async def start_worker(self) -> None:
        """Run the always-on pieces. Called once the lease is ours, at start or after a takeover."""
        self.has_lease = True
        await self.state.recover()
        await self.recover_missions()
        self.refresh_index()
        loops = (self.work(), self.schedule_loop(), self.dispatch_loop(), self.lease_loop())
        self.tasks = [asyncio.create_task(loop) for loop in loops]

    async def standby_loop(self) -> None:
        """A process that started while another held the lease keeps trying: a worker that died
        without releasing it leaves the lease to expire, and the queue must not wait forever."""
        while True:
            await asyncio.sleep(self.settings.lease_ttl / 3)
            if await self.state.acquire_lease(self.owner, self.settings.lease_ttl):
                log.info("The worker lease expired; this process is now the worker.")
                await self.start_worker()
                return

    async def recover_missions(self) -> None:
        """After a restart. Scoping and planning re-run from their re-delivered events. A run that
        was executing or validating comes back as interrupted, with Continue: the approval is part
        of the saved state and stands, so the person is never asked to approve again. Continuing
        reads the plan, the correction plan in progress, the finished steps and the workspace
        back from disk. Nothing is replanned."""
        for mission in self.store.all():
            if mission.phase not in {"executing", "validating"}:
                continue
            if mission.plan is None or mission.approved_hash != mission.plan.digest():
                await self.pause(mission, INTERRUPTED)
                continue
            mission.paused_from, mission.pause_id = mission.phase, secrets.token_hex(6)
            mission.error, mission.pending = INTERRUPTED, None
            await self.move(mission, "paused")
            self.log(mission, "recovered", {"reason": "restart", "phase": mission.paused_from})
            self.refresh_index()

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
                await self.interruptible(event)
            except asyncio.CancelledError:
                raise
            except Exception as error:
                log.exception("event %s failed", event.type)
                await self.state.fail(event, f"{type(error).__name__}: {error}")
            else:
                await self.state.done(event)

    async def interruptible(self, event: InboxEvent) -> None:
        """Observe stops even when another process accepted them or the model is streaming."""
        if event.type not in PRECONDITIONS:
            await self.handle(event)
            return
        mid = event.mission_id
        if await self.state.stop_requested(mid):
            return  # the durable cancellation event will settle it
        task = asyncio.create_task(self.handle(event))
        try:
            while not task.done():
                done, _ = await asyncio.wait({task}, timeout=0.25)
                if done:
                    break
                if mid in self.cancel_flags or await self.state.stop_requested(mid):
                    self.cancel_flags.add(mid)
                    task.cancel()
                    break
            await task
        finally:
            if not task.done():
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)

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
            raise Rejected("Missão não encontrada.", 404)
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
            raise Rejected(f"Descreva a missão em 1 a {MAX_MISSION_CHARS} caracteres.", 422)
        mission_id = self.store.new_id()
        mission = Mission(
            id=mission_id,
            text=text,
            created_at=time.time(),
            backend=backend or self.settings.backend,
            model=(model or "").strip()[:100],
            effort=effort or self.settings.effort,
            schedule_id=schedule_id,
            workspace=str(self.prefs.base.resolve() / folder_name(text, mission_id) / "workspace"),
        )
        self.store.save(mission)
        self.log(mission, "phase", {"phase": "scoping", "schedule": schedule_id})
        await self.state.put(
            InboxEvent(type="mission.created", mission_id=mission.id, dedupe_key="created")
        )
        return mission

    async def answer(
        self, mission_id: str, answers: dict[str, str | list[str]], key: str | None = None
    ) -> None:
        mission = self.require(mission_id, "clarifying")
        wanted = {q.id: q for q in mission.questions}
        if set(answers) != set(wanted):
            raise Rejected("Responda todas as perguntas.", 422)
        clean: dict[str, str | list[str]] = {}
        for qid, value in answers.items():
            if wanted[qid].multiple:  # a list; a lone string is one pick
                picks = [value] if isinstance(value, str) else value
                picked = list(dict.fromkeys(a.strip() for a in picks if a.strip()))
                if not picked or any(len(a) > MAX_ANSWER_CHARS for a in picked):
                    raise Rejected("Cada resposta precisa ter de 1 a 500 caracteres.", 422)
                clean[qid] = picked
            else:
                if not isinstance(value, str) or not value.strip() or len(value) > MAX_ANSWER_CHARS:
                    raise Rejected("Cada resposta precisa ter de 1 a 500 caracteres.", 422)
                clean[qid] = value.strip()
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
            raise Rejected("Essa aprovação não é do plano que está esperando. Recarregue a página.")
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
            raise Rejected("Descreva a mudança em 1 a 500 caracteres.", 422)
        await self.state.put(
            InboxEvent(
                type="plan.revision_requested",
                mission_id=mission_id,
                dedupe_key=f"revise-{secrets.token_hex(4)}",
                payload={"feedback": feedback},
            )
        )

    async def delete(self, mission_id: str) -> None:
        def remove() -> None:
            mission = self.get(mission_id)
            if mission.phase not in TERMINAL and mission.phase not in {
                "clarifying",
                "paused",
                "awaiting_approval",
            }:
                raise Rejected("Pare a missão antes de excluir.")
            self.remove_workspace(mission)
            self.store.delete(mission_id)

        self.get(mission_id)
        if not await self.state.forget(mission_id, remove):
            raise Rejected("Pare a missão antes de excluir.")
        self.refresh_index()

    def remove_workspace(self, mission: Mission) -> None:
        """Deleting a mission deletes its folder and the files produced there. Only a folder that
        carries this mission's own name is touched, whatever the saved path says."""
        workspace = self.workspace_dir(mission).resolve()
        if not workspace.exists():
            return
        if not owns_folder(workspace, mission.id):
            return
        try:
            remove_tree(workspace)
            workspace.parent.rmdir()  # its own folder, once empty; the state folder is not empty
        except FileNotFoundError:
            pass
        except OSError:
            if workspace.exists():
                raise Rejected(
                    "Não consegui apagar a pasta da missão. Feche os arquivos abertos nela."
                ) from None

    async def pause(self, mission: Mission, reason: str) -> None:
        if mission.id in self.cancel_flags:
            await self.finish(mission, "cancelled")
            return
        mission.paused_from = mission.phase
        mission.pause_id = secrets.token_hex(6)
        mission.error = reason
        mission.pending = None
        await self.move(mission, "paused")
        self.log(mission, "paused", {"reason": reason, "attempt": mission.attempt})
        self.refresh_index()

    async def resume(self, mission_id: str, pause_id: str) -> None:
        mission = self.require(mission_id, "paused")
        if not pause_id or pause_id != mission.pause_id:
            raise Rejected("A missão mudou de etapa enquanto isso. Recarregue a página.")
        await self.state.put(
            InboxEvent(
                type="mission.resumed",
                mission_id=mission_id,
                dedupe_key=f"resume-{pause_id}",
                payload={"pause_id": pause_id},
            )
        )

    async def set_model(self, mission_id: str, backend: str, model: str, effort: str) -> None:
        """Change the model for the steps still to run. Allowed whenever nothing is running, so a
        paused or waiting mission is never stuck with a model that cannot serve it."""
        mission = self.get(mission_id)
        if mission.phase not in {"paused", "awaiting_approval", "clarifying"}:
            raise Rejected("Troque o modelo quando a missão estiver pausada ou aguardando você.")
        if backend not in BACKENDS or effort not in EFFORTS or len(model) > 100:
            raise Rejected("Modelo ou esforço inválido.", 422)
        mission.backend, mission.model, mission.effort = backend, model.strip(), effort  # type: ignore[assignment]
        self.store.save(mission)
        self.log(mission, "model_changed", {"backend": backend, "model": mission.model})

    async def continue_mission(self, mission: Mission, payload: dict[str, object]) -> None:
        if not mission.pause_id or mission.pause_id != payload.get("pause_id"):
            return
        previous = mission.paused_from
        mission.paused_from = None
        mission.pause_id = ""
        mission.error = mission.stopped_by = None
        self.log(mission, "resumed", {"attempt": mission.attempt})
        if previous in {"validating", "executing"} and mission.plan:
            # execute rechecks the digest. A resume can never authorize a new plan.
            await self.execute(mission)
        elif previous == "planning":
            await self.plan(mission)
        else:
            await self.move(mission, "scoping")
            await self.scope(mission)

    async def cancel(self, mission_id: str) -> None:
        mission = self.get(mission_id)
        if mission.phase in TERMINAL:
            raise Rejected("A missão já terminou.")
        self.cancel_flags.add(mission_id)  # interrupt policy: a running run notices at once
        await self.state.put(
            InboxEvent(type="mission.cancelled", mission_id=mission_id, dedupe_key="cancelled")
        )

    def require(self, mission_id: str, phase: Phase) -> Mission:
        mission = self.get(mission_id)
        if mission.phase != phase:
            raise Rejected("A missão mudou de etapa enquanto isso. Recarregue a página.")
        return mission

    # -- worker -------------------------------------------------------------------------------
    @contextlib.asynccontextmanager
    async def model(self, mission: Mission) -> AsyncIterator[LLM]:
        async with self.llm_factory(mission.backend, mission.model) as llm:
            yield Observed(llm, self, mission)

    def doing(self, mission: Mission, text: str, detail: str = "") -> None:
        activity = self.activity.get(mission.id)
        if activity is not None:
            activity.doing, activity.detail = text, detail

    def retrying(self, mission: Mission, what: str) -> Callable[[str], None]:
        def note(problem: str) -> None:
            log.info("mission %s: %s draft rejected, asking again:\n%s", mission.id, what, problem)
            self.log(mission, "retry", {"what": what})
            self.doing(mission, f"O rascunho do {what} veio incompleto; pedindo a correção")

        return note

    def settle(self, mission: Mission) -> None:
        """Add what this run spent to the mission's totals."""
        activity = self.activity.pop(mission.id, None)
        if activity is None:
            return
        mission.tokens_total += activity.tokens
        mission.model_calls += activity.calls
        mission.busy_seconds = round(mission.busy_seconds + time.time() - activity.started, 1)
        self.store.save(mission)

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
        if phase == "paused":
            await self.state.emit(
                mission.id,
                "mission_paused",
                "Missão pausada",
                f"{topic}\n{mission.error} {link}",
                f"pause-{mission.pause_id}",
            )
        elif phase == "awaiting_approval" and mission.pending and mission.plan:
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
        allowed = PRECONDITIONS.get(event.type)
        starting = STARTING.get(event.type)
        if starting is not None and allowed is not None and mission.phase in allowed:
            self.activity[mission.id] = Activity(doing=starting, started=time.time())
        try:
            if event.type == "mission.cancelled":
                await self.finish(mission, "cancelled")
            elif event.type == "timer.followup":
                await self.remind(mission, event.payload)
            elif allowed is None or mission.phase not in allowed:
                self.log(mission, "ignored", {"event": event.type, "phase": mission.phase})
            elif event.type == "mission.resumed":
                await self.continue_mission(mission, event.payload)
            elif event.type == "mission.created":
                await self.scope(mission)
            elif event.type == "answers.submitted":
                await self.take_answers(mission, event.payload)
            elif event.type == "plan.revision_requested":
                note = str(event.payload.get("feedback", ""))[:500]
                if not mission.revision_notes or mission.revision_notes[-1] != note:
                    mission.revision_notes.append(note)
                    self.log(mission, "revision", {"feedback": note})
                mission.pending = mission.approved_hash = None
                self.present.add(mission.id)  # they asked for this plan; they are looking at it
                await self.plan(mission)
            else:
                await self.start_execution(mission, event.payload)
        except asyncio.CancelledError:
            if mission.id not in self.cancel_flags:
                raise  # shutdown or lost lease, never a user stop
            await self.finish(mission, "cancelled")
        except Cancelled:
            await self.finish(mission, "cancelled")
        except SchemaError as error:
            log.warning(
                "mission %s: the model never produced a valid %s:\n%s",
                mission.id,
                error.schema,
                error.detail,
            )
            await self.pause(mission, friendly(error))
        except BackendError as error:
            log.warning("mission %s: model server error: %s", mission.id, error)
            await self.pause(mission, friendly(error))
        except Exception:
            log.exception("mission %s failed", mission.id)
            await self.pause(
                mission, "Algo deu errado no harness. O detalhe está no log do servidor."
            )
        finally:
            self.settle(mission)
            self.cancel_flags.discard(mission.id)
            self.present.discard(mission.id)
            self.live.pop(mission.id, None)

    async def finish(self, mission: Mission, phase: Phase, error: str | None = None) -> None:
        for plan in mission.corrections[-1:]:
            for step in plan.steps:
                if step.state == "current":
                    step.state = "stopped"  # the run ended inside this step
        mission.repair = None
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
        async with self.model(mission) as llm:
            assessment, usages = await assess_scope(
                llm, mission, self.memory.context(), self.retrying(mission, "escopo")
            )
        self.observe(usages)
        mission.scope_summary = assessment.summary
        mission.assumptions = assessment.assumptions
        asking = bool(
            not assessment.closed
            and assessment.questions
            and mission.clarification_rounds < self.settings.max_clarification_rounds
        )
        self.log(
            mission,
            "scope",
            {
                "summary": assessment.summary,
                "assumptions": assessment.assumptions,
                "questions": [q.model_dump() for q in assessment.questions] if asking else [],
            },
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
            new = exchanges_from(
                mission,
                {str(k): v if isinstance(v, list) else str(v) for k, v in answers.items()},
            )
            mission.exchanges += new
            self.log(mission, "answers", {"pairs": [e.model_dump() for e in new]})
        mission.questions = []
        await self.move(mission, "scoping")
        await self.scope(mission)

    # phase 2
    async def plan(self, mission: Mission) -> None:
        await self.move(mission, "planning")
        self.doing(
            mission,
            "Refazendo o plano com o seu pedido" if mission.revision_notes else "Montando o plano",
        )
        async with self.model(mission) as llm:
            plan, usages = await make_plan(
                llm,
                mission,
                self.settings,
                self.calibration,
                self.memory.context(),
                self.retrying(mission, "plano"),
            )
        self.observe(usages)
        mission.completed_tasks = 0
        mission.repair = None
        mission.corrections, mission.validations = [], []  # a new plan starts a new record
        mission.task_notes, mission.attempt = [], 0
        mission.plan, mission.plan_hash = plan, plan.digest()
        est = plan.estimates
        self.log(
            mission,
            "plan",
            {"hash": mission.plan_hash, "tasks": est.task_count, "seconds": est.seconds},
        )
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
        self.log(mission, "approved", {"hash": pending.plan_hash})
        await self.execute(mission)

    async def close_report(
        self,
        mission: Mission,
        llm: LLM,
        meter: Meter,
        workspace: Workspace,
        notes: list[str],
        report: str,
    ) -> Delivery | None:
        """Reuse the last response or request one bounded, tool-free handoff."""
        if delivery := parse_delivery(report):
            return delivery
        self.doing(mission, "Preparando o resumo final")
        prompt = (
            f"Mission: {mission.text}\n"
            f"Approved entry: {mission.plan.entry_point if mission.plan else ''}\n"
            f"Files: {workspace.listing()[:40]}\n"
            f"Task notes: {notes[-8:]}\nFinal response: {report[:4000]}"
        )
        try:
            reply = await llm.chat(
                [
                    ChatMessage(role="system", content=CLOSING),
                    ChatMessage(role="user", content=prompt),
                ],
                schema=Delivery,
                effort=mission.effort,
            )
            meter.add_usage(reply.usage)
            return parse_delivery(reply.message.content)
        except (BackendError, ValueError):
            log.warning("No structured closing report for %s", mission.id)
            return None

    async def execute(self, mission: Mission) -> None:
        plan = mission.plan
        if plan is None or mission.approved_hash != plan.digest():
            raise RuntimeError("Refusing to run a plan that was not approved.")
        if not (mission.corrections and mission.corrections[-1].result == "running"):
            mission.repair = None  # otherwise this run continues a correction plan already begun
        await self.move(mission, "executing")
        settings = self.settings
        workspace = Workspace(
            self.workspace_dir(mission),
            commands=settings.allowed_commands,
            command_timeout=settings.command_timeout,
        )
        meter = Meter()
        self.live[mission.id] = meter
        toolbox = Toolbox(
            workspace,
            commands_enabled=bool(settings.allowed_commands),
            memory=self.memory,
            on_memory_change=self.refresh_index,
        )

        toolbox.inspected.update({issue.id: issue for issue in mission.inspected})  # on a resume

        def cancelled() -> bool:
            return mission.id in self.cancel_flags

        total = len(plan.tasks)

        def emit(kind: str, data: dict[str, object]) -> None:
            self.log(mission, kind, data)
            if kind == "task_start" and data.get("task"):
                self.doing(
                    mission, f"Executando a tarefa {data['task']} de {total}: {data['title']}"
                )
            elif kind == "tool":
                mission.inspected = list(toolbox.inspected.values())  # saved with the next step
                self.doing(mission, self.activity_text(mission), f"usou {data['name']}")

        self.doing(mission, "Preparando a pasta de trabalho e as ferramentas")
        async with AsyncExitStack() as stack:
            llm = await stack.enter_async_context(self.model(mission))
            if settings.issues is not None:
                session = await stack.enter_async_context(
                    Client(server_parameters(settings.issues))
                )
                await toolbox.attach(session)
            system = system_prompt(mission, plan, self.memory.context(), self.settings.self_test)
            notes = mission.task_notes  # restored from disk when this run continues an earlier one
            outcome = TaskOutcome("")
            mismatch: dict[str, object] = {}

            for task in plan.tasks[mission.completed_tasks :]:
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
                mission.completed_tasks += 1
                notes.append(f"{task.title}: {outcome.summary}")
                self.store.save(mission)  # a finished task stays finished, whatever happens next
            while True:
                if cancelled():
                    raise Cancelled
                correction = mission.corrections[-1] if mission.corrections else None
                if (
                    correction
                    and correction.result == "running"
                    and not all(step.state == "done" for step in correction.steps)
                ):
                    # Continuing a correction plan that was interrupted: same plan, same verdict,
                    # and only the steps that are not done. Nothing is replanned or revalidated.
                    verdict = mission.validations[-1]
                    emit("correction_resumed", {"plan": correction.n})
                else:
                    conflict = reconcile_entry(plan, workspace)
                    if conflict and conflict != mismatch:
                        emit("entry_contract", conflict)
                    if conflict or not mismatch.get("fixed"):
                        mismatch = conflict
                    mission.attempt = attempt = len(mission.validations) + 1
                    await self.move(mission, "validating")
                    self.doing(
                        mission, f"Conferindo os critérios de conclusão (tentativa {attempt})"
                    )
                    verdict = await validate(plan, workspace, toolbox.inspected, attempt)
                    if mission.id in self.cancel_flags:
                        raise Cancelled
                    self.doing(mission, "Finalizando a validação")
                    await asyncio.to_thread(static_checks, workspace, verdict)
                    memory = self.store.memory_path(mission.id)
                    await capture(workspace, memory, verdict, plan.entry_point)
                    if mission.id in self.cancel_flags:
                        raise Cancelled
                    if verdict.passed and not self.settings.self_test:
                        # Nothing past the gates: judged criteria are listed, not pretended-checked.
                        verdict.results.extend(not_tested(plan))
                    elif verdict.passed:
                        # The gates passed: the executor now tests its own work and decides.
                        record = await self.self_test(
                            mission, plan, llm, toolbox, workspace, system, meter, emit, cancelled
                        )
                        if record is None:
                            raise Cancelled
                        verdict.selftest = record
                        row = result_row(record)
                        verdict.results.append(row)
                        verdict.passed = row.passed
                    if verdict.passed:
                        mission.delivery = await self.close_report(
                            mission, llm, meter, workspace, notes, outcome.report
                        )
                    if mission.id in self.cancel_flags:
                        raise Cancelled
                    mission.validations.append(verdict)
                    if mission.corrections and mission.corrections[-1].result == "running":
                        mission.corrections[-1].result = "passed" if verdict.passed else "failed"
                    mission.usage = meter.snapshot()
                    self.store.save(mission)
                    emit("validation", verdict.model_dump(mode="json"))
                    if verdict.passed:
                        break
                    if all(r.unverified for r in verdict.failures()):
                        await self.pause(
                            mission, "Algumas verificações não puderam ser executadas."
                        )
                        return
                    # Replan: the failed criteria become a new correction plan, shown as the
                    # active plan and run step by step. Failing validation writes the next one.
                    correction = CorrectionPlan(
                        n=len(mission.corrections) + 1,
                        attempt=verdict.attempt,
                        steps=[
                            CorrectionStep(id=i, **step.model_dump())
                            for i, step in enumerate(correction_steps(mission.validations), start=1)
                        ],
                    )
                    mission.corrections.append(correction)
                    self.store.save(mission)
                    emit("correction_plan", correction.model_dump(mode="json"))
                await self.move(mission, "executing")
                for step in correction.steps:
                    if step.state == "done":
                        continue
                    step.state = "current"
                    mission.repair = step
                    self.store.save(mission)
                    emit(
                        "repair_start",
                        {
                            **step.model_dump(exclude={"state"}),
                            "failed": len(verdict.failures()),
                            "plan": correction.n,
                            "steps": len(correction.steps),
                        },
                    )
                    self.doing(mission, "Corrigindo o que a validação apontou")
                    if step.repeated:
                        # Yield between no-op responses, including deterministic local models.
                        await asyncio.sleep(min(2.0, 0.1 * step.repeated))
                    outcome = await run_task(
                        llm,
                        toolbox,
                        plan,
                        system,
                        repair_prompt(
                            verdict,
                            workspace.listing(),
                            repair=step,
                            plan=plan,
                            mismatch=mismatch,
                            last_change=outcome.summary if step.repeated else "",
                        ),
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
                        step.state = "stopped"
                        self.store.save(mission)
                        raise Cancelled
                    step.state = "done"
                    self.store.save(mission)
        mission.usage = meter.snapshot()
        self.observe_run(meter)
        if cancelled() or await self.state.stop_requested(mission.id):
            raise Cancelled
        await self.finish(mission, "done")

    async def self_test(
        self,
        mission: Mission,
        plan: Plan,
        llm: LLM,
        toolbox: Toolbox,
        workspace: Workspace,
        system: str,
        meter: Meter,
        emit: Callable[[str, dict[str, object]], None],
        cancelled: Callable[[], bool],
    ) -> SelfTestRecord | None:
        """The executor's verification session, with the harness's browser and workspace tools.
        What it must cover comes from the mission (a game or interactive page, a gamepad) and
        from what the page shows when opened; how to test and what to conclude are the model's."""
        attempt = mission.attempt
        texts = mission_texts(mission.text, plan)
        entry = web_page(workspace, plan.entry_point)
        needs = []
        if entry and claims(texts):
            needs.append("interaction")
        if entry and wants_gamepad(texts):
            needs.append("gamepad")
        tester = SelfTest(workspace, self.store.memory_path(mission.id), attempt, entry, needs)
        emit("selftest_start", {"attempt": attempt, "entry": entry, "needs": needs})
        self.doing(mission, f"Autoteste do executor (tentativa {attempt})")
        prompt = self_test_prompt(tester, checklist(plan), workspace.listing(), attempt)
        record = await run_self_test(
            llm, toolbox, tester, plan, system, prompt, meter, mission.effort, emit, cancelled
        )
        report = record.report if record else None
        emit(
            "task_end",
            {
                "task": 0,
                "summary": (
                    "cancelled"
                    if record is None
                    else (report.diagnosis or ("works" if report.works else "does not work"))
                    if report
                    else "no report"
                )[:500],
                "stopped": "cancelled" if record is None else None,
                "meter": meter.snapshot(),
            },
        )
        return record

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
        now = time.time()
        activity = self.activity.get(mission.id)
        data["activity"] = activity.view(now) if activity is not None else None
        data["totals"] = {
            "tokens": mission.tokens_total + (activity.tokens if activity else 0),
            "calls": mission.model_calls + (activity.calls if activity else 0),
            "seconds": round(mission.busy_seconds + (now - activity.started if activity else 0), 1),
            "running": activity is not None,
        }
        return data

    def activity_text(self, mission: Mission) -> str:
        activity = self.activity.get(mission.id)
        return activity.doing if activity is not None else ""

    def busy_with_other(self, mission: Mission) -> bool:
        return any(other != mission.id for other in self.activity)
