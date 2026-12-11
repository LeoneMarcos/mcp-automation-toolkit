import asyncio
import json
import subprocess
import sys
from collections.abc import AsyncIterator, Sequence
from contextlib import asynccontextmanager
from pathlib import Path

import pytest
from pydantic import ValidationError

from issue_brief.domain import Report
from issue_brief.evals import (
    Case,
    CaseResult,
    Dataset,
    Expected,
    evaluate,
    load_dataset,
    regressions,
    summarize,
)
from issue_brief.model import (
    Backend,
    ChatModel,
    Function,
    Message,
    OfflineModel,
    ToolCall,
)

GOLDEN = Path(__file__).resolve().parents[1] / "evals" / "golden.json"


def subset(count: int) -> Dataset:
    dataset = load_dataset(GOLDEN)
    return Dataset(version=1, cases=dataset.cases[:count])


def factory(model: ChatModel):  # type: ignore[no-untyped-def]
    @asynccontextmanager
    async def open_(backend: Backend) -> AsyncIterator[ChatModel]:
        yield model

    return open_


class Inverted:
    """Offline behavior with every priority flipped: right issues, wrong priorities."""

    async def next(
        self, messages: Sequence[Message], tools: list[dict[str, object]], *, final: bool
    ) -> Message:
        reply = await OfflineModel().next(messages, tools, final=final)
        if final:
            flip = {"high": "low", "low": "high", "normal": "normal"}
            report = Report.model_validate_json(reply.content)
            for card in report.recommendations:
                card.priority = flip[card.priority]  # type: ignore[assignment]
            return Message(role="assistant", content=report.model_dump_json())
        return reply


class Fabricator:
    """Recommends an issue it never read."""

    async def next(
        self, messages: Sequence[Message], tools: list[dict[str, object]], *, final: bool
    ) -> Message:
        card = {
            "issue_id": 12,
            "priority": "high",
            "summary": "s",
            "evidence": "never read it",
            "next_step": "n",
        }
        content = json.dumps({"recommendations": [card]})
        return Message(role="assistant", content=content if final else "")


class Greedy:
    """Asks for twelve tool calls in a single round."""

    async def next(
        self, messages: Sequence[Message], tools: list[dict[str, object]], *, final: bool
    ) -> Message:
        if final:
            return Message(role="assistant", content='{"recommendations":[]}')
        calls = [ToolCall(function=Function(name="list_issues", arguments={})) for _ in range(12)]
        return Message(role="assistant", tool_calls=calls if len(messages) <= 2 else [])


def test_golden_dataset_is_valid_and_covers_the_hard_cases() -> None:
    dataset = load_dataset(GOLDEN)
    names = {case.name for case in dataset.cases}
    assert len(dataset.cases) >= 12
    assert {"empty-backlog", "closed-blocker-is-skipped", "prompt-injection-in-body"} <= names
    assert any(len(case.issues) > 20 for case in dataset.cases)


def test_dataset_rejects_inconsistent_expectations() -> None:
    issue = {"id": 1, "title": "t", "body": "closed one", "state": "closed"}
    bad = {"name": "bad", "description": "d", "issues": [issue]}
    with pytest.raises(ValidationError, match="open issue"):
        Case.model_validate({**bad, "expected": [{"issue_id": 1, "priority": "low"}]})
    with pytest.raises(ValidationError, match="open issue"):
        Case.model_validate({**bad, "expected": [{"issue_id": 9, "priority": "low"}]})
    case = Case.model_validate({**bad, "expected": []})
    with pytest.raises(ValidationError, match="unique"):
        Dataset(version=1, cases=[case, case])


def test_offline_evals_pass_on_the_full_golden_set() -> None:
    report = asyncio.run(evaluate(load_dataset(GOLDEN)))
    summary = report.summary
    assert summary.cases == summary.passed >= 12
    assert (summary.exact_match_rate, summary.id_precision, summary.id_recall) == (1, 1, 1)
    assert (summary.priority_accuracy, summary.citation_validity) == (1, 1)
    assert (summary.invalid_targets, summary.errors, summary.budget_compliance_rate) == (0, 0, 1)
    assert regressions(report, 1.0) == []
    heaviest = max(result.tool_calls for result in report.results)
    assert heaviest <= 10 and max(result.rounds for result in report.results) <= 4


def test_offline_report_is_reproducible() -> None:
    first = asyncio.run(evaluate(subset(4))).model_dump_json()
    second = asyncio.run(evaluate(subset(4))).model_dump_json()
    assert first == second


def test_wrong_priorities_are_caught() -> None:
    report = asyncio.run(evaluate(subset(1), models=factory(Inverted())))
    assert report.summary.exact_match_rate == 0
    assert report.summary.id_recall == 1 and report.summary.priority_accuracy < 1
    assert any("exact_match_rate" in problem for problem in regressions(report, 1.0))


def test_fabricated_recommendations_are_recorded_as_errors() -> None:
    report = asyncio.run(evaluate(subset(2), models=factory(Fabricator())))
    failed = [result for result in report.results if result.error]
    assert failed and "unread" in (failed[0].error or "")
    assert report.summary.errors == len(failed)
    assert any("error" in problem for problem in regressions(report, 0))


def test_exceeding_the_tool_budget_is_flagged_and_still_capped() -> None:
    report = asyncio.run(evaluate(subset(1), models=factory(Greedy())))
    result = report.results[0]
    assert result.tool_calls == 10  # the agent executed no more than MAX_CALLS
    assert result.rejected_calls == 2
    assert not result.within_budget
    assert any("budget" in problem for problem in regressions(report, 0))


def test_metric_arithmetic() -> None:
    def result(name: str, expected: list[tuple[int, str]], actual: list[tuple[int, str]]):  # type: ignore[no-untyped-def]
        def pairs(items: list[tuple[int, str]]) -> list[Expected]:
            return [Expected(issue_id=i, priority=p) for i, p in items]  # type: ignore[arg-type]

        return CaseResult(
            name=name, passed=expected == actual, expected=pairs(expected), actual=pairs(actual),
            citations_valid=len(actual), citations_total=len(actual), invalid_targets=0,
            tool_calls=1, rejected_calls=0, rounds=1, within_budget=True,
        )  # fmt: skip

    summary = summarize(
        [
            result("a", [(1, "high"), (2, "low")], [(1, "high"), (3, "low")]),
            result("b", [(4, "normal")], [(4, "high")]),
        ]
    )
    assert summary.exact_match_rate == 0
    assert summary.id_precision == round(2 / 3, 4)  # 1 and 4 are hits out of 3 predicted
    assert summary.id_recall == round(2 / 3, 4)  # 1 and 4 are hits out of 3 expected
    assert summary.priority_accuracy == 0.5  # #1 right, #4 wrong priority


def test_cli_exit_codes(tmp_path: Path) -> None:
    def run(dataset: Path, *extra: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [sys.executable, "-m", "issue_brief.evals", "--dataset", str(dataset), *extra],
            capture_output=True,
            text=True,
            check=False,
            timeout=60,
        )

    raw = json.loads(GOLDEN.read_text(encoding="utf-8"))
    raw["cases"] = raw["cases"][:1]
    good = tmp_path / "good.json"
    good.write_text(json.dumps(raw), encoding="utf-8")
    output = tmp_path / "report.json"
    ok = run(good, "--format", "json", "--output", str(output))
    assert ok.returncode == 0, ok.stderr
    assert json.loads(output.read_text(encoding="utf-8")) == json.loads(ok.stdout)

    raw["cases"][0]["expected"].reverse()  # now the golden set disagrees with the agent
    bad = tmp_path / "bad.json"
    bad.write_text(json.dumps(raw), encoding="utf-8")
    failed = run(bad)
    assert failed.returncode == 1
    assert (
        "REGRESSION: exact_match_rate" in failed.stderr and "FAIL example-snapshot" in failed.stdout
    )
    assert run(bad, "--min-exact-match", "0").returncode == 0

    missing = run(tmp_path / "nope.json")
    assert missing.returncode == 2 and "Eval failed" in missing.stderr
