---
name: workspace
description: How the workspace and its tools behave, and why paths are relative.
---
All files live in one folder made for this mission. The tools refuse paths that leave it, so use
relative paths such as notes/summary.md. run_command starts a program directly, without a shell,
so pipes and redirects do not work; write files with write_file instead. Files persist between
tasks and are the shared memory of the mission, so leave results where the next task can find them.
In an HTML page, images, fonts and stylesheets may come from a public https URL (Google Fonts,
placeholder images). Scripts may not, and fetch/XHR to other sites does not work.
The person opens the page straight from the folder (file://), with no server. Use plain
<script src="..."> tags, not type="module", and do not fetch() local files.
