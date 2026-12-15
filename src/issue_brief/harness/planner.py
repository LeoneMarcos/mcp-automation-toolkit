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
)
from .skills import catalogue, load_skills
from .tools import GENERAL
from .workspace import WorkspaceError, parse_command, path_arguments, safe_relative

EXECUTOR_OVERHEAD_TOKENS = 700  # system prompt, tool schemas and skill catalogue

# What a small model needs to see to fix a criterion that lacks a field (sent back as feedback).
FIELD_EXAMPLES = {
    "path": '{"kind": "file_exists", "path": "index.html", "description": "index.html exists"}',
    "text": '{"kind": "file_contains", "path": "index.html", "text": "hero", "description": "x"}',
    "command": '{"kind": "command_succeeds", "command": "python main.py", "description": "x"}',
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

    def need(value: str, label: str) -> str:
        if not value.strip():
            raise ValueError(
                f'Criterion {draft.description!r} ({draft.kind}) needs the field "{label}"'
                f" (its own key, not only the description). Example: {FIELD_EXAMPLES[label]}"
            )
        return value

    if draft.kind == "file_exists":
        return FileExists(id=cid, description=text, path=safe_relative(need(draft.path, "path")))
    if draft.kind == "file_contains":
        return FileContains(
            id=cid,
            description=text,
            path=safe_relative(need(draft.path, "path")),
            text=need(draft.text, "text"),
        )
    if draft.kind == "report_valid":
        return ReportValid(id=cid, description=text, path=safe_relative(need(draft.path, "path")))
    if draft.kind == "command_succeeds":
        command = need(draft.command, "command")
        try:
            for part in path_arguments(parse_command(command, allowed)):
                safe_relative(part)
        except WorkspaceError as error:
            raise ValueError(f"Criterion {draft.description!r}: {error}") from None
        return CommandSucceeds(id=cid, description=text, command=command)
    return Judged(id=cid, description=text, path=draft.path)


def build_plan(
    draft: PlanDraft,
    mission: Mission,
    settings: Settings,
    calibration: Calibration,
    context: str = "",
) -> Plan:
    allowed = frozenset(settings.allowed_commands)
    tasks = [Task(id=i, **t.model_dump()) for i, t in enumerate(draft.tasks, start=1)]
    criteria = [criterion_from(c, i, allowed) for i, c in enumerate(draft.criteria, start=1)]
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
