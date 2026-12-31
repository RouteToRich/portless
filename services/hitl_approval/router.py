"""HITL Approval HTTP router.

Routes:
  POST /hitl-approval/approvals                      Create approval request
  GET  /hitl-approval/approvals                      List (filter by status/deal_id)
  GET  /hitl-approval/approvals/{approval_id}        Get single approval
  POST /hitl-approval/approvals/{approval_id}/resolve Operator resolves APPROVE|REJECT
  GET  /hitl-approval/stream                         SSE stream for UI notifications
  GET  /hitl-approval/health

SSE stream contract (text/event-stream)
---------------------------------------
  On connect   → replays recent buffered events so the UI catches up
  Ongoing      → pushes `approval_created` and `approval_resolved` events
  Heartbeat    → `: heartbeat` comment every 30s to keep connection alive

Event JSON shape:
  {
    "event_type": "approval_created" | "approval_resolved",
    "occurred_at": "2026-06-25T10:00:00Z",
    "approval":    { ...ApprovalResponse fields... }
  }
"""
from __future__ import annotations

import asyncio
import json
import logging
from typing import Any, AsyncGenerator, Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field

from shared.auth.dependencies import AuthUser, require_portless

from .notification import deregister_sse_client, get_recent_events, notify, register_sse_client
from .schemas import (
    ApprovalResponse,
    CreateApprovalRequest,
    ResolveApprovalRequest,
)
from .service import (
    ApprovalAlreadyResolved,
    ApproverNotProvenError,
    NotMoneyApprover,
    ComplianceBlockedError,
    DealMovedOn,
    SameApproverError,
    ApprovalNotFoundError,
    InvalidAction,
    audit_decision,
    create_approval,
    get_approval,
    list_approvals,
    resolve_approval,
)

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/hitl-approval", tags=["hitl-approval"])


# ---------------------------------------------------------------------------
# Autonomy policy (per-action L0–L3) — backs the Autonomy Settings page
# ---------------------------------------------------------------------------

class GateOverride(BaseModel):
    """Per-action gate settings; omit a key to leave it, null to clear it."""
    level: str | None = None
    timeout_seconds: int | None = None
    default_on_timeout: str | None = None
    auto_approve_below_usd: float | None = None


class AutonomyPolicyUpdate(BaseModel):
    levels: dict[str, str | None] = Field(default_factory=dict)
    """action → L0|L1|L2|L3; null clears the level override for that action."""
    gates: dict[str, GateOverride | None] = Field(default_factory=dict)
    """action → timeout / on-timeout / value-threshold overrides; null clears all of them."""
    money_auto_approve_below_usd: float | None = None
    """Global value threshold for money-moving gates; only applied when
    ``set_money_threshold`` is true (so a plain level save never touches it)."""
    set_money_threshold: bool = False
    updated_by: str = "operator"


def _policy_view() -> dict[str, Any]:
    from shared.orchestration.autonomy_policy import (
        effective_policy, money_auto_approve_below_usd, money_ceiling,
    )
    return {
        "money_ceiling": money_ceiling(),
        "money_auto_approve_below_usd": money_auto_approve_below_usd(),
        "actions": list(effective_policy().values()),
    }


class TrustAnswer(BaseModel):
    answer: Literal["yes", "no", "take_back"]


@router.get("/trust")
async def api_trust(_user: AuthUser = Depends(require_portless)) -> list[dict[str, Any]]:
    """Steps PortLess could do by itself, how many unchanged approvals each has, and what was answered."""
    from shared.orchestration import trust
    return await trust.overview()


@router.post("/trust/{action}")
async def api_trust_answer(action: str, req: TrustAnswer, user: AuthUser = Depends(require_portless)) -> list[dict[str, Any]]:
    from shared.orchestration import trust
    by = user.email or user.user_id
    if action not in trust.ELIGIBLE:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail="this step always asks a person")
    try:
        if req.answer == "take_back":
            await trust.take_back(action, f"{by} wants to be asked again", by=by)
        else:
            await trust.answer(action, req.answer == "yes", by)
    except ValueError as exc:
        raise HTTPException(status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    return await trust.overview()


@router.get("/scorecard")
async def api_scorecard(days: int = 30) -> dict:
    """One row per agent: gates opened, approved / rejected / auto-approved / edited, money its
    approved gates moved, agreement with people and the autonomy level its record supports."""
    from shared.orchestration import agent_scorecard
    return await agent_scorecard.scorecard(days)


@router.get("/learning")
async def api_learning() -> dict:
    """Feedback loop: calibration of the match board's chance of closing against real
    outcomes, counterparty track records, indicative-offer acceptance, and the
    evidence-based recommendation for each prospect gate's autonomy level."""
    from shared.orchestration import outcomes
    from shared.orchestration.matchmaking import min_probability
    rows = await outcomes.all_outcomes()
    evidence = outcomes.autonomy_evidence(rows, threshold=min_probability())
    records = outcomes.track_records(rows)
    return {
        "evidence": evidence,
        "offer_pricing": outcomes.offer_pricing(rows),
        "track_records": dict(sorted(records.items(), key=lambda kv: -kv[1]["deals"])[:50]),
        "recent": [o.model_dump(mode="json") for o in rows[:25]],
    }


@router.get("/autonomy-policy")
async def api_get_autonomy_policy() -> dict[str, Any]:
    """Effective autonomy level, L1 timeout, timeout default and value threshold
    per action class, and where each one comes from (override / env / default /
    money ceiling / value threshold)."""
    return _policy_view()


@router.put("/autonomy-policy")
async def api_put_autonomy_policy(req: AutonomyPolicyUpdate) -> dict[str, Any]:
    """Set per-action overrides (persisted in Mongo when configured)."""
    from shared.orchestration.autonomy_policy import set_policy

    gates = {
        a: (g.model_dump(exclude_unset=True) if g is not None else None)
        for a, g in req.gates.items()
    }
    try:
        await set_policy(
            req.levels, updated_by=req.updated_by, gates=gates,
            money_auto_approve_below_usd=(
                req.money_auto_approve_below_usd if req.set_money_threshold else "__unchanged__"
            ),
        )
    except ValueError as exc:
        raise HTTPException(422, detail=str(exc))
    return _policy_view()


# ---------------------------------------------------------------------------
# Approvals CRUD
# ---------------------------------------------------------------------------

@router.post("/approvals", response_model=ApprovalResponse, status_code=status.HTTP_201_CREATED)
async def api_create_approval(req: CreateApprovalRequest) -> ApprovalResponse:
    """Create a HITL approval request.

    Autonomy-level gate:
    - L0: Persists PENDING, notifies UI via SSE/webhook, blocks until resolved.
    - L1: Persists PENDING, notifies UI, auto-resolves after expires_at.
    - L2: Auto-approves immediately, notifies UI (non-blocking operator view).
    - L3: Auto-approves and logs (caller should avoid HITL at L3).
    """
    try:
        return await create_approval(req)
    except InvalidAction as exc:
        raise HTTPException(422, detail=str(exc))


@router.get("/approvals", response_model=list[ApprovalResponse])
async def api_list_approvals(
    status_filter: str | None = Query(default=None, alias="status"),
    deal_id: str | None = Query(default=None),
) -> list[ApprovalResponse]:
    """List approvals, optionally filtered by ``status`` and/or ``deal_id``."""
    return await list_approvals(status=status_filter, deal_id=deal_id)


@router.get("/approvals/{approval_id}", response_model=ApprovalResponse)
async def api_get_approval(approval_id: str) -> ApprovalResponse:
    """Deep-link target for the approval UI page."""
    try:
        return await get_approval(approval_id)
    except ApprovalNotFoundError as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail=str(exc))


async def _apply_signed_in_approver(req: ResolveApprovalRequest, request: Request) -> bool:
    """Who decided is the signed-in caller, never a name in the request body.

    The monolith's AuthMiddleware has already identified the caller; a
    standalone service checks the token itself. Returns whether the approver
    is proven: the service refuses a two-approver gate when it is not."""
    caller = getattr(request.state, "user", None)
    if caller is not None:
        req.resolved_by = caller.email or caller.user_id
        return True
    from services.auth.organization import is_portless_user
    from shared.auth.dependencies import bearer_token
    from shared.auth.identity import IdentityError, resolve

    try:
        identity = await resolve(request.headers, bearer_token(request))
    except IdentityError:
        return False
    if not is_portless_user(identity.email):
        raise HTTPException(status.HTTP_403_FORBIDDEN, detail="Only Portless platform staff can decide approvals.")
    req.resolved_by = identity.email
    return True


async def _assert_money_network(approval_id: str, req: ResolveApprovalRequest, request: Request) -> None:
    """APPROVE of a money-moving gate only from the approved networks / devices
    (shared/auth/money_network.py); REJECT is never restricted."""
    from shared.auth import money_network
    from .repository import get_repository as _repo
    from .service import is_money_action
    try:
        record = await _repo().get(approval_id)
    except Exception:  # noqa: BLE001
        record = None
    if record is None or not is_money_action(record.action):
        return
    reason = money_network.check(request)
    if reason:
        from shared import audit_log
        await audit_log.record("approval.refused_network", req.resolved_by, approval_id,
                               {"action": record.action, "address": money_network.request_address(request)})
        raise HTTPException(status.HTTP_403_FORBIDDEN, detail=reason)


@router.post("/approvals/{approval_id}/resolve", response_model=ApprovalResponse)
async def api_resolve_approval(
    approval_id: str,
    req: ResolveApprovalRequest,
    request: Request,
) -> ApprovalResponse:
    """Operator approves or rejects a PENDING approval.

    APPROVE → saga callback executed; emits approval.resolved.
    REJECT  → emits deal.exception + approval.resolved.
    """
    approver_proven = await _apply_signed_in_approver(req, request)
    if str(getattr(req.decision, "value", req.decision)) == "APPROVE":
        await _assert_money_network(approval_id, req, request)
    try:
        resolved = await resolve_approval(approval_id, req, approver_proven=approver_proven)
        await audit_decision(req, resolved)
        return resolved
    except ApproverNotProvenError as exc:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, detail=str(exc))
    except NotMoneyApprover as exc:
        raise HTTPException(status.HTTP_403_FORBIDDEN, detail=str(exc))
    except ApprovalNotFoundError as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail=str(exc))
    except ApprovalAlreadyResolved as exc:
        raise HTTPException(status.HTTP_409_CONFLICT, detail=str(exc))
    except (SameApproverError, ComplianceBlockedError, DealMovedOn) as exc:
        raise HTTPException(status.HTTP_409_CONFLICT, detail=str(exc))


@router.post("/approvals/{approval_id}/retry", response_model=ApprovalResponse)
async def api_retry_approval(approval_id: str, request: Request,
                             user: AuthUser = Depends(require_portless)) -> ApprovalResponse:
    """Run the action of an approved gate again after it failed or was cut off (``callback_state``
    FAILED / LOST). The answer shows how it went this time."""
    by = user.email or user.user_id
    await _assert_money_network(approval_id, ResolveApprovalRequest(decision="APPROVE", resolved_by=by), request)
    from shared import audit_log
    from .service import CallbackNotRetryable, retry_callback
    try:
        out = await retry_callback(approval_id, by)
    except NotMoneyApprover as exc:
        raise HTTPException(status.HTTP_403_FORBIDDEN, detail=str(exc))
    except ApprovalNotFoundError as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail=str(exc))
    except (CallbackNotRetryable, ComplianceBlockedError) as exc:
        raise HTTPException(status.HTTP_409_CONFLICT, detail=str(exc))
    await audit_log.record("approval.retried", by, approval_id,
                           {"action": out.action, "deal_id": out.deal_id, "outcome": out.callback_state,
                            "error": out.callback_error})
    return out


# ---------------------------------------------------------------------------
# Approve / reject from Telegram (telegram_approvals.py)
# ---------------------------------------------------------------------------

@router.post("/webhooks/telegram")
async def api_telegram_webhook(request: Request) -> dict[str, Any]:
    """A button press or a link code from the operator bot. Telegram proves itself with the secret
    the webhook was registered with; always answered 200 after that, so it does not repeat."""
    from . import telegram_approvals
    if not telegram_approvals.secret_valid(request.headers.get(telegram_approvals.SECRET_HEADER)):
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, detail="not a call from the connected bot")
    try:
        update = json.loads(await request.body())
    except ValueError as exc:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, detail="Webhook body is not valid JSON") from exc
    try:
        return {"done": await telegram_approvals.handle_update(update if isinstance(update, dict) else {})}
    except Exception as exc:  # noqa: BLE001 - an error here would make Telegram send it again and again
        logger.error("Telegram: update not handled: %s", type(exc).__name__, exc_info=True)
        return {"done": "failed"}


@router.get("/telegram")
async def api_telegram_status(user: AuthUser = Depends(require_portless)) -> dict[str, Any]:
    """Is the bot set up, do its buttons work, who is linked."""
    from . import telegram_approvals
    return await telegram_approvals.status(user.email)


async def _telegram_step(step: Any, audit: str, user: AuthUser) -> Any:
    from shared.audit_log import staff_relay

    from .telegram_approvals import TelegramSetupError
    try:
        out = await step
    except TelegramSetupError as exc:
        raise HTTPException(status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    await staff_relay(user, audit, "telegram")
    return out


@router.post("/telegram/connect")
async def api_telegram_connect(user: AuthUser = Depends(require_portless)) -> dict[str, Any]:
    """Register the bot's webhook with Telegram: from now on approvals carry buttons."""
    from . import telegram_approvals
    return await _telegram_step(telegram_approvals.connect(user.email), "telegram.connected", user)


@router.post("/telegram/link")
async def api_telegram_link(user: AuthUser = Depends(require_portless)) -> dict[str, Any]:
    """A one-time link that ties the caller's own Telegram account to their sign-in."""
    from . import telegram_approvals
    return await _telegram_step(telegram_approvals.link_url(user.email), "telegram.link_requested", user)


@router.delete("/telegram/link")
async def api_telegram_unlink(email: str | None = None, user: AuthUser = Depends(require_portless)) -> dict[str, Any]:
    """Take a Telegram account off: the caller's own, or ``email``'s (a lost phone)."""
    from shared.audit_log import staff_relay

    from . import telegram_approvals
    removed = await telegram_approvals.unlink(email or user.email)
    await staff_relay(user, "telegram.unlinked", email or user.email)
    return {"removed": removed}


@router.post("/telegram/test")
async def api_telegram_test(user: AuthUser = Depends(require_portless)) -> dict[str, Any]:
    """Send a message to the operator chat."""
    from shared import telegram
    return {"sent": await telegram.send_message(f"PortLess · test message, asked for by {user.email}")}


# ---------------------------------------------------------------------------
# Audit log (hash-chained, shared/audit_log.py)
# ---------------------------------------------------------------------------

@router.get("/audit", response_model=list[dict])
async def api_audit_log(limit: int = 200, subject: str | None = None,
                        user=Depends(require_portless)) -> list[dict]:
    """Staff decisions that move money or override a control, newest first."""
    from shared import audit_log
    return await audit_log.entries(limit=min(max(limit, 1), 1000), subject=subject)


@router.get("/audit/verify", response_model=dict)
async def api_audit_verify(user=Depends(require_portless)) -> dict:
    """Recompute the hash chain: ``ok`` or the first entry that was changed or removed."""
    from shared import audit_log
    return await audit_log.verify()


# ---------------------------------------------------------------------------
# Kill Switch (global pause)
# ---------------------------------------------------------------------------

class KillSwitchRequest(BaseModel):
    paused: bool
    reason: str = Field(min_length=3)


@router.get("/kill-switch")
async def api_kill_switch_status(refresh: bool = False) -> dict[str, Any]:
    """Is the platform paused, since when, by whom — plus the recent history.
    ``unreadable`` = stopped only because the stored state cannot be read;
    ``refresh=true`` re-reads it now (the console's "Check again")."""
    from shared.orchestration import kill_switch
    if refresh:
        await kill_switch._refresh(force=True)  # noqa: SLF001
    return await kill_switch.status()


@router.post("/kill-switch")
async def api_kill_switch_set(body: KillSwitchRequest, user: AuthUser = Depends(require_portless)) -> dict[str, Any]:
    """Pause or resume every outward action (staff only, reason required, audited)."""
    from shared.orchestration import kill_switch
    by = user.email or user.user_id
    try:
        result = await (kill_switch.pause if body.paused else kill_switch.resume)(by, body.reason.strip())
    except kill_switch.KillSwitchStoreError as exc:
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(exc)) from exc
    await notify("platform_paused" if body.paused else "platform_resumed", result)
    return result


# ---------------------------------------------------------------------------
# Daily operator digest
# ---------------------------------------------------------------------------

@router.get("/daily-list")
async def api_daily_list(_user: AuthUser = Depends(require_portless)) -> dict[str, Any]:
    """Everything that waits for a person, the most money first, each with a suggested answer."""
    from shared.orchestration import daily_list
    return await daily_list.build()


@router.get("/digest")
async def api_digest(format: str = "json") -> Any:
    """Preview today's operator digest (pending gates, deals per stage, stalls,
    open exceptions, money, Apify spend). ``?format=text`` renders the message."""
    from fastapi.responses import PlainTextResponse
    from shared.orchestration.digest import build_digest, render_digest_text
    d = await build_digest()
    if format == "text":
        return PlainTextResponse(render_digest_text(d))
    return {**d, "text": render_digest_text(d)}


@router.post("/digest/send")
async def api_digest_send() -> dict[str, Any]:
    """Send the digest now on every configured channel (Telegram / e-mail)."""
    from shared.orchestration.digest import send_daily_digest
    return await send_daily_digest()


# ---------------------------------------------------------------------------
# SSE stream
# ---------------------------------------------------------------------------

_POLL_SECONDS = 10


async def _event_generator(request: Request) -> AsyncGenerator[str, None]:
    client_id, queue = register_sse_client()
    try:
        # Replay recent events on connect so the UI catches up
        for event in get_recent_events():
            yield f"data: {json.dumps(event, default=str)}\n\n"

        # Stream live events
        while True:
            if await request.is_disconnected():
                break
            try:
                event = await asyncio.wait_for(queue.get(), timeout=30.0)
                yield f"data: {json.dumps(event, default=str)}\n\n"
            except asyncio.TimeoutError:
                # Heartbeat keeps the connection alive through proxies
                yield ": heartbeat\n\n"
    except asyncio.CancelledError:
        pass
    finally:
        deregister_sse_client(client_id)


@router.get("/stream")
async def api_sse_stream(request: Request) -> StreamingResponse:
    """Server-Sent Events stream for real-time approval notifications.

    The UI app connects once and receives all approval_created and
    approval_resolved events in real time.  Recent events are replayed
    on reconnect so the UI stays consistent after a disconnect.

    **Usage (JavaScript):**
    ```js
    const es = new EventSource('/hitl-approval/stream');
    es.onmessage = (e) => {
      const event = JSON.parse(e.data);
      if (event.event_type === 'approval_created') showApprovalBanner(event.approval);
      if (event.event_type === 'approval_resolved') updateApprovalStatus(event.approval);
    };
    ```
    """
    from shared.hosting import serverless
    if serverless():
        # An open stream would keep one paid function busy per console tab and still miss what other
        # instances decide: the console is told to ask instead.
        return StreamingResponse(iter([f"event: poll\ndata: {_POLL_SECONDS}\n\n"]), media_type="text/event-stream",
                                 headers={"Cache-Control": "no-cache"})
    return StreamingResponse(
        _event_generator(request),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",  # Disable nginx buffering
        },
    )


# ---------------------------------------------------------------------------
# Health
# ---------------------------------------------------------------------------

@router.get("/health")
async def health() -> dict[str, Any]:
    from .notification import _sse_clients
    return {
        "service": "hitl-approval",
        "status": "ok",
        "connected_sse_clients": len(_sse_clients),
    }
