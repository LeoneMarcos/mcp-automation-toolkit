import asyncio
import os
import sys
from pathlib import Path

import pytest

from issue_brief.harness.workspace import MAX_FILE_BYTES, Workspace, WorkspaceError

COMMANDS = ("python", "ls", "cat")


def make(tmp_path: Path, **kwargs: object) -> Workspace:
    return Workspace(tmp_path / "ws", commands=COMMANDS, **kwargs)  # type: ignore[arg-type]


@pytest.mark.parametrize(
    "path",
    ["../x", "a/../../x", "/etc/passwd", "~/x", "C:\\Windows\\x", "\\\\host\\share", "", "a\x00b"],
)
def test_paths_that_leave_the_workspace_are_refused(tmp_path: Path, path: str) -> None:
    workspace = make(tmp_path)
    with pytest.raises(WorkspaceError):
        workspace.write(path, "x")
    with pytest.raises(WorkspaceError):
        workspace.read(path)
    assert not (tmp_path / "x").exists()


def test_symlinks_cannot_be_used_to_escape(tmp_path: Path) -> None:
    secret = tmp_path / "secret.txt"
    secret.write_text("top secret")
    workspace = make(tmp_path)
    try:
        os.symlink(secret, workspace.root / "link.txt")
        os.symlink(tmp_path, workspace.root / "dir")
    except (OSError, NotImplementedError):
        pytest.skip("symlinks unavailable")
    with pytest.raises(WorkspaceError):
        workspace.read("link.txt")
    with pytest.raises(WorkspaceError):
        workspace.write("dir/new.txt", "x")
    assert secret.read_text() == "top secret" and not (tmp_path / "new.txt").exists()
    assert "link.txt" not in workspace.listing()


def test_write_read_list_and_limits(tmp_path: Path) -> None:
    workspace = make(tmp_path)
    workspace.write("notes/a.txt", "hello")
    assert workspace.read("notes/a.txt") == "hello"
    assert workspace.listing() == ["notes/", "notes/a.txt"]
    with pytest.raises(WorkspaceError):
        workspace.write("big.txt", "x" * (MAX_FILE_BYTES + 1))
    with pytest.raises(WorkspaceError):
        workspace.write("notes", "now a file over a folder")
    with pytest.raises(WorkspaceError):
        workspace.read("missing.txt")


@pytest.mark.parametrize(
    "command",
    [
        "rm -rf x",
        "curl http://example.com",
        "/bin/ls",
        "./run.sh",
        "cat ../secret",
        "cat /etc/passwd",
        "python --check=/etc/passwd",
        "python ~/x.py",
        "ls 'unterminated",
    ],
)
def test_commands_are_allowlisted_and_arguments_stay_inside(tmp_path: Path, command: str) -> None:
    with pytest.raises(WorkspaceError):
        asyncio.run(make(tmp_path).run(command))


def test_commands_run_in_the_workspace_with_a_clean_environment(tmp_path: Path) -> None:
    workspace = make(tmp_path)
    workspace.write(
        "show.py", "import os\nprint(os.getcwd())\nprint(os.environ.get('SECRET_TOKEN'))\n"
    )
    os.environ["SECRET_TOKEN"] = "do-not-leak"
    try:
        code, output = asyncio.run(workspace.run("python show.py"))
    finally:
        del os.environ["SECRET_TOKEN"]
    assert code == 0
    assert str(workspace.root) in output and "do-not-leak" not in output


@pytest.mark.parametrize(
    "command",
    [
        "cat a.txt > /tmp/out.txt",
        "cat a.txt | wc",
        "python a.py >> log.txt",
        "python a.py 2>&1",
        "python - <<'PYEOF'\nprint('hi')\nPYEOF",
        "python3 - <<'PYEOF'\nx = '''<a href=\"/x\">'''\n",  # an unclosed quote, as a heredoc body
    ],
)
def test_shell_syntax_is_refused_with_what_to_do_instead(tmp_path: Path, command: str) -> None:
    with pytest.raises(WorkspaceError, match="write_file"):
        asyncio.run(make(tmp_path).run(command))


def test_a_pipe_inside_quotes_is_just_text(tmp_path: Path) -> None:
    code, output = asyncio.run(make(tmp_path).run('python -c "print(1 | 2)"'))
    assert code == 0 and output.strip() == "3"


def test_inline_code_with_a_colon_says_to_save_a_script(tmp_path: Path) -> None:
    with pytest.raises(WorkspaceError, match="write_file"):
        asyncio.run(make(tmp_path).run("python -c \"\nprint('size:', 1/2)\n\""))


def test_append_builds_a_file_in_parts_under_the_same_limits(tmp_path: Path) -> None:
    workspace = make(tmp_path)
    workspace.append("page.html", "<html>")  # created when missing
    workspace.append("page.html", "<body></body>")
    workspace.append("page.html", "</html>")
    assert workspace.read("page.html") == "<html><body></body></html>"
    assert "page.html" in workspace.created
    with pytest.raises(WorkspaceError):
        workspace.append("page.html", "x" * MAX_FILE_BYTES)
    with pytest.raises(WorkspaceError):
        workspace.append("../escape.txt", "x")


def test_a_command_that_runs_too_long_is_killed(tmp_path: Path) -> None:
    workspace = make(tmp_path, command_timeout=1)
    workspace.write("slow.py", "import time\ntime.sleep(30)\n")
    with pytest.raises(WorkspaceError, match="timed out"):
        asyncio.run(workspace.run("python slow.py"))


def test_python_is_the_harness_interpreter(tmp_path: Path) -> None:
    workspace = make(tmp_path)
    workspace.write("v.py", "import sys\nprint(sys.executable)\n")
    _, output = asyncio.run(workspace.run("python v.py"))
    assert output.strip() == sys.executable
