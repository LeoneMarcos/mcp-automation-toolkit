"""Bounded input, report schema, and evidence validation."""

from pathlib import Path
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field

MAX_FILE_BYTES = 256 * 1024
MAX_CARDS = 3
MAX_CALLS = 10


class StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


IssueID = Annotated[int, Field(gt=0, strict=True)]
Short = Annotated[str, Field(min_length=1, max_length=160)]
Evidence = Annotated[str, Field(min_length=5, max_length=180)]
Label = Annotated[str, Field(min_length=1, max_length=40)]


class Issue(StrictModel):
    id: IssueID
    title: Short
    body: str = Field(min_length=1, max_length=4000)
    labels: list[Label] = Field(default_factory=list, max_length=10)
    state: Literal["open", "closed"] = "open"


class Snapshot(StrictModel):
    issues: list[Issue] = Field(max_length=40)


class Card(StrictModel):
    issue_id: IssueID
    priority: Literal["high", "normal", "low"]
    summary: Short
    evidence: Evidence
    next_step: Short


class Report(StrictModel):
    recommendations: list[Card] = Field(max_length=MAX_CARDS)


def load_snapshot(path: Path) -> dict[int, Issue]:
    with path.open("rb") as stream:
        data = stream.read(MAX_FILE_BYTES + 1)
    if len(data) > MAX_FILE_BYTES:
        raise ValueError("Snapshot exceeds 256 KiB.")
    issues = Snapshot.model_validate_json(data).issues
    indexed = {issue.id: issue for issue in issues}
    if len(indexed) != len(issues):
        raise ValueError("Issue IDs must be unique.")
    return indexed


def check_report(report: Report, inspected: dict[int, Issue]) -> Report:
    ids = set()
    for card in report.recommendations:
        issue = inspected.get(card.issue_id)
        if issue is None or issue.state != "open":
            raise ValueError(
                f"Recommendation references an unread or closed issue: #{card.issue_id}"
            )
        if card.issue_id in ids:
            raise ValueError(f"Duplicate recommendation: #{card.issue_id}")
        if card.evidence not in issue.body:
            raise ValueError(
                f"Evidence for #{card.issue_id} does not appear verbatim in its issue."
            )
        ids.add(card.issue_id)
    return report
