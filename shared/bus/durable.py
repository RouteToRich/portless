"""An event bus that survives a crash, on the database the app already has.

On Vercel nothing runs between requests, so a broker's consumers (NATS JetStream) have nowhere to
live, and an in-process event is gone when its instance is stopped. Here every event with
subscribers is written to Mongo ``event_outbox`` before its handlers start, and each handler that
finishes is ticked off. ``replay`` (watch_tick.py ``recovery``, or the recovery loop of a long-running
server) runs what is left once the lease of the first attempt has ended:

- a stopped instance: the handlers that did not finish run again, in any instance;
- a handler that raised: again after a pause; after ``MAX_ATTEMPTS`` a person is told (deal.exception).

At least once, never at most once: every handler finds what it already made (gates, notices, orders and
documents carry keys). ``replaying`` is True inside a repeated handler, whose first run may already
have moved the deal on. If the database does not take the event its handlers still run, as in-process.
"""
from __future__ import annotations

import logging
from contextvars import ContextVar
from datetime import datetime, timedelta, timezone
from typing import Any

from shared.domain.events import DomainEvent, EventTopic

from .publisher import EventHandler, InProcessEventBus, turn

logger = logging.getLogger(__name__)

COLLECTION = "event_outbox"
BEGAN = "began"
"""The record of when this store began: what happened before cannot be in it."""
LEASE = timedelta(minutes=15)
"""Longer than any request lives (300 s on Vercel): nobody repeats a handler that is still running."""
RETRY = timedelta(minutes=2)
MAX_ATTEMPTS = 4
KEEP_DONE = timedelta(days=7)
KEEP_DEAD = timedelta(days=30)

replaying: ContextVar[bool] = ContextVar("event_replaying", default=False)


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _name(handler: EventHandler) -> str:
    return getattr(handler, "__name__", None) or type(handler).__name__


class MongoEventBus(InProcessEventBus):
    def __init__(self, collection: Any, *, consume: bool = True) -> None:
        super().__init__()
        self._col = collection
        self._consume = consume
        self._running: set[str] = set()

    async def prepare(self) -> None:
        """Indexes. Raises when the database is away (the caller decides)."""
        from pymongo import ASCENDING, IndexModel
        await self._col.create_indexes([
            IndexModel([("state", ASCENDING), ("next_at", ASCENDING)], name="due"),
            IndexModel([("deal_id", ASCENDING), ("topic", ASCENDING), ("at", ASCENDING)], name="by_deal"),
            IndexModel([("expires_at", ASCENDING)], name="expiry", expireAfterSeconds=0),
        ])
        await self._col.update_one({"_id": BEGAN}, {"$setOnInsert": {"state": "BEGAN", "at": _now()}}, upsert=True)

    async def publish(self, event: DomainEvent) -> None:
        handlers = self._handlers.get(event.topic, [])
        if self._consume and not handlers:
            return
        now = _now()
        stored = True
        try:
            await self._col.insert_one({
                "_id": event.event_id, "topic": event.topic.value, "deal_id": event.deal_id, "at": now,
                "ids": [str(v) for k, v in event.payload.items() if k.endswith("_id") and v],
                "event": event.model_dump_json(), "state": "OPEN", "attempts": 1 if self._consume else 0,
                "left": [_name(h) for h in handlers] if self._consume else None,
                "next_at": now + LEASE if self._consume else now,
            })
        except Exception as exc:  # noqa: BLE001 - the step itself must still happen
            stored = False
            logger.error("Outbox: %s (deal=%s) not stored, its steps run without a safety net: %s",
                         event.topic.value, event.deal_id, exc)
        logger.info("Outbox: %s (deal=%s, event_id=%s) → %d handler(s)",
                    event.topic.value, event.deal_id, event.event_id, len(handlers))
        for handler in handlers:
            self._start(self._deliver(handler, event, stored=stored))

    def _start(self, coro: Any) -> None:
        import asyncio
        task = asyncio.create_task(coro)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def _deliver(self, handler: EventHandler, event: DomainEvent, *, stored: bool, again: bool = False) -> bool:
        from shared.deal_costs import deal_scope
        key, name = f"{event.event_id}:{_name(handler)}", _name(handler)
        self._running.add(key)
        mark = replaying.set(again)
        try:
            async with turn(handler, event):
                with deal_scope(event.deal_id):
                    await handler(event)
        except Exception as exc:  # noqa: BLE001
            logger.exception("Outbox: handler %s failed for %s (deal=%s, event_id=%s)",
                             name, event.topic.value, event.deal_id, event.event_id)
            if stored:
                await self._write(event.event_id, {"$set": {"next_at": _now() + RETRY, "error": f"{name}: {exc}"[:300]}})
            return False
        finally:
            replaying.reset(mark)
            self._running.discard(key)
        if stored:
            await self._write(event.event_id, {"$pull": {"left": name}})
            now = _now()
            await self._write(event.event_id, {"$set": {"state": "DONE", "done_at": now, "expires_at": now + KEEP_DONE}},
                              only={"left": []})
        return True

    async def _write(self, event_id: str, update: dict[str, Any], only: dict[str, Any] | None = None) -> None:
        try:
            await self._col.update_one({"_id": event_id, **(only or {})}, update)
        except Exception as exc:  # noqa: BLE001 - at worst the handler runs once more
            logger.warning("Outbox: event %s not updated: %s", event_id, exc)

    async def replay(self, now: datetime | None = None, *, limit: int = 50) -> dict[str, int]:
        """Run the handlers that were cut off or failed. One instance takes each event."""
        now = now or _now()
        out = {"again": 0, "given_up": 0}
        for _ in range(limit):
            doc = await self._col.find_one_and_update(
                {"state": "OPEN", "next_at": {"$lte": now}},
                {"$set": {"next_at": now + LEASE}, "$inc": {"attempts": 1}}, sort=[("at", 1)],
                return_document=True)
            if doc is None:
                break
            event = DomainEvent.model_validate_json(doc["event"])
            left = doc.get("left")
            handlers = [h for h in self._handlers.get(event.topic, []) if left is None or _name(h) in left]
            if any(f"{event.event_id}:{_name(h)}" in self._running for h in handlers):
                continue  # still at work in this very process
            if handlers and doc["attempts"] >= MAX_ATTEMPTS:
                await self._write(event.event_id, {"$set": {"state": "DEAD", "expires_at": now + KEEP_DEAD}})
                out["given_up"] += 1
                await self._tell(event, [_name(h) for h in handlers], doc.get("error"))
                continue
            await self._write(event.event_id, {"$set": {"left": [_name(h) for h in handlers]}})
            if not handlers:
                await self._write(event.event_id, {"$set": {"state": "DONE", "done_at": now, "expires_at": now + KEEP_DONE}})
            for handler in handlers:
                out["again"] += await self._deliver(handler, event, stored=True, again=True)
        return out

    async def _tell(self, event: DomainEvent, names: list[str], error: str | None) -> None:
        logger.critical("Outbox: gave up on %s (deal=%s, event_id=%s, %s): %s",
                        event.topic.value, event.deal_id, event.event_id, ", ".join(names), error)
        if event.topic == EventTopic.DEAL_EXCEPTION:
            return  # a problem report never makes another one
        await self.publish(DomainEvent(topic=EventTopic.DEAL_EXCEPTION, deal_id=event.deal_id, payload={
            "category": "CALLBACK_FAILED", "source": "event_outbox", "stage": f"{event.topic.value}:not_finished",
            "failed_topic": event.topic.value, "failed_event_id": event.event_id,
            "error": f"the step after {event.topic.value} was cut off or failed {MAX_ATTEMPTS - 1} times"
                     + (f" ({error})" if error else ""),
            "action_required": "manual_retry_or_intervention"}))

    async def seen(self, deal_id: str, topic: EventTopic, *, since: datetime, ref: str | None = None) -> bool:
        """An event of this topic was stored for the deal since then (naming ``ref``, when given). True
        for a time before the store began: nobody can tell, so nothing is started a second time."""
        began = (await self._col.find_one({"_id": BEGAN}) or {}).get("at")
        if began is None or since < began.replace(tzinfo=began.tzinfo or timezone.utc):
            return True
        query: dict[str, Any] = {"deal_id": deal_id, "topic": topic.value, "at": {"$gte": since}}
        if ref:
            query["ids"] = ref
        return await self._col.find_one(query, {"_id": 1}) is not None
