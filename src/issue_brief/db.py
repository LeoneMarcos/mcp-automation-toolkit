"""Create the schema and seed PostgreSQL from a JSON snapshot (idempotent)."""

import argparse
import sys
from importlib import resources
from pathlib import Path

import psycopg

from .domain import load_snapshot
from .store import DATABASE_ENV, database_url_from_env


def init_schema(url: str) -> None:
    script = resources.files("issue_brief").joinpath("schema.sql").read_text(encoding="utf-8")
    with psycopg.connect(url, connect_timeout=5) as conn:
        conn.execute(script)


def seed(url: str, snapshot: Path) -> int:
    """Upsert every issue and replace its labels, in one transaction. Returns the issue count."""
    issues = load_snapshot(snapshot)  # validates size, schema, and unique IDs first
    with psycopg.connect(url, connect_timeout=5) as conn:
        for issue in issues.values():
            conn.execute(
                """INSERT INTO issues (id, title, body, state) VALUES (%s, %s, %s, %s)
                   ON CONFLICT (id) DO UPDATE
                   SET title = EXCLUDED.title, body = EXCLUDED.body, state = EXCLUDED.state""",
                [issue.id, issue.title, issue.body, issue.state],
            )
            conn.execute("DELETE FROM issue_labels WHERE issue_id = %s", [issue.id])
            for position, name in enumerate(dict.fromkeys(issue.labels)):
                row = conn.execute(
                    """INSERT INTO labels (name) VALUES (%s)
                       ON CONFLICT (name) DO UPDATE SET name = EXCLUDED.name RETURNING id""",
                    [name],
                ).fetchone()
                assert row is not None
                conn.execute(
                    "INSERT INTO issue_labels (issue_id, label_id, position) VALUES (%s, %s, %s)",
                    [issue.id, row[0], position],
                )
    return len(issues)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, epilog=f"Connection: ${DATABASE_ENV}.")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("init", help="Create tables if they do not exist.")
    seed_parser = commands.add_parser("seed", help="Create tables, then load a JSON snapshot.")
    seed_parser.add_argument("snapshot", type=Path)
    args = parser.parse_args()
    try:
        url = database_url_from_env()
        init_schema(url)
        if args.command == "seed":
            print(f"Seeded {seed(url, args.snapshot)} issues.")
        else:
            print("Schema ready.")
    except (psycopg.Error, ValueError, OSError) as error:
        print(f"Database setup failed: {error}", file=sys.stderr)
        raise SystemExit(1) from None


if __name__ == "__main__":
    main()
