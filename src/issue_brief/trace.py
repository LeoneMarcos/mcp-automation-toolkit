"""Optional local JSONL trace; untrusted text and full tool payloads stay out."""

import json
import os
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import TextIO

TOOLS = frozenset({"list_issues", "get_issue"})


class ToolTrace:
    def __init__(self, stream: TextIO) -> None:
        self.stream = stream
        self.sequence = 0

    def record(
        self,
        round_number: int,
        name: str,
        arguments: dict[str, object],
        elapsed_ms: float,
        *,
        result: dict[str, object] | None = None,
        reason: str | None = None,
    ) -> None:
        self.sequence += 1
        event = {
            "schema_version": 1,
            "sequence": self.sequence,
            "round": round_number,
            "tool": name if name in TOOLS else "<unpublished>",
            "arguments": trace_arguments(name, arguments),
            "elapsed_ms": round(elapsed_ms, 3),
            "status": "ok" if reason is None else "rejected",
            "result": result,
            "rejection_reason": reason,
        }
        self.stream.write(json.dumps(event, allow_nan=False) + "\n")
        self.stream.flush()


def trace_arguments(name: str, arguments: dict[str, object]) -> dict[str, object]:
    safe: dict[str, object] = {}
    if name == "list_issues":
        if "state" in arguments:
            state = arguments["state"]
            safe["state"] = state if state in ("open", "closed", "all") else "<redacted>"
        if "query" in arguments:
            safe["query"] = "<redacted>"
    if name == "get_issue" and "issue_id" in arguments:
        value = arguments["issue_id"]
        safe["issue_id"] = value if type(value) is int and 0 < value < 2**63 else "<redacted>"
    omitted = len(arguments) - len(safe)
    if omitted:
        safe["_omitted_fields"] = omitted
    return safe


@contextmanager
def open_trace(path: Path) -> Iterator[ToolTrace]:
    # Never overwrite an input, existing trace, or symlink. Restrict new files on POSIX.
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as stream:
        yield ToolTrace(stream)
