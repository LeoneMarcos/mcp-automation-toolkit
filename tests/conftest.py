import os
from collections.abc import Iterator

import psycopg
import pytest

TEST_DATABASE_ENV = "ISSUE_BRIEF_TEST_DATABASE_URL"


@pytest.fixture
def database_url() -> Iterator[str]:
    """A scratch PostgreSQL database. Skipped locally when absent; required in CI."""
    url = os.environ.get(TEST_DATABASE_ENV)
    if not url:
        if os.environ.get("CI"):
            pytest.fail(f"{TEST_DATABASE_ENV} must be set in CI so PostgreSQL tests really run.")
        pytest.skip(f"set {TEST_DATABASE_ENV} to run the PostgreSQL tests")
    from issue_brief.db import init_schema

    init_schema(url)
    with psycopg.connect(url) as conn:
        conn.execute("TRUNCATE issues, labels RESTART IDENTITY CASCADE")
    yield url
