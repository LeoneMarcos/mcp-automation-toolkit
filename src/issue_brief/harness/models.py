"""Strict data shapes: what the model may return, the approved plan, and mission state."""

import hashlib
import json
import re
from typing import Annotated, Literal

from pydantic import Field, model_validator
from pydantic.json_schema import SkipJsonSchema

from ..domain import Issue, StrictModel
from .config import Backend, Effort

Slug = Annotated[str, Field(pattern=r"^[a-z0-9][a-z0-9_-]{0,31}$")]
RelPath = Annotated[str, Field(min_length=1, max_length=200)]
Line = Annotated[str, Field(min_length=1, max_length=300)]


# --- Leniency for what small local models write --------------------------------------------------
# Drafts are model output. A small model (gemma, qwen 4B) often leaves out a field it could not
# get wrong, such as a task title, or names it differently. Each draft fills those gaps from what
# the model did write, before validation, instead of failing the whole plan. Anything that cannot
# be derived (a criterion, an objective) still fails and goes back to the model once with the
# specific error (llm.structured), so nothing is invented.


def _text(value: object) -> str:
    return value.strip() if isinstance(value, str) else ""


def _lines(value: object, limit: int, width: int) -> list[str]:
    items = [value] if isinstance(value, str) else value if isinstance(value, list) else []
    return [str(i).strip()[:width] for i in items if str(i).strip()][:limit]


def short_title(text: str, words: int = 8, width: int = 80) -> str:
    """A title from the first clause of a sentence: "Read the open issues so..." -> "Read the
    open issues"."""
    first = re.split(
        r"(?<=[.!?;:])\s|\s(?:so that|so|in order to|para que|para)\s", text, maxsplit=1
    )[0]
    picked = " ".join(first.split()[:words]).rstrip(" .,;:!?-")[:width].strip()
    return (picked[:1].upper() + picked[1:]) if picked else "Task"


def _known(
    cls: type[StrictModel], data: dict[str, object], aliases: dict[str, str]
) -> dict[str, object]:
    data = dict(data)
    for alias, field in aliases.items():
        if alias in data and field not in data:
            data[field] = data.pop(alias)
    return {k: v for k, v in data.items() if k in cls.model_fields}


def _count(value: object, default: int, low: int, high: int) -> int:
    if isinstance(value, bool):
        return default
    if isinstance(value, int | float):
        return max(low, min(high, int(value)))
    if isinstance(value, str) and re.fullmatch(r"\s*\d+\s*", value):
        return max(low, min(high, int(value)))
    return default


def _slug(value: object, fallback: str) -> str:
    slug = re.sub(r"[^a-z0-9_-]+", "_", _text(value).lower()).strip("_-")[:32]
    return slug if slug and slug[0].isalnum() else fallback


# --- Phase 1: scope ---------------------------------------------------------------------------
class Question(StrictModel):
    id: Slug
    text: Annotated[str, Field(min_length=1, max_length=300)]
    options: list[Annotated[str, Field(min_length=1, max_length=120)]] = Field(
        default_factory=list, max_length=6
    )  # empty means free text
    multiple: bool = False  # more than one option may be picked; the answer is then a list

    @model_validator(mode="before")
    @classmethod
    def lenient(cls, data: object) -> object:
        if not isinstance(data, dict):
            return data
        data = _known(
            cls,
            data,
            {
                "question": "text",
                "choices": "options",
                "key": "id",
                "allow_multiple": "multiple",
                "multi_select": "multiple",
                "multiselect": "multiple",
            },
        )
        data["id"] = _slug(data.get("id"), "q")
        data["options"] = _lines(data.get("options"), 6, 120)
        flag = data.get("multiple")
        # Only a real choice can be multi-select, and a string such as "true" is still a yes.
        data["multiple"] = bool(data["options"]) and (
            flag is True
            or (isinstance(flag, str) and flag.strip().lower() in {"true", "yes", "sim"})
        )
        return data


class ScopeAssessment(StrictModel):
    """Model output. `closed` means a competent person could start and recognise the result."""

    closed: bool
    summary: Annotated[str, Field(min_length=1, max_length=600)]
    assumptions: list[Line] = Field(default_factory=list, max_length=6)
    questions: list[Question] = Field(default_factory=list, max_length=4)

    @model_validator(mode="before")
    @classmethod
    def lenient(cls, data: object) -> object:
        if not isinstance(data, dict):
            return data
        data = _known(cls, data, {"scope_closed": "closed", "is_closed": "closed"})
        if "summary" in data:
            data["summary"] = _text(data["summary"])[:600]
        data["assumptions"] = _lines(data.get("assumptions"), 6, 300)
        questions = data.get("questions")
        if isinstance(questions, list):
            questions = questions[:4]
            for number, item in enumerate(questions, start=1):
                if isinstance(item, dict) and not _text(item.get("id")):
                    item["id"] = f"q{number}"
            data["questions"] = questions
        return data


# --- Phase 2: plan ----------------------------------------------------------------------------
class TaskDraft(StrictModel):
    title: Annotated[str, Field(min_length=1, max_length=120)]
    objective: Annotated[str, Field(min_length=1, max_length=500)]
    why: str = Field(default="", max_length=300)
    subtasks: list[Line] = Field(default_factory=list, max_length=8)
    expected_tool_calls: Annotated[int, Field(ge=0, le=60, strict=True)]

    @model_validator(mode="before")
    @classmethod
    def lenient(cls, data: object) -> object:
        if not isinstance(data, dict):
            return data
        data = _known(
            cls,
            data,
            {
                "name": "title",
                "description": "objective",
                "goal": "objective",
                "reason": "why",
                "rationale": "why",
                "steps": "subtasks",
                "tool_calls": "expected_tool_calls",
            },
        )
        title, objective = _text(data.get("title")), _text(data.get("objective"))
        if not objective and title:
            objective = title  # a bare title is still a statement of what to do
        if not title and objective:
            title = short_title(objective)
        data["title"], data["objective"] = title[:120], objective[:500]
        data["why"] = _text(data.get("why"))[:300]
        data["subtasks"] = _lines(data.get("subtasks"), 8, 300)
        data["expected_tool_calls"] = _count(data.get("expected_tool_calls"), 4, 0, 60)
        return data


CriterionKind = Literal[
    "file_exists", "file_contains", "report_valid", "command_succeeds", "judged"
]
FILE_KINDS = frozenset({"file_exists", "file_contains", "report_valid"})
_FILE_NAME = re.compile(r"^[\w/\\-][\w./\\-]*\.[A-Za-z0-9]{1,5}$")


FILE_EXTENSIONS = frozenset(
    "html htm css js mjs ts tsx jsx py json md txt csv svg png jpg jpeg gif webp ico xml yaml yml "
    "toml sh bat cmd ps1 gd tscn cs java kt rs go c cpp h sql pdf".split()
)


# Library names that look like files ("Node.js") but are not something to create.
LIBRARY_NAMES = frozenset(
    "node vue react three p5 next nuxt express d3 chart phaser alpine deno".split()
)


def file_name(word: str) -> str:
    """`word` when it looks like a file the person named (`index.html`, `css/style.css`)."""
    word = word.strip("`'\".,;:()[]")
    stem, _, extension = word.rpartition(".")
    if _FILE_NAME.match(word) and extension.lower() in FILE_EXTENSIONS:
        return "" if stem.lower() in LIBRARY_NAMES else word
    return ""


def _file_name(description: str) -> str:
    """The first word of a description that looks like a file name, or "" when none does."""
    return next((name for name in map(file_name, description.split()) if name), "")


class CriterionDraft(StrictModel):
    kind: CriterionKind
    description: Annotated[str, Field(min_length=1, max_length=300)]
    path: str = Field(default="", max_length=200)
    text: str = Field(default="", max_length=300)
    command: str = Field(default="", max_length=300)

    @model_validator(mode="before")
    @classmethod
    def lenient(cls, data: object) -> object:
        if not isinstance(data, dict):
            return data
        data = _known(cls, data, {"type": "kind", "file": "path", "contains": "text"})
        if data.get("kind") in FILE_KINDS and not _text(data.get("path")):
            # A small model often names the file only in the description: `index.html`.
            name = _file_name(_text(data.get("description")))
            if name:
                data["path"] = name
        if not _text(data.get("description")):
            what = _text(data.get("path")) or _text(data.get("command")) or _text(data.get("text"))
            if what:
                data["description"] = f"{_text(data.get('kind')) or 'check'}: {what}"[:300]
        return data


class PlanDraft(StrictModel):
    entry_point: str = Field(default="", max_length=200)
    goal: Annotated[str, Field(min_length=1, max_length=400)]
    tasks: list[TaskDraft] = Field(min_length=1, max_length=12)
    # Never asked of the model (a small model paraphrases a requirement into a contradiction, and
    # the paraphrase then becomes law). The harness derives the checks from the request itself;
    # this hidden field only lets the offline plan and tests add exact ones.
    extra_criteria: SkipJsonSchema[list[CriterionDraft]] = Field(default_factory=list)

    @model_validator(mode="before")
    @classmethod
    def lenient(cls, data: object) -> object:
        if not isinstance(data, dict):
            return data
        data = _known(cls, data, {"objective": "goal", "summary": "goal", "steps": "tasks"})
        tasks = data.get("tasks")
        if not _text(data.get("goal")) and isinstance(tasks, list) and tasks:
            first = tasks[0] if isinstance(tasks[0], dict) else {}
            seed = _text(first.get("objective")) or _text(first.get("title"))
            if seed:
                data["goal"] = seed[:400]
        if isinstance(tasks, list):
            data["tasks"] = tasks[:12]
        return data


class Task(StrictModel):
    id: Annotated[int, Field(gt=0, strict=True)]
    title: str
    objective: str
    why: str
    subtasks: list[str]
    done_when: list[str] = Field(default_factory=list)  # legacy plans only
    expected_tool_calls: int


class FileExists(StrictModel):
    kind: Literal["file_exists"] = "file_exists"
    id: Slug
    description: str
    path: RelPath


class FileContains(StrictModel):
    kind: Literal["file_contains"] = "file_contains"
    id: Slug
    description: str
    path: RelPath
    text: Annotated[str, Field(min_length=1, max_length=300)]


class ReportValid(StrictModel):
    """A JSON `Report` (recommendations with evidence) checked by the existing evidence rules."""

    kind: Literal["report_valid"] = "report_valid"
    id: Slug
    description: str
    path: RelPath


class CommandSucceeds(StrictModel):
    kind: Literal["command_succeeds"] = "command_succeeds"
    id: Slug
    description: str
    command: Annotated[str, Field(min_length=1, max_length=300)]


class Judged(StrictModel):
    """A criterion no mechanical check can express. Nobody grades it from outside: it is part of
    the checklist that guides the executor's own self-test. (The kind keeps its old name so
    plans approved before this change keep their approval hash.)"""

    kind: Literal["judged"] = "judged"
    id: Slug
    description: str
    path: str = ""


Criterion = Annotated[
    FileExists | FileContains | ReportValid | CommandSucceeds | Judged, Field(discriminator="kind")
]


class TaskEstimate(StrictModel):
    task_id: int
    tokens: int
    seconds: int


class Estimates(StrictModel):
    """Generated by the system from measured speed, not typed in by the model."""

    task_count: int
    tokens: int
    seconds: int
    per_task: list[TaskEstimate]
    tokens_per_second: float
    basis: Literal["measured", "default"]


class Limits(StrictModel):
    """Legacy. Plans approved before budgets were removed still carry these, and only so their
    approval hash keeps matching. Nothing reads them: no limit ever stops a mission."""

    seconds: int
    tokens: int
    tool_calls: int
    rounds_per_task: int


class Plan(StrictModel):
    entry_point: str = ""
    goal: str
    assumptions: list[str]
    tasks: list[Task]
    criteria: list[Criterion]
    estimates: Estimates
    limits: Limits | None = None  # legacy, never enforced; absent from new plans

    @model_validator(mode="after")
    def unique_ids(self) -> "Plan":
        ids = [c.id for c in self.criteria]
        if len(set(ids)) != len(ids):
            raise ValueError("Criterion ids must be unique.")
        return self

    def digest(self) -> str:
        """What a human approves. Any change to the plan changes this hash."""
        data = self.model_dump(mode="json")
        if not self.entry_point:
            data.pop("entry_point")  # pending approvals created before this field existed
        if self.limits is None:
            data.pop("limits")  # new plans have no budget; old ones keep theirs in the hash
        canonical = json.dumps(data, sort_keys=True, ensure_ascii=False)
        return hashlib.sha256(canonical.encode()).hexdigest()[:16]


# --- Phase 4: validation ----------------------------------------------------------------------
class CriterionResult(StrictModel):
    unverified: bool = False
    id: str
    kind: str
    description: str
    passed: bool
    detail: str


class SessionStep(StrictModel):
    """One thing the executor did with the self-test tools, as the harness recorded it."""

    n: int
    tool: str
    args: str = ""
    result: str = ""
    shot: int = 0  # screenshot number saved for this step, 0 when none
    ok: bool = True


class VerificationReport(StrictModel):
    """The executor's own account of its self-test, in its words. The harness keeps it as written:
    it never replaces the conclusion with a verdict of its own."""

    tested: list[Annotated[str, Field(max_length=400)]] = Field(default_factory=list, max_length=12)
    observed: list[Annotated[str, Field(max_length=400)]] = Field(
        default_factory=list, max_length=12
    )
    works: bool
    diagnosis: str = Field(default="", max_length=1500)

    @model_validator(mode="before")
    @classmethod
    def lenient(cls, data: object) -> object:
        if not isinstance(data, dict):
            return data
        data = _known(
            cls,
            data,
            {
                "what_i_tested": "tested",
                "tests": "tested",
                "testei": "tested",
                "observations": "observed",
                "what_i_observed": "observed",
                "observei": "observed",
                "conclusion": "works",
                "funciona": "works",
                "passed": "works",
                "problem": "diagnosis",
                "diagnostico": "diagnosis",
                "diagnóstico": "diagnosis",
            },
        )
        data["tested"] = _lines(data.get("tested"), 12, 400)
        data["observed"] = _lines(data.get("observed"), 12, 400)
        works = data.get("works")
        if isinstance(works, str):
            word = works.strip().lower()
            data["works"] = word in {"true", "yes", "sim", "works", "funciona", "ok", "pass"}
        data["diagnosis"] = _text(data.get("diagnosis"))[:1500]
        return data


class SelfTestRecord(StrictModel):
    """Evidence that the executor tested the work itself: the session the harness recorded, what
    it had to cover, and the report the executor wrote at the end."""

    entry: str = ""  # the page it had to open, empty for deliveries without HTML
    browser: Literal["used", "unavailable", "not_needed"] = "not_needed"
    needs: list[str] = Field(default_factory=list)  # page, interaction, gamepad
    steps: list[SessionStep] = Field(default_factory=list)
    blocked: list[str] = Field(default_factory=list)  # evidence gaps sent back before concluding
    report: VerificationReport | None = None


class ValidationResult(StrictModel):
    screenshot: str | None = None  # HTML path, empty on failure, None if inapplicable
    after_screenshot: bool = False  # legacy: the old harness-driven interaction capture
    attempt: int
    passed: bool
    results: list[CriterionResult]
    selftest: SelfTestRecord | None = None  # absent when a mechanical gate already failed

    def failures(self) -> list[CriterionResult]:
        return [r for r in self.results if not r.passed]


# --- Mission state ----------------------------------------------------------------------------
Phase = Literal[
    "paused",
    "scoping",
    "clarifying",
    "planning",
    "awaiting_approval",
    "executing",
    "validating",
    "done",
    "failed",
    "cancelled",
]
ACTIVE: frozenset[str] = frozenset({"scoping", "planning", "executing", "validating"})
TERMINAL: frozenset[str] = frozenset({"done", "failed", "cancelled"})


class Exchange(StrictModel):
    question: str
    answer: str


class DeferredCall(StrictModel):
    """A pending human decision. The run ends here; the answer returns as an inbox event."""

    id: str
    kind: Literal["approve_plan"]
    plan_hash: str
    requested_at: float


class Delivery(StrictModel):
    built: Annotated[str, Field(min_length=1, max_length=2000)]
    usage: Annotated[str, Field(min_length=1, max_length=2000)]
    notes: Annotated[str, Field(max_length=1500)]


class Repair(StrictModel):
    check_kind: str
    attempt: int
    criterion: str
    description: str
    strategy: str
    repeated: int
    evidence: str


class CorrectionStep(Repair):
    """One step of a correction plan: it targets one criterion the validator rejected."""

    id: int
    state: Literal["pending", "current", "done", "stopped"] = "pending"


class CorrectionPlan(StrictModel):
    """The plan the harness writes after a failed validation. Each failed validation produces the
    next one; the mission keeps them all so the person can follow every replan."""

    n: int
    attempt: int  # the validation attempt that was rejected
    steps: list[CorrectionStep]
    result: Literal["running", "passed", "failed"] = "running"


class Mission(StrictModel):
    repair: Repair | None = None
    corrections: list[CorrectionPlan] = Field(default_factory=list)
    inspected: list[Issue] = Field(default_factory=list)  # evidence the model gathered, kept
    task_notes: list[str] = Field(
        default_factory=list
    )  # what finished tasks reported, kept for a resume
    paused_from: Phase | None = None
    pause_id: str = ""
    completed_tasks: int = 0
    delivery: Delivery | None = None
    id: str
    text: str
    created_at: float
    backend: Backend
    model: str
    effort: Effort
    phase: Phase = "scoping"
    clarification_rounds: int = 0
    scope_summary: str = ""
    assumptions: list[str] = Field(default_factory=list)
    questions: list[Question] = Field(default_factory=list)
    exchanges: list[Exchange] = Field(default_factory=list)
    plan: Plan | None = None
    plan_hash: str | None = None
    approved_hash: str | None = None
    pending: DeferredCall | None = None
    revision_notes: list[str] = Field(default_factory=list)
    attempt: int = 0
    validations: list[ValidationResult] = Field(default_factory=list)
    stopped_by: str | None = None
    usage: dict[str, float] = Field(default_factory=dict)
    error: str | None = None
    schedule_id: str | None = None
    # Everything the model spent on this mission, all phases (scope, plan, run, validation).
    tokens_total: int = 0
    busy_seconds: float = 0.0
    model_calls: int = 0
    # Absolute path of this mission's workspace, fixed when it is created. Empty on missions made
    # before the folder was configurable: those live at <home>/missions/<id>/workspace.
    workspace: str = ""
