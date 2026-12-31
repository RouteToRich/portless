"""Post-deploy smoke test: run it against a freshly deployed backend and block the rollout on
a non-zero exit.

    python scripts/smoke_check.py --base https://api.example.com --token "$PORTLESS_SMOKE_TOKEN"
    python scripts/smoke_check.py --base http://localhost:8081 --token … --allow-warn --json

Checks, in order (each with a timeout):
1. ``GET /health`` answers ``ok`` (no sign-in);
2. every module's ``GET /<module>/health`` answers 200;
3. ``GET /health/readiness`` (signed in): no ``fail``; ``warn`` only with ``--allow-warn`` (which outside
   ``ENV_PROFILE=production`` also reports a ``fail`` without failing the check);
4. one signed-in read per area (deals, approvals, exceptions, escrow ledgers, directory,
   opportunities) answers 200 — the database is reachable and the routes are mounted.

The token is a staff bearer token (auth-service). Exit 0 = all passed, 1 = something failed,
2 = the backend could not be reached at all.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
import time
from pathlib import Path
from typing import Any

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parent))
from github_token import token_for_checks  # noqa: E402
from uptime_check import alert  # noqa: E402

MODULES = ["deals", "trade-min", "match-engine", "sourcing", "negotiation-agent", "dealmaker", "shield-link",
           "docugen", "escrow-guard", "hitl-approval", "exception-resolver", "email-gateway", "email-processor"]
READS = [
    ("deals", "/deals?limit=1"),
    ("approvals", "/hitl-approval/approvals?status=PENDING"),
    ("exceptions", "/exception-resolver/exceptions?limit=1"),
    ("escrow ledgers", "/escrow-guard/ledgers"),
    ("directory", "/trade-min/directory/buyers/page?limit=1"),
    ("opportunities", "/trade-min/opportunities?limit=1"),
]


async def run(base: str, token: str | None, *, allow_warn: bool = False, timeout: float = 20.0,
              client: httpx.AsyncClient | None = None) -> dict[str, Any]:
    base = base.rstrip("/")
    auth = {"Authorization": f"Bearer {token}"} if token else {}
    own = client is None
    client = client or httpx.AsyncClient(timeout=timeout)
    results: list[dict[str, Any]] = []

    def add(name: str, ok: bool, detail: str) -> None:
        results.append({"check": name, "ok": ok, "detail": detail})

    try:
        try:
            r = await client.get(f"{base}/health")
        except httpx.HTTPError as exc:
            return {"ok": False, "unreachable": True, "results": [{"check": "health", "ok": False, "detail": str(exc)}]}
        add("health", r.status_code == 200 and r.json().get("status") == "ok", f"HTTP {r.status_code}")

        async def module(m: str) -> None:
            try:
                resp = await client.get(f"{base}/{m}/health")
                add(f"{m} health", resp.status_code == 200, f"HTTP {resp.status_code}")
            except httpx.HTTPError as exc:
                add(f"{m} health", False, str(exc))
        await asyncio.gather(*(module(m) for m in MODULES))

        try:
            resp = await client.get(f"{base}/health/readiness", headers=auth)
            if resp.status_code != 200:
                add("readiness", False, f"HTTP {resp.status_code}")
            else:
                rep = resp.json()
                fails = [c["id"] for c in rep.get("checks", []) if c.get("status") == "fail"]
                warns = [c["id"] for c in rep.get("checks", []) if c.get("status") == "warn"]
                # Settings still to be made are the operator's list, not a fault of this version. In
                # production the app itself refuses to start with one of them missing.
                ok = (not fails or (allow_warn and rep.get("profile") != "production")) and (allow_warn or not warns)
                # A job's log may be public: there only the numbers, the names are on System Health.
                add("readiness", ok, f"fail: {len(fails)} · warn: {len(warns)} (see System Health)" if os.getenv("GITHUB_ACTIONS")
                    else f"fail: {', '.join(fails) or 'none'} · warn: {', '.join(warns) or 'none'}")
        except (httpx.HTTPError, ValueError) as exc:
            add("readiness", False, str(exc))

        for name, path in READS:
            try:
                resp = await client.get(f"{base}{path}", headers=auth)
                add(f"read {name}", resp.status_code == 200, f"HTTP {resp.status_code}")
            except httpx.HTTPError as exc:
                add(f"read {name}", False, str(exc))
    finally:
        if own:
            await client.aclose()
    return {"ok": all(r["ok"] for r in results), "unreachable": False, "results": results}


def wait_for(base: str, commit: str, *, minutes: float = 12.0, get: Any = httpx.get, sleep: Any = time.sleep,
             clock: Any = time.monotonic) -> str | None:
    """Wait until the backend runs this commit. The problem when it does not, None when it does."""
    end, running = clock() + minutes * 60, "no answer"
    while True:
        try:
            running = str(get(f"{base.rstrip('/')}/health", timeout=20.0).json().get("commit") or "a version without a commit")
        except (httpx.HTTPError, ValueError, AttributeError) as exc:
            running = type(exc).__name__
        if running == commit:
            return None
        if clock() >= end:
            return f"commit {commit[:7]} is not live after {minutes:.0f} minutes (running: {running[:40]})"
        sleep(15)


async def _all(base: str, token: str | None, allow_warn: bool, late: str | None) -> dict[str, Any]:
    report = await run(base, token, allow_warn=allow_warn)
    if late:
        report["ok"] = False
        report["results"].insert(0, {"check": "deployed", "ok": False, "detail": late})
    if not report["ok"]:
        bad = "; ".join(f"{r['check']}: {r['detail']}" for r in report["results"] if not r["ok"])
        await alert(f"PORTLESS: the check after the deploy failed: {bad}"[:900],
                    os.getenv("HITL_TELEGRAM_BOT_TOKEN"), os.getenv("HITL_TELEGRAM_CHAT_ID"))
    return report


def _execute(base: str, token: str | None, allow_warn: bool, late: str | None = None) -> dict[str, Any]:
    return asyncio.run(_all(base, token, allow_warn, late))


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--base", required=True, help="backend base URL")
    ap.add_argument("--token", default=None, help="staff bearer token (or PORTLESS_SMOKE_TOKEN)")
    ap.add_argument("--allow-warn", action="store_true", help="readiness warnings do not fail the check")
    ap.add_argument("--json", action="store_true", help="print the report as JSON")
    ap.add_argument("--wait-commit", default="", help="wait until /health names this commit")
    args = ap.parse_args(argv)
    late = wait_for(args.base, args.wait_commit) if args.wait_commit else None
    token = token_for_checks(args.token or os.getenv("PORTLESS_SMOKE_TOKEN"))
    report = _execute(args.base, token, args.allow_warn, late)
    if args.json:
        print(json.dumps(report, indent=2))
    else:
        for r in report["results"]:
            print(f"{'PASS' if r['ok'] else 'FAIL'}  {r['check']:<28} {r['detail']}")
        print("SMOKE OK" if report["ok"] else "SMOKE FAILED")
    if report.get("unreachable"):
        return 2
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
