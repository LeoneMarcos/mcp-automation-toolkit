"""Phase 4: one validation gate, run once on finished work against the plan's criteria."""

from pydantic import ValidationError

from ..domain import Issue, Report, check_report
from .config import Effort
from .llm import LLM, BackendError, ChatMessage, structured
from .models import (
    CommandSucceeds,
    Criterion,
    CriterionResult,
    FileContains,
    FileExists,
    Judged,
    JudgeVerdicts,
    Plan,
    ReportValid,
    ValidationResult,
)
from .workspace import Workspace, WorkspaceError

JUDGE_FILE_CHARS = 3_000
JUDGE_TOTAL_CHARS = 12_000


def result(c: Criterion, passed: bool, detail: str) -> CriterionResult:
    return CriterionResult(
        id=c.id, kind=c.kind, description=c.description, passed=passed, detail=detail
    )


async def check_mechanical(
    c: FileExists | FileContains | ReportValid | CommandSucceeds,
    workspace: Workspace,
    inspected: dict[int, Issue],
) -> CriterionResult:
    try:
        if isinstance(c, FileExists):
            ok = workspace.resolve(c.path).is_file()
            return result(c, ok, "found" if ok else f"{c.path} was not created")
        if isinstance(c, FileContains):
            found = c.text in workspace.read(c.path)
            return result(c, found, "found" if found else f"{c.path} does not contain {c.text!r}")
        if isinstance(c, ReportValid):
            report = Report.model_validate_json(workspace.read(c.path))
            check_report(report, inspected)  # the repo's existing evidence rules
            return result(c, True, f"{len(report.recommendations)} recommendation(s) verified")
        code, output = await workspace.run(c.command)
        tail = output.strip()[-400:]
        return result(c, code == 0, "exit code 0" if code == 0 else f"exit code {code}: {tail}")
    except WorkspaceError as error:
        return result(c, False, str(error)).model_copy(
            update={"unverified": str(error).startswith("Command not found on this machine:")}
        )
    except ValidationError as error:
        first = error.errors()[0]
        where = ".".join(str(p) for p in first["loc"]) or "report"
        return result(c, False, f"invalid report at {where}: {first['msg']}")
    except ValueError as error:
        return result(c, False, str(error)[:300])


async def judge(
    criteria: list[Judged], workspace: Workspace, llm: LLM, effort: Effort, entry: str = ""
) -> list[CriterionResult]:
    files, budget = [], JUDGE_TOTAL_CHARS
    paths = workspace.files_under(workspace.root)
    preferred = {c.path for c in criteria} | {entry}
    paths.sort(key=lambda p: p.relative_to(workspace.root).as_posix() not in preferred)
    for path in paths:
        rel = path.relative_to(workspace.root).as_posix()
        text = workspace.read(rel)
        # Startup and input handling often live at the end of the launcher.
        limit = min(budget, JUDGE_FILE_CHARS * (2 if rel == entry else 1))
        if len(text) > limit:
            text = (
                text[: limit // 2] + "\n[…]\n" + text[-(limit // 2) :]
                if limit > 10
                else text[:limit]
            )
        budget -= len(text)
        files.append(f"--- {rel}\n{text}")
        if budget <= 0:
            break
    wanted = "\n".join(f"[{c.id}] {c.description}" for c in criteria)
    prompt = (
        "Judge each criterion against the files of a finished piece of work. A criterion passes "
        "only if the files show it is met; give a reason in each criterion’s language.\n\n"
        f"{wanted}\n\nFiles:\n" + "\n".join(files)
    )
    try:
        verdicts, _ = await structured(
            llm, [ChatMessage(role="user", content=prompt)], JudgeVerdicts, effort=effort
        )
    except BackendError as error:
        return [
            result(c, False, f"could not be judged: {error}").model_copy(
                update={"unverified": True}
            )
            for c in criteria
        ]
    by_id = {v.id: v for v in verdicts.verdicts}
    return [
        result(c, by_id[c.id].passed, by_id[c.id].reason)
        if c.id in by_id
        else result(c, False, "the judge gave no verdict")
        for c in criteria
    ]


async def validate(
    plan: Plan,
    workspace: Workspace,
    inspected: dict[int, Issue],
    llm: LLM,
    effort: Effort,
    attempt: int,
) -> ValidationResult:
    results: dict[str, CriterionResult] = {}
    judged = [c for c in plan.criteria if isinstance(c, Judged)]
    for c in plan.criteria:
        if not isinstance(c, Judged):
            results[c.id] = await check_mechanical(c, workspace, inspected)
    if judged:
        results.update(
            {r.id: r for r in await judge(judged, workspace, llm, effort, plan.entry_point)}
        )
    ordered = [results[c.id] for c in plan.criteria]
    return ValidationResult(attempt=attempt, passed=all(r.passed for r in ordered), results=ordered)
