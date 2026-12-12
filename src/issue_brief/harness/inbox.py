"""Inbox event shape and the protocol the worker reads. The durable tables live in `durable.py`.

Every outside action (answers, approval, revision, cancel) and every timer firing is an event with
a dedupe key, handled by one worker. HTTP handlers only append and return, so a slow run never
blocks a request, and the inbox rows (not memory) are the source of truth.
"""

from typing import Literal, Protocol

from ..domain import StrictModel

EventType = Literal[
    "mission.created",
    "answers.submitted",
    "approval.granted",
    "plan.revision_requested",
    "mission.cancelled",
    "mission.resumed",
    "timer.followup",
    "timer.schedule",
]
NO_MISSION = "-"  # events that belong to a timer, not to a mission


class InboxEvent(StrictModel):
    type: EventType
    mission_id: str
    dedupe_key: str
    payload: dict[str, object] = {}
    id: int = 0  # assigned by the durable inbox


class Inbox(Protocol):
    async def put(self, event: InboxEvent) -> bool:
        """Append the event. False means it was a duplicate and was dropped."""
        ...

    async def get(self) -> InboxEvent:
        """Wait for the next pending event and claim it (at-least-once delivery)."""
        ...

    async def done(self, event: InboxEvent) -> None: ...

    async def fail(self, event: InboxEvent, error: str) -> None: ...

    async def idle(self) -> None: ...
