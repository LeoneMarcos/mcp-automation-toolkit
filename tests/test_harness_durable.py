import asyncio
import json
from collections.abc import Iterator
from pathlib import Path

import pytest

from issue_brief.harness.durable import MAX_ATTEMPTS, Db, DurableState
from issue_brief.harness.inbox import NO_MISSION, InboxEvent


class Clock:
    def __init__(self) -> None:
        self.now = 1_000_000.0

    def __call__(self) -> float:
        return self.now


def make_state(kind: str, target: str | Path, clock: Clock) -> DurableState:
    return DurableState(Db(kind, target), clock)  # type: ignore[arg-type]


@pytest.fixture(params=["sqlite", "postgres"])
def backend(request: pytest.FixtureRequest, tmp_path: Path) -> Iterator[tuple[str, str | Path]]:
    if request.param == "sqlite":
        yield "sqlite", tmp_path / "harness.db"
        return
    url = request.getfixturevalue("database_url")  # skips locally, required in CI
    import psycopg

    with psycopg.connect(url, autocommit=True) as conn:
        conn.execute(
            "DROP TABLE IF EXISTS harness_inbox, harness_timers, harness_outbox, harness_lease"
        )
    yield "postgres", url


def run(coro):  # type: ignore[no-untyped-def]
    return asyncio.run(coro)


def event(key: str, mission: str = "m1", kind: str = "mission.created") -> InboxEvent:
    return InboxEvent(type=kind, mission_id=mission, dedupe_key=key)  # type: ignore[arg-type]


def test_inbox_dedupes_orders_and_tracks_status(backend) -> None:  # type: ignore[no-untyped-def]
    async def scenario() -> None:
        state = make_state(*backend, Clock())
        await state.init()
        assert await state.put(event("a")) is True
        assert await state.put(event("a")) is False  # same source-provided key: dropped
        assert await state.put(event("a", mission="m2")) is True  # keys are per mission
        await state.put(event("b"))
        first = await state.claim()
        assert first is not None and first.dedupe_key == "a" and first.mission_id == "m1"
        rows = {r["id"]: r["status"] for r in await state.inbox_rows()}
        assert rows[first.id] == "processing"
        await state.done(first)
        second = await state.claim()
        assert second is not None and second.mission_id == "m2"
        await state.done(second)
        await state.done(await state.claim())  # type: ignore[arg-type]
        assert await state.claim() is None
        await state.close()

    run(scenario())


def test_failed_events_retry_then_stop(backend) -> None:  # type: ignore[no-untyped-def]
    async def scenario() -> None:
        clock = Clock()
        state = make_state(*backend, clock)
        await state.init()
        await state.put(event("x"))
        for _ in range(MAX_ATTEMPTS):
            claimed = await state.claim()
            assert claimed is not None
            await state.fail(claimed, "boom")
            assert await state.claim() is None  # backing off
            clock.now += 10
        statuses = [r["status"] for r in await state.inbox_rows()]
        assert statuses == ["failed"]
        await state.close()

    run(scenario())


def test_events_held_by_a_dead_worker_are_reclaimed(backend) -> None:  # type: ignore[no-untyped-def]
    async def scenario() -> None:
        state = make_state(*backend, Clock())
        await state.init()
        await state.put(event("a"))
        held = await state.claim()
        assert held is not None  # the worker dies here, without calling done()
        restarted = make_state(*backend, Clock())
        assert await restarted.recover() == 1
        again = await restarted.claim()
        assert again is not None and again.id == held.id
        await state.close()
        await restarted.close()

    run(scenario())


def test_only_one_worker_holds_the_lease_until_it_expires(backend) -> None:  # type: ignore[no-untyped-def]
    async def scenario() -> None:
        clock = Clock()
        one, two = make_state(*backend, clock), make_state(*backend, clock)
        await one.init()
        assert await one.acquire_lease("one", 30) is True
        assert await two.acquire_lease("two", 30) is False
        assert await one.acquire_lease("one", 30) is True  # renewal
        clock.now += 31  # one stopped renewing
        assert await two.acquire_lease("two", 30) is True
        assert await one.acquire_lease("one", 30) is False
        await two.release_lease("two")
        assert await one.acquire_lease("one", 30) is True
        await one.close()
        await two.close()

    run(scenario())


def test_two_workers_never_claim_the_same_event(backend) -> None:  # type: ignore[no-untyped-def]
    async def scenario() -> None:
        clock = Clock()
        one, two = make_state(*backend, clock), make_state(*backend, clock)
        await one.init()
        for n in range(20):
            await one.put(event(f"k{n}"))

        async def drain(state: DurableState) -> list[int]:
            got = []
            while (claimed := await state.claim()) is not None:
                got.append(claimed.id)
            return got

        a, b = await asyncio.gather(drain(one), drain(two))
        assert sorted(a + b) == sorted(set(a + b)) and len(a + b) == 20
        await one.close()
        await two.close()

    run(scenario())


def test_followup_timers_fire_once_into_the_inbox(backend) -> None:  # type: ignore[no-untyped-def]
    async def scenario() -> None:
        clock = Clock()
        state = make_state(*backend, clock)
        await state.init()
        await state.add_followup("reminder-1", "m1", clock.now + 60, {"call_id": "c1"})
        await state.add_followup("reminder-1", "m1", clock.now + 60, {"call_id": "c1"})  # same key
        assert await state.fire_due() == 0  # not due yet
        clock.now += 61
        assert await state.fire_due() == 1
        assert await state.fire_due() == 0  # done timers do not fire again
        rows = await state.inbox_rows()
        assert [(r["type"], r["mission_id"]) for r in rows] == [("timer.followup", "m1")]
        assert json.loads(rows[0]["payload"])["call_id"] == "c1"
        await state.add_followup("reminder-2", "m1", clock.now + 5, {})
        await state.cancel_followups("m1")
        clock.now += 10
        assert await state.fire_due() == 0  # cancelled before it was due
        await state.close()

    run(scenario())


def test_schedules_recur_and_skip_missed_runs(backend) -> None:  # type: ignore[no-untyped-def]
    async def scenario() -> None:
        clock = Clock()
        state = make_state(*backend, clock)
        await state.init()
        await state.add_schedule("s1", "Daily brief", "offline", "", "medium", 3600, clock.now + 10)
        clock.now += 10
        assert await state.fire_due() == 1
        (schedule,) = await state.schedules()
        assert schedule.next_due == clock.now + 3600 and schedule.mission == "Daily brief"
        clock.now += 3 * 3600 + 5  # the machine was asleep for three intervals
        assert await state.fire_due() == 1  # one event, not a burst of three
        (schedule,) = await state.schedules()
        assert schedule.next_due > clock.now
        rows = await state.inbox_rows()
        assert [r["type"] for r in rows] == ["timer.schedule"] * 2
        assert {r["mission_id"] for r in rows} == {NO_MISSION}
        assert await state.cancel_schedule("s1") is True
        assert await state.schedules() == []
        clock.now += 10 * 3600
        assert await state.fire_due() == 0
        await state.close()

    run(scenario())


def test_a_timer_and_its_event_commit_together(backend) -> None:  # type: ignore[no-untyped-def]
    async def scenario() -> None:
        clock = Clock()
        state = make_state(*backend, clock)
        await state.init()
        await state.add_followup("good", "m1", clock.now, {})
        await state.db.run(  # a second timer whose payload cannot be read
            lambda cx: cx.q(
                "INSERT INTO harness_timers (id, kind, key, mission_id, due_at, payload, "
                "created_at) VALUES ('bad', 'followup', 'bad', 'm2', ?, 'not json', ?)",
                (clock.now + 1, clock.now),
            )
        )
        clock.now += 5
        with pytest.raises(ValueError):
            await state.fire_due()
        assert await state.inbox_rows() == []  # the good timer's event was rolled back too
        statuses = await state.db.run(lambda cx: cx.q("SELECT status FROM harness_timers"))
        assert {r["status"] for r in statuses} == {"active"}
        await state.close()

    run(scenario())


def test_outbox_dedupes_and_feeds_delivered_messages(backend) -> None:  # type: ignore[no-untyped-def]
    async def scenario() -> None:
        clock = Clock()
        state = make_state(*backend, clock)
        await state.init()
        assert await state.emit("m1", "approval_needed", "t", "b", "k1") is True
        assert await state.emit("m1", "approval_needed", "t", "b", "k1") is False
        await state.emit("m1", "mission_done", "t2", "b2", "k2")
        assert await state.feed() == []  # nothing is visible until the dispatcher delivers it
        first, second = await state.pending_messages()
        await state.settle_message(first.id, "delivered")
        await state.settle_message(second.id, "dropped")
        feed = await state.feed()
        assert [m.id for m in feed] == [first.id] and feed[0].status == "delivered"
        assert await state.feed(after=first.id) == []
        await state.mark_seen(first.id)
        assert (await state.feed())[0].seen_at is not None
        await state.close()

    run(scenario())


def test_cancelling_a_call_never_leaves_a_transaction_running_under_the_next_one(
    tmp_path: Path,
) -> None:
    """Cancelling `await to_thread(...)` frees the lock while the thread still holds its
    transaction. The next call must wait for it instead of opening a second one."""
    import asyncio
    import time

    from issue_brief.harness.durable import Db

    async def scenario() -> None:
        db = Db("sqlite", tmp_path / "cancel.db")
        slow = asyncio.create_task(db.run(lambda cx: time.sleep(0.4)))
        await asyncio.sleep(0.1)  # the thread is now inside BEGIN ... COMMIT
        slow.cancel()
        with pytest.raises(asyncio.CancelledError):
            await slow
        assert await db.run(lambda cx: cx.q("SELECT 1 AS one")) == [{"one": 1}]
        await db.close()

    asyncio.run(scenario())
