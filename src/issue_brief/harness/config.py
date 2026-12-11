"""Harness settings, read once from the environment. Nothing here reaches a paid or cloud API."""

import os
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal, get_args

Backend = Literal["offline", "ollama", "lmstudio"]
StateBackend = Literal["sqlite", "postgres"]
Effort = Literal["low", "medium", "high"]
BACKENDS: tuple[str, ...] = get_args(Backend)
EFFORTS: tuple[str, ...] = get_args(Effort)

# Cross-platform on purpose (the agent has file tools for everything else). No shell, so no pipes
# or redirects; no network or VCS tools. Add Unix utilities yourself on Linux/macOS if you want.
DEFAULT_COMMANDS = "python,python3,py,pytest"
DEFAULT_NOTIFY = "approval_needed,input_needed,mission_done,mission_failed,approval_reminder"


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
    # Base folder where missions create their isolated workspaces. None: <home>/missions. A choice
    # saved from the UI (preferences.json) overrides this.
    workspaces: Path | None = None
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
    # Phase 2: durable state and the always-on pieces.
    state_backend: StateBackend = "sqlite"
    database_url: str = field(default="", repr=False)  # may hold a password
    approval_reminder_minutes: int = 60  # 0 turns the reminder off
    scheduler_tick: float = 15.0
    dispatch_tick: float = 2.0
    lease_ttl: float = 30.0
    notify_kinds: tuple[str, ...] = tuple(DEFAULT_NOTIFY.split(","))
    notify_max_per_hour: int = 30
    min_schedule_minutes: int = 5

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
        raw_workspaces = env.get("HARNESS_WORKSPACES", "").strip()

        def optional(name: str) -> int | None:
            return _int(env, name, 1) if env.get(name, "").strip() else None

        store = env.get("HARNESS_STORE", "sqlite").strip().lower() or "sqlite"
        if store not in ("sqlite", "postgres"):
            raise ValueError("HARNESS_STORE must be sqlite or postgres.")
        database_url = env.get("HARNESS_DATABASE_URL", "").strip()
        if store == "postgres" and not database_url:
            raise ValueError("HARNESS_STORE=postgres needs HARNESS_DATABASE_URL.")
        reminder = env.get("HARNESS_APPROVAL_REMINDER_MINUTES", "").strip()
        if reminder and (not reminder.isdigit() or int(reminder) > 7 * 24 * 60):
            raise ValueError("HARNESS_APPROVAL_REMINDER_MINUTES must be 0-10080.")
        notify = env.get("HARNESS_NOTIFY", DEFAULT_NOTIFY)

        return cls(
            state_backend=store,  # type: ignore[arg-type]
            database_url=database_url,
            approval_reminder_minutes=int(reminder) if reminder else 60,
            notify_kinds=tuple(k.strip() for k in notify.split(",") if k.strip()),
            notify_max_per_hour=_int(env, "HARNESS_NOTIFY_MAX_PER_HOUR", 30),
            backend=backend,  # type: ignore[arg-type]
            effort=effort,  # type: ignore[arg-type]
            ollama_url=env.get("OLLAMA_URL", cls.ollama_url),
            ollama_model=env.get("OLLAMA_MODEL", cls.ollama_model),
            ollama_num_ctx=_int(env, "OLLAMA_NUM_CTX", cls.ollama_num_ctx),
            lmstudio_url=env.get("LMSTUDIO_URL", cls.lmstudio_url),
            lmstudio_model=env.get("LMSTUDIO_MODEL", "").strip(),
            request_timeout=float(_int(env, "HARNESS_REQUEST_TIMEOUT", 600)),
            home=Path(env.get("HARNESS_HOME", ".harness")),
            workspaces=Path(raw_workspaces) if raw_workspaces else None,
            issues=issues if issues.is_file() else None,
            allowed_commands=tuple(c.strip().lower() for c in commands.split(",") if c.strip()),
            command_timeout=_int(env, "HARNESS_COMMAND_TIMEOUT", 60),
            max_seconds=optional("HARNESS_MAX_SECONDS"),
            max_tokens=optional("HARNESS_MAX_TOKENS"),
            max_tool_calls=optional("HARNESS_MAX_TOOL_CALLS"),
            max_rounds_per_task=optional("HARNESS_MAX_ROUNDS_PER_TASK"),
            validation_retries=_int(env, "HARNESS_VALIDATION_RETRIES", 2),
        )
