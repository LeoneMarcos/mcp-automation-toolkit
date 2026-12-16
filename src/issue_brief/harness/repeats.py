"""Catches a model that writes the same file with the same content again and again."""

import hashlib
from dataclasses import dataclass, field

WARN_AT = 3  # identical writes of one file before the model is told it is going in circles
STOP_AT = 5  # and before the task is ended


@dataclass
class RepeatGuard:
    counts: dict[tuple[str, str], int] = field(default_factory=dict)

    def note_write(self, path: str, content: str) -> int:
        """Count one write; returns how many times this exact content went to this path."""
        key = (path, hashlib.sha256(content.encode()).hexdigest())
        self.counts[key] = self.counts.get(key, 0) + 1
        return self.counts[key]


def warning(path: str, times: int) -> str:
    return (
        f"Warning: you have now written {path} with identical content {times} times. Nothing "
        "changes. Stop rewriting it: finish the task, or change approach."
    )
