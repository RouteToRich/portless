"""Run the deployed backend's scheduled jobs (.github/workflows/scheduled-scans.yml, watchers.yml).

    python scripts/run_scheduled_scans.py [/trade-min/scheduled/run | /scheduled/watchers]

Calls the route until the backend says there is nothing left to do. Each call
does one job inside the request (services/trade_min/scheduled_scan.py). The proof of identity is the
workflow's own GitHub token, asked again for every call because it lives a few minutes; nothing is stored.

Exit 0: all due work done, or it waits for tomorrow's Apify runs. Exit 1: the backend refused, cannot
scan, or three calls in a row failed. Standard library only.
"""
from __future__ import annotations

import json
import os
import sys
import time
import urllib.error
import urllib.request
from collections.abc import Callable
from typing import Any

AUDIENCE = "portless-scheduler"
PATH = "/trade-min/scheduled/run"
MAX_CALLS = 60
MAX_FAILURES = 3
BUDGET_SECONDS = 50 * 60


def github_token() -> str:
    url = os.environ["ACTIONS_ID_TOKEN_REQUEST_URL"] + f"&audience={AUDIENCE}"
    req = urllib.request.Request(url, headers={"Authorization": f"Bearer {os.environ['ACTIONS_ID_TOKEN_REQUEST_TOKEN']}"})
    with urllib.request.urlopen(req, timeout=30) as r:  # noqa: S310 - GitHub's own address
        return json.load(r)["value"]


def call(base: str, token: str) -> tuple[int, dict[str, Any]]:
    """(status, body); status 0 = no answer."""
    req = urllib.request.Request(f"{base.rstrip('/')}{PATH}", data=b"", method="POST",
                                 headers={"Authorization": f"Bearer {token}"})
    try:
        with urllib.request.urlopen(req, timeout=330) as r:  # noqa: S310
            return r.status, json.load(r)
    except urllib.error.HTTPError as exc:
        return exc.code, {"detail": exc.read(300).decode("utf-8", "replace")}
    except (OSError, ValueError) as exc:
        return 0, {"detail": f"{type(exc).__name__}: {exc}"}


def run(base: str, *, token: Callable[[], str] = github_token,
        post: Callable[[str, str], tuple[int, dict[str, Any]]] = call,
        sleep: Callable[[float], None] = time.sleep, clock: Callable[[], float] = time.monotonic) -> int:
    failures, started = 0, clock()
    for _ in range(MAX_CALLS):
        if clock() - started > BUDGET_SECONDS:
            print("time is up; the next run goes on from here")
            return 0
        status, body = post(base, token())
        if status in (401, 403, 404):
            print(f"refused ({status}): {body.get('detail')}")
            return 1
        if status != 200:
            failures += 1
            print(f"no result ({status or 'no answer'}): {str(body.get('detail'))[:200]}")
            if failures >= MAX_FAILURES:
                return 1
            sleep(20)
            continue
        failures = 0
        what = " ".join(str(body[k]) for k in ("job", "hs_code", "market", "result") if body.get(k))
        print(f"{what or 'finished'}: {body.get('detail')}")
        if body.get("done"):
            return 1 if body.get("problem") else 0
    print("many steps done; the next run goes on from here")
    return 0


if __name__ == "__main__":
    base_url = os.getenv("PORTLESS_BACKEND_URL", "").strip()
    if not base_url:
        sys.exit("PORTLESS_BACKEND_URL is not set")
    if len(sys.argv) > 1:
        PATH = sys.argv[1]
    sys.exit(run(base_url))
