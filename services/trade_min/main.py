"""Standalone FastAPI app for the Trade-Min service (FR-1, LLD 4.5, §10).

Lifespan
--------
startup  — initialise MongoDB (falls back to in-memory if URI absent)
           + start APScheduler cron jobs
shutdown — stop scheduler + close MongoDB connection

Scheduled jobs (§10.7)
-----------------------
nightly / 6-hourly — what is due: corridors, prices, re-screen (scheduled_scan.py, configurable)
On a serverless host no timer runs: the scheduled-scans GitHub workflow calls the same steps.

Reuse from combined app
-----------------------
``app.py`` calls ``on_startup()`` / ``on_shutdown()`` directly so the combined
dev server shares the same scheduler and repository without duplicating logic.
"""
from __future__ import annotations

import logging
from contextlib import asynccontextmanager
from typing import AsyncIterator

from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.cron import CronTrigger
from fastapi import FastAPI

from .cache import close_cache, init_cache
from .config import settings
from .repository import close_repository, init_repository
from .router import router

logger = logging.getLogger(__name__)

_scheduler: AsyncIOScheduler | None = None


# ---------------------------------------------------------------------------
# Scheduled job bodies
# ---------------------------------------------------------------------------

async def _run_scheduled() -> None:
    """Every due corridor, the price refresh and the re-screen (scheduled_scan.py)."""
    from . import scheduled_scan
    await scheduled_scan.run_all()


async def _run_rescreen() -> None:
    """Re-screen verified counterparties of open prospects / deals whose check is old."""
    from shared import leader_lock
    if not await leader_lock.acquire("trade_min_rescreen", ttl_seconds=3 * 3600):
        return
    try:
        from services.trade_min import rescreen
        await rescreen.run()
    except Exception as exc:  # noqa: BLE001
        logger.exception("Scheduler: re-screen failed: %s", exc)


# ---------------------------------------------------------------------------
# Reusable startup / shutdown (called by both standalone and combined app)
# ---------------------------------------------------------------------------

async def on_startup() -> None:
    """Initialise MongoDB and start the APScheduler."""
    global _scheduler

    await init_repository()  # logs WARNING if falling back to in-memory
    await init_cache()       # raw API response cache (Mongo TTL / in-memory)
    try:
        from shared.catalogue import load_catalogue
        await load_catalogue()  # operator's product lines / corridors (scan defaults)
    except Exception as exc:  # noqa: BLE001
        logger.warning("Trade-Min: catalogue not loaded: %s", exc)

    from shared.hosting import serverless
    platform = serverless()
    if platform:
        logger.info("Trade-Min scheduler not started: %s stops the app between requests; "
                    ".github/workflows/scheduled-scans.yml runs the schedule", platform)
        return

    _scheduler = AsyncIOScheduler(timezone="UTC")
    _scheduler.add_job(
        _run_scheduled,
        CronTrigger(**_cron_to_kwargs(settings.scheduler_nightly_cron)),
        id="trade_min_nightly",
        max_instances=1,
        coalesce=True,
        misfire_grace_time=300,
    )
    _scheduler.add_job(
        _run_scheduled,
        CronTrigger(**_cron_to_kwargs(settings.scheduler_reorder_cron)),
        id="trade_min_reorder",
        max_instances=1,
        coalesce=True,
        misfire_grace_time=120,
    )
    _scheduler.add_job(
        _run_rescreen,
        CronTrigger(**_cron_to_kwargs(settings.scheduler_rescreen_cron)),
        id="trade_min_rescreen",
        max_instances=1,
        coalesce=True,
        misfire_grace_time=600,
    )
    _scheduler.start()
    logger.info(
        "Trade-Min scheduler started (nightly=%s, reorder=%s)",
        settings.scheduler_nightly_cron,
        settings.scheduler_reorder_cron,
    )


async def on_shutdown() -> None:
    """Stop the APScheduler and close the MongoDB connection."""
    global _scheduler
    if _scheduler is not None and _scheduler.running:
        _scheduler.shutdown(wait=False)
        logger.info("Trade-Min scheduler stopped")
        _scheduler = None
    await close_cache()
    await close_repository()


# ---------------------------------------------------------------------------
# FastAPI lifespan (standalone deployment)
# ---------------------------------------------------------------------------

@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    await on_startup()
    # Publish-only event bus (NATS when creds present; never raises).
    from shared.bus import close_event_bus, init_event_bus
    await init_event_bus(consume=False)
    yield
    await close_event_bus()
    await on_shutdown()


# ---------------------------------------------------------------------------
# App factory
# ---------------------------------------------------------------------------

def create_app() -> FastAPI:
    app = FastAPI(
        title="PortLess · Trade-Min Service",
        version="2.0.0",
        lifespan=lifespan,
    )
    app.include_router(router)
    return app


app = create_app()


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _cron_to_kwargs(cron_expr: str) -> dict[str, str]:
    """Parse a standard 5-field cron expression into APScheduler CronTrigger kwargs.

    Format: ``minute hour day month day_of_week``
    Example: ``"0 2 * * *"``  → every day at 02:00 UTC
    """
    parts = cron_expr.strip().split()
    if len(parts) != 5:
        raise ValueError(f"Expected 5-field cron expression, got: {cron_expr!r}")
    minute, hour, day, month, day_of_week = parts
    return {
        "minute":      minute,
        "hour":        hour,
        "day":         day,
        "month":       month,
        "day_of_week": day_of_week,
    }
