"""Event inbox seam. Phase 1 keeps it in memory; the durable table plugs in behind the protocol.

Every outside action (answers, approval, revision, cancel) is an event with a dedupe key, handled
by one worker. HTTP handlers only append and return, so a slow run never blocks a request.
"""

import asyncio
from typing import Literal, Protocol

from ..domain import StrictModel

EventType = Literal[
    "mission.created",
    "answers.submitted",
    "approval.granted",
    "plan.revision_requested",
    "mission.cancelled",
]


class InboxEvent(StrictModel):
    type: EventType
    mission_id: str
    dedupe_key: str
    payload: dict[str, object] = {}


class Inbox(Protocol):
    async def put(self, event: InboxEvent) -> bool:
        """Append the event. False means it was a duplicate and was dropped."""
        ...

    async def get(self) -> InboxEvent: ...

    async def done(self, event: InboxEvent) -> None: ...

    async def idle(self) -> None: ...


class MemoryInbox:
    def __init__(self) -> None:
        self.queue: asyncio.Queue[InboxEvent] = asyncio.Queue()
        self.seen: set[tuple[str, str]] = set()

    async def put(self, event: InboxEvent) -> bool:
        key = (event.mission_id, event.dedupe_key)
        if key in self.seen:
            return False
        self.seen.add(key)
        await self.queue.put(event)
        return True

    async def get(self) -> InboxEvent:
        return await self.queue.get()

    async def done(self, event: InboxEvent) -> None:
        self.queue.task_done()

    async def idle(self) -> None:
        await self.queue.join()
