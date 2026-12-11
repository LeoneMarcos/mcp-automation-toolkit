import asyncio
from pathlib import Path

import psycopg
import pytest

from issue_brief.agent import server_parameters, triage
from issue_brief.db import seed
from issue_brief.domain import load_snapshot
from issue_brief.model import OfflineModel
from issue_brief.store import PostgresSource, PostgresStore, SnapshotStore, State

EXAMPLE = Path(__file__).resolve().parents[1] / "examples" / "issues.json"


def test_seed_is_idempotent_and_keeps_label_order(database_url: str) -> None:
    assert seed(database_url, EXAMPLE) == 5
    assert seed(database_url, EXAMPLE) == 5
    with psycopg.connect(database_url) as conn:
        assert conn.execute("SELECT count(*) FROM issues").fetchone() == (5,)
        assert conn.execute("SELECT count(*) FROM labels").fetchone() == (4,)
    store = PostgresStore(database_url)
    try:
        issue = store.get_issue(12)
        assert issue is not None and issue.labels == ["bug", "blocking"]
        empty = store.get_issue(31)
        assert empty is not None and empty.labels == ["design"]
    finally:
        store.close()


@pytest.mark.parametrize("state", ["open", "closed", "all"])
@pytest.mark.parametrize("query", ["", "BUG", "  digest ", "design", "nothing-matches"])
def test_postgres_matches_snapshot_store(database_url: str, state: State, query: str) -> None:
    seed(database_url, EXAMPLE)
    snapshot = SnapshotStore(load_snapshot(EXAMPLE))
    store = PostgresStore(database_url)
    try:
        assert store.list_issues(state, query) == snapshot.list_issues(state, query)
        for issue_id in (12, 44, 999):
            assert store.get_issue(issue_id) == snapshot.get_issue(issue_id)
    finally:
        store.close()


def test_store_session_is_read_only(database_url: str) -> None:
    seed(database_url, EXAMPLE)
    store = PostgresStore(database_url)
    try:
        with pytest.raises(psycopg.errors.ReadOnlySqlTransaction):
            store.conn.execute("DELETE FROM issues")
        with pytest.raises(psycopg.errors.ReadOnlySqlTransaction):
            store.conn.execute("UPDATE issues SET title = 'x'")
    finally:
        store.close()


def test_schema_constraints_reject_bad_rows(database_url: str) -> None:
    with psycopg.connect(database_url) as conn:
        with pytest.raises(psycopg.errors.CheckViolation):
            conn.execute("INSERT INTO issues (id, title, body) VALUES (0, 't', 'b')")
    with psycopg.connect(database_url) as conn:
        with pytest.raises(psycopg.errors.CheckViolation):
            conn.execute("INSERT INTO issues (id, title, body) VALUES (1, %s, 'b')", ["x" * 161])
    with psycopg.connect(database_url) as conn:
        with pytest.raises(psycopg.errors.CheckViolation):
            conn.execute("INSERT INTO issues (id, title, body, state) VALUES (1, 't', 'b', 'x')")


def test_triage_over_postgres_equals_snapshot_triage(database_url: str) -> None:
    seed(database_url, EXAMPLE)
    from_db = asyncio.run(triage(PostgresSource(database_url), OfflineModel()))
    from_file = asyncio.run(triage(EXAMPLE, OfflineModel()))
    assert from_db == from_file
    assert [card.issue_id for card in from_db.recommendations] == [12, 17, 22]


def test_database_url_stays_out_of_argv_and_repr() -> None:
    source = PostgresSource("postgresql://user:s3cret@db/app")
    params = server_parameters(source)
    assert "s3cret" not in " ".join(params.args)
    assert "s3cret" not in repr(source)
    assert params.env == {"ISSUE_BRIEF_DATABASE_URL": "postgresql://user:s3cret@db/app"}
