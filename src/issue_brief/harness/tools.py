"""The executor's tools. General ones first; the MCP issue tools are read-only and allowlisted."""

import json
from collections.abc import Callable
from dataclasses import dataclass, field
from time import perf_counter

from mcp import Client

from ..domain import Issue
from .llm import ToolCall
from .memory import Memory, NoteError
from .selftest import SelfTest
from .skills import load_skills
from .workspace import Workspace, WorkspaceError

MAX_RESULT_CHARS = 10_000
MCP_TOOLS = frozenset({"list_issues", "get_issue"})
WRITERS = frozenset({"write_file", "append_file"})  # what the self-test must not use


def function(
    name: str, description: str, properties: dict[str, object], required: list[str]
) -> dict[str, object]:
    return {
        "type": "function",
        "function": {
            "name": name,
            "description": description,
            "parameters": {"type": "object", "properties": properties, "required": required},
        },
    }


STRING = {"type": "string"}
GENERAL: list[dict[str, object]] = [
    function("read_file", "Read a text file in the workspace.", {"path": STRING}, ["path"]),
    function(
        "write_file",
        "Create or overwrite a text file in the workspace (parent folders are created).",
        {"path": STRING, "content": STRING},
        ["path", "content"],
    ),
    function(
        "append_file",
        "Add text to the end of a file (created if missing). Use it to build a long file in parts "
        "of about 150 lines: write_file for the first part, then append_file for each next one.",
        {"path": STRING, "content": STRING},
        ["path", "content"],
    ),
    function("list_files", "List files in the workspace or a folder of it.", {"path": STRING}, []),
    function(
        "run_command",
        "Run an allowed program inside the workspace (no shell: no pipes or redirects).",
        {"command": STRING},
        ["command"],
    ),
    function("load_skill", "Read a skill note by name.", {"name": STRING}, ["name"]),
]
MEMORY: list[dict[str, object]] = [
    function(
        "read_memory",
        "Read a note from memory by name (see the memory index), or 'reported' for what was "
        "already sent to the person.",
        {"name": STRING},
        ["name"],
    ),
    function(
        "save_note",
        "Save a short note for future runs. Keep only what cannot be looked up again; for "
        "anything that lives in another system or a workspace file, save where to find it "
        "instead of copying it.",
        {"name": STRING, "text": STRING},
        ["name", "text"],
    ),
]


@dataclass
class ToolResult:
    text: str
    ok: bool
    ms: float


@dataclass
class Toolbox:
    workspace: Workspace
    session: Client | None = None
    inspected: dict[int, Issue] = field(default_factory=dict)
    mcp_names: set[str] = field(default_factory=set)
    commands_enabled: bool = True
    memory: Memory | None = None
    on_memory_change: Callable[[], None] | None = None
    tester: SelfTest | None = None  # set during the executor's self-test: browser tools, no writes

    async def attach(self, session: Client) -> None:
        self.session = session
        listed = (await session.list_tools()).tools
        self.mcp_names = {t.name for t in listed if t.name in MCP_TOOLS}
        self.mcp_schemas = [
            function(
                t.name,
                t.description or "",
                dict(t.input_schema.get("properties", {})),
                list(t.input_schema.get("required", [])),
            )
            for t in listed
            if t.name in self.mcp_names
        ]

    mcp_schemas: list[dict[str, object]] = field(default_factory=list)

    def schemas(self) -> list[dict[str, object]]:
        general = [s for s in GENERAL if self.commands_enabled or "run_command" not in str(s)]
        if self.tester is not None:
            general = [s for s in general if not any(w in str(s) for w in WRITERS)]
            return [*general, *self.tester.schemas(), *self.mcp_schemas]
        return [*general, *(MEMORY if self.memory else []), *self.mcp_schemas]

    async def call(self, call: ToolCall) -> ToolResult:
        started = perf_counter()
        try:
            if "__invalid_json__" in call.arguments:
                raise WorkspaceError("Tool arguments were not valid JSON; send an object.")
            text = await self.dispatch(call.name, call.arguments)
            ok = True
        except (WorkspaceError, NoteError) as error:
            text, ok = f"Error: {error}", False
        except Exception as error:  # a tool failure goes back to the model, never crashes a run
            text, ok = f"Error: {type(error).__name__}: {str(error)[:200]}", False
        if len(text) > MAX_RESULT_CHARS:
            text = text[:MAX_RESULT_CHARS] + f"\n[truncated {len(text) - MAX_RESULT_CHARS} chars]"
        return ToolResult(text=text, ok=ok, ms=(perf_counter() - started) * 1000)

    async def dispatch(self, name: str, args: dict[str, object]) -> str:
        def text(key: str, default: str | None = None) -> str:
            value = args.get(key, default)
            if not isinstance(value, str):
                raise WorkspaceError(f"Argument '{key}' must be a string.")
            return value

        if self.tester is not None:
            if self.tester.handles(name):
                return await self.tester.call(name, args)
            if name in WRITERS | {"save_note"}:
                raise WorkspaceError(
                    "Files cannot change during the self-test. Put what must change in your "
                    "diagnosis: you fix it right after."
                )
            self.tester.counted()
        if name == "read_file":
            return self.workspace.read(text("path"))
        if name == "write_file":
            return self.workspace.write(text("path"), text("content"))
        if name == "append_file":
            return self.workspace.append(text("path"), text("content"))
        if name == "list_files":
            names = self.workspace.listing(text("path", "."))
            return "\n".join(names) if names else "(empty)"
        if name == "run_command" and self.commands_enabled:
            code, output = await self.workspace.run(text("command"))
            return f"exit code {code}\n{output}"
        if name == "read_memory" and self.memory is not None:
            return self.memory.read_note(text("name"))
        if name == "save_note" and self.memory is not None:
            result = self.memory.write_note(text("name"), text("text"))
            if self.on_memory_change is not None:
                self.on_memory_change()
            return result
        if name == "load_skill":
            skill = load_skills().get(text("name"))
            if skill is None:
                raise WorkspaceError("Unknown skill. Known: " + ", ".join(load_skills()))
            return skill.body
        if name in self.mcp_names and self.session is not None:
            return await self.call_mcp(name, args)
        raise WorkspaceError(f"Unknown tool: {name}")

    async def call_mcp(self, name: str, args: dict[str, object]) -> str:
        assert self.session is not None
        result = await self.session.call_tool(name, args, read_timeout_seconds=15)
        if result.is_error or result.structured_content is None:
            raise WorkspaceError(f"The issue tool rejected the call to {name}.")
        data = result.structured_content
        if name == "get_issue":
            issue = Issue.model_validate(data)
            self.inspected[issue.id] = issue
        return json.dumps(data, ensure_ascii=False)
