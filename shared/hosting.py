"""Which kind of host this backend runs on.

A serverless function is frozen once it answers and stopped after its time limit: a timer, a
watcher or a task left in the background does not go on there. Work that must happen has to
happen inside a request (see services/trade_min/scheduled_scan.py).
"""
from __future__ import annotations

import os


def serverless() -> str | None:
    """The serverless platform's name, or None on a long-running server."""
    if os.getenv("VERCEL") or os.getenv("VERCEL_ENV"):
        return "Vercel"
    if os.getenv("AWS_LAMBDA_FUNCTION_NAME"):
        return "AWS Lambda"
    if os.getenv("FUNCTIONS_WORKER_RUNTIME"):
        return "Azure Functions"
    return None
