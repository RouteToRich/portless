"""The background watchers, run from outside on a host where no loop stays alive.

``.github/workflows/watchers.yml`` calls ``POST /scheduled/watchers`` every ten minutes until it
answers ``done``. Each watcher runs when its last beat (shared/heartbeat.py) is old enough, under a
lease of its own, so two calls never run the same one. The jobs are the ones the loops of a
long-running server run; there the loops go on and this route has nothing to do.
"""
from __future__ import annotations

import asyncio
import logging
import time
import uuid
from collections.abc import Awaitable, Callable
from datetime import datetime, timezone
from typing import Any

from shared.heartbeat import WatcherProblem

logger = logging.getLogger(__name__)

EXPECTED_SECONDS = 3600.0
"""GitHub starts a schedule late under load: a watcher counts as stopped after three times this."""
JOB_SECONDS = 240.0
CALL_SECONDS = 60.0
"""No further watcher is started in a call after this long (a request is cut off at 300 s)."""


async def _mail() -> Any:
    from services.email_gateway.main import poll_once
    return await poll_once()


async def _timeouts() -> Any:
    from services.hitl_approval.service import resolve_expired
    return await resolve_expired()


async def _escrow() -> Any:
    from services.escrow_guard.service import watch_once
    return await watch_once()


async def _deals() -> Any:
    from shared.orchestration.deal_watcher import sweep_stalled_deals
    return await sweep_stalled_deals(data_jobs=False)


async def _data() -> Any:
    from shared.orchestration.deal_watcher import sweep_data_jobs
    return await sweep_data_jobs()


async def _negotiations() -> Any:
    from agents.negotiation_agent.service import settings, sweep_stale_negotiations
    return await sweep_stale_negotiations() if settings.stale_watcher_enabled else "off"


async def _recovery() -> Any:
    from shared.orchestration import recovery
    return await recovery.sweep()


async def _digest() -> Any:
    from shared.orchestration import digest
    return await digest.send_if_due()


async def _monitor() -> Any:
    from shared import failure_monitor, heartbeat
    sent = await heartbeat.check_and_alert()
    await failure_monitor.check_and_alert()
    return len(sent)


JOBS: tuple[tuple[str, float, Callable[[], Awaitable[Any]]], ...] = (
    ("inbound_mail", 240.0, _mail),
    ("hitl_timeout_watcher", 240.0, _timeouts),
    ("escrow_watcher", 240.0, _escrow),
    ("negotiation_stale_watcher", 540.0, _negotiations),
    ("deal_watcher", 540.0, _deals),
    ("recovery", 540.0, _recovery),
    ("daily_digest_check", 540.0, _digest),
    ("heartbeat_monitor", 240.0, _monitor),
    ("data_jobs", 540.0, _data),  # last: a slow outside website holds nothing else up
)


async def step() -> dict[str, Any]:
    """Run the watchers that are due; ``done`` False when some are left for the next call."""
    from shared import heartbeat, leader_lock
    from shared.background import drain
    started = time.monotonic()
    # One that failed is due again at once: it notices by itself when the cause is gone.
    beats = {w["name"]: w["age_seconds"] for w in (await heartbeat.status())["watchers"] if not w.get("problem")}
    ran: dict[str, str] = {}
    failed: dict[str, str] = {}
    for name, gap, job in JOBS:
        age = beats.get(name)
        if age is not None and age < gap:
            continue
        if time.monotonic() - started > CALL_SECONDS:
            return {"done": False, "job": "watchers", "detail": ran, "problem": await _report(failed)}
        holder = uuid.uuid4().hex
        if not await leader_lock.acquire(f"tick:{name}", JOB_SECONDS * 2, holder=holder):
            continue
        try:
            out = await asyncio.wait_for(job(), JOB_SECONDS)
            await drain(30.0)  # what the watcher's events started
            ran[name] = str(out)[:200]
        except TimeoutError:
            logger.error("Watcher %s not finished in %.0f s", name, JOB_SECONDS)
            ran[name] = failed[name] = f"not finished in {JOB_SECONDS:.0f} s"
        except Exception as exc:  # noqa: BLE001 - the others still run
            logger.exception("Watcher %s failed", name)
            failed[name] = str(exc) if isinstance(exc, WatcherProblem) else type(exc).__name__
            ran[name] = f"failed: {failed[name]}"
        else:
            await heartbeat.beat(name, EXPECTED_SECONDS, now=datetime.now(timezone.utc))
        await leader_lock.release(f"tick:{name}", holder=holder)
    return {"done": True, "job": "watchers", "detail": ran or "nothing is due",
            "problem": await _report(failed)}


async def _report(failed: dict[str, str]) -> bool:
    """Keep each failure on System Health; True when one is new, so a standing fault (a refused
    mailbox password) turns the workflow red once a day and not every ten minutes."""
    from shared import heartbeat, leader_lock
    new = False
    for name, why in failed.items():
        await heartbeat.fail(name, EXPECTED_SECONDS, why)
        new = await leader_lock.once(f"problem:{name}", 20 * 3600.0) or new
    return new
