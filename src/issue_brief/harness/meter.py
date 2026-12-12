"""Real time and token counters shown to the agent and the UI, plus the plan estimator.

They only measure. There is no budget: a local model's tokens cost nothing, so a mission keeps
working until its criteria pass or the person stops it."""

import json
import math
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from time import perf_counter

from .llm import Usage
from .models import Estimates, Task, TaskEstimate

DEFAULT_TPS = 25.0  # generation tokens per second when nothing has been measured yet
PREFILL_TPS = 800.0
OUT_TOKENS_PER_ROUND = 160
RESULT_TOKENS_PER_CALL = 300
TOOL_SECONDS = 0.5


def rough_tokens(text: str) -> int:
    return math.ceil(len(text) / 3.5)


def clock_text(seconds: float) -> str:
    seconds = max(0, int(seconds))
    return f"{seconds // 60}m{seconds % 60:02d}s"


class Calibration:
    """Speed measured from this machine's earlier runs, kept in the harness home."""

    def __init__(self, path: Path | None = None) -> None:
        self.path = path
        self.tps = DEFAULT_TPS
        self.measured = False
        if path is not None and path.is_file():
            try:
                value = float(json.loads(path.read_text())["tokens_per_second"])
                if 0.5 <= value <= 5000:
                    self.tps, self.measured = value, True
            except (ValueError, KeyError, TypeError, OSError):
                pass

    def observe(self, usages: list[Usage]) -> None:
        tokens = sum(u.completion_tokens for u in usages)
        seconds = sum(u.seconds for u in usages)
        if tokens < 20 or seconds <= 0:
            return
        sample = min(max(tokens / seconds, 0.5), 5000.0)
        self.tps = sample if not self.measured else 0.6 * self.tps + 0.4 * sample
        self.measured = True
        if self.path is not None:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            self.path.write_text(json.dumps({"tokens_per_second": round(self.tps, 2)}))


def estimate(tasks: list[Task], base_prompt_tokens: int, calibration: Calibration) -> Estimates:
    """Tokens and time from the plan's structure and the measured speed of this machine.

    A task of R rounds re-sends a context that grows by one tool result per round.
    """
    per_task: list[TaskEstimate] = []
    for task in tasks:
        rounds = task.expected_tool_calls + 1
        prompt = rounds * base_prompt_tokens + RESULT_TOKENS_PER_CALL * rounds * (rounds - 1) // 2
        out = rounds * OUT_TOKENS_PER_ROUND
        seconds = (
            prompt / PREFILL_TPS + out / calibration.tps + task.expected_tool_calls * TOOL_SECONDS
        )
        per_task.append(
            TaskEstimate(task_id=task.id, tokens=prompt + out, seconds=math.ceil(seconds))
        )
    return Estimates(
        task_count=len(tasks),
        tokens=sum(t.tokens for t in per_task),
        seconds=sum(t.seconds for t in per_task),
        per_task=per_task,
        tokens_per_second=round(calibration.tps, 1),
        basis="measured" if calibration.measured else "default",
    )


@dataclass
class Meter:
    """Counts only. Nothing here can stop a mission: tokens and time are the model's to spend."""

    clock: Callable[[], float] = perf_counter
    prompt_tokens: int = 0
    completion_tokens: int = 0
    tool_calls: int = 0
    rounds: int = 0
    started: float = 0.0

    def __post_init__(self) -> None:
        self.started = self.clock()

    @property
    def elapsed(self) -> float:
        return self.clock() - self.started

    @property
    def tokens(self) -> int:
        return self.prompt_tokens + self.completion_tokens

    def add_usage(self, usage: Usage) -> None:
        self.prompt_tokens += usage.prompt_tokens
        self.completion_tokens += usage.completion_tokens
        self.rounds += 1

    def snapshot(self) -> dict[str, float]:
        return {
            "seconds": round(self.elapsed, 1),
            "tokens": self.tokens,
            "prompt_tokens": self.prompt_tokens,
            "completion_tokens": self.completion_tokens,
            "tool_calls": self.tool_calls,
            "rounds": self.rounds,
        }

    def signal(self, estimates: Estimates) -> str:
        """The line the agent sees, so it can plan around real time and token use."""
        time = f"{clock_text(self.elapsed)} (estimate {clock_text(estimates.seconds)})"
        tokens = f"{self.tokens:,} (estimate {estimates.tokens:,})"
        return (
            f"[resources] time {time} | tokens {tokens} | tool calls {self.tool_calls} | no limit"
        )
