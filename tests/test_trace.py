import asyncio
import io
import json
import os
import stat
import subprocess
import sys
from collections.abc import Sequence
from pathlib import Path

import pytest

from issue_brief.agent import triage
from issue_brief.domain import MAX_CALLS
from issue_brief.model import Function, Message, ToolCall
from issue_brief.trace import ToolTrace

EXAMPLE = Path(__file__).resolve().parents[1] / "examples" / "issues.json"
MARKER = "private text that must not be logged"


class ScriptedModel:
    def __init__(self, batches: list[list[ToolCall]], final: list[ToolCall] | None = None):
        self.batches = iter(batches)
        self.final = final or []

    async def next(
        self, messages: Sequence[Message], tools: list[dict[str, object]], *, final: bool
    ) -> Message:
        if final:
            return Message(
                role="assistant", content='{"recommendations":[]}', tool_calls=self.final
            )
        return Message(role="assistant", tool_calls=next(self.batches, []))


def request(name: str, **arguments: object) -> ToolCall:
    return ToolCall(function=Function(name=name, arguments=arguments))


def cli(snapshot: Path, trace: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [
            sys.executable,
            "-m",
            "issue_brief.cli",
            str(snapshot),
            "--format",
            "json",
            "--trace",
            str(trace),
        ],
        capture_output=True,
        text=True,
        check=False,
        timeout=20,
    )


def rows(stream: str) -> list[dict]:
    return [json.loads(line) for line in stream.splitlines()]


def test_cli_records_real_mcp_calls_without_copying_issue_text(tmp_path: Path) -> None:
    trace = tmp_path / "run.jsonl"
    result = cli(EXAMPLE, trace)
    assert result.returncode == 0, result.stderr
    assert len(json.loads(result.stdout)["recommendations"]) == 3
    raw_trace = trace.read_text(encoding="utf-8")
    events = rows(raw_trace)
    assert len(events) == 5
    assert events[0].keys() == {
        "schema_version",
        "sequence",
        "round",
        "tool",
        "arguments",
        "elapsed_ms",
        "status",
        "result",
        "rejection_reason",
    }
    assert [(e["round"], e["tool"]) for e in events] == [
        (1, "list_issues"),
        *[(2, "get_issue")] * 4,
    ]
    assert events[0]["result"] == {"issue_count": 4}
    assert events[1]["arguments"] == events[1]["result"] == {"issue_id": 12}
    assert all(e["schema_version"] == 1 and e["elapsed_ms"] >= 0 for e in events)
    assert [e["sequence"] for e in events] == list(range(1, 6))
    assert all(e["status"] == "ok" and e["rejection_reason"] is None for e in events)
    assert "CSV export" not in raw_trace and "zero events" not in raw_trace
    if os.name == "posix":
        assert stat.S_IMODE(trace.stat().st_mode) == 0o600


def test_trace_never_overwrites_snapshot_or_existing_file(tmp_path: Path) -> None:
    snapshot = tmp_path / "issues.json"
    snapshot.write_bytes(EXAMPLE.read_bytes())
    result = cli(snapshot, snapshot)
    assert result.returncode == 1
    assert snapshot.read_bytes() == EXAMPLE.read_bytes()


@pytest.mark.parametrize(
    ("call", "reason", "tool"),
    [
        (request(MARKER, command=MARKER), "unpublished_tool", "<unpublished>"),
        (request("get_issue", issue_id=12345), "mcp_rejected", "get_issue"),
    ],
)
def test_rejected_calls_are_recorded_before_failure(call: ToolCall, reason: str, tool: str) -> None:
    stream = io.StringIO()
    model = ScriptedModel([[call]])
    with pytest.RaisesGroup(pytest.RaisesExc(ValueError), flatten_subgroups=True):
        asyncio.run(triage(EXAMPLE, model, trace=ToolTrace(stream)))
    (event,) = rows(stream.getvalue())
    assert event["status"] == "rejected" and event["rejection_reason"] == reason
    assert event["tool"] == tool and event["result"] is None and event["elapsed_ms"] >= 0
    assert MARKER not in stream.getvalue()


def test_trace_records_budget_and_final_rejections_without_executing_them() -> None:
    stream = io.StringIO()
    query = request("list_issues", state="open", query=MARKER)
    model = ScriptedModel([[query] * (MAX_CALLS + 1)], final=[query])
    with pytest.raises(ValueError, match="Final report"):
        asyncio.run(triage(EXAMPLE, model, trace=ToolTrace(stream)))
    events = rows(stream.getvalue())
    assert len(events) == MAX_CALLS + 2
    assert events[0]["arguments"] == {"state": "open", "query": "<redacted>"}
    assert all(e["result"] == {"issue_count": 0} for e in events[:MAX_CALLS])
    assert [e["rejection_reason"] for e in events[-2:]] == ["call_limit", "final_tools_forbidden"]
    assert all(e["elapsed_ms"] == 0 and e["result"] is None for e in events[-2:])
    assert MARKER not in stream.getvalue()
