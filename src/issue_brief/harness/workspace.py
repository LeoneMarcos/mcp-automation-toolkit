"""The mission workspace. The boundary lives here, in code, and not in any prompt."""

import asyncio
import contextlib
import os
import shlex
import shutil
import subprocess
import sys
from pathlib import Path, PurePosixPath, PureWindowsPath

MAX_FILE_BYTES = 256 * 1024
MAX_WORKSPACE_BYTES = 8 * 1024 * 1024
MAX_LISTING = 200
MAX_OUTPUT_CHARS = 12_000
PYTHON_NAMES = {"python", "python3", "py"}


class WorkspaceError(Exception):
    """Refusals and failures phrased so the model can correct itself."""


def safe_relative(path: str) -> str:
    """Syntactic check shared by plan validation and the tools; the tools also resolve links."""
    if not path or "\x00" in path or len(path) > 200:
        raise WorkspaceError("Path is empty or invalid.")
    posix, windows = PurePosixPath(path), PureWindowsPath(path)
    if (
        posix.is_absolute()
        or windows.is_absolute()
        or windows.drive
        or path.startswith(("~", "\\"))
    ):
        raise WorkspaceError("Use a path relative to the workspace, not an absolute one.")
    if ".." in posix.parts or ".." in windows.parts:
        raise WorkspaceError("Paths may not leave the workspace ('..').")
    if os.name == "nt" and ":" in path:
        raise WorkspaceError("':' is not allowed in workspace paths.")
    for part in (*posix.parts, *windows.parts):
        if part.split(".")[0].lower() in RESERVED or part != part.rstrip(". "):
            raise WorkspaceError(f"'{part}' is not a usable file name on every platform.")
    return path


RESERVED = {
    "con",
    "prn",
    "aux",
    "nul",
    *(f"com{n}" for n in range(1, 10)),
    *(f"lpt{n}" for n in range(1, 10)),
}


def split_command(command: str, windows: bool | None = None) -> list[str]:
    """shlex splitting that keeps backslashes on Windows, where they are path separators."""
    if not (os.name == "nt" if windows is None else windows):
        return shlex.split(command)
    tokens = shlex.split(command, posix=False)
    return [t[1:-1] if len(t) > 1 and t[0] == t[-1] and t[0] in "\"'" else t for t in tokens]


SHELL_TOKENS = {"|", "||", "&&", "&", ";", ">", ">>", "<", "2>", "2>&1", "&>"}
NO_SHELL = (
    "No shell here: heredocs, pipes and redirects do not work. Save the script with write_file "
    "(or append_file for the next parts) and run it, for example: python script.py"
)
INLINE_CODE = (
    "Inline code (python -c) with a ':' or '/' in it is refused, because it looks like a path "
    "outside the workspace. Save the code with write_file and run: python script.py"
)


def uses_shell_syntax(command: str) -> bool:
    """A pipe, a redirect or a heredoc as its own token. Quoted text (`python -c "a | b"`) is one
    token, so it does not count."""
    try:
        tokens = split_command(command)
    except ValueError:  # an unclosed quote is what a heredoc body usually looks like
        tokens = command.split()
    return any(t in SHELL_TOKENS or t.startswith("<<") for t in tokens)


def looks_like_path(token: str) -> bool:
    return (
        "/" in token
        or "\\" in token
        or token.startswith(("~", ".."))
        or (len(token) > 1 and token[1] == ":")
    )


def parse_command(command: str, allowed: frozenset[str]) -> list[str]:
    """Split without a shell and accept only an allowlisted bare program name."""
    try:
        argv = split_command(command)
    except ValueError as error:
        raise WorkspaceError(f"Cannot parse the command: {error}") from None
    if not argv:
        raise WorkspaceError("Empty command.")
    name = argv[0]
    if looks_like_path(name):
        raise WorkspaceError("Give the program name only, without a path.")
    if name.lower().removesuffix(".exe") not in allowed:
        listed = ", ".join(sorted(allowed)) or "none"
        raise WorkspaceError(f"'{name}' is not an allowed command. Allowed: {listed}.")
    return argv


def path_arguments(argv: list[str]) -> list[str]:
    """Arguments (or the value of --flag=value) that look like filesystem paths."""
    found = []
    for token in argv[1:]:
        for part in token.split("=", 1) if token.startswith("-") else [token]:
            if looks_like_path(part) and part not in {"-", "--"}:
                found.append(part)
    return found


class Workspace:
    def __init__(
        self, root: Path, *, commands: tuple[str, ...] = (), command_timeout: int = 60
    ) -> None:
        root.mkdir(parents=True, exist_ok=True)
        self.root = root.resolve()
        self.commands = frozenset(commands)
        self.command_timeout = command_timeout
        self.created: set[str] = set()

    # -- files --------------------------------------------------------------------------------
    def resolve(self, rel: str) -> Path:
        safe_relative(rel)
        target = (self.root / rel).resolve()
        if not target.is_relative_to(self.root):
            raise WorkspaceError("That path resolves outside the workspace.")
        return target

    def read(self, rel: str) -> str:
        target = self.resolve(rel)
        if not target.is_file():
            raise WorkspaceError(f"No such file: {rel}")
        with target.open("rb") as stream:
            data = stream.read(MAX_FILE_BYTES + 1)
        text = data[:MAX_FILE_BYTES].decode("utf-8", errors="replace")
        return text + ("\n[file truncated]" if len(data) > MAX_FILE_BYTES else "")

    def write(self, rel: str, content: str) -> str:
        data = content.encode("utf-8")
        if len(data) > MAX_FILE_BYTES:
            raise WorkspaceError(f"File too large (limit {MAX_FILE_BYTES // 1024} KiB).")
        target = self.resolve(rel)
        if target == self.root or target.is_dir():
            raise WorkspaceError("That path is a directory.")
        new = not target.exists()
        existing = 0 if new else target.stat().st_size
        if self.size() - existing + len(data) > MAX_WORKSPACE_BYTES:
            raise WorkspaceError("Workspace size limit reached.")
        target.parent.mkdir(parents=True, exist_ok=True)
        if not target.parent.resolve().is_relative_to(self.root):
            raise WorkspaceError("That path resolves outside the workspace.")
        target.write_bytes(data)
        if new:
            self.created.add(target.relative_to(self.root).as_posix())
        return f"Wrote {len(data)} bytes to {rel}"

    def append(self, rel: str, content: str) -> str:
        """Add to the end of a file (created if missing), under the same limits as `write`."""
        target = self.resolve(rel)
        before = target.read_bytes().decode("utf-8", errors="replace") if target.is_file() else ""
        self.write(rel, before + content)
        added, total = len(content.encode("utf-8")), target.stat().st_size
        return f"Appended {added} bytes to {rel} ({total} total)"

    def size(self) -> int:
        return sum(p.stat().st_size for p in self.files_under(self.root))

    def files_under(self, base: Path) -> list[Path]:
        return [p for p in sorted(base.rglob("*")) if p.is_file() and not p.is_symlink()]

    def listing(self, rel: str = ".") -> list[str]:
        target = self.resolve(rel) if rel not in ("", ".") else self.root
        if not target.is_dir():
            raise WorkspaceError(f"Not a directory: {rel}")
        names = [
            p.relative_to(self.root).as_posix() + ("/" if p.is_dir() else "")
            for p in sorted(target.rglob("*"))
            if not p.is_symlink()
        ]
        return names[:MAX_LISTING]

    # -- commands -----------------------------------------------------------------------------
    def check_argv(self, command: str) -> list[str]:
        if uses_shell_syntax(command):
            raise WorkspaceError(NO_SHELL)
        argv = parse_command(command, self.commands)
        for part in path_arguments(argv):
            try:
                self.resolve(part)
            except WorkspaceError:
                if any(c.isspace() for c in part):
                    raise WorkspaceError(INLINE_CODE) from None
                raise WorkspaceError(f"Argument '{part}' points outside the workspace.") from None
        return argv

    async def run(self, command: str) -> tuple[int, str]:
        argv = self.check_argv(command)
        stem = argv[0].lower().removesuffix(".exe")
        program = sys.executable if stem in PYTHON_NAMES else shutil.which(argv[0])
        if program is None:
            raise WorkspaceError(f"Command not found on this machine: {argv[0]}")
        argv[0] = program
        env = {
            key: value
            for key, value in os.environ.items()
            if key in {"PATH", "SYSTEMROOT", "LANG", "LC_ALL", "PATHEXT", "COMSPEC"}
        }
        env.update(
            HOME=str(self.root),
            USERPROFILE=str(self.root),
            TMPDIR=str(self.root),
            TEMP=str(self.root),
            TMP=str(self.root),
            PYTHONDONTWRITEBYTECODE="1",
        )
        kwargs: dict[str, object] = {}
        if os.name == "posix":
            kwargs["start_new_session"] = True
            kwargs["preexec_fn"] = self.limits
        else:
            kwargs["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP  # type: ignore[attr-defined]
        process = await asyncio.create_subprocess_exec(
            *argv,
            cwd=self.root,
            env=env,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
            **kwargs,  # type: ignore[arg-type]
        )
        try:
            out, _ = await asyncio.wait_for(process.communicate(), self.command_timeout)
        except TimeoutError:
            self.kill(process)
            await process.wait()
            raise WorkspaceError(f"Command timed out after {self.command_timeout}s.") from None
        except asyncio.CancelledError:
            self.kill(process)
            raise
        text = out.decode("utf-8", errors="replace")
        if len(text) > MAX_OUTPUT_CHARS:
            text = text[:MAX_OUTPUT_CHARS] + "\n[output truncated]"
        return process.returncode if process.returncode is not None else -1, text

    def limits(self) -> None:  # runs in the child on POSIX, before exec
        import resource

        cpu = self.command_timeout + 5
        resource.setrlimit(resource.RLIMIT_CPU, (cpu, cpu))
        resource.setrlimit(resource.RLIMIT_FSIZE, (MAX_WORKSPACE_BYTES, MAX_WORKSPACE_BYTES))

    @staticmethod
    def kill(process: asyncio.subprocess.Process) -> None:
        with contextlib.suppress(ProcessLookupError):
            if os.name == "posix":
                import signal

                os.killpg(process.pid, signal.SIGKILL)
            else:
                process.kill()
