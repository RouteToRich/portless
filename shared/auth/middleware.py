"""Global authentication + Portless-vs-org-user access middleware.

Every request except a small public allowlist (health, API docs, CORS
preflight) must carry an auth-service identity — a bearer token checked with
the shared API gateway, or the gateway's identity headers when
``AUTH_TRUST_GATEWAY_HEADERS`` is on (see shared/auth/identity.py). There is
no /auth/login or /auth/register here any more: those are auth-service's, at
the gateway's ``/auth/*``. On success the caller (identity + PortLess's local
record: organization, staff flag) is attached to ``request.state.user`` so
downstream dependencies don't resolve it again.

Access model:
  - Portless platform staff (``is_portless``) reach every endpoint — no
    additional restriction here (per-endpoint checks, e.g. ``require_portless``
    on org-admin routes, already narrow those further).
  - Everyone else (regular org users) is restricted to a small allowlist —
    today just ``GET /deals`` (their own organization's deals + status,
    filtered by ``require_org_scope`` inside the Deals router) plus
    ``GET /identity/me`` (needed by the UI shell to read its own session).
    Every other endpoint 403s for them, regardless of org membership — this
    mirrors the UI, where non-Portless users only ever see a read-only deals
    list (see portless-ui/src/pages/OrgDeals.tsx), not the full Ops Console.

Mount once on the app::

    from shared.auth.middleware import AuthMiddleware
    app.add_middleware(AuthMiddleware)
"""
from __future__ import annotations

from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request
from starlette.responses import JSONResponse

from . import scheduler_token
from .dependencies import AuthUser, bearer_token, resolve_user
from .identity import IdentityError

# Paths reachable without a token. Prefixes are matched with startswith.
_PUBLIC_PREFIXES = (
    "/docs",
    "/redoc",
    "/openapi.json",
)

# (method, exact path) pairs reachable by an authenticated but non-Portless
# user. Everything else 403s for them — see module docstring.
_NON_PORTLESS_ALLOWED = frozenset({
    ("GET", "/identity/me"),
    ("GET", "/deals"),
    ("GET", "/trade-min/hs-names"),   # product names for HS codes — nothing deal-specific
})

# Paths where the browser's native EventSource API is the only client (SSE) —
# it cannot set an Authorization header, so these accept a ?token= query
# param as a narrow, path-scoped exception rather than weakening auth
# elsewhere.
_QUERY_TOKEN_PATHS = ("/hitl-approval/stream",)

# Provider callbacks: the sender has no PortLess identity and proves itself
# with a signature instead (shared/webhooks.py). A call without a valid token
# passes marked ``anonymous_webhook``, and the route refuses it unless it is
# correctly signed — so an unset secret never means "open to anyone".
_PROVIDER_WEBHOOK_PATHS = (
    "/escrow-guard/webhooks/escrow-funded",
    "/escrow-guard/webhooks/payout",
    "/escrow-guard/webhooks/tazapay",
    "/escrow-guard/webhooks/escrow-com",
    "/shield-link/qc/webhook",
    "/shield-link/freight/webhook",
    "/shield-link/carrier/maersk/webhook",
    "/email-processor/inbound/sendgrid",
    "/email-processor/inbound/mailgun",
    "/hitl-approval/webhooks/telegram",
    "/whatsapp/webhook",
)


# Signed read-only links for an outside party with no PortLess sign-in: the
# escrow provider downloads a tranche's proof sheet. The route itself refuses
# any call whose ``exp`` / ``sig`` query parameters do not verify
# (shared/orchestration/escrow_proof.py), signed in or not.
# Meta proves the WhatsApp webhook address with a GET that carries our verify token.
_SIGNED_LINK_PATHS = ("/escrow-guard/proof/", "/whatsapp/webhook")
# A buyer's or supplier's private page (services/portal): the signed link is the key, and the
# route checks it before it shows or does anything.
_PRIVATE_PAGE_PREFIX = "/p/"
# The page where a buyer asks for an offer: open to everyone, checked in services/portal/buyer_requests.py.
_REQUEST_PAGE = "/request"
# The unsubscribe link in outreach e-mails (shared/orchestration/unsubscribe.py): a GET shows
# a confirm page, the POST from it records the opt-out; the route verifies ``sig`` itself.
_SIGNED_FORM_PATHS = ("/trade-min/unsubscribe",)


MAX_ANONYMOUS_BYTES = 5_000_000
"""No provider call, file or form of an outside party is larger (the hosted backend takes 4.5 MB)."""


def _limited(request: Request) -> JSONResponse | None:
    """429 when an anonymous caller exceeds the public rate limit (shared/rate_limit.py)."""
    from shared import rate_limit
    size = request.headers.get("content-length", "")
    if size.isdigit() and int(size) > MAX_ANONYMOUS_BYTES:
        return JSONResponse(status_code=413, content={"detail": "too large"})
    client = rate_limit.client_address(request.headers.get("x-forwarded-for"),
                                       request.client.host if request.client else None)
    ok, retry = rate_limit.allow(f"{client}|{rate_limit.door(request.url.path)}")
    if ok:
        return None
    return JSONResponse(status_code=429, content={"detail": "too many requests — slow down"},
                        headers={"Retry-After": str(retry)})


def _route(request: Request) -> str:
    """The path as the app routes it, without a prefix the server is mounted under. The public doors
    below are compared with the whole of it: a path that only ends like one is not public."""
    path, root = request.url.path, request.scope.get("root_path") or ""
    return path[len(root):] if root and path.startswith(root + "/") else path


def _is_public(method: str, path: str) -> bool:
    # "/health" and any "<service>/health" liveness endpoint are public (reading only).
    # The deeper reports (/health/downstream, /health/readiness — which names
    # every integration that is or is not configured) need a bearer token.
    if method not in ("GET", "HEAD"):
        return False
    if path.endswith("/health") and path.count("/") <= 2:
        return True
    return any(path == p or path.startswith(p + "/") for p in _PUBLIC_PREFIXES)


class AuthMiddleware(BaseHTTPMiddleware):
    async def dispatch(self, request: Request, call_next):
        path = _route(request)
        # CORS preflight carries no auth header.
        if request.method == "OPTIONS" or _is_public(request.method, path):
            return await call_next(request)
        if request.method == "GET" and path.startswith(_SIGNED_LINK_PATHS):
            return _limited(request) or await call_next(request)
        if request.method in ("GET", "POST") and (path.rstrip("/") in _SIGNED_FORM_PATHS or path == _REQUEST_PAGE
                                                  or path.startswith((_PRIVATE_PAGE_PREFIX, _REQUEST_PAGE + "/"))):
            return _limited(request) or await call_next(request)

        # The scheduled jobs: our GitHub workflows prove themselves with GitHub's signed token.
        if request.method == "POST" and path in scheduler_token.PATHS:
            token = bearer_token(request)
            if scheduler_token.is_scheduler_secret(token):
                request.state.scheduler = {"sub": "cron"}
                return await call_next(request)
            if scheduler_token.is_github_token(token):
                limited = _limited(request)
                if limited:
                    return limited
                claims = await scheduler_token.verify(token)
                if claims is None:
                    return JSONResponse(status_code=401, content={"detail": "scheduler token refused"},
                                        headers={"WWW-Authenticate": "Bearer"})
                request.state.scheduler = claims
                return await call_next(request)

        # The uptime, after-deploy and nightly checks: the same proof, read-only, a fixed list of pages.
        if request.method == "GET" and path in scheduler_token.CHECK_PATHS:
            token = bearer_token(request)
            if scheduler_token.is_github_token(token):
                if await scheduler_token.verify(token, check=True) is None:
                    return _limited(request) or JSONResponse(status_code=401, content={"detail": "check token refused"},
                                                             headers={"WWW-Authenticate": "Bearer"})
                request.state.user = AuthUser(user_id="github-checks", name="GitHub checks", is_portless=True)
                return await call_next(request)

        allow_query = path in _QUERY_TOKEN_PATHS
        try:
            user = await resolve_user(request, allow_query_token=allow_query)
        except IdentityError as exc:
            if request.method == "POST" and path in _PROVIDER_WEBHOOK_PATHS:
                request.state.anonymous_webhook = True
                return _limited(request) or await call_next(request)
            return JSONResponse(
                status_code=exc.status,
                content={"detail": exc.detail},
                headers={"WWW-Authenticate": "Bearer"} if exc.status == 401 else None,
            )
        request.state.user = user

        if not user.is_portless and (request.method, path) not in _NON_PORTLESS_ALLOWED:
            return JSONResponse(
                status_code=403,
                content={"detail": "This feature is restricted to Portless platform staff."},
            )

        return await call_next(request)
