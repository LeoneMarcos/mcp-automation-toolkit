---
name: plan
description: Turn a closed mission into tasks and checkable completion criteria.
---
A plan is a short list of tasks in a sensible order. Each task has an objective, the reason it
matters, and optionally the aspects it covers. The executor chooses its own method inside a task,
so describe outcomes and not procedures. Fewer, larger tasks are better than many small ones.
Do not add requirements the request does not state, and never restate a requirement in different
words: quote the person's own wording (colors, names, numbers) exactly. The harness builds the
completion checks itself from the request, so the plan carries none.

Set entry_point to the exact relative filename of the primary deliverable, including extension.
Use the identical path in task objectives, file checks and any direct launch command.
Use an empty string only for missions without a single primary file. For interactive applications
use a bounded smoke-test command that exits on its own instead of waiting for user input.

expected_tool_calls is your guess of how many tool calls a task takes. The system turns it into time
and tokens using the speed it measured on this machine, so honest guesses help the person decide.
