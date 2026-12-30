"""The public https address of this backend, for links and webhook addresses given to outsiders.

``PORTLESS_PUBLIC_BASE_URL``; on Vercel, without it, the project's production address, which the
platform puts in the environment."""
from __future__ import annotations

import os


def base() -> str:
    url = os.getenv("PORTLESS_PUBLIC_BASE_URL", "").strip().rstrip("/")
    if url:
        return url
    host = os.getenv("VERCEL_PROJECT_PRODUCTION_URL", "").strip().strip("/")
    return f"https://{host}" if host else ""


def is_public_https(url: str) -> bool:
    host = url.removeprefix("https://").split("/")[0].split(":")[0]
    return url.startswith("https://") and "." in host and not host.startswith("127.")
