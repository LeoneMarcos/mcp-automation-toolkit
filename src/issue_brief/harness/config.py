"""Harness settings, read once from the environment. Nothing here reaches a paid or cloud API."""

import os
import sys
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Literal, get_args

Backend = Literal["offline", "ollama", "lmstudio"]
Effort = Literal["low", "medium", "high"]
BACKENDS: tuple[str, ...] = get_args(Backend)
EFFORTS: tuple[str, ...] = get_args(Effort)

# Commands run without a shell, so there are no pipes or redirects. No network or VCS tools.
DEFAULT_COMMANDS = "python,python3,py,pytest,ls,cat,grep,head,tail,wc,sort,uniq,diff"


def _int(env: Mapping[str, str], name: str, default: int) -> int:
    raw = env.get(name, "").strip()
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError:
        raise ValueError(f"{name} must be an integer.") from None
    if value <= 0:
        raise ValueError(f"{name} must be positive.")
    return value


@dataclass(frozen=True)
class Settings:
    backend: Backend = "offline"
    effort: Effort = "medium"
    ollama_url: str = "http://127.0.0.1:11434"
    ollama_model: str = "qwen3:4b"
    ollama_num_ctx: int = 16384
    lmstudio_url: str = "http://127.0.0.1:1234"
    lmstudio_model: str = ""  # empty: use the first model LM Studio reports as loaded
    request_timeout: float = 600.0
    home: Path = Path(".harness")
    issues: Path | None = None
    allowed_commands: tuple[str, ...] = tuple(DEFAULT_COMMANDS.split(","))
    command_timeout: int = 60
    # Hard backstops. None means "derive from the plan's estimate, with generous slack".
    max_seconds: int | None = None
    max_tokens: int | None = None
    max_tool_calls: int | None = None
    max_rounds_per_task: int | None = None
    validation_retries: int = 2
    max_clarification_rounds: int = 2

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> "Settings":
        env = os.environ if env is None else env
        backend = env.get("HARNESS_BACKEND", "offline").strip().lower() or "offline"
        effort = env.get("HARNESS_EFFORT", "medium").strip().lower() or "medium"
        if backend not in BACKENDS:
            raise ValueError(f"HARNESS_BACKEND must be one of: {', '.join(BACKENDS)}.")
        if effort not in EFFORTS:
            raise ValueError(f"HARNESS_EFFORT must be one of: {', '.join(EFFORTS)}.")
        issues_raw = env.get("HARNESS_ISSUES", "").strip()
        issues = Path(issues_raw) if issues_raw else Path("examples/issues.json")
        commands = env.get("HARNESS_ALLOW_COMMANDS", DEFAULT_COMMANDS)

        def optional(name: str) -> int | None:
            return _int(env, name, 1) if env.get(name, "").strip() else None

        return cls(
            backend=backend,  # type: ignore[arg-type]
            effort=effort,  # type: ignore[arg-type]
            ollama_url=env.get("OLLAMA_URL", cls.ollama_url),
            ollama_model=env.get("OLLAMA_MODEL", cls.ollama_model),
            ollama_num_ctx=_int(env, "OLLAMA_NUM_CTX", cls.ollama_num_ctx),
            lmstudio_url=env.get("LMSTUDIO_URL", cls.lmstudio_url),
            lmstudio_model=env.get("LMSTUDIO_MODEL", "").strip(),
            request_timeout=float(_int(env, "HARNESS_REQUEST_TIMEOUT", 600)),
            home=Path(env.get("HARNESS_HOME", ".harness")),
            issues=issues if issues.is_file() else None,
            allowed_commands=tuple(c.strip().lower() for c in commands.split(",") if c.strip()),
            command_timeout=_int(env, "HARNESS_COMMAND_TIMEOUT", 60),
            max_seconds=optional("HARNESS_MAX_SECONDS"),
            max_tokens=optional("HARNESS_MAX_TOKENS"),
            max_tool_calls=optional("HARNESS_MAX_TOOL_CALLS"),
            max_rounds_per_task=optional("HARNESS_MAX_ROUNDS_PER_TASK"),
            validation_retries=_int(env, "HARNESS_VALIDATION_RETRIES", 2),
        )


def python_executable() -> str:
    return sys.executable
