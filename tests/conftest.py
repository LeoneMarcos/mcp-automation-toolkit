import os
from collections.abc import Iterator

import keyring
import keyring.backend
import psycopg
import pytest
from keyring.errors import PasswordDeleteError

TEST_DATABASE_ENV = "ISSUE_BRIEF_TEST_DATABASE_URL"


class MemoryKeyring(keyring.backend.KeyringBackend):
    """A vault in memory, so no test ever reads or writes the real one."""

    priority = 1  # type: ignore[assignment]

    def __init__(self) -> None:
        self.items: dict[tuple[str, str], str] = {}

    def get_password(self, service: str, username: str) -> str | None:
        return self.items.get((service, username))

    def set_password(self, service: str, username: str, password: str) -> None:
        self.items[(service, username)] = password

    def delete_password(self, service: str, username: str) -> None:
        if self.items.pop((service, username), None) is None:
            raise PasswordDeleteError("not found")


@pytest.fixture(autouse=True)
def vault(monkeypatch: pytest.MonkeyPatch) -> Iterator[MemoryKeyring]:
    backend = MemoryKeyring()
    previous = keyring.get_keyring()
    keyring.set_keyring(backend)
    monkeypatch.delenv("GROQ_API_KEY", raising=False)
    yield backend
    keyring.set_keyring(previous)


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
