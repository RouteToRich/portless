"""Work started after a request, and finishing it on a host that stops the app when it answers.

An approval's action, an event's next step, a Telegram message: each is started as a task so the
caller is not kept waiting. On a long-running server that is fine. A serverless function is frozen
the moment the answer is sent (shared/hosting.py): the task stops half way, and the gate says
APPROVED with nothing done. There ``ServerlessMiddleware`` holds the end of the answer until the
started work is done (at most ``SERVERLESS_DRAIN_SECONDS``, 200), and reads again the settings
another instance may have changed.
"""
from __future__ import annotations

import asyncio
import logging
import os
import time
from collections.abc import Coroutine, Iterable
from typing import Any

from .hosting import serverless

logger = logging.getLogger(__name__)

_tasks: set[asyncio.Task] = set()
SETTINGS_SECONDS = 60.0
_settings_read = 0.0


def spawn(coro: Coroutine[Any, Any, Any]) -> asyncio.Task:
    """Start work that outlives the caller; kept referenced, and awaited by ``drain``."""
    task = asyncio.create_task(coro)
    _tasks.add(task)
    task.add_done_callback(_tasks.discard)
    return task


def _pending() -> set[asyncio.Task]:
    """Started work of this event loop: here, the event bus, cost lines, memory notes."""
    from shared import cost_meter, deal_costs, knowledge
    from shared.bus import get_publisher
    bus = get_publisher()
    groups: Iterable[Any] = (_tasks, getattr(bus, "_tasks", ()), getattr(bus, "_local_tasks", ()),
                             deal_costs._tasks, cost_meter._tasks, knowledge._pending)
    loop = asyncio.get_running_loop()
    return {t for g in groups for t in list(g) if not t.done() and t.get_loop() is loop}


async def drain(timeout: float) -> int:
    """Wait until no started work is left (a handler may start more). Returns what is still running."""
    end = time.monotonic() + timeout
    me = asyncio.current_task()
    while pending := _pending() - {me}:
        left = end - time.monotonic()
        if left <= 0:
            logger.error("Background: %d task(s) still running after %.0f s — the host may stop them", len(pending), timeout)
            return len(pending)
        await asyncio.wait(pending, timeout=left, return_when=asyncio.FIRST_COMPLETED)
    return 0


def drain_seconds() -> float:
    try:
        return max(0.0, float(os.getenv("SERVERLESS_DRAIN_SECONDS", "") or 200.0))
    except ValueError:
        return 200.0


async def read_settings_again() -> None:
    """Settings kept in memory that staff change in the console, possibly on another instance."""
    global _settings_read
    if time.monotonic() - _settings_read < SETTINGS_SECONDS and _settings_read:
        return
    _settings_read = time.monotonic()
    from shared import catalogue, country_profiles, platform_switches, registrations
    from shared.orchestration import autonomy_policy
    for load in (autonomy_policy.load_policy, catalogue.load_catalogue, country_profiles.load, registrations.held,
                 platform_switches.load):
        try:
            await load()
        except Exception as exc:  # noqa: BLE001 - the values in memory stay
            logger.warning("Settings not read again (%s): %s", load.__module__, exc)


class ServerlessMiddleware:
    """Plain ASGI, so a stream (the approvals feed) is passed through as it comes."""

    def __init__(self, app: Any) -> None:
        self.app = app

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        if scope["type"] != "http" or not serverless():
            await self.app(scope, receive, send)
            return
        await read_settings_again()
        reading = scope["method"] in ("GET", "HEAD", "OPTIONS")

        async def held(message: Any) -> None:
            last = message["type"] == "http.response.body" and not message.get("more_body", False)
            if last and not reading:
                await drain(drain_seconds())
            await send(message)
        await self.app(scope, receive, held)
        if reading:  # a page load is not kept waiting for someone else's work
            await drain(5.0)
