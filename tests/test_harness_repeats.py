from pathlib import Path

from issue_brief.harness.repeats import STOP_AT, WARN_AT, RepeatGuard
from issue_brief.harness.workspace import Workspace


def test_guard_counts_only_identical_writes_to_the_same_path() -> None:
    guard = RepeatGuard()
    assert [guard.note_write("a.css", "x") for _ in range(WARN_AT)] == [1, 2, 3]
    assert guard.note_write("a.css", "y") == 1  # different content restarts the count
    assert guard.note_write("b.css", "x") == 1  # another file is separate
    assert STOP_AT > WARN_AT


def test_rewriting_the_same_content_says_unchanged(tmp_path: Path) -> None:
    ws = Workspace(tmp_path)
    assert ws.write("style.css", "body{}").startswith("Wrote")
    assert ws.write("style.css", "body{}").startswith("unchanged")
    assert ws.write("style.css", "body{color:red}").startswith("Wrote")
