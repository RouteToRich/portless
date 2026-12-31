"""Request/response models for the HITL Approval service.

Approval lifecycle:
  PENDING      → Created, awaiting human decision
  APPROVED     → Operator explicitly approved; saga callback executed
  REJECTED     → Operator explicitly rejected; deal.exception emitted
  AUTO_APPROVED → L2 autonomy or L1 timeout fired with APPROVE default
  TIMED_OUT    → L1 timeout fired with REJECT default

Autonomy levels (from shared/domain/enums.py):
  L0 → Always ask, no timeout auto-resolution
  L1 → Ask, auto-resolve with default_on_timeout after expires_at
  L2 → Auto-approve immediately, notify operator (no blocking)
  L3 → Fully autonomous, caller should never reach HITL
"""
from __future__ import annotations

from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, Field

from shared.record_merge import Remembering


# ---------------------------------------------------------------------------
# Persisted record
# ---------------------------------------------------------------------------

class ApprovalSignature(BaseModel):
    """One operator's APPROVE on a gate that needs several (four-eyes)."""
    approved_by: str
    approved_at: datetime
    note: str | None = None


class ApprovalRecord(Remembering):
    FINAL = {"status": frozenset(["APPROVED", "AUTO_APPROVED", "REJECTED", "TIMED_OUT"])}
    approval_id: str
    deal_id: str
    action: str
    """ApprovalAction value: RELEASE_SUPPLIER_PAYOUT | BOOK_FREIGHT | ISSUE_PO | FILE_CUSTOMS | RESOLVE_EXCEPTION | SEND_NEGOTIATION_EMAIL | CONFIRM_NEGOTIATION_AGREEMENT"""
    summary: str | None = None
    financial_impact_usd: float | None = None
    risk_flags: list[str] = Field(default_factory=list)
    autonomy_level: str = "L0"
    status: Literal["PENDING", "APPROVED", "REJECTED", "AUTO_APPROVED", "TIMED_OUT"]
    expires_at: datetime | None = None
    default_on_timeout: Literal["APPROVE", "REJECT"] = "REJECT"
    deep_link: str | None = None

    # Saga continuation — serialised request payload forwarded to the target
    # service when the approval is resolved with APPROVE.
    callback_payload: dict[str, Any] = Field(default_factory=dict)

    # Resolution fields
    decision: Literal["APPROVE", "REJECT"] | None = None
    resolved_by: str | None = None
    resolved_at: datetime | None = None
    resolution_note: str | None = None
    modified_body: str | None = None
    """For SEND_NEGOTIATION_EMAIL: operator-supplied replacement email body."""

    # Four-eyes: money gates at/above FOUR_EYES_THRESHOLD_USD need two distinct
    # approvers; the first APPROVE is recorded here and the gate stays PENDING.
    required_approvals: int = 1
    approvals: list[ApprovalSignature] = Field(default_factory=list)

    # What became of the approved action: RUNNING is saved with the decision, so an action cut off by
    # the host is seen (shared/orchestration/recovery.py). None on records from before this field.
    callback_state: Literal["RUNNING", "DONE", "FAILED", "LOST"] | None = None
    callback_error: str | None = None
    callback_at: datetime | None = None
    limits_note: str | None = None
    """What the deal's limits said (deal_limits.py): why it went ahead, or why a person is asked."""

    created_at: datetime
    updated_at: datetime
    idempotency_key: str | None = None


# ---------------------------------------------------------------------------
# Request / response
# ---------------------------------------------------------------------------

class CreateApprovalRequest(BaseModel):
    deal_id: str
    action: str
    summary: str | None = None
    financial_impact_usd: float | None = None
    risk_flags: list[str] = Field(default_factory=list)
    autonomy_level: str = "L0"
    expires_at: str | None = None
    """ISO-8601 UTC datetime after which the approval auto-resolves (L1 only)."""
    default_on_timeout: Literal["APPROVE", "REJECT"] = "REJECT"
    callback_payload: dict[str, Any] = Field(default_factory=dict)
    """Full request body forwarded to the target service on APPROVE."""
    person_required: str | None = None
    """Why this one needs a person whatever the deal's limits allow (missing proof, forced review)."""
    idempotency_key: str | None = None


class ResolveApprovalRequest(BaseModel):
    decision: Literal["APPROVE", "REJECT"]
    resolved_by: str
    note: str | None = None
    modified_body: str | None = None
    """For SEND_NEGOTIATION_EMAIL approvals: provide a replacement email body
    to send instead of the LLM draft.  Only meaningful when decision=APPROVE."""


class ApprovalResponse(BaseModel):
    approval_id: str
    deal_id: str
    action: str
    summary: str | None = None
    financial_impact_usd: float | None = None
    risk_flags: list[str] = Field(default_factory=list)
    autonomy_level: str
    status: str
    expires_at: datetime | None = None
    default_on_timeout: str
    deep_link: str | None = None
    callback_payload: dict[str, Any] = Field(default_factory=dict)
    """Exposed to the operator UI: for SEND_NEGOTIATION_EMAIL it carries
    email_id/negotiation_id/party, which the Approvals Inbox uses to fetch and
    display the FULL drafted email (the ``summary`` field is a 150-char
    preview only). Omitting this previously left the UI stuck on the
    truncated summary."""
    decision: str | None = None
    resolved_by: str | None = None
    resolved_at: datetime | None = None
    resolution_note: str | None = None
    modified_body: str | None = None
    required_approvals: int = 1
    approvals: list[ApprovalSignature] = Field(default_factory=list)
    approvals_remaining: int = 0
    """How many more distinct approvers a PENDING four-eyes gate still needs."""
    callback_state: str | None = None
    """Approved gates: RUNNING, DONE, FAILED or LOST (the server stopped). FAILED and LOST can be run
    again with ``POST /hitl-approval/approvals/{id}/retry``."""
    callback_error: str | None = None
    limits_note: str | None = None
    created_at: datetime
    updated_at: datetime | None = None

    @classmethod
    def from_record(cls, r: ApprovalRecord) -> "ApprovalResponse":
        remaining = max(0, r.required_approvals - len(r.approvals)) if r.status == "PENDING" else 0
        return cls(
            required_approvals=r.required_approvals,
            approvals=r.approvals,
            approvals_remaining=remaining,
            callback_state=r.callback_state,
            callback_error=r.callback_error,
            limits_note=r.limits_note,
            approval_id=r.approval_id,
            deal_id=r.deal_id,
            action=r.action,
            summary=r.summary,
            financial_impact_usd=r.financial_impact_usd,
            risk_flags=r.risk_flags,
            autonomy_level=r.autonomy_level,
            status=r.status,
            expires_at=r.expires_at,
            default_on_timeout=r.default_on_timeout,
            deep_link=r.deep_link,
            callback_payload=r.callback_payload,
            decision=r.decision,
            resolved_by=r.resolved_by,
            resolved_at=r.resolved_at,
            resolution_note=r.resolution_note,
            modified_body=r.modified_body,
            created_at=r.created_at,
            updated_at=r.updated_at,
        )


# ---------------------------------------------------------------------------
# SSE event envelope
# ---------------------------------------------------------------------------

class ApprovalSseEvent(BaseModel):
    """Envelope pushed over the SSE stream to connected UI clients."""
    event_type: Literal["approval_created", "approval_resolved", "heartbeat"]
    approval: ApprovalResponse | None = None
