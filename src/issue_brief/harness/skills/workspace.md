---
name: workspace
description: How the workspace and its tools behave, and why paths are relative.
---
All files live in one folder made for this mission. The tools refuse paths that leave it, so use
relative paths such as notes/summary.md. run_command starts a program directly, without a shell,
so pipes, redirects and heredocs do not work; write files with write_file instead. A long file
goes in parts of about 150 lines: write_file for the first, append_file for each next one, so a
reply that gets cut off never loses the whole file. Files persist between
tasks and are the shared memory of the mission, so leave results where the next task can find them.
