"""Phases 1 and 2: judge whether the scope is closed, then write the plan with estimates."""

import json
from collections.abc import Callable

from ..domain import StrictModel
from .config import Settings
from .contract import entry_contract
from .llm import LLM, ChatMessage, Usage, structured
from .meter import Calibration, estimate, rough_tokens
from .models import (
    CommandSucceeds,
    Criterion,
    CriterionDraft,
    Exchange,
    FileContains,
    FileExists,
    Judged,
    Mission,
    Plan,
    PlanDraft,
    ReportValid,
    ScopeAssessment,
    Task,
    file_name,
)
from .skills import catalogue, load_skills
from .tools import GENERAL
from .workspace import WorkspaceError, parse_command, path_arguments, safe_relative

EXECUTOR_OVERHEAD_TOKENS = 700  # system prompt, tool schemas and skill catalogue

# Fields each kind of check cannot do without.
REQUIRED = {
    "file_exists": ("path",),
    "file_contains": ("path", "text"),
    "report_valid": ("path",),
    "command_succeeds": ("command",),
}


class Scoped(StrictModel):
    assessment: ScopeAssessment
    usages: list[Usage]

    model_config = {"arbitrary_types_allowed": True}


def mission_brief(mission: Mission) -> str:
    parts = [f"Mission:\n{mission.text}"]
    if mission.exchanges:
        lines = [f"- {e.question} -> {e.answer}" for e in mission.exchanges]
        parts.append("Clarifications:\n" + "\n".join(lines))
    return "\n\n".join(parts)


def with_context(text: str, context: str) -> str:
    text += "\nUse the mission’s language for all human-readable text. Keep schema keys unchanged."
    return f"{text}\n\n{context}" if context else text


async def assess_scope(
    llm: LLM,
    mission: Mission,
    context: str = "",
    on_retry: Callable[[str], None] | None = None,
) -> tuple[ScopeAssessment, list[Usage]]:
    messages = [
        ChatMessage(role="system", content=with_context(load_skills()["scope"].body, context)),
        ChatMessage(role="user", content=mission_brief(mission)),
    ]
    return await structured(
        llm, messages, ScopeAssessment, effort=mission.effort, on_retry=on_retry
    )


def criterion_from(draft: CriterionDraft, number: int, allowed: frozenset[str]) -> Criterion:
    cid, text = f"c{number}", draft.description
    if any(not getattr(draft, field).strip() for field in REQUIRED.get(draft.kind, ())):
        # A small model often describes a check well and forgets one of its keys. Keep it as a
        # judged item, which the executor tests by itself, instead of rejecting the whole plan.
        return Judged(id=cid, description=text, path=draft.path)

    def safe(path: str) -> str:
        try:
            return safe_relative(path)
        except WorkspaceError as error:  # a plan error to send back to the model, not a crash
            raise ValueError(f"Criterion {draft.description!r}: {error}") from None

    if draft.kind == "file_exists":
        return FileExists(id=cid, description=text, path=safe(draft.path))
    if draft.kind == "file_contains":
        return FileContains(id=cid, description=text, path=safe(draft.path), text=draft.text)
    if draft.kind == "report_valid":
        return ReportValid(id=cid, description=text, path=safe(draft.path))
    if draft.kind == "command_succeeds":
        try:
            for part in path_arguments(parse_command(draft.command, allowed)):
                safe_relative(part)
        except WorkspaceError as error:
            raise ValueError(f"Criterion {draft.description!r}: {error}") from None
        return CommandSucceeds(id=cid, description=text, command=draft.command)
    return Judged(id=cid, description=text, path=draft.path)


def requested_files(mission: Mission) -> list[str]:
    """File names the person wrote in the request or in their answers, in order, once each.
    These are the only checks the harness invents: the person's own words, not a paraphrase."""
    texts = [mission.text, *(e.answer for e in mission.exchanges)]
    names: list[str] = []
    for text in texts:
        for word in text.split():
            name = file_name(word)
            if name and name not in names:
                names.append(name)
    return names


def build_plan(
    draft: PlanDraft,
    mission: Mission,
    settings: Settings,
    calibration: Calibration,
    context: str = "",
) -> Plan:
    allowed = frozenset(settings.allowed_commands)
    tasks = [Task(id=i, **t.model_dump()) for i, t in enumerate(draft.tasks, start=1)]
    criteria: list[Criterion] = []
    for name in requested_files(mission):
        try:
            criteria.append(
                FileExists(
                    id=f"c{len(criteria) + 1}",
                    description=f"{name} was created",
                    path=safe_relative(name),
                )
            )
        except WorkspaceError:
            continue  # an unsafe path the person typed is not something to demand
    for extra in draft.extra_criteria:
        criteria.append(criterion_from(extra, len(criteria) + 1, allowed))
    entry = entry_contract(draft.entry_point, criteria)
    base = (
        EXECUTOR_OVERHEAD_TOKENS
        + rough_tokens(context)
        + rough_tokens(
            json.dumps([t.model_dump() for t in tasks] + [c.model_dump() for c in criteria])
        )
    )
    estimates = estimate(tasks, base, calibration)
    return Plan(
        entry_point=entry,
        goal=draft.goal,
        assumptions=mission.assumptions,
        tasks=tasks,
        criteria=criteria,
        estimates=estimates,
    )


async def make_plan(
    llm: LLM,
    mission: Mission,
    settings: Settings,
    calibration: Calibration,
    context: str = "",
    on_retry: Callable[[str], None] | None = None,
) -> tuple[Plan, list[Usage]]:
    tool_names = ", ".join(str(s["function"]["name"]) for s in GENERAL)  # type: ignore[index]
    system = (
        load_skills()["plan"].body
        + f"\n\nThe executor has these tools: {tool_names}, and read-only issue tools"
        + " (list_issues, get_issue) when a snapshot is configured. Skills it can load:\n"
        + catalogue()
    )
    system = with_context(system, context)
    user = mission_brief(mission) + f"\n\nScope: {mission.scope_summary}"
    if mission.assumptions:
        user += "\nAssumptions:\n" + "\n".join(f"- {a}" for a in mission.assumptions)
    if mission.revision_notes:
        user += "\n\nThe person asked for changes to the previous plan:\n"
        user += "\n".join(f"- {note}" for note in mission.revision_notes)
    messages = [
        ChatMessage(role="system", content=system),
        ChatMessage(role="user", content=user),
    ]
    built: list[Plan] = []

    def check(draft: PlanDraft) -> None:
        built.clear()
        built.append(build_plan(draft, mission, settings, calibration, context))

    _, usages = await structured(
        llm, messages, PlanDraft, effort=mission.effort, check=check, on_retry=on_retry
    )
    return built[0], usages


def exchanges_from(mission: Mission, answers: dict[str, str | list[str]]) -> list[Exchange]:
    """What the person said, word for word. A multi-select answer reads as one line."""
    by_id = {q.id: q for q in mission.questions}
    return [
        Exchange(
            question=by_id[qid].text, answer=text if isinstance(text, str) else "; ".join(text)
        )
        for qid, text in answers.items()
    ]
