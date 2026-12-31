"""One address for an outside timer (``POST /scheduled/timer`` every ten minutes).

Cron services wait about thirty seconds for an answer and switch a job off after many late ones. The
watchers and a scan step take minutes. So this address only starts them: it calls the app's own
``/scheduled/watchers`` and ``/trade-min/scheduled/run`` with the caller's token, waits until both
requests have been handed over, and answers. Each then runs in a request of its own; nobody has to
wait for its answer (a serverless function goes on when its caller hangs up). Calling too often does
nothing: each job is leased and runs only when due.
"""
from __future__ import annotations

import asyncio
import logging
import os
from typing import Any

import httpx

logger = logging.getLogger(__name__)

JOBS = ("/scheduled/watchers", "/trade-min/scheduled/run")
HANDOVER_SECONDS = 5.0


def own_address(host: str) -> str:
    """Our public address: the caller's token is sent there, so it comes from settings first."""
    base = os.getenv("PORTLESS_PUBLIC_BASE_URL", "").strip().rstrip("/")
    if base:
        return base
    return "https://" + (os.getenv("VERCEL_PROJECT_PRODUCTION_URL", "").strip() or host)


async def _start(client: httpx.AsyncClient, url: str, token: str) -> str:
    try:
        r = await client.post(url, headers={"Authorization": f"Bearer {token}"})
    except httpx.ReadTimeout:
        return "started"
    except httpx.HTTPError as exc:
        logger.error("Timer: %s not started: %s", url, exc)
        return f"not started: {type(exc).__name__}"
    return "done" if r.status_code == 200 else f"refused ({r.status_code})"


async def start(host: str, token: str, *, transport: Any = None) -> dict[str, Any]:
    base = own_address(host)
    async with httpx.AsyncClient(timeout=httpx.Timeout(10.0, read=HANDOVER_SECONDS), transport=transport) as client:
        answers = await asyncio.gather(*(_start(client, base + path, token) for path in JOBS))
    jobs = dict(zip(JOBS, answers, strict=True))
    return {"ok": all(a in ("started", "done") for a in answers), "done": True, "job": "timer",
            "detail": ", ".join(f"{k}: {v}" for k, v in jobs.items()), "jobs": jobs}
