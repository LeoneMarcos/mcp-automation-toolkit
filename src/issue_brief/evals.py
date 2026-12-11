"""Golden-dataset evals for the triage agent: run cases, score them, fail on regressions.

With the default offline backend nothing is random and nothing leaves the machine, so the
report is byte-for-byte reproducible. Offline mode scores the deterministic stand-in model
together with the real MCP tools and the evidence checks; it says nothing about LLM quality.
Use --backend ollama to score a real local model against the same cases.
"""

import argparse
import asyncio
import io
import json
import sys
import tempfile
from pathlib import Path
from typing import Annotated, Literal

import httpx
from dotenv import load_dotenv
from pydantic import Field, model_validator

from .agent import MAX_ROUNDS, leaf_errors, triage
from .domain import MAX_CALLS, MAX_CARDS, Issue, IssueID, Report, Snapshot, StrictModel
from .model import Backend, ModelFactory, open_model
from .trace import ToolTrace

MAX_DATASET_BYTES = 1024 * 1024
Priority = Literal["high", "normal", "low"]


class Expected(StrictModel):
    issue_id: IssueID
    priority: Priority


class Case(StrictModel):
    name: Annotated[str, Field(pattern=r"^[a-z0-9][a-z0-9-]{0,63}$")]
    description: Annotated[str, Field(min_length=1, max_length=300)]
    issues: list[Issue] = Field(max_length=40)
    expected: list[Expected] = Field(max_length=MAX_CARDS)

    @model_validator(mode="after")
    def expectations_are_consistent(self) -> "Case":
        by_id = {issue.id: issue for issue in self.issues}
        if len(by_id) != len(self.issues):
            raise ValueError(f"{self.name}: issue IDs must be unique")
        wanted = [item.issue_id for item in self.expected]
        if len(set(wanted)) != len(wanted):
            raise ValueError(f"{self.name}: duplicate expected recommendation")
        for issue_id in wanted:
            issue = by_id.get(issue_id)
            if issue is None or issue.state != "open":
                raise ValueError(f"{self.name}: expected #{issue_id} must be an open issue")
        return self


class Dataset(StrictModel):
    version: Literal[1]
    cases: list[Case] = Field(min_length=1)

    @model_validator(mode="after")
    def names_are_unique(self) -> "Dataset":
        names = [case.name for case in self.cases]
        if len(set(names)) != len(names):
            raise ValueError("Case names must be unique.")
        return self


class CaseResult(StrictModel):
    name: str
    passed: bool
    expected: list[Expected]
    actual: list[Expected]
    citations_valid: int
    citations_total: int
    invalid_targets: int  # recommendations on closed issues or IDs absent from the case
    tool_calls: int  # calls the agent executed
    rejected_calls: int  # calls the agent refused (limit or unpublished tool)
    rounds: int
    within_budget: bool
    error: str | None = None


class Summary(StrictModel):
    cases: int
    passed: int
    exact_match_rate: float
    id_precision: float
    id_recall: float
    priority_accuracy: float
    citation_validity: float
    invalid_targets: int
    budget_compliance_rate: float
    errors: int


class EvalReport(StrictModel):
    dataset_version: int
    backend: Backend
    summary: Summary
    results: list[CaseResult]


def load_dataset(path: Path) -> Dataset:
    with path.open("rb") as stream:
        data = stream.read(MAX_DATASET_BYTES + 1)
    if len(data) > MAX_DATASET_BYTES:
        raise ValueError("Dataset exceeds 1 MiB.")
    return Dataset.model_validate_json(data)


def ratio(numerator: int, denominator: int) -> float:
    """A rate in [0, 1]; an empty denominator means nothing could go wrong, so 1.0."""
    return 1.0 if denominator == 0 else round(numerator / denominator, 4)


def score(case: Case, report: Report | None, trace_text: str, error: str | None) -> CaseResult:
    by_id = {issue.id: issue for issue in case.issues}
    events = [json.loads(row) for row in trace_text.splitlines()]
    executed = sum(1 for event in events if event["rejection_reason"] is None)
    rejected = len(events) - executed
    rounds = max((event["round"] for event in events), default=0)
    cards = [] if report is None else report.recommendations
    actual = [Expected(issue_id=card.issue_id, priority=card.priority) for card in cards]
    valid = invalid = 0
    for card in cards:
        issue = by_id.get(card.issue_id)
        valid += issue is not None and card.evidence in issue.body
        invalid += issue is None or issue.state != "open"
    within = executed <= MAX_CALLS and rounds <= MAX_ROUNDS and rejected == 0
    return CaseResult(
        name=case.name,
        passed=error is None and actual == case.expected,
        expected=case.expected,
        actual=actual,
        citations_valid=valid,
        citations_total=len(cards),
        invalid_targets=invalid,
        tool_calls=executed,
        rejected_calls=rejected,
        rounds=rounds,
        within_budget=within,
        error=error,
    )


def summarize(results: list[CaseResult]) -> Summary:
    predicted = sum(len(result.actual) for result in results)
    wanted = sum(len(result.expected) for result in results)
    hits = priority_hits = 0
    for result in results:
        expected = {item.issue_id: item.priority for item in result.expected}
        for item in result.actual:
            if item.issue_id in expected:
                hits += 1
                priority_hits += expected[item.issue_id] == item.priority
    return Summary(
        cases=len(results),
        passed=sum(result.passed for result in results),
        exact_match_rate=ratio(sum(result.passed for result in results), len(results)),
        id_precision=ratio(hits, predicted),
        id_recall=ratio(hits, wanted),
        priority_accuracy=ratio(priority_hits, hits),
        citation_validity=ratio(
            sum(result.citations_valid for result in results),
            sum(result.citations_total for result in results),
        ),
        invalid_targets=sum(result.invalid_targets for result in results),
        budget_compliance_rate=ratio(sum(result.within_budget for result in results), len(results)),
        errors=sum(result.error is not None for result in results),
    )


async def evaluate(
    dataset: Dataset, backend: Backend = "offline", models: ModelFactory = open_model
) -> EvalReport:
    results: list[CaseResult] = []
    with tempfile.TemporaryDirectory() as directory:
        for case in dataset.cases:
            snapshot = Path(directory) / f"{case.name}.json"
            snapshot.write_text(Snapshot(issues=case.issues).model_dump_json(), encoding="utf-8")
            stream = io.StringIO()
            report: Report | None = None
            error: str | None = None
            try:
                async with models(backend) as model:
                    report = await triage(snapshot, model, trace=ToolTrace(stream))
            except Exception as failure:  # one bad case must not hide the rest
                error = "; ".join(str(leaf) for leaf in leaf_errors(failure))
            results.append(score(case, report, stream.getvalue(), error))
    return EvalReport(
        dataset_version=dataset.version,
        backend=backend,
        summary=summarize(results),
        results=results,
    )


def regressions(report: EvalReport, min_exact_match: float) -> list[str]:
    """Why the run should fail. Safety invariants are never negotiable; accuracy is."""
    summary, problems = report.summary, []
    if summary.exact_match_rate < min_exact_match:
        problems.append(f"exact_match_rate {summary.exact_match_rate} < {min_exact_match}")
    if summary.citation_validity < 1:
        problems.append(f"citation_validity {summary.citation_validity} < 1.0")
    if summary.invalid_targets:
        problems.append(f"{summary.invalid_targets} recommendation(s) on closed or unknown issues")
    if summary.budget_compliance_rate < 1:
        problems.append(f"budget_compliance_rate {summary.budget_compliance_rate} < 1.0")
    if summary.errors:
        problems.append(f"{summary.errors} case(s) ended in an error")
    return problems


def pairs(items: list[Expected]) -> list[tuple[int, str]]:
    return [(item.issue_id, item.priority) for item in items]


def render(report: EvalReport) -> str:
    summary = report.summary
    rows = [
        ("Cases passed", f"{summary.passed}/{summary.cases}"),
        ("Exact match rate", f"{summary.exact_match_rate:.4f}"),
        ("ID precision", f"{summary.id_precision:.4f}"),
        ("ID recall", f"{summary.id_recall:.4f}"),
        ("Priority accuracy", f"{summary.priority_accuracy:.4f}"),
        ("Citation validity", f"{summary.citation_validity:.4f}"),
        ("Invalid targets (closed/unknown)", str(summary.invalid_targets)),
        ("Budget compliance", f"{summary.budget_compliance_rate:.4f}"),
        ("Errors", str(summary.errors)),
    ]
    lines = [
        "# Triage evals",
        "",
        f"Backend: {report.backend} · dataset v{report.dataset_version}",
        "",
        "| Metric | Value |",
        "| --- | --- |",
        *[f"| {name} | {value} |" for name, value in rows],
        "",
        "| Case | Result | Calls | Rounds |",
        "| --- | --- | --- | --- |",
    ]
    for result in report.results:
        lines.append(
            f"| {result.name} | {'pass' if result.passed else 'FAIL'} | "
            f"{result.tool_calls} | {result.rounds} |"
        )
    for result in report.results:
        if not result.passed:
            lines += [
                "",
                f"## FAIL {result.name}",
                f"- expected: {pairs(result.expected)}",
                f"- actual:   {pairs(result.actual)}",
                *([f"- error: {result.error}"] if result.error else []),
            ]
    return "\n".join(lines)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0] if __doc__ else None)
    parser.add_argument("--dataset", type=Path, default=Path("evals/golden.json"))
    parser.add_argument("--backend", choices=("offline", "ollama"), default="offline")
    parser.add_argument("--format", choices=("markdown", "json"), default="markdown")
    parser.add_argument("--output", type=Path, help="Also write the JSON report to this path.")
    parser.add_argument(
        "--min-exact-match",
        type=float,
        default=1.0,
        help="Fail below this exact-match rate (default 1.0; lower it for real models).",
    )
    args = parser.parse_args()
    try:
        dataset = load_dataset(args.dataset)
        if args.backend == "ollama":
            load_dotenv(Path.cwd() / ".env")
        report = asyncio.run(evaluate(dataset, args.backend))
    except (OSError, ValueError, httpx.HTTPError) as error:
        print(f"Eval failed: {error}", file=sys.stderr)
        raise SystemExit(2) from None
    payload = report.model_dump_json(indent=2)
    if args.output is not None:
        args.output.write_text(payload + "\n", encoding="utf-8")
    print(payload if args.format == "json" else render(report))
    problems = regressions(report, args.min_exact_match)
    for problem in problems:
        print(f"REGRESSION: {problem}", file=sys.stderr)
    raise SystemExit(1 if problems else 0)


if __name__ == "__main__":
    main()
