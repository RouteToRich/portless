"""Features staff switch on and off from the console.

The environment variable is the starting value; a switch set in the console wins over it and
is kept in Mongo (``platform_switches``), so it holds after a restart and on every instance
(read at start-up, and again before a request on a serverless host: shared/background.py).
``is_on`` is synchronous because the code that asks for it is. A switch that could not be
saved is not changed: the console never shows "on" for something the next instance has off.
"""
from __future__ import annotations

import logging
import os
from datetime import datetime, timezone
from typing import Any

logger = logging.getLogger(__name__)

COMPOSITION = "deal_composition"
ENV = {COMPOSITION: ("DEAL_COMPOSITION_ENABLED", "false")}

_COLLECTION = "platform_switches"
_set: dict[str, dict[str, Any]] = {}


class SwitchStoreError(RuntimeError):
    """The switch could not be saved, so it was not changed."""


def _collection() -> Any | None:
    from shared.config import settings
    if not settings.mongo_uri:
        return None
    from shared.mongo import get_client
    client: Any = get_client(settings.mongo_uri)
    return client[settings.mongo_db_name][_COLLECTION]


def _default(name: str) -> bool:
    env, fallback = ENV[name]
    return os.getenv(env, fallback).strip().lower() in ("1", "true", "yes", "on")


def is_on(name: str) -> bool:
    row = _set.get(name)
    return bool(row["on"]) if row else _default(name)


def status(name: str) -> dict[str, Any]:
    row = _set.get(name) or {}
    return {"enabled": is_on(name), "source": "console" if row else "environment",
            "updated_by": row.get("updated_by"), "updated_at": row.get("updated_at"), "reason": row.get("reason")}


async def load() -> None:
    """Read the stored switches. What is in memory stays when the store does not answer."""
    col = _collection()
    if col is None:
        return
    rows = {}
    async for d in col.find({}):
        if d.get("_id") in ENV and isinstance(d.get("on"), bool):
            rows[d["_id"]] = {k: v for k, v in d.items() if k != "_id"}
    _set.clear()
    _set.update(rows)


async def turn(name: str, on: bool, *, by: str, reason: str) -> dict[str, Any]:
    if name not in ENV:
        raise ValueError(f"unknown switch {name!r}")
    row = {"on": bool(on), "updated_by": by, "reason": reason,
           "updated_at": datetime.now(timezone.utc).isoformat()}
    col = _collection()
    if col is not None:
        try:
            await col.replace_one({"_id": name}, {"_id": name, **row}, upsert=True)
        except Exception as exc:  # noqa: BLE001
            raise SwitchStoreError(f"the switch was not saved ({type(exc).__name__}), nothing changed") from exc
    _set[name] = row
    logger.info("Switch %s turned %s by %s", name, "on" if on else "off", by)
    return status(name)


def reset_for_tests() -> None:
    _set.clear()
