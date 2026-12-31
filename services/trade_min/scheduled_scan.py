"""The scheduled scans, one short step at a time.

A full scan takes minutes and the deployed backend runs on serverless functions: no timer runs
between requests, and a request is stopped after a few minutes. So the schedule is a series of
calls, each doing **one** due job inside its own request (``POST /trade-min/scheduled/run``, called
by ``.github/workflows/scheduled-scans.yml`` until it answers ``done``):

1. the next product x market the scan plan (scan_plan.py) says to scan or rescan;
2. when no corridor is due: the real prices behind the radar profit (profit_inputs.py), once a day;
3. then the re-screen of counterparties of open deals (rescreen.py), once a day.

What is due comes from Mongo, so any instance can take the next step, and calling too often does
nothing. Each step takes a lease first: two callers never scan the same corridor, and a corridor
whose step was cut off is not tried again before the lease ends (its finished Apify runs are then
answered from the result cache). A long-running server runs the same steps from its own timer.

The scans stop at ``SCHEDULED_SCAN_APIFY_SHARE_PCT`` (75) of the day's Apify runs, so operators
still have some for checks and rescores; without runs a scan finds nobody and would look like
"no buyers".
"""
from __future__ import annotations

import asyncio
import logging
import os
import uuid
from datetime import datetime, timezone
from typing import Any

logger = logging.getLogger(__name__)

HEARTBEAT = "scheduled_scan"
HEARTBEAT_SECONDS = 12 * 3600.0
"""How often the workflow calls (its cron); stale after three missed times."""
_CORRIDOR_LEASE = 3 * 3600.0
_DAILY_LEASE = 20 * 3600.0
MAX_STEPS = 60

_done_today: dict[str, str] = {}
"""Daily jobs this process has done, per UTC day (the lease store needs Mongo)."""


def reset_for_tests() -> None:
    _done_today.clear()


def _number(name: str, default: float) -> float:
    try:
        return float(os.getenv(name, "") or default)
    except ValueError:
        return default


def step_seconds() -> float:
    """Time one step may take; under the host's request limit (300 s on Vercel)."""
    return max(10.0, _number("SCHEDULED_SCAN_STEP_SECONDS", 270.0))


def enabled() -> bool:
    return os.getenv("SCHEDULED_SCANS_ENABLED", "true").strip().lower() not in ("0", "false", "no", "off")


def _finished(why: str, **more: Any) -> dict[str, Any]:
    return {"done": True, "job": None, "detail": why, **more}


async def _runs_left_for_scans() -> bool:
    from shared.connectors import apify_usage
    usage = await apify_usage.usage_today()
    cap = int(usage["max_runs_per_day"] or 0)
    share = min(100.0, max(0.0, _number("SCHEDULED_SCAN_APIFY_SHARE_PCT", 75.0))) / 100.0
    return bool(usage["budget_left"]) and (not cap or usage["runs_today"] < cap * share)


async def _any_runs_left() -> bool:
    from shared.connectors import apify_usage
    return bool((await apify_usage.usage_today())["budget_left"])


async def _scan_next(rows: list[dict[str, Any]]) -> dict[str, Any] | None:
    """Scan the first due corridor nobody else holds."""
    from shared import leader_lock

    from . import service
    for i, row in enumerate(rows):
        name = f"trade_min_scan:{row['hs_code']}:{row['market']}"
        holder = uuid.uuid4().hex  # per step: two requests in one process are two callers
        if not await leader_lock.acquire(name, _CORRIDOR_LEASE, holder=holder):
            continue
        out = {"done": False, "job": "scan", "hs_code": row["hs_code"], "market": row["market"],
               "left": len(rows) - i - 1}
        try:
            result = await asyncio.wait_for(service.scan_corridor(row["hs_code"], row["market"]), step_seconds())
        except TimeoutError:
            logger.warning("Scheduled scan: %s x %s not finished in %.0f s", row["hs_code"], row["market"], step_seconds())
            return {**out, "result": "timeout", "detail": "not finished in time; tried again later"}
        # The report now says when it was scanned, so the plan skips it.
        await leader_lock.release(name, holder=holder)
        return {**out, "result": result.result, "detail": result.reason}
    return None


async def _daily(name: str, job: Any, now: datetime) -> dict[str, Any] | None:
    """Run a once-a-day job; None when it was done already or someone else has it."""
    from shared import leader_lock
    day = now.strftime("%Y-%m-%d")
    if _done_today.get(name) == day or not await leader_lock.acquire(name, _DAILY_LEASE, holder=uuid.uuid4().hex):
        return None
    _done_today[name] = day
    try:
        detail = await asyncio.wait_for(job(), step_seconds())
    except TimeoutError:
        return {"done": False, "job": name, "result": "timeout", "detail": "not finished in time; the rest tomorrow"}
    except Exception as exc:  # noqa: BLE001 - the next job still runs
        logger.exception("Scheduled job %s failed", name)
        return {"done": False, "job": name, "result": "error", "detail": str(exc)[:200] or type(exc).__name__}
    return {"done": False, "job": name, "result": "ok", "detail": detail}


async def _prices() -> str:
    from . import profit_inputs
    state = await profit_inputs.run(by="schedule")
    if state.get("error"):
        raise RuntimeError(state["error"])
    return f"{state.get('changed') or 0} opportunities changed"


async def _rescreen() -> str:
    from . import rescreen
    out = await rescreen.run()
    return out["skipped"] or f"{out['checked']} of {out['due']} due companies checked"


async def step(now: datetime | None = None) -> dict[str, Any]:
    """Do the next due job. ``done`` True = nothing (more) to do now."""
    from shared import heartbeat
    from shared.connectors.apify import apify_enabled

    from . import profit_inputs, scan_plan
    now = now or datetime.now(timezone.utc)
    if not enabled():
        return _finished("scheduled scans are switched off (SCHEDULED_SCANS_ENABLED)")
    if not apify_enabled():
        return _finished("no Apify token on this server: a scan would find no companies", problem=True)
    await heartbeat.beat(HEARTBEAT, HEARTBEAT_SECONDS, now=now)
    rows = [r for r in (await scan_plan.build_plan(now))["corridors"] if r["action"] in ("scan", "rescan")]
    waiting = 0
    if rows:
        if await _runs_left_for_scans():
            out = await _scan_next(rows)
            if out is not None:
                return out
        else:
            waiting = len(rows)
    if not await _any_runs_left():  # a daily job started now would find nothing and be spent for the day
        return _finished(f"today's Apify runs are used ({waiting} corridors wait)", waiting=waiting)
    if profit_inputs.enabled():
        out = await _daily("trade_min_prices", _prices, now)
        if out is not None:
            return out
    out = await _daily("trade_min_rescreen", _rescreen, now)
    if out is not None:
        return out
    if waiting:
        return _finished(f"{waiting} corridors wait: the scans' share of today's Apify runs is used", waiting=waiting)
    return _finished("nothing is due")


async def run_all() -> int:
    """Every due step, one after the other (the timer of a long-running server). Never raises."""
    steps = 0
    try:
        while steps < MAX_STEPS:
            out = await step()
            if out["done"]:
                logger.info("Scheduled scans: %d steps, %s", steps, out["detail"])
                break
            steps += 1
    except Exception as exc:  # noqa: BLE001
        logger.exception("Scheduled scans stopped: %s", exc)
    return steps
