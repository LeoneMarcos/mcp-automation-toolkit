"""Phase 3: one agent, task by task. No per-step review; only resource limits stop a run."""

from collections.abc import Callable
from dataclasses import dataclass

from .config import Effort
from .llm import LLM, ChatMessage, extract_json
from .meter import Meter
from .models import Delivery, Mission, Plan, Task, ValidationResult
from .skills import catalogue
from .tools import Toolbox

Emit = Callable[[str, dict[str, object]], None]
MAX_PARALLEL_CALLS = 8
NOTE_CHARS = 500
CLOSING = (
    "After completing the work, use your last reply (without tools) to report on the entire "
    "mission in its original language. Return JSON with three plain text fields: "
    "built (what you delivered), usage (entry point, actual commands or controls), "
    "notes (notable decisions, limitations or untested behavior). Use only observed facts. "
    "Do not claim validation passed. For web projects describe controls, not server setup, "
    "which the UI supplies. Do not recommend file://."
)


def parse_delivery(text: str) -> Delivery | None:
    try:
        delivery = Delivery.model_validate_json(extract_json(text))
    except ValueError:
        return None
    return delivery if delivery.built.strip() and delivery.usage.strip() else None


SPENDING = (
    "Use the time and tokens the work needs. The estimate is a guide for planning, not a "
    "deadline, and a complete result is worth more than a fast one; if the work is finished "
    "sooner than estimated, stop there, since unused budget has no value. Stopping too early "
    "usually looks like one of these: calling a task done without writing the file it names, "
    "leaving a completion criterion unmet or unchecked, ending a turn with a note about what "
    "remains instead of doing it, handing back a partial or placeholder result as final, or "
    "giving up at the first error without finding its cause."
)


@dataclass
class TaskOutcome:
    summary: str
    report: str = ""
    stopped: str | None = None  # why a backstop or a cancellation ended the task


def system_prompt(mission: Mission, plan: Plan, context: str = "") -> str:
    criteria = "\n".join(f"- [{c.id}] {c.description}" for c in plan.criteria)
    est, lim = plan.estimates, plan.limits
    prompt = (
        "You carry out one mission inside a private workspace folder, using the tools provided.\n\n"
        "Use the mission’s language for summaries and user-facing text.\n"
        f"Mission: {mission.text}\nGoal: {plan.goal}\n"
        + (("Assumptions: " + "; ".join(plan.assumptions) + "\n") if plan.assumptions else "")
        + "\nThe workspace is the only place you can read or write; the tools refuse any other "
        "path, so use relative paths. Files persist from task to task and are how work carries "
        "over. Tasks come one at a time. When a task is done, reply without calling a tool.\n\n"
        "When all tasks are finished, a validator checks the workspace once against these "
        f"completion criteria:\n{criteria}\n\n"
        f"Skills you can read with load_skill:\n{catalogue()}\n\n"
        f"Time and tokens are real and shown after every tool result. The plan estimated "
        f"{est.seconds}s and {est.tokens:,} tokens; the hard limits ({lim.seconds}s, "
        f"{lim.tokens:,} tokens, {lim.tool_calls} tool calls) are a safety stop, not a target.\n\n"
        + SPENDING
    )
    return f"{prompt}\n\n{context}" if context else prompt


def task_prompt(plan: Plan, task: Task, files: list[str], notes: list[str]) -> str:
    lines = [
        f"Task {task.id} of {len(plan.tasks)}: {task.title}",
        f"Objective: {task.objective}",
        *([f"Why it matters: {task.why}"] if task.why else []),
        "Done when:",
        *[f"- {item}" for item in task.done_when],
    ]
    if task.subtasks:
        lines += [
            "Aspects this task covers (scope, not steps; the method is yours):",
            *[f"- {item}" for item in task.subtasks],
        ]
    if notes:
        lines += ["Earlier tasks reported:", *[f"- {note}" for note in notes]]
    lines.append("Workspace now: " + (", ".join(files[:40]) if files else "(empty)"))
    if task.id == plan.tasks[-1].id:
        lines.append(CLOSING)
    return "\n".join(lines)


def repair_prompt(validation: ValidationResult, files: list[str]) -> str:
    failed = "\n".join(f"- [{r.id}] {r.description}: {r.detail}" for r in validation.failures())
    return (
        "Task 0 of 0: repair\n"
        f"The final validation found these completion criteria unmet:\n{failed}\n"
        "Every other criterion passed. Change the workspace so these pass, then reply without "
        "calling a tool.\nWorkspace now: " + (", ".join(files[:40]) if files else "(empty)")
    )


async def run_task(
    llm: LLM,
    toolbox: Toolbox,
    plan: Plan,
    system: str,
    prompt: str,
    meter: Meter,
    effort: Effort,
    emit: Emit,
    cancelled: Callable[[], bool],
) -> TaskOutcome:
    messages = [
        ChatMessage(role="system", content=system),
        ChatMessage(role="user", content=prompt),
    ]
    tools = toolbox.schemas()
    for _ in range(plan.limits.rounds_per_task):
        if cancelled():
            return TaskOutcome("cancelled", stopped="cancelled")
        if (reason := meter.exceeded()) is not None:
            return TaskOutcome("stopped", stopped=reason)
        reply = await llm.chat(messages, tools=tools, effort=effort)
        meter.add_usage(reply.usage)
        message = reply.message
        if not message.tool_calls:
            text = message.content.strip()
            delivery = parse_delivery(text)
            note = delivery.built if delivery else text
            return TaskOutcome(note[:NOTE_CHARS] or "done", report=text[:6000])
        calls = message.tool_calls[:MAX_PARALLEL_CALLS]
        messages.append(message.model_copy(update={"tool_calls": calls}))
        for call in calls:
            if (reason := meter.exceeded()) is not None:
                return TaskOutcome("stopped", stopped=reason)
            result = await toolbox.call(call)
            meter.tool_calls += 1
            emit(
                "tool",
                {
                    "name": call.name,
                    "ok": result.ok,
                    "ms": round(result.ms),
                    "args": brief_args(call.arguments),
                    "meter": meter.snapshot(),
                },
            )
            messages.append(
                ChatMessage(
                    role="tool",
                    content=f"{result.text}\n\n{meter.signal(plan.estimates)}",
                    tool_call_id=call.id,
                    name=call.name,
                )
            )
    return TaskOutcome("stopped", stopped=f"round limit ({plan.limits.rounds_per_task})")


def brief_args(arguments: dict[str, object]) -> dict[str, object]:
    """Short, UI-safe view of tool arguments: long text is cut, never logged whole."""
    return {
        k: (v if not isinstance(v, str) or len(v) <= 80 else v[:80] + "…")
        for k, v in arguments.items()
    }
