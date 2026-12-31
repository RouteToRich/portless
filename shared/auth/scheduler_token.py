"""Who may run the scheduled jobs: our own GitHub Actions workflows, without a stored secret.

The deployed backend cannot run a timer (shared/hosting.py), so ``.github/workflows/scheduled-scans.yml``
calls ``POST /trade-min/scheduled/run`` and ``watchers.yml`` calls ``POST /scheduled/watchers``. GitHub signs a short-lived identity token (OpenID Connect)
for that workflow run, naming the repository, branch and workflow file. This module checks the
signature against GitHub's public keys and that the token is for exactly these workflows on ``main``,
issued for this purpose (audience). A fork, a pull request or another workflow gets a token with
other names in it and is refused.

GitHub starts a frequent schedule hours late, so a cron service may call the same routes with
``Authorization: Bearer <SCHEDULER_SECRET>`` (32 characters or more; unset or shorter: closed).

``POST /scheduled/timer`` starts both (shared/orchestration/timer.py).

The checks (``uptime.yml``, ``post-deploy-smoke.yml``, ``nightly-automation.yml``) prove themselves
the same way and may only read ``CHECK_PATHS``.

The scheduler opens those routes only, and they only do work that is due. PortLess staff may call it
with their own sign-in. ``SCHEDULER_GITHUB_WORKFLOW`` names other workflows, comma-separated
(``owner/repo/.github/workflows/file.yml@refs/heads/main``); empty closes this door.
"""
from __future__ import annotations

import asyncio
import hmac
import logging
import os
from typing import Any

import jwt
from fastapi import HTTPException, Request

logger = logging.getLogger(__name__)

ISSUER = "https://token.actions.githubusercontent.com"
AUDIENCE = "portless-scheduler"
PATH_SUFFIXES = ("/trade-min/scheduled/run", "/scheduled/watchers", "/scheduled/timer")
DEFAULT_WORKFLOWS = ",".join(f"RouteToRich/portless/.github/workflows/{f}.yml@refs/heads/main"
                             for f in ("scheduled-scans", "watchers"))
_EVENTS = ("schedule", "workflow_dispatch")
CHECK_WORKFLOWS = ("uptime", "post-deploy-smoke", "nightly-automation")
CHECK_EVENTS = (*_EVENTS, "push", "repository_dispatch")
CHECK_PATHS = frozenset({
    "/health/readiness", "/health/watchers", "/deals", "/deals/board/money", "/deals/prospects/desk",
    "/hitl-approval/approvals", "/exception-resolver/exceptions", "/escrow-guard/ledgers", "/trade-min/buyers",
    "/trade-min/directory/buyers/page", "/trade-min/opportunities"})
"""What the checks read (GET only): they look at the status and the time, and print no content."""

_jwks: Any = None


def allowed_workflows() -> tuple[str, ...]:
    return tuple(w.strip() for w in os.getenv("SCHEDULER_GITHUB_WORKFLOW", DEFAULT_WORKFLOWS).split(",") if w.strip())


def is_scheduler_secret(token: str | None) -> bool:
    secret = os.getenv("SCHEDULER_SECRET", "").strip()
    return len(secret) >= 32 and bool(token) and hmac.compare_digest(str(token).encode(), secret.encode())


def is_github_token(token: str | None) -> bool:
    """The token says it comes from GitHub (not a proof: only picks the check to make)."""
    if not token:
        return False
    try:
        return jwt.decode(token, options={"verify_signature": False}).get("iss") == ISSUER
    except jwt.PyJWTError:
        return False


def _signing_key(token: str) -> Any:
    global _jwks
    if _jwks is None:
        _jwks = jwt.PyJWKClient(f"{ISSUER}/.well-known/jwks", cache_keys=True, timeout=10)
    return _jwks.get_signing_key_from_jwt(token).key


def check_workflows() -> tuple[str, ...]:
    """The check workflows of the repository that runs the schedule; none when that door is closed."""
    repos = {w.split("/.github/", 1)[0] for w in allowed_workflows()}
    return tuple(f"{r}/.github/workflows/{f}.yml@refs/heads/main" for r in sorted(repos) for f in CHECK_WORKFLOWS)


async def verify(token: str, *, check: bool = False) -> dict[str, Any] | None:
    """The token's claims when it proves our scheduler workflow (``check``: a check workflow), else None."""
    workflows = check_workflows() if check else allowed_workflows()
    events = CHECK_EVENTS if check else _EVENTS
    if not workflows:
        return None
    try:
        key = await asyncio.to_thread(_signing_key, token)
        claims = jwt.decode(token, key, algorithms=["RS256"], audience=AUDIENCE, issuer=ISSUER,
                            options={"require": ["exp", "iat", "iss", "aud"]})
    except jwt.PyJWTError as exc:
        logger.warning("Scheduler token refused: %s", exc)
        return None
    ref = str(claims.get("workflow_ref"))
    if (ref not in workflows or claims.get("event_name") not in events
            or claims.get("repository") != ref.split("/.github/", 1)[0]):
        logger.warning("Scheduler token refused: it is for %s (%s)", claims.get("workflow_ref"), claims.get("event_name"))
        return None
    return claims


async def require_scheduler(request: Request) -> str:
    """Route dependency: the scheduler workflow (checked by AuthMiddleware) or PortLess staff."""
    claims = getattr(request.state, "scheduler", None)
    if claims:
        return "schedule"
    from .dependencies import get_current_user
    user = await get_current_user(request)
    if not user.is_portless:
        raise HTTPException(status_code=403, detail="This feature is restricted to Portless platform staff.")
    return user.email
