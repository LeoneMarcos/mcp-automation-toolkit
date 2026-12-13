---
name: plan
description: Turn a closed mission into tasks and checkable completion criteria.
---
A plan is a short list of tasks in a sensible order. Each task has an objective, the reason it
matters, what done looks like, and optionally the aspects it covers. The executor chooses its own
method inside a task, so describe outcomes and not procedures. Fewer, larger tasks are better than
many small ones.

Set entry_point to the exact relative filename of the primary deliverable, including extension.
Use the identical path in task objectives, file checks and any direct launch command.
Use an empty string only for missions without a single primary file. For interactive applications
use a bounded smoke-test command that exits on its own instead of waiting for user input.

Completion criteria are checked once, after all tasks, by a validator. Prefer criteria a machine
can check from the workspace files:
- file_exists: a file the mission must produce (path).
- file_contains: a file must include a given text (path, text).
- report_valid: a JSON file shaped like {"recommendations": [{"issue_id", "priority", "summary",
  "evidence", "next_step"}]} whose evidence is quoted verbatim from issues the agent read through
  the issue tools (path). Use it for issue triage.
- command_succeeds: a command that exits 0, run inside the workspace (command).
- judged: use only when no mechanical check can express the criterion. Nobody grades it from
  outside: it becomes the executor's checklist for its own self-test, so write what to try and
  what should be seen (for example "the arrows move the player").

expected_tool_calls is your guess of how many tool calls a task takes. The system turns it into time
and tokens using the speed it measured on this machine, so honest guesses help the person decide.
