"""Outbox dispatcher: delivers results to the UI feed, starting quiet.

The default policy sends only what a person needs to act on or read: a plan waiting for approval,
a question that blocks a mission, and the final result. Progress is never sent. Messages for the
same mission that a later final result makes stale are dropped instead of delivered.
"""

import asyncio
import logging
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Protocol

from .durable import DurableState, Message

log = logging.getLogger("issue_brief.harness.outbox")
FINAL = frozenset({"mission_done", "mission_failed"})
SUPERSEDED_BY_FINAL = frozenset(
    {"approval_needed", "approval_reminder", "input_needed", "mission_paused"}
)
DEFAULT_KINDS = (
    "approval_needed",
    "input_needed",
    "mission_done",
    "mission_failed",
    "mission_paused",
    "approval_reminder",
)


@dataclass(frozen=True)
class Policy:
    kinds: frozenset[str] = frozenset(DEFAULT_KINDS)
    max_per_hour: int = 30
    retry_seconds: float = 30.0


class Sink(Protocol):
    async def deliver(self, message: Message) -> None:
        """Raise to have the dispatcher retry later."""
        ...


class FeedSink:
    """The UI reads delivered rows from the outbox table, so delivering is making them visible."""

    async def deliver(self, message: Message) -> None:
        return None


def coalesce(messages: Sequence[Message], policy: Policy) -> tuple[list[Message], list[Message]]:
    """Split pending messages into (deliver, drop)."""
    finished = {m.mission_id for m in messages if m.kind in FINAL}
    send: list[Message] = []
    drop: list[Message] = []
    for message in messages:
        stale = message.mission_id in finished and message.kind in SUPERSEDED_BY_FINAL
        (drop if stale or message.kind not in policy.kinds else send).append(message)
    return send, drop


class Dispatcher:
    def __init__(
        self,
        state: DurableState,
        policy: Policy,
        sinks: Sequence[Sink] = (FeedSink(),),
        on_delivered: Callable[[Message], None] | None = None,
    ) -> None:
        self.state, self.policy, self.sinks, self.on_delivered = state, policy, sinks, on_delivered

    async def tick(self) -> int:
        pending = await self.state.pending_messages()
        send, drop = coalesce(pending, self.policy)
        for message in drop:
            await self.state.settle_message(message.id, "dropped")
        sent = await self.state.delivered_since(self.state.clock() - 3600)
        delivered = 0
        for message in send:
            if sent + delivered >= self.policy.max_per_hour:
                await self.state.delay_message(message.id, self.policy.retry_seconds)
                continue
            try:
                for sink in self.sinks:
                    await sink.deliver(message)
            except Exception:
                log.exception("delivery of message %s failed", message.id)
                await self.state.delay_message(message.id, self.policy.retry_seconds)
                continue
            await self.state.settle_message(message.id, "delivered")
            delivered += 1
            if self.on_delivered is not None:
                self.on_delivered(message)
        return delivered

    async def run(self, every: float) -> None:
        while True:
            try:
                await self.tick()
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("dispatcher tick failed")
            await asyncio.sleep(every)
