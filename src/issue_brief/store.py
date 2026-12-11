"""Read-only issue stores: the JSON snapshot and PostgreSQL behind one small interface."""

import os
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal, Protocol

import psycopg
from psycopg.rows import dict_row

from .domain import Issue, load_snapshot

DATABASE_ENV = "ISSUE_BRIEF_DATABASE_URL"
MAX_ROWS = 500

State = Literal["open", "closed", "all"]


@dataclass(frozen=True)
class PostgresSource:
    """Where to read issues from. The URL may hold a password, so it never appears in repr."""

    url: str = field(repr=False)


Source = Path | PostgresSource


class IssueStore(Protocol):
    def list_issues(self, state: State, query: str) -> list[Issue]: ...

    def get_issue(self, issue_id: int) -> Issue | None: ...


def matches(issue: Issue, state: State, needle: str) -> bool:
    """The one search rule, shared by every store so backends cannot drift apart."""
    return (state == "all" or issue.state == state) and needle in (
        f"{issue.title} {' '.join(issue.labels)}".casefold()
    )


class SnapshotStore:
    def __init__(self, issues: Mapping[int, Issue]) -> None:
        self.issues = issues

    def list_issues(self, state: State, query: str) -> list[Issue]:
        needle = query.casefold().strip()
        ordered = sorted(self.issues.values(), key=lambda issue: issue.id)
        return [issue for issue in ordered if matches(issue, state, needle)]

    def get_issue(self, issue_id: int) -> Issue | None:
        return self.issues.get(issue_id)


SELECT = """
SELECT i.id, i.title, i.body, i.state,
       COALESCE(array_agg(l.name ORDER BY il.position) FILTER (WHERE l.id IS NOT NULL),
                '{}') AS labels
FROM issues i
LEFT JOIN issue_labels il ON il.issue_id = i.id
LEFT JOIN labels l ON l.id = il.label_id
"""


class PostgresStore:
    """Reads only. The session itself is read-only, so a bug here cannot write."""

    def __init__(self, url: str) -> None:
        self.conn = psycopg.connect(
            url,
            autocommit=True,
            row_factory=dict_row,
            options="-c default_transaction_read_only=on",
            connect_timeout=5,
        )

    def close(self) -> None:
        self.conn.close()

    def list_issues(self, state: State, query: str) -> list[Issue]:
        needle = query.casefold().strip()
        where, params = ("", []) if state == "all" else ("WHERE i.state = %s", [state])
        sql = f"{SELECT} {where} GROUP BY i.id ORDER BY i.id LIMIT {MAX_ROWS}"
        rows = self.conn.execute(sql, params).fetchall()
        issues = (Issue.model_validate(row) for row in rows)
        return [issue for issue in issues if matches(issue, state, needle)]

    def get_issue(self, issue_id: int) -> Issue | None:
        sql = f"{SELECT} WHERE i.id = %s GROUP BY i.id"
        row = self.conn.execute(sql, [issue_id]).fetchone()
        return None if row is None else Issue.model_validate(row)


def database_url_from_env() -> str:
    url = os.environ.get(DATABASE_ENV, "").strip()
    if not url:
        raise ValueError(f"Set {DATABASE_ENV} to a PostgreSQL connection URL.")
    return url


def open_store(source: Source) -> IssueStore:
    if isinstance(source, PostgresSource):
        return PostgresStore(source.url)
    return SnapshotStore(load_snapshot(source))
