"""One instance at a time for each background watcher.

Several backend instances (a rolling deploy, two containers, a scaled service) each start the
deal watcher, the escrow watcher, the HITL timeout watcher, the stale-negotiation watcher and
the digest. Without a lock they all act: two reminders to the same buyer, two auto-releases
racing, two digests. Each tick first takes a lease:

    if not await leader_lock.acquire("deal_watcher", ttl_seconds=interval * 3):
        continue  # another instance holds it

The lease is a document in Mongo collection ``watcher_locks`` (``_id`` = watcher name,
``holder`` = this process, ``expires_at``), taken atomically when free or expired, renewed
by the holder each tick. If the holder dies its lease runs out and another instance takes
over. Without Mongo (one process, dev / tests) every acquire succeeds. If Mongo cannot be
reached the tick is skipped (``LEADER_LOCK_FAIL_OPEN=true`` runs it anyway).
"""
from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import socket
import time
import uuid
from collections.abc import AsyncIterator
from datetime import datetime, timedelta, timezone
from typing import Any
from weakref import WeakValueDictionary

logger = logging.getLogger(__name__)

HOLDER = f"{socket.gethostname()}:{os.getpid()}:{uuid.uuid4().hex[:6]}"
_COLLECTION = "watcher_locks"
_col: Any = None
_resolved = False
last_error_at: datetime | None = None
"""When the lock store last failed to answer (the heartbeat monitor alerts on it)."""


def _collection() -> Any:
    global _col, _resolved
    if _resolved:
        return _col
    _resolved = True
    try:
        from shared.config import settings
        if not settings.mongo_uri:
            return None
        from shared.mongo import get_client
        _col = get_client(settings.mongo_uri)[settings.mongo_db_name][_COLLECTION]
    except Exception as exc:  # noqa: BLE001
        logger.warning("LeaderLock: Mongo unavailable (%s) — every instance runs its watchers", exc)
        _col = None
    return _col


def set_collection_for_tests(col: Any) -> None:
    global _col, _resolved
    _col, _resolved = col, True


def _fail_open() -> bool:
    return os.getenv("LEADER_LOCK_FAIL_OPEN", "false").strip().lower() in ("1", "true", "yes", "on")


async def acquire(name: str, ttl_seconds: float, *, now: datetime | None = None, holder: str = HOLDER) -> bool:
    """Take or renew the lease for ``name``. True = this instance runs the tick."""
    col = _collection()
    if col is None:
        return True
    now = now or datetime.now(timezone.utc)
    expires = now + timedelta(seconds=max(1.0, ttl_seconds))
    try:
        from pymongo import ReturnDocument
        from pymongo.errors import DuplicateKeyError
        try:
            doc = await col.find_one_and_update(
                {"_id": name, "$or": [{"holder": holder}, {"expires_at": {"$lte": now}}]},
                {"$set": {"holder": holder, "expires_at": expires, "renewed_at": now}},
                upsert=True, return_document=ReturnDocument.AFTER,
            )
        except DuplicateKeyError:
            return False  # the document exists, held by someone else and not expired
        return bool(doc) and doc.get("holder") == holder
    except Exception as exc:  # noqa: BLE001
        global last_error_at
        last_error_at = datetime.now(timezone.utc)
        logger.warning("LeaderLock: %s not acquired (%s) — %s", name, exc,
                       "running anyway (LEADER_LOCK_FAIL_OPEN)" if _fail_open() else "skipping this tick")
        return _fail_open()


class Busy(RuntimeError):
    """Another copy of the app is doing exactly this right now."""


_here: WeakValueDictionary[tuple[int, str], asyncio.Lock] = WeakValueDictionary()


@contextlib.asynccontextmanager
async def one_at_a_time(name: str, *, wait_seconds: float = 60.0, life_seconds: float = 180.0) -> AsyncIterator[None]:
    """Whoever comes second waits, in this process and in any other, and then sees what the first one made.
    For an order at a provider: looking for an earlier one and placing it must be one step. A copy that
    dies inside is waited for until ``life_seconds`` have passed."""
    key = (id(asyncio.get_running_loop()), name)
    lock = _here.get(key)
    if lock is None:
        lock = _here[key] = asyncio.Lock()
    async with lock:
        token, end = uuid.uuid4().hex, time.monotonic() + wait_seconds
        while not await acquire(f"do:{name}", life_seconds, holder=token):
            if time.monotonic() >= end:
                raise Busy(f"{name} is being done by another copy of the app, or the lock store does not answer")
            await asyncio.sleep(0.2)
        try:
            yield
        finally:
            await release(f"do:{name}", holder=token)


async def once(name: str, seconds: float) -> bool:
    """True for the first caller in ``seconds``, on any instance. For work an in-memory "done today"
    marker cannot protect: such a marker is empty on every new serverless instance."""
    return await acquire(f"once:{name}", seconds, holder=uuid.uuid4().hex)


async def again_in(name: str, seconds: float = 0.0) -> None:
    """Let ``once(name)`` answer True again after ``seconds`` (the work failed, or was not due)."""
    col = _collection()
    if col is None:
        return
    try:
        await col.update_one({"_id": f"once:{name}"},
                             {"$set": {"expires_at": datetime.now(timezone.utc) + timedelta(seconds=seconds)}})
    except Exception as exc:  # noqa: BLE001
        logger.debug("LeaderLock: once:%s not reset: %s", name, exc)


async def release(name: str, *, holder: str = HOLDER) -> None:
    col = _collection()
    if col is None:
        return
    try:
        await col.delete_one({"_id": name, "holder": holder})
    except Exception as exc:  # noqa: BLE001
        logger.debug("LeaderLock: %s not released: %s", name, exc)
