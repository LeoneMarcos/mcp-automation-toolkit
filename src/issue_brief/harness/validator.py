"""Phase 4, mechanical gates: checks whose feedback is exact and literal.

Files exist, contain a text, a report parses and keeps the evidence rules, a command exits 0.
A failure returns the literal diagnosis (file, line, error), never an abstract judgement.
Judged criteria are not graded here or anywhere else: they are the checklist that guides the
executor's own self-test (selftest.py), and its conclusion counts.
"""

from pydantic import ValidationError

from ..domain import Issue, Report, check_report
from .models import (
    CommandSucceeds,
    Criterion,
    CriterionResult,
    FileContains,
    FileExists,
    Judged,
    Plan,
    ReportValid,
    ValidationResult,
)
from .workspace import Workspace, WorkspaceError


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


def checklist(plan: Plan) -> list[str]:
    """The plan's judged criteria, as the self-test checklist."""
    return [f"[{c.id}] {c.description}" for c in plan.criteria if isinstance(c, Judged)]


async def validate(
    plan: Plan, workspace: Workspace, inspected: dict[int, Issue], attempt: int
) -> ValidationResult:
    """Only the mechanical criteria are gates. Judged ones go to the self-test checklist."""
    ordered = [
        await check_mechanical(c, workspace, inspected)
        for c in plan.criteria
        if not isinstance(c, Judged)
    ]
    return ValidationResult(attempt=attempt, passed=all(r.passed for r in ordered), results=ordered)
