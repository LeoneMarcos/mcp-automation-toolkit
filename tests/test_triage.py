import asyncio
import json
import subprocess
import sys
from pathlib import Path

import httpx
import pytest

from issue_brief.agent import triage
from issue_brief.domain import Issue, Report, check_report, load_snapshot
from issue_brief.model import OllamaModel

EXAMPLE = Path(__file__).resolve().parents[1] / "examples" / "issues.json"


def cli(path: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-m", "issue_brief.cli", str(path), "--format", "json"],
        check=False,
        capture_output=True,
        text=True,
        timeout=20,
    )


def test_offline_cli_runs_the_real_mcp_subprocess() -> None:
    result = cli(EXAMPLE)
    assert result.returncode == 0, result.stderr
    cards = Report.model_validate_json(result.stdout).recommendations
    assert [(card.issue_id, card.priority) for card in cards] == [
        (12, "high"),
        (17, "normal"),
        (22, "low"),
    ]


def test_empty_snapshot(tmp_path: Path) -> None:
    path = tmp_path / "empty.json"
    path.write_text('{"issues":[]}', encoding="utf-8")
    result = cli(path)
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout) == {"recommendations": []}


def test_duplicate_ids_are_rejected(tmp_path: Path) -> None:
    path = tmp_path / "duplicate.json"
    issue = {"id": 1, "title": "Same", "body": "Repeated"}
    path.write_text(json.dumps({"issues": [issue, issue]}), encoding="utf-8")
    with pytest.raises(ValueError, match="unique"):
        load_snapshot(path)


def test_oversized_snapshot_is_rejected(tmp_path: Path) -> None:
    path = tmp_path / "oversized.json"
    path.write_bytes(b"x" * (256 * 1024 + 1))
    with pytest.raises(ValueError, match="256"):
        load_snapshot(path)


def report_dict(issue_id: int = 12, evidence: str = "zero events") -> dict:
    return {
        "recommendations": [
            {
                "issue_id": issue_id,
                "priority": "high",
                "summary": "Export fails on empty input",
                "evidence": evidence,
                "next_step": "Add a regression test.",
            }
        ]
    }


@pytest.mark.parametrize(
    ("issue_id", "evidence", "pattern"),
    [(44, "fixed", "unread or closed"), (55, "missing", "unread"), (12, "invented", "verbatim")],
)
def test_evidence_gate(issue_id: int, evidence: str, pattern: str) -> None:
    report = Report.model_validate(report_dict(issue_id, evidence))
    inspected = load_snapshot(EXAMPLE)
    with pytest.raises(ValueError, match=pattern):
        check_report(report, inspected)


def test_duplicate_recommendation_is_rejected() -> None:
    payload = report_dict()
    payload["recommendations"] *= 2
    with pytest.raises(ValueError, match="Duplicate recommendation"):
        check_report(Report.model_validate(payload), load_snapshot(EXAMPLE))


def test_ollama_protocol_with_real_mcp_and_stubbed_model() -> None:
    requests: list[dict] = []

    def endpoint(request: httpx.Request) -> httpx.Response:
        assert request.url == "http://127.0.0.1:11434/api/chat"
        payload = json.loads(request.content)
        requests.append(payload)
        if "format" in payload:
            tool_messages = [item for item in payload["messages"] if item["role"] == "tool"]
            issue = Issue.model_validate_json(tool_messages[-1]["content"])
            assert issue.id == 12
            assert tool_messages[-1]["tool_name"] == "get_issue"
            message = {"role": "assistant", "content": json.dumps(report_dict())}
        else:
            definitions = {t["function"]["name"] for t in payload["tools"]}
            assert definitions == {"get_issue", "list_issues"}
            histories = [item for item in payload["messages"] if item["role"] == "tool"]
            calls = {
                0: [{"function": {"name": "list_issues", "arguments": {"state": "open"}}}],
                1: [{"function": {"name": "get_issue", "arguments": {"issue_id": 12}}}],
            }
            message = {
                "role": "assistant",
                "content": "" if len(histories) < 2 else "Ready",
                "tool_calls": calls.get(len(histories), []),
            }
        return httpx.Response(200, json={"message": message})

    async def run() -> Report:
        async with httpx.AsyncClient(transport=httpx.MockTransport(endpoint)) as client:
            return await triage(
                EXAMPLE, OllamaModel(client, "http://127.0.0.1:11434", "local-test")
            )

    assert asyncio.run(run()).recommendations[0].issue_id == 12
    assert len(requests) == 4


def test_ollama_rejects_remote_endpoint() -> None:
    with pytest.raises(ValueError, match="loopback"):
        OllamaModel(httpx.AsyncClient(trust_env=False), "https://example.com", "local-test")


def test_model_cannot_call_other_tools() -> None:
    async def run() -> None:
        def endpoint(request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                200,
                json={
                    "message": {
                        "role": "assistant",
                        "tool_calls": [
                            {"function": {"name": "delete_issue", "arguments": {"issue_id": 12}}}
                        ],
                    }
                },
            )

        async with httpx.AsyncClient(transport=httpx.MockTransport(endpoint)) as client:
            await triage(EXAMPLE, OllamaModel(client, "http://127.0.0.1:11434", "local-test"))

    with pytest.RaisesGroup(
        pytest.RaisesExc(ValueError, match="unpublished tool"), flatten_subgroups=True
    ):
        asyncio.run(run())
