"""Resolve the entry point before approval. Execution cannot change the approved target."""

from pathlib import PurePosixPath

from .models import CommandSucceeds, Criterion, FileContains, FileExists, Plan
from .workspace import PYTHON_NAMES, Workspace, WorkspaceError, safe_relative, split_command

LAUNCHERS = {**dict.fromkeys(PYTHON_NAMES, (".py", ".pyw")), "node": (".js", ".mjs", ".cjs")}
DEFAULT_NAMES = {"main", "app", "game", "index"}


def launch_path(command: str) -> str:
    args = split_command(command)
    if len(args) < 2:
        return ""
    suffixes = LAUNCHERS.get(args[0].lower().removesuffix(".exe"))
    if not suffixes:
        return ""
    for arg in args[1:]:
        if arg in {"-u", "-B", "-O", "-I", "-s", "-S", "-E"}:
            continue
        if arg.startswith("-") or not arg.lower().endswith(suffixes):
            return ""  # -m, -c, module runners and unrelated tests aren't direct launchers
        return PurePosixPath(safe_relative(arg).replace("\\", "/")).as_posix()
    return ""


def entry_contract(explicit: str, criteria: list[Criterion]) -> str:
    """Use a single direct launch command as evidence, including a missing extension."""
    commands = {launch_path(c.command) for c in criteria if isinstance(c, CommandSucceeds)}
    commands.discard("")
    files = [c.path for c in criteria if isinstance(c, (FileExists, FileContains))]
    entry = explicit or (next(iter(commands)) if len(commands) == 1 else "")
    if not entry:
        candidates = {f for f in files if f.lower().endswith((".py", ".html", ".htm", ".js"))}
        if len(candidates) == 1:
            entry = candidates.pop()
        elif len(set(files)) == 1:
            entry = files[0]
    if not entry:
        return ""
    try:
        entry = PurePosixPath(safe_relative(entry).replace("\\", "/")).as_posix()
        safe_relative(entry)
    except WorkspaceError as error:
        raise ValueError(str(error)) from None
    if entry == "." or entry.startswith("-"):
        raise ValueError("Use a relative filename for entry_point.")
    if len(commands) == 1:
        launcher = next(iter(commands))
        if entry == str(PurePosixPath(launcher).with_suffix("")):
            entry = launcher
    if explicit and commands and entry not in commands:
        raise ValueError(
            f"entry_point {entry} conflicts with the launch command: {sorted(commands)}"
        )
    for criterion in criteria:
        if isinstance(criterion, (FileExists, FileContains)):
            path = PurePosixPath(criterion.path.replace("\\", "/")).as_posix()
            if path in {entry, str(PurePosixPath(entry).with_suffix(""))}:
                criterion.path = entry
    # Keep separate artifacts (e.g. a test script). Do not silently replace another criterion.
    if not any(isinstance(c, (FileExists, FileContains)) and c.path == entry for c in criteria):
        criteria.append(FileExists(id="entry_point", description=entry, path=entry))
    return entry


def reconcile_entry(plan: Plan, workspace: Workspace) -> dict[str, object]:
    """Recover a single newly produced default launcher. Never guess between modules."""
    expected = plan.entry_point
    if not expected:
        return {}
    dest = workspace.resolve(expected)
    if dest.is_file():
        return {}
    suffix = dest.suffix.lower()
    candidates = [
        p.relative_to(workspace.root).as_posix()
        for p in workspace.files_under(workspace.root)
        if p.suffix.lower() == suffix
    ]
    evidence: dict[str, object] = {"expected": expected, "found": candidates[:12], "fixed": False}
    if len(candidates) != 1 or dest.exists():
        return evidence
    name = candidates[0]
    source = workspace.resolve(name)
    if (
        name not in workspace.created
        or source.stem.lower() not in DEFAULT_NAMES
        or source.parent != dest.parent
        or suffix not in {".py", ".html", ".htm", ".js", ".mjs"}
        or any(getattr(c, "path", "") == name for c in plan.criteria)
    ):
        return evidence
    # The destination's absence was checked in this mission's single writer. Avoid following
    # links or touching any previously existing file, even on case-insensitive filesystems.
    if (workspace.root / expected).is_symlink():
        return evidence
    try:
        dest.hardlink_to(source)
        source.unlink()
    except OSError:
        return evidence
    evidence["fixed"] = True
    return evidence
