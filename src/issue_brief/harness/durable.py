"""Durable inbox, timers, outbox and the worker lease, on SQLite (default) or PostgreSQL.

One small SQL dialect layer, one set of statements. Both drivers are synchronous and run in a
thread behind a lock, so the same code works with any asyncio loop (including Windows').
"""

import asyncio
import json
import sqlite3
import time
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any, Literal, TypeVar

import psycopg
from psycopg.rows import dict_row
from pydantic import BaseModel

from .inbox import NO_MISSION, EventType, InboxEvent

T = TypeVar("T")
Row = dict[str, Any]
MAX_ATTEMPTS = 3
RETRY_SECONDS = 5.0
LEASE = "worker"


def schema(pg: bool) -> list[str]:
    pk = "BIGSERIAL PRIMARY KEY" if pg else "INTEGER PRIMARY KEY AUTOINCREMENT"
    return [
        f"""CREATE TABLE IF NOT EXISTS harness_inbox (
            id {pk}, mission_id TEXT NOT NULL, type TEXT NOT NULL, dedupe_key TEXT NOT NULL,
            payload TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'pending'
                CHECK (status IN ('pending', 'processing', 'done', 'failed')),
            attempts INTEGER NOT NULL DEFAULT 0, created_at DOUBLE PRECISION NOT NULL,
            available_at DOUBLE PRECISION NOT NULL, error TEXT,
            UNIQUE (mission_id, dedupe_key))""",
        """CREATE INDEX IF NOT EXISTS harness_inbox_pending ON harness_inbox (status, id)""",
        """CREATE TABLE IF NOT EXISTS harness_timers (
            id TEXT PRIMARY KEY, kind TEXT NOT NULL CHECK (kind IN ('followup', 'schedule')),
            key TEXT UNIQUE, mission_id TEXT NOT NULL, due_at DOUBLE PRECISION NOT NULL,
            interval_seconds INTEGER, payload TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'active' CHECK (status IN ('active', 'done', 'cancelled')),
            created_at DOUBLE PRECISION NOT NULL, last_fired_at DOUBLE PRECISION)""",
        """CREATE INDEX IF NOT EXISTS harness_timers_due ON harness_timers (status, due_at)""",
        f"""CREATE TABLE IF NOT EXISTS harness_outbox (
            id {pk}, mission_id TEXT NOT NULL, kind TEXT NOT NULL, title TEXT NOT NULL,
            body TEXT NOT NULL, dedupe_key TEXT NOT NULL UNIQUE,
            status TEXT NOT NULL DEFAULT 'pending'
                CHECK (status IN ('pending', 'delivered', 'dropped')),
            attempts INTEGER NOT NULL DEFAULT 0, created_at DOUBLE PRECISION NOT NULL,
            available_at DOUBLE PRECISION NOT NULL, delivered_at DOUBLE PRECISION,
            seen_at DOUBLE PRECISION)""",
        """CREATE TABLE IF NOT EXISTS harness_lease (
            name TEXT PRIMARY KEY, owner TEXT NOT NULL, expires_at DOUBLE PRECISION NOT NULL)""",
    ]


class Cx:
    """One transaction's worth of statements. `?` placeholders work on both databases."""

    def __init__(self, conn: Any, pg: bool) -> None:
        self.conn, self.pg = conn, pg

    def q(self, sql: str, params: Sequence[object] = ()) -> list[Row]:
        cursor = self.conn.execute(sql.replace("?", "%s") if self.pg else sql, params)
        if cursor.description is None:
            return []
        rows = cursor.fetchall()
        return list(rows) if self.pg else [dict(row) for row in rows]


class Db:
    def __init__(self, kind: Literal["sqlite", "postgres"], target: str | Path) -> None:
        self.kind, self.target = kind, target
        self.conn: Any = None
        self.lock = asyncio.Lock()

    @property
    def pg(self) -> bool:
        return self.kind == "postgres"

    def connect(self) -> Any:
        if self.pg:
            return psycopg.connect(str(self.target), autocommit=True, row_factory=dict_row)
        Path(self.target).parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(self.target), isolation_level=None, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA busy_timeout=5000")
        return conn

    def transact(self, fn: Callable[[Cx], T]) -> T:
        if self.conn is None or getattr(self.conn, "closed", False):
            self.conn = self.connect()
        if self.pg:
            with self.conn.transaction():
                return fn(Cx(self.conn, True))
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            result = fn(Cx(self.conn, False))
        except BaseException:
            self.conn.execute("ROLLBACK")
            raise
        self.conn.execute("COMMIT")
        return result

    async def run(self, fn: Callable[[Cx], T]) -> T:
        async with self.lock:
            work = asyncio.ensure_future(asyncio.to_thread(self.transact, fn))
            try:
                return await asyncio.shield(work)
            except asyncio.CancelledError:
                # A thread cannot be cancelled. Keep the lock until its transaction ends, or the
                # next caller would open a second one on the same connection.
                await asyncio.wait({work})
                if not work.cancelled():
                    work.exception()  # already handled by the caller's cancellation; mark retrieved
                raise

    async def close(self) -> None:
        async with self.lock:
            if self.conn is not None:
                await asyncio.to_thread(self.conn.close)
                self.conn = None


class Schedule(BaseModel):
    id: str
    mission: str
    backend: str
    model: str
    effort: str
    every_seconds: int
    next_due: float
    status: str
    last_mission_id: str | None = None


class Message(BaseModel):
    id: int
    mission_id: str
    kind: str
    title: str
    body: str
    status: str
    created_at: float
    delivered_at: float | None = None
    seen_at: float | None = None


class DurableState:
    """Inbox, timers, outbox and lease in one database, so a timer firing and the event it
    creates commit together: a crash can neither lose the event nor fire it twice."""

    def __init__(self, db: Db, clock: Callable[[], float] = time.time) -> None:
        self.db, self.clock = db, clock
        self.wake = asyncio.Event()
        self.poll_seconds = 0.5

    async def init(self) -> None:
        def create(cx: Cx) -> None:
            for statement in schema(self.db.pg):
                cx.q(statement)

        await self.db.run(create)

    async def close(self) -> None:
        await self.db.close()

    # -- worker lease: only one process runs the worker, scheduler and dispatcher ----------------
    async def acquire_lease(self, owner: str, ttl: float) -> bool:
        now = self.clock()

        def op(cx: Cx) -> bool:
            rows = cx.q(
                "INSERT INTO harness_lease (name, owner, expires_at) VALUES (?, ?, ?) "
                "ON CONFLICT (name) DO UPDATE SET owner = excluded.owner, "
                "expires_at = excluded.expires_at "
                "WHERE harness_lease.owner = excluded.owner OR harness_lease.expires_at < ? "
                "RETURNING owner",
                (LEASE, owner, now + ttl, now),
            )
            return bool(rows) and rows[0]["owner"] == owner

        return await self.db.run(op)

    async def release_lease(self, owner: str) -> None:
        await self.db.run(
            lambda cx: cx.q(
                "DELETE FROM harness_lease WHERE name = ? AND owner = ?", (LEASE, owner)
            )
        )

    # -- inbox ------------------------------------------------------------------------------------
    async def put(self, event: InboxEvent) -> bool:
        now = self.clock()
        payload = json.dumps(event.payload, ensure_ascii=False)

        def op(cx: Cx) -> bool:
            return bool(
                cx.q(
                    "INSERT INTO harness_inbox (mission_id, type, dedupe_key, payload, created_at, "
                    "available_at) VALUES (?, ?, ?, ?, ?, ?) "
                    "ON CONFLICT (mission_id, dedupe_key) DO NOTHING RETURNING id",
                    (event.mission_id, event.type, event.dedupe_key, payload, now, now),
                )
            )

        added = await self.db.run(op)
        if added:
            self.wake.set()
        return added

    async def stop_requested(self, mission_id: str) -> bool:
        return bool(
            await self.db.run(
                lambda cx: cx.q(
                    "SELECT 1 FROM harness_inbox WHERE mission_id = ? "
                    "AND type = 'mission.cancelled' "
                    "AND status = 'pending'",
                    (mission_id,),
                )
            )
        )

    async def claim(self) -> InboxEvent | None:
        now = self.clock()
        skip = " FOR UPDATE SKIP LOCKED" if self.db.pg else ""

        def op(cx: Cx) -> InboxEvent | None:
            rows = cx.q(
                "UPDATE harness_inbox SET status = 'processing', attempts = attempts + 1 "
                "WHERE id = (SELECT id FROM harness_inbox WHERE status = 'pending' "
                f"AND available_at <= ? ORDER BY id LIMIT 1{skip}) RETURNING *",
                (now,),
            )
            if not rows:
                return None
            row = rows[0]
            return InboxEvent(
                id=row["id"],
                type=row["type"],
                mission_id=row["mission_id"],
                dedupe_key=row["dedupe_key"],
                payload=json.loads(row["payload"]),
            )

        return await self.db.run(op)

    async def get(self) -> InboxEvent:
        while True:
            event = await self.claim()
            if event is not None:
                return event
            self.wake.clear()
            try:
                await asyncio.wait_for(self.wake.wait(), self.poll_seconds)
            except TimeoutError:
                pass

    async def done(self, event: InboxEvent) -> None:
        await self.db.run(
            lambda cx: cx.q("UPDATE harness_inbox SET status = 'done' WHERE id = ?", (event.id,))
        )

    async def fail(self, event: InboxEvent, error: str) -> None:
        retry_at = self.clock() + RETRY_SECONDS

        def op(cx: Cx) -> None:
            cx.q(
                "UPDATE harness_inbox SET error = ?, available_at = ?, "
                "status = CASE WHEN attempts >= ? THEN 'failed' ELSE 'pending' END WHERE id = ?",
                (error[:300], retry_at, MAX_ATTEMPTS, event.id),
            )

        await self.db.run(op)

    async def recover(self) -> int:
        """Events a dead worker was holding go back to pending; handlers are idempotent."""
        rows = await self.db.run(
            lambda cx: cx.q(
                "UPDATE harness_inbox SET status = 'pending' WHERE status = 'processing' "
                "RETURNING id"
            )
        )
        if rows:
            self.wake.set()
        return len(rows)

    async def idle(self, timeout: float = 30.0) -> None:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            rows = await self.db.run(
                lambda cx: cx.q(
                    "SELECT COUNT(*) AS n FROM harness_inbox "
                    "WHERE status IN ('pending', 'processing')"
                )
            )
            if rows[0]["n"] == 0:
                return
            await asyncio.sleep(0.02)
        raise TimeoutError("The inbox did not become idle.")

    async def forget(self, mission_id: str, remove: Callable[[], None]) -> bool:
        """Exclude worker claims while checking for outstanding decisions and deleting."""

        def op(cx: Cx) -> bool:
            rows = cx.q(
                "SELECT status FROM harness_inbox WHERE mission_id = ?"
                + (" FOR UPDATE" if self.db.pg else ""),
                (mission_id,),
            )
            if any(row["status"] in ("pending", "processing") for row in rows):
                return False
            cx.q(
                "DELETE FROM harness_timers WHERE mission_id = ? AND kind = 'followup'",
                (mission_id,),
            )
            cx.q("DELETE FROM harness_outbox WHERE mission_id = ?", (mission_id,))
            cx.q("DELETE FROM harness_inbox WHERE mission_id = ?", (mission_id,))
            remove()
            return True

        return await self.db.run(op)

    async def inbox_rows(self) -> list[Row]:
        return await self.db.run(lambda cx: cx.q("SELECT * FROM harness_inbox ORDER BY id"))

    # -- timers -----------------------------------------------------------------------------------
    async def add_followup(
        self, key: str, mission_id: str, due_at: float, payload: dict[str, object]
    ) -> None:
        now = self.clock()
        await self.db.run(
            lambda cx: cx.q(
                "INSERT INTO harness_timers (id, kind, key, mission_id, due_at, payload, "
                "created_at) VALUES (?, 'followup', ?, ?, ?, ?, ?) ON CONFLICT (key) DO NOTHING",
                (key, key, mission_id, due_at, json.dumps(payload), now),
            )
        )

    async def cancel_followups(self, mission_id: str) -> None:
        await self.db.run(
            lambda cx: cx.q(
                "UPDATE harness_timers SET status = 'cancelled' WHERE mission_id = ? "
                "AND kind = 'followup' AND status = 'active'",
                (mission_id,),
            )
        )

    async def add_schedule(
        self,
        schedule_id: str,
        mission: str,
        backend: str,
        model: str,
        effort: str,
        every_seconds: int,
        first_due: float,
    ) -> None:
        payload = {"mission": mission, "backend": backend, "model": model, "effort": effort}
        now = self.clock()
        await self.db.run(
            lambda cx: cx.q(
                "INSERT INTO harness_timers (id, kind, mission_id, due_at, interval_seconds, "
                "payload, created_at) VALUES (?, 'schedule', ?, ?, ?, ?, ?)",
                (schedule_id, NO_MISSION, first_due, every_seconds, json.dumps(payload), now),
            )
        )

    @staticmethod
    def schedule_from(row: Row) -> Schedule:
        data = json.loads(row["payload"])
        return Schedule(
            id=row["id"],
            mission=data["mission"],
            backend=data["backend"],
            model=data["model"],
            effort=data["effort"],
            every_seconds=row["interval_seconds"],
            next_due=row["due_at"],
            status=row["status"],
            last_mission_id=data.get("last_mission_id"),
        )

    async def schedules(self, active_only: bool = True) -> list[Schedule]:
        where = " AND status = 'active'" if active_only else ""
        rows = await self.db.run(
            lambda cx: cx.q(
                f"SELECT * FROM harness_timers WHERE kind = 'schedule'{where} ORDER BY created_at"
            )
        )
        return [self.schedule_from(r) for r in rows]

    async def schedule(self, schedule_id: str) -> Schedule | None:
        rows = await self.db.run(
            lambda cx: cx.q(
                "SELECT * FROM harness_timers WHERE id = ? AND kind = 'schedule'", (schedule_id,)
            )
        )
        return self.schedule_from(rows[0]) if rows else None

    async def cancel_schedule(self, schedule_id: str) -> bool:
        rows = await self.db.run(
            lambda cx: cx.q(
                "UPDATE harness_timers SET status = 'cancelled' WHERE id = ? AND kind = 'schedule'"
                " AND status = 'active' RETURNING id",
                (schedule_id,),
            )
        )
        return bool(rows)

    async def note_schedule_run(self, schedule_id: str, mission_id: str) -> None:
        def op(cx: Cx) -> None:
            rows = cx.q("SELECT payload FROM harness_timers WHERE id = ?", (schedule_id,))
            if rows:
                data = json.loads(rows[0]["payload"])
                data["last_mission_id"] = mission_id
                cx.q(
                    "UPDATE harness_timers SET payload = ? WHERE id = ?",
                    (json.dumps(data), schedule_id),
                )

        await self.db.run(op)

    async def fire_due(self) -> int:
        """Turn due timers into inbox events and advance them, all in one transaction."""
        now = self.clock()

        def op(cx: Cx) -> int:
            due = cx.q(
                "SELECT * FROM harness_timers WHERE status = 'active' AND due_at <= ? "
                "ORDER BY due_at LIMIT 50",
                (now,),
            )
            for row in due:
                kind: EventType = (
                    "timer.schedule" if row["kind"] == "schedule" else "timer.followup"
                )
                payload = {**json.loads(row["payload"]), "timer_id": row["id"]}
                cx.q(
                    "INSERT INTO harness_inbox (mission_id, type, dedupe_key, payload, created_at, "
                    "available_at) VALUES (?, ?, ?, ?, ?, ?) "
                    "ON CONFLICT (mission_id, dedupe_key) DO NOTHING",
                    (
                        row["mission_id"],
                        kind,
                        f"timer-{row['id']}-{int(row['due_at'])}",
                        json.dumps(payload),
                        now,
                        now,
                    ),
                )
                if row["kind"] == "schedule":
                    step = int(row["interval_seconds"])
                    next_due = row["due_at"] + step * (int((now - row["due_at"]) // step) + 1)
                    cx.q(
                        "UPDATE harness_timers SET due_at = ?, last_fired_at = ? WHERE id = ?",
                        (next_due, now, row["id"]),
                    )  # missed runs are skipped, not replayed
                else:
                    cx.q(
                        "UPDATE harness_timers SET status = 'done', last_fired_at = ? WHERE id = ?",
                        (now, row["id"]),
                    )
            return len(due)

        fired = await self.db.run(op)
        if fired:
            self.wake.set()
        return fired

    # -- outbox -----------------------------------------------------------------------------------
    async def emit(
        self, mission_id: str, kind: str, title: str, body: str, dedupe_key: str
    ) -> bool:
        now = self.clock()
        rows = await self.db.run(
            lambda cx: cx.q(
                "INSERT INTO harness_outbox (mission_id, kind, title, body, dedupe_key, created_at,"
                " available_at) VALUES (?, ?, ?, ?, ?, ?, ?) ON CONFLICT (dedupe_key) DO NOTHING "
                "RETURNING id",
                (mission_id, kind, title[:200], body[:600], dedupe_key, now, now),
            )
        )
        return bool(rows)

    async def pending_messages(self) -> list[Message]:
        now = self.clock()
        rows = await self.db.run(
            lambda cx: cx.q(
                "SELECT * FROM harness_outbox WHERE status = 'pending' AND available_at <= ? "
                "ORDER BY id LIMIT 100",
                (now,),
            )
        )
        return [Message.model_validate(r) for r in rows]

    async def settle_message(
        self, message_id: int, status: Literal["delivered", "dropped"]
    ) -> None:
        now = self.clock()
        await self.db.run(
            lambda cx: cx.q(
                "UPDATE harness_outbox SET status = ?, delivered_at = ? WHERE id = ?",
                (status, now if status == "delivered" else None, message_id),
            )
        )

    async def delay_message(self, message_id: int, seconds: float) -> None:
        later = self.clock() + seconds
        await self.db.run(
            lambda cx: cx.q(
                "UPDATE harness_outbox SET attempts = attempts + 1, available_at = ? WHERE id = ?",
                (later, message_id),
            )
        )

    async def delivered_since(self, since: float) -> int:
        rows = await self.db.run(
            lambda cx: cx.q(
                "SELECT COUNT(*) AS n FROM harness_outbox WHERE status = 'delivered' "
                "AND delivered_at >= ?",
                (since,),
            )
        )
        return int(rows[0]["n"])

    async def feed(
        self, after: int = 0, limit: int = 50, unseen_only: bool = False
    ) -> list[Message]:
        extra = " AND seen_at IS NULL" if unseen_only else ""
        rows = await self.db.run(
            lambda cx: cx.q(
                "SELECT * FROM harness_outbox WHERE status = 'delivered' AND id > ?"
                f"{extra} ORDER BY id LIMIT ?",
                (after, limit),
            )
        )
        return [Message.model_validate(r) for r in rows]

    async def mark_seen(self, message_id: int) -> None:
        now = self.clock()
        await self.db.run(
            lambda cx: cx.q(
                "UPDATE harness_outbox SET seen_at = ? WHERE id = ? AND seen_at IS NULL",
                (now, message_id),
            )
        )

    async def all_messages(self) -> list[Message]:
        rows = await self.db.run(lambda cx: cx.q("SELECT * FROM harness_outbox ORDER BY id"))
        return [Message.model_validate(r) for r in rows]
