"""Escrow-Guard business logic.

Hold lifecycle
--------------
  create_hold()                 ESCROW_PENDING → (side-effect) creates PaymentIntent
  handle_escrow_funded_webhook() webhook confirms funds → deal → ESCROW_FUNDED, emits escrow.funded
  release_hold()                internal helper — capture PI when deal is ready to pay

Payout lifecycle
----------------
  request_payout()              deal CLEARED → initiates supplier disbursement → emits payout.requested
  handle_payout_webhook()       provider confirms completion → emits payout.completed → deal → PAID

Guards
------
  • Idempotency key on every create to prevent double-holds / double-payouts
  • Deal state validation before every state-changing operation
  • HMAC webhook verification (Stripe Stripe-Signature, Payoneer x-payoneer-signature)
    + replay protection on provider ``event_id``
  • Funding shortfall: a provider total below the principal keeps the escrow
    ``PARTIALLY_FUNDED`` and the deal in ESCROW_PENDING (no PO against money
    that is not there)
  • Tranches release strictly in schedule order, never while the deal is in
    DISPUTE / CANCELLED / REFUNDED, never above the principal
  • Supplier payouts never exceed the net funds released from escrow; the deal
    is PAID only once the supplier received the full PO value
  • Graceful stub: when API keys are absent the connectors return realistic stubs
    so the deal pipeline can progress in dev/CI

Exceptions
----------
  DealNotFoundError    404
  InvalidDealState     422
  HoldNotFoundError    404
  PayoutNotFoundError  404
  ConnectorCallError   502
  WebhookVerifyError   401
"""
from __future__ import annotations

import asyncio
import logging
import os
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from typing import Any
from uuid import uuid4

from shared import provider_connections
from shared.bus import get_publisher
from shared.connectors.escrow import (
    EscrowComConnector,
    TazapayEscrowConnector,
    buyer_accepts_at_provider,
    display_name,
)
from shared.connectors.payments import ConnectorError, PayoneerConnector, StripeTreasuryConnector
from shared.domain.enums import DealStatus
from shared.domain.events import DomainEvent, EventTopic
from shared.domain.state_machine import can_transition
from shared.webhooks import signature_valid

from .config import settings
from .repository import CLAIM_LIFE, get_repository
from .schemas import (
    AcceptEscrowRequest,
    CreateEscrowRequest,
    DealEscrowSummary,
    DealLedger,
    DisputeEscrowRequest,
    EscrowFundedWebhookPayload,
    EscrowHoldRecord,
    EscrowHoldRequest,
    EscrowResponse,
    PayoutRecord,
    PayoutRequest,
    PayoutResponse,
    PayoutWebhookPayload,
    RefundRequest,
    ReleaseTrancheRequest,
    TrancheInput,
    TrancheSpec,
    TrancheTrigger,
)

# Default staged-release schedule (pcts sum to 1.0). See target spec §4.1.
DEFAULT_TRANCHES: list[tuple[str, TrancheTrigger, float]] = [
    ("T1", "PO_ISSUED", 0.30),  # production advance
    ("T2", "QC_PASSED", 0.40),  # quality cleared (buyer-opted QC team CRF)
    ("T3", "CLEARED", 0.20),    # exported (BL + customs LEO)
    ("T4", "ACCEPTED", 0.10),   # delivered / accepted (+ PortLess margin)
]

# Tolerance (major currency units) for funding / reconciliation comparisons.
_FUNDING_TOLERANCE = 0.01

# Deal statuses in which no money may leave the escrow towards PortLess.
_RELEASE_BLOCKING_DEAL_STATUSES = {"DISPUTE", "CANCELLED", "REFUNDED", "QC_FAILED"}
_REFUND_NOTICED_BY_CANCELLATION = {"PI_SENT", "PI_ACCEPTED", "ESCROW_PENDING", "CANCELLED"}
"""Deal statuses where a refund belongs to the cancel_unfunded playbook, whose
deal_cancelled notice already tells the buyer about the refund."""

# Provider fee (% of each release) when the connector cannot quote one.
_DEFAULT_FEE_PCT = {"tazapay": 1.0, "escrow_com": 0.89, "stripe": 2.9, "stripe_treasury": 2.9}


async def _refuse_if_compliance_blocked(deal_id: str) -> None:
    """No money leaves while a block-level compliance hold is open. Refunds to
    the buyer are deliberately not covered: they are the way out of a block."""
    from shared.orchestration import compliance
    blocks = await compliance.open_blocks(deal_id)
    if blocks:
        raise InvalidDealState(deal_id, f"compliance block: {', '.join(blocks)}", "no open compliance block")


def _normalize_funded_amount(provider: str, amount: float | int | None) -> float | None:
    """Normalize a webhook-reported funded amount to **major** units.

    Stripe reports amounts in **minor** units (cents); the neutral-escrow
    providers report **major** units. Returns None when the webhook omits it.
    """
    if amount is None:
        return None
    if provider in ("stripe", "stripe_treasury"):
        return round(amount / 100.0, 2)
    return round(float(amount), 2)

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Custom exceptions
# ---------------------------------------------------------------------------

class DealNotFoundError(Exception):
    def __init__(self, deal_id: str) -> None:
        super().__init__(f"Deal {deal_id!r} not found")
        self.deal_id = deal_id


class LegacyHoldDisabled(Exception):
    """The legacy Stripe hold is not offered (ESCROW_LEGACY_STRIPE_HOLD off)."""


def legacy_hold_enabled() -> bool:
    """ESCROW_LEGACY_STRIPE_HOLD (default off): the old Stripe PaymentIntent hold with no tranches.
    Buyers are offered only the neutral staged escrow; the hold stays readable for old deals."""
    return os.getenv("ESCROW_LEGACY_STRIPE_HOLD", "false").strip().lower() in ("1", "true", "yes", "on")


class InvalidDealState(Exception):
    def __init__(self, deal_id: str, current: str, required: str) -> None:
        super().__init__(f"Deal {deal_id!r} is {current!r}; required {required!r}")


class TrancheReleaseInProgress(InvalidDealState):
    """Another caller holds the tranche's release claim (DEF-13)."""

    def __init__(self, deal_id: str, tranche_id: str) -> None:
        Exception.__init__(self, f"Deal {deal_id!r}: tranche {tranche_id} is being released by another request — "
                                 "nothing was sent twice; refresh in a moment")


class MoneyDecisionInProgress(InvalidDealState):
    """Another refund or payout of the same escrow is being decided right now."""

    def __init__(self, deal_id: str) -> None:
        super().__init__(deal_id, "another refund or payout of this escrow is in progress", "try again in a moment")


class _MoneyClaimHeld(InvalidDealState):
    """A stage meets a refund, payout or money-back decision in progress: it waits its turn."""

    def __init__(self, deal_id: str) -> None:
        super().__init__(deal_id, "a refund or payout is being decided", "try again in a moment")


class MoneyBackWaits(InvalidDealState):
    """The last stages cannot leave the escrow while part of them may have to go back to the buyer."""

    def __init__(self, deal_id: str, amount: float) -> None:
        super().__init__(deal_id, f"{amount:.2f} may go back to the buyer", "decide the REFUND_ESCROW approval first")


class HoldNotFoundError(Exception):
    def __init__(self, escrow_id: str) -> None:
        super().__init__(f"Escrow hold {escrow_id!r} not found")


class PayoutNotFoundError(Exception):
    def __init__(self, payout_id: str) -> None:
        super().__init__(f"Payout {payout_id!r} not found")


class ConnectorCallError(Exception):
    """Provider returned a non-retryable error."""


class WebhookVerifyError(Exception):
    """Webhook signature verification failed."""


# ---------------------------------------------------------------------------
# ID generators
# ---------------------------------------------------------------------------

def _new_escrow_id() -> str:
    return f"ESC-{uuid4().hex[:10].upper()}"


def _new_payout_id() -> str:
    return f"PAY-{uuid4().hex[:10].upper()}"


# ---------------------------------------------------------------------------
# Deal bridge
# ---------------------------------------------------------------------------

async def _fetch_deal(deal_id: str) -> Any:
    try:
        from services.deals.service import get_deal  # type: ignore[import]
        return await get_deal(deal_id)
    except Exception as exc:
        if "not found" in str(exc).lower():
            raise DealNotFoundError(deal_id) from exc
        raise


async def _transition_deal(deal_id: str, target: str, reason: str) -> None:
    try:
        from services.deals.service import update_status  # type: ignore[import]
        from services.deals.schemas import UpdateStatusRequest  # type: ignore[import]
        await update_status(deal_id, UpdateStatusRequest(target_status=DealStatus(target), reason=reason))
    except Exception as exc:
        logger.error("EscrowGuard: deal transition %s→%s failed: %s", deal_id, target, exc)
        raise


# ---------------------------------------------------------------------------
# Event helper
# ---------------------------------------------------------------------------

async def _emit(topic: EventTopic, deal_id: str, payload: dict) -> None:
    try:
        await get_publisher().publish(DomainEvent(topic=topic, deal_id=deal_id, payload=payload))
    except Exception as exc:
        logger.warning("EscrowGuard: emit %s failed: %s", topic, exc)
    await _sync_status(deal_id)


async def _sync_status(deal_id: str | None) -> None:
    """Keep the deal's escrow status line (provider + stage) in step. Never raises."""
    try:
        from shared.orchestration import escrow_status
        await escrow_status.sync(deal_id)
    except Exception as exc:  # noqa: BLE001
        logger.debug("EscrowGuard: escrow status sync failed for %s: %s", deal_id, exc)


async def _assert_platform_running(what: str) -> None:
    from shared.orchestration import kill_switch
    await kill_switch.assert_running(what)


# ---------------------------------------------------------------------------
# Connector factory
# ---------------------------------------------------------------------------

def _payment_connector(provider: str):
    """Resolve any money-rail connector by provider name.

    Covers the legacy Stripe/Payoneer rails **and** the neutral staged-escrow
    providers (Tazapay, Escrow.com). All implement ``book`` + ``webhook_verify``;
    the escrow ones additionally implement ``release`` / ``refund``.
    """
    if provider in ("stripe", "stripe_treasury"):
        return StripeTreasuryConnector()
    if provider == "payoneer":
        return PayoneerConnector()
    if provider == "tazapay":
        return TazapayEscrowConnector()
    if provider == "escrow_com":
        return EscrowComConnector()
    raise ValueError(f"Unknown payment provider: {provider!r}")


# ---------------------------------------------------------------------------
# Create hold
# ---------------------------------------------------------------------------

async def create_hold(req: EscrowHoldRequest) -> EscrowResponse:
    """Create a buyer-side escrow hold.

    Pre-condition: deal must be in ESCROW_PENDING state.
    Post: creates PaymentIntent; deal remains ESCROW_PENDING until funded webhook arrives.
    Idempotent on ``idempotency_key``. Refused unless ``ESCROW_LEGACY_STRIPE_HOLD`` is on.
    """
    if not legacy_hold_enabled():
        raise LegacyHoldDisabled("the legacy Stripe hold is not offered — open a neutral escrow "
                                 "(POST /escrow-guard/escrows, Tazapay / Escrow.com)")
    repo = get_repository()

    if req.idempotency_key:
        existing = await repo.get_hold_by_idempotency_key(req.idempotency_key)
        if existing is not None:
            return EscrowResponse.from_record(existing)

    # Check for existing non-failed hold (one hold per deal)
    existing_by_deal = await repo.get_hold_by_deal(req.deal_id)
    if existing_by_deal and existing_by_deal.status not in ("FAILED",):
        return EscrowResponse.from_record(existing_by_deal)

    deal = await _fetch_deal(req.deal_id)
    deal_status = deal.status.value if hasattr(deal.status, "value") else str(deal.status)
    if deal_status != "ESCROW_PENDING":
        raise InvalidDealState(req.deal_id, deal_status, "ESCROW_PENDING")

    now = datetime.now(timezone.utc)
    escrow_id = _new_escrow_id()
    provider = req.provider or settings.default_payment_provider

    # PENDING record before connector call
    record = EscrowHoldRecord(
        escrow_id=escrow_id,
        deal_id=req.deal_id,
        provider=provider,
        amount=req.amount,
        currency=req.currency.upper(),
        status="PENDING",
        idempotency_key=req.idempotency_key,
        fee_pct=await _provider_fee_pct(provider),
        created_at=now,
        updated_at=now,
    )
    await repo.save_hold(record)

    connector = _payment_connector(provider)
    amount_minor = int(req.amount * 100)  # cents/paise
    try:
        result = await connector.book({
            "amount": amount_minor,
            "currency": req.currency.lower(),
            "metadata": {
                "deal_id": req.deal_id,
                "escrow_id": escrow_id,
            },
        })
    except ConnectorError as exc:
        failed = record.model_copy(update={"status": "FAILED", "updated_at": datetime.now(timezone.utc)})
        await repo.save_hold(failed)
        raise ConnectorCallError(f"Escrow hold failed for deal {req.deal_id}: {exc}") from exc

    updated = record.model_copy(update={
        "ext_ref": result.get("ext_ref"),
        "client_secret": result.get("client_secret"),
        "provider_payload": result,
        "updated_at": datetime.now(timezone.utc),
    })
    await repo.save_hold(updated)

    logger.info("EscrowGuard: hold created %s for deal %s (ext_ref=%s)", escrow_id, req.deal_id, result.get("ext_ref"))
    return EscrowResponse.from_record(updated)


# ---------------------------------------------------------------------------
# Escrow funded webhook
# ---------------------------------------------------------------------------

async def handle_escrow_funded_webhook(
    payload: EscrowFundedWebhookPayload,
    raw_headers: dict[str, str],
    raw_body: bytes,
    *,
    require_signature: bool = False,
) -> dict[str, Any]:
    """Process escrow-funded webhook from payment provider.

    Verifies signature, transitions deal → ESCROW_FUNDED, emits escrow.funded.
    Idempotent: if deal is already ESCROW_FUNDED, returns success.
    """
    repo = get_repository()

    hold = await repo.get_hold_by_ext_ref(payload.ext_ref)
    if hold is None:
        raise HoldNotFoundError(payload.ext_ref)

    # Verify webhook signature
    connector = _payment_connector(hold.provider)
    if not await signature_valid(connector, raw_headers, raw_body, require_signature=require_signature):
        raise WebhookVerifyError(f"Escrow webhook signature invalid for ext_ref={payload.ext_ref}")

    # Replay protection — a provider re-delivering the same event is acknowledged, not re-applied.
    if payload.event_id and payload.event_id in hold.processed_events:
        logger.info("EscrowGuard: funded webhook event %s already applied — ignored", payload.event_id)
        return {"status": "ok", "escrow_id": hold.escrow_id, "deal_id": hold.deal_id, "replayed": True}

    # Idempotent — already funded (or past funding)
    if hold.status in ("FUNDED", "RELEASED", "REFUNDED"):
        return {"status": "ok", "escrow_id": hold.escrow_id, "deal_id": hold.deal_id}

    # Paid in another currency than the PI (DEF-15): never booked as funding — the amounts are
    # not comparable and the PO must not go out against it.
    if payload.currency and hold.currency and payload.currency.strip().upper() != hold.currency.upper():
        logger.warning("EscrowGuard: deal %s funded in %s, the PI is in %s — not booked",
                       hold.deal_id, payload.currency, hold.currency)
        await _funding_currency_mismatch(hold, payload.amount, payload.currency)
        return {"status": "held", "reason": "currency_mismatch", "escrow_id": hold.escrow_id, "deal_id": hold.deal_id}

    return await _apply_funding(
        hold,
        funded_amount=_normalize_funded_amount(hold.provider, payload.amount),
        event_id=payload.event_id,
        ext_ref=payload.ext_ref,
        payer_name=payload.payer_name,
        payer_country=payload.payer_country,
        event_payload=payload.model_dump(),
    )


async def _apply_funding(
    hold: EscrowHoldRecord, *, funded_amount: float | None, event_id: str | None, ext_ref: str | None,
    payer_name: str | None = None, payer_country: str | None = None, event_payload: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Book a payment once, however many copies of the app hear of it at the same moment."""
    from shared import leader_lock
    async with leader_lock.one_at_a_time(f"funding:{hold.escrow_id}"):
        hold = await get_repository().get_hold(hold.escrow_id) or hold
        known = {"status": "ok", "escrow_id": hold.escrow_id, "deal_id": hold.deal_id}
        if event_id and event_id in hold.processed_events:
            return {**known, "replayed": True}
        if hold.status in ("FUNDED", "RELEASED", "REFUNDED"):
            return known
        if (hold.status == "PARTIALLY_FUNDED" and not event_id and funded_amount is not None and hold.funded_amount is not None
                and abs(funded_amount - hold.funded_amount) <= _FUNDING_TOLERANCE):
            return known  # the same part payment, read by two copies
        return await _book_funding(hold, funded_amount=funded_amount, event_id=event_id, ext_ref=ext_ref,
                                   payer_name=payer_name, payer_country=payer_country, event_payload=event_payload)


async def _book_funding(
    hold: EscrowHoldRecord, *, funded_amount: float | None, event_id: str | None, ext_ref: str | None,
    payer_name: str | None = None, payer_country: str | None = None, event_payload: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Book what the provider holds: FUNDED (deal → ESCROW_FUNDED), or a shortfall."""
    repo = get_repository()
    now = datetime.now(timezone.utc)
    events = list(hold.processed_events) + ([event_id] if event_id else [])
    base_update: dict[str, Any] = {
        "updated_at": now,
        "processed_events": events,
        "provider_payload": {**hold.provider_payload, "funded_event": event_payload or {}},
    }

    # Funding shortfall: the provider holds less than the Proforma Invoice total.
    # Money that is not there cannot back a PO — keep the deal waiting, tell the
    # buyer the balance, and raise an exception so the operator sees it.
    if funded_amount is not None and funded_amount < hold.amount - _FUNDING_TOLERANCE:
        shortfall = round(hold.amount - funded_amount, 2)
        updated = hold.model_copy(update={
            **base_update,
            "status": "PARTIALLY_FUNDED",
            "funded_amount": funded_amount,
            "shortfall": shortfall,
        })
        await repo.save_hold(updated)
        logger.warning(
            "EscrowGuard: funding shortfall for deal %s — expected %.2f, received %.2f %s (short %.2f)",
            hold.deal_id, hold.amount, funded_amount, hold.currency, shortfall,
        )
        await _emit(EventTopic.DEAL_EXCEPTION, hold.deal_id, {
            "source": "escrow_guard",
            "escrow_id": hold.escrow_id,
            "reason": "funding_shortfall",
            "category": "PAYMENT_FAILED",
            "expected": hold.amount,
            "received": funded_amount,
            "shortfall": shortfall,
            "currency": hold.currency,
            "action_required": "buyer_must_fund_balance",
        })
        await _emit(EventTopic.ESCROW_FUNDING_SHORTFALL, hold.deal_id, {
            "escrow_id": hold.escrow_id,
            "expected": hold.amount,
            "received": funded_amount,
            "shortfall": shortfall,
            "currency": hold.currency,
            "checkout_url": hold.checkout_url,
        })
        if await _return_money_of_closed_deal(updated, funded_amount):
            return {"status": "deal_closed", "escrow_id": hold.escrow_id, "deal_id": hold.deal_id}
        await _notify_funding_shortfall(updated)
        return {"status": "shortfall", "escrow_id": hold.escrow_id, "deal_id": hold.deal_id,
                "shortfall": shortfall}

    update: dict[str, Any] = {
        **base_update,
        "status": "FUNDED",
        "funded_at": now,
        "shortfall": None,
    }
    if funded_amount is not None:
        update["funded_amount"] = funded_amount
        if funded_amount > hold.amount + _FUNDING_TOLERANCE:
            update["overpaid"] = round(funded_amount - hold.amount, 2)
    updated = hold.model_copy(update=update)
    await repo.save_hold(updated)
    if await _return_money_of_closed_deal(updated, funded_amount):
        return {"status": "deal_closed", "escrow_id": hold.escrow_id, "deal_id": hold.deal_id}

    try:
        await _transition_deal(hold.deal_id, "ESCROW_FUNDED", f"Escrow funded — ref {ext_ref}")
    except Exception as exc:
        logger.error("EscrowGuard: ESCROW_FUNDED transition failed for deal %s: %s", hold.deal_id, exc)

    # Over-funding is not a blocker (the surplus is refundable) but it is a
    # ledger mismatch the operator must see.
    if funded_amount is not None and funded_amount > hold.amount + _FUNDING_TOLERANCE:
        logger.warning(
            "EscrowGuard: over-funding for deal %s — expected %.2f, received %.2f %s",
            hold.deal_id, hold.amount, funded_amount, hold.currency,
        )
        await _emit(EventTopic.DEAL_EXCEPTION, hold.deal_id, {
            "source": "escrow_guard",
            "escrow_id": hold.escrow_id,
            "reason": "funding_amount_mismatch",
            "category": "PAYMENT_FAILED",
            "expected": hold.amount,
            "received": funded_amount,
            "overpaid": round(funded_amount - hold.amount, 2),
            "currency": hold.currency,
            "action_required": "return_the_excess_to_the_buyer_through_the_provider",
        })
        if hold.provider == "tazapay":  # Escrow.com can only cancel a whole transaction
            await _ask_refund(updated, reason=f"The buyer paid {update['overpaid']:,.2f} {hold.currency} more than the invoice",
                              excess_only=True)

    await _emit(EventTopic.ESCROW_FUNDED, hold.deal_id, {
        "escrow_id": hold.escrow_id,
        "ext_ref": ext_ref,
        "amount": hold.amount,
        "funded_amount": funded_amount,
        "currency": hold.currency,
        "payer_name": payer_name,
        "payer_country": payer_country,
        "provider": hold.provider,
    })

    logger.info("EscrowGuard: hold %s funded for deal %s", hold.escrow_id, hold.deal_id)
    return {"status": "ok", "escrow_id": hold.escrow_id, "deal_id": hold.deal_id}


async def _funding_currency_mismatch(hold: EscrowHoldRecord, received: float | None, currency: str) -> None:
    await _emit(EventTopic.DEAL_EXCEPTION, hold.deal_id, {
        "source": "escrow_guard", "escrow_id": hold.escrow_id, "reason": "funding_currency_mismatch",
        "category": "PAYMENT_FAILED", "received": received, "received_currency": currency,
        "expected": hold.amount, "currency": hold.currency,
        "action_required": "ask_the_provider_and_buyer_to_fund_in_the_pi_currency",
    })


_CLOSED_DEAL = ("CANCELLED", "REFUNDED", "NEGOTIATION_FAILED")


async def _return_money_of_closed_deal(hold: EscrowHoldRecord, funded_amount: float | None) -> bool:
    """Money that arrives for an order that no longer exists goes back: a person approves the refund."""
    status = await _deal_status(hold.deal_id)
    if status not in _CLOSED_DEAL:
        return False
    await _emit(EventTopic.DEAL_EXCEPTION, hold.deal_id, {
        "source": "escrow_guard", "escrow_id": hold.escrow_id, "reason": "funding_after_deal_closed",
        "category": "PAYMENT_FAILED", "received": funded_amount if funded_amount is not None else hold.amount,
        "currency": hold.currency, "deal_status": status, "action_required": "refund_the_buyer",
    })
    await _ask_refund(hold, reason=f"The buyer paid after the order was closed ({status})")
    return True


async def _ask_refund(hold: EscrowHoldRecord, *, reason: str, excess_only: bool = False) -> None:
    """The refund gate PortLess opens by itself. Never raises: the exception already tells a person."""
    try:
        await request_refund(hold.escrow_id, RefundRequest(reason=reason, excess_only=excess_only, requested_by="PortLess"))
    except Exception as exc:  # noqa: BLE001
        logger.error("EscrowGuard: refund gate for %s not opened: %s", hold.escrow_id, exc)


async def _notify_funding_shortfall(hold: EscrowHoldRecord) -> None:
    """Best-effort buyer notice with the outstanding balance (templated e-mail)."""
    try:
        from services.deals.service import get_deal  # type: ignore[import]
        from shared.orchestration import notifications
        deal = await get_deal(hold.deal_id)
        await notifications.notify_funding_shortfall(deal, hold)
    except Exception as exc:  # noqa: BLE001
        logger.warning("EscrowGuard: shortfall notice for deal %s not sent: %s", hold.deal_id, exc)


async def _provider_fee_pct(provider: str) -> float | None:
    """Fee the provider takes on each release (from its quote, else a documented default)."""
    try:
        connector = _payment_connector(provider)
        quote = await connector.quote({})
        fee = quote.get("fee_pct") if isinstance(quote, dict) else None
        if fee is not None:
            return float(fee)
    except Exception as exc:  # noqa: BLE001
        logger.debug("EscrowGuard: fee quote for %s unavailable: %s", provider, exc)
    return _DEFAULT_FEE_PCT.get(provider)


def _fee_on(hold: EscrowHoldRecord, amount: float) -> float:
    return round(amount * (hold.fee_pct or 0.0) / 100.0, 2)


async def _deal_status(deal_id: str) -> str | None:
    """Best-effort deal status (None when the deal service is unreachable)."""
    try:
        deal = await _fetch_deal(deal_id)
        return deal.status.value if hasattr(deal.status, "value") else str(deal.status)
    except Exception:  # noqa: BLE001
        return None


async def _supplier_owed(deal_id: str) -> float | None:
    """What the supplier is owed in total — the Purchase Order value (best-effort)."""
    try:
        from services.dealmaker.repository import get_repository as _dm_repo  # type: ignore[import]
        repo = _dm_repo()
        pos = await repo.list_pos_by_deal(deal_id) if hasattr(repo, "list_pos_by_deal") else []
        if len([p for p in pos if getattr(p, "leg_id", None)]) > 1:  # a multi-supplier deal: every leg's PO (todo 13.4)
            return round(sum(float(p.total_value) for p in pos if p.leg_id), 2)
        po = await repo.get_po_by_deal(deal_id)
        if po is not None and po.total_value:
            return round(float(po.total_value), 2)
    except Exception as exc:  # noqa: BLE001
        logger.debug("EscrowGuard: PO lookup failed for %s: %s", deal_id, exc)
    return None


async def _leg_check(deal: Any, req: Any, payouts: list[Any]) -> None:
    """Multi-supplier deal: a payout goes to one leg's supplier and never above that leg's due."""
    from shared.orchestration import supplier_legs
    if not supplier_legs.is_multi(deal):
        return
    leg = next((x for x in supplier_legs.active_legs(deal) if f"SUPPLIER-{x.supplier_id}" == req.payee_id), None)
    if leg is None:
        raise InvalidDealState(req.deal_id, f"payee {req.payee_id} is no supplier leg of the deal", "payee = a leg's supplier")
    owed = (await supplier_legs.owed_by_leg(req.deal_id, deal)).get(leg.leg_id, 0.0)
    done, pend = supplier_legs.paid_by_leg(deal, payouts).get(leg.leg_id, (0.0, 0.0))
    if done + pend + req.amount > owed + _FUNDING_TOLERANCE:
        raise InvalidDealState(req.deal_id, f"payout {req.amount:.2f} would pay leg {leg.leg_id} more than its "
                               f"{owed:.2f} ({done + pend:.2f} paid or pending)", "payout <= that leg's due")


async def _net_owed(deal_id: str, owed: float | None) -> float | None:
    """The supplier's entitlement after chargebacks (a re-inspection after its own failed QC)."""
    try:
        from shared.orchestration import chargebacks
        return await chargebacks.net_owed(deal_id, owed)
    except Exception as exc:  # noqa: BLE001 - never block a payout on the lookup
        logger.warning("EscrowGuard: chargebacks of %s unreadable: %s", deal_id, exc)
        return owed


async def _owed_now(deal_id: str, given: float | None) -> float | None:
    """The order's value less every charge to the supplier. ``given`` (the figure an approval carried) already
    has the charges taken off, so it counts only when there is no order to read."""
    value = await _supplier_owed(deal_id)
    return given if value is None else await _net_owed(deal_id, value)


def _net_received(hold: EscrowHoldRecord) -> float:
    """Cash PortLess holds from this escrow: released tranches net of fees, or —
    for a legacy Stripe hold (no tranches) — the funded principal."""
    if hold.tranches:
        return round(hold.released_total - hold.fees_total
                     - sum(m.amount for m in hold.money_back if m.status == "PAID" and m.paid_by == "bank"), 2)
    if hold.status in ("FUNDED", "RELEASED"):
        return round(hold.funded_amount if hold.funded_amount is not None else hold.amount, 2)
    return 0.0


def _payout_totals(payouts: list[PayoutRecord]) -> tuple[float, float]:
    """→ (completed_total, pending_total) over non-failed payouts."""
    completed = round(sum(p.amount for p in payouts if p.status == "COMPLETED"), 2)
    pending = round(sum(p.amount for p in payouts if p.status in ("REQUESTED", "PROCESSING")), 2)
    return completed, pending


def supplier_retention_enabled() -> bool:
    return os.getenv("SUPPLIER_RETENTION_ENABLED", "true").strip().lower() not in (
        "0", "false", "no", "off",
    )


def _retained_until_acceptance(hold: EscrowHoldRecord, owed: float | None) -> float:
    """Part of the supplier's money held back until the buyer has accepted the
    goods: the same share as the buyer's unreleased acceptance tranche(s).

    Without it a healthy margin lets the supplier be paid in full at customs
    clearance, with the goods still at sea and only the last tranche left to
    answer a dispute. Zero for a legacy hold (no tranches), an unknown PO value
    and once the acceptance tranche has left the escrow."""
    if owed is None or not supplier_retention_enabled():
        return 0.0
    share = sum(t.pct or 0.0 for t in hold.tranches if t.trigger == "ACCEPTED" and t.status == "PENDING")
    return round(owed * share, 2)


async def _settle_if_complete(hold: EscrowHoldRecord, now: datetime) -> EscrowHoldRecord:
    """When every tranche is RELEASED: stamp ``settled_at``, emit ESCROW_SETTLED,
    refresh the deal's realised margin. Idempotent."""
    if hold.settled_at is not None or not hold.tranches:
        return hold
    if not all(t.status == "RELEASED" for t in hold.tranches):
        return hold
    repo = get_repository()
    settled = hold.model_copy(update={"settled_at": now, "updated_at": now})
    await repo.save_hold(settled)
    owed = await _net_owed(hold.deal_id, await _supplier_owed(hold.deal_id))
    completed, pending = _payout_totals(await repo.list_payouts_by_deal(hold.deal_id))
    await _emit(EventTopic.ESCROW_SETTLED, hold.deal_id, {
        "escrow_id": hold.escrow_id,
        "provider": hold.provider,
        "principal": hold.amount,
        "released_total": settled.released_total,
        "fees_total": settled.fees_total,
        "net_to_portless": _net_received(settled),
        "supplier_owed": owed,
        "supplier_paid": completed,
        "supplier_pending": pending,
        "supplier_balance_due": round(owed - completed - pending, 2) if owed is not None else None,
        "currency": hold.currency,
    })
    await _patch_deal_realized_margin(hold.deal_id)
    logger.info("EscrowGuard: escrow %s settled for deal %s (released %.2f, fees %.2f)",
                hold.escrow_id, hold.deal_id, settled.released_total, settled.fees_total)
    if (hold.money_back and owed is not None and not pending and completed >= owed - _FUNDING_TOLERANCE
            and await _deal_status(hold.deal_id) == "CLEARED"):
        # A charge to the supplier can leave nothing to pay at the end: no payout will close the order.
        await _transition_deal(hold.deal_id, "PAID", "The supplier has everything it is owed")
    return settled


# ---------------------------------------------------------------------------
# Request payout
# ---------------------------------------------------------------------------

_PAYOUT_ANSWER_TIME = timedelta(minutes=15)


async def _assert_payout_room(hold: EscrowHoldRecord, amount: float, total_owed: float | None,
                              *, exclude: str | None = None) -> float:
    """Refuse a payout above what the escrow released, what the supplier is owed, or what may be paid
    before the buyer accepts. Returns what is available. ``exclude``: this payout itself, already saved."""
    deal_id = hold.deal_id
    completed, pending = _payout_totals(
        [p for p in await get_repository().list_payouts_by_deal(deal_id) if p.payout_id != exclude])
    # Never pay out money PortLess has not received from the escrow.
    available = round(_net_received(hold) - completed - pending, 2)
    if amount > available + _FUNDING_TOLERANCE:
        raise InvalidDealState(
            deal_id,
            f"payout {amount:.2f} exceeds funds released from escrow (available {available:.2f})",
            "amount <= available_for_payout",
        )
    # The last part of the supplier's money waits for the buyer's acceptance.
    owed = await _owed_now(deal_id, total_owed)
    if owed is not None and completed + pending + amount > owed + _FUNDING_TOLERANCE:
        raise InvalidDealState(
            deal_id,
            f"payout {amount:.2f} would pay the supplier more than it is owed ({owed:.2f} after chargebacks, "
            f"{completed + pending:.2f} paid or pending)",
            "payouts <= supplier owed",
        )
    retained = _retained_until_acceptance(hold, owed)
    if owed is not None and retained and completed + pending + amount > owed - retained + _FUNDING_TOLERANCE:
        raise InvalidDealState(
            deal_id,
            f"payout {amount:.2f} reaches the {retained:.2f} held back until the buyer accepts the goods "
            f"(already committed {completed + pending:.2f} of {owed:.2f})",
            "buyer acceptance or a lapsed inspection window",
        )
    return available


@asynccontextmanager
async def _money_claim(hold: EscrowHoldRecord) -> AsyncIterator[None]:
    """One decision about this escrow's money at a time, across people and app instances."""
    repo, token = get_repository(), uuid4().hex[:12]
    for _ in range(100):
        if await repo.claim_money(hold.escrow_id, token):
            break
        await asyncio.sleep(0.05)
    else:
        raise MoneyDecisionInProgress(hold.deal_id)
    try:
        yield
    finally:
        await repo.release_money_claim(hold.escrow_id, token)


async def _save_payout_request(req: PayoutRequest, existing: PayoutRecord | None) -> PayoutRecord:
    repo = get_repository()
    now = datetime.now(timezone.utc)
    record = PayoutRecord(
        payout_id=_new_payout_id(),
        deal_id=req.deal_id,
        payee_id=req.payee_id,
        amount=req.amount,
        currency=req.currency.upper(),
        status="REQUESTED",
        description=req.description or await _payout_note(req),
        idempotency_key=req.idempotency_key,
        kind=req.kind,
        total_owed=req.total_owed,
        created_at=now,
        updated_at=now,
    )
    if existing is not None:  # the failed one being tried again
        await repo.save_payout(existing.model_copy(update={
            "idempotency_key": f"{existing.idempotency_key}#failed-{existing.payout_id}"}))
    await repo.save_payout(record)
    return record


async def request_payout(req: PayoutRequest) -> PayoutResponse:
    """Initiate a supplier payout.

    Pre-condition: deal must be in CLEARED state (cargo has arrived).
    Guard: deal must have a FUNDED escrow hold (funds are in escrow).
    Idempotent on ``idempotency_key`` — exactly-once payout guarantee.
    """
    await _assert_platform_running(f"Supplier payout for deal {req.deal_id}")
    repo = get_repository()

    # Idempotency
    provider_key = req.idempotency_key
    existing = await repo.get_payout_by_idempotency_key(req.idempotency_key)
    if existing is not None and existing.status == "FAILED":
        # An approved payout tried again. The failed record stays under its own key. The provider gets
        # the same key when it never answered the first time (it may have paid: it must not pay twice),
        # a new one when it reported the first payout as failed.
        if existing.ext_ref:
            provider_key = f"{req.idempotency_key}-after-{existing.payout_id}"
    elif existing is not None:
        if existing.status == "REQUESTED" and not existing.ext_ref and (
                datetime.now(timezone.utc) - existing.created_at > _PAYOUT_ANSWER_TIME):
            raise ConnectorCallError(
                f"Payout {existing.payout_id} was started but the provider's answer was lost. Look it up at the "
                "provider, then record it as paid or as failed; only a failed one can be sent again")
        return PayoutResponse.from_record(existing)

    deal = await _fetch_deal(req.deal_id)
    deal_status = deal.status.value if hasattr(deal.status, "value") else str(deal.status)
    # The main payout needs cleared cargo; the balance payout follows the final
    # tranche and may land after the deal is already PAID-on-paper (CLEARED/PAID).
    allowed = ("CLEARED", "PAID") if req.kind == "supplier_balance" else ("CLEARED",)
    if deal_status not in allowed:
        raise InvalidDealState(req.deal_id, deal_status, "/".join(allowed))

    # Verify funded escrow exists (RELEASED = every tranche already left the
    # escrow towards PortLess — the money is there to pay the supplier from).
    hold = await repo.get_hold_by_deal(req.deal_id)
    if hold is None or hold.status not in ("FUNDED", "RELEASED"):
        raise InvalidDealState(
            req.deal_id,
            f"escrow={hold.status if hold else 'none'}",
            "escrow=FUNDED",
        )
    if hold.disputed:
        raise InvalidDealState(req.deal_id, "escrow disputed", "not_disputed")
    await _refuse_if_compliance_blocked(req.deal_id)

    if req.amount <= 0:
        raise InvalidDealState(req.deal_id, "payout amount <= 0", "amount > 0")

    # Two payouts asked for at the same moment must not both count the same money as free:
    # the check and the saved request are one step per escrow.
    async with _money_claim(hold):
        started = await repo.get_payout_by_idempotency_key(req.idempotency_key)
        if started is not None and (existing is None or started.payout_id != existing.payout_id):
            return PayoutResponse.from_record(started)
        hold = await repo.get_hold(hold.escrow_id) or hold
        if hold.disputed or hold.status not in ("FUNDED", "RELEASED"):
            raise InvalidDealState(req.deal_id, f"escrow={hold.status}, disputed={hold.disputed}", "escrow=FUNDED")
        available = await _assert_payout_room(hold, req.amount, req.total_owed)
        await _leg_check(deal, req, await repo.list_payouts_by_deal(req.deal_id))
        payout_record = await _save_payout_request(req, existing)
    payout_id = payout_record.payout_id
    now = payout_record.created_at
    connector = PayoneerConnector()
    try:
        result = await connector.book({
            "payee_id": req.payee_id,
            "amount": req.amount,
            "currency": req.currency.upper(),
            "description": payout_record.description,
            "idempotency_key": provider_key,
        })
    except ConnectorError as exc:
        failed = payout_record.model_copy(update={"status": "FAILED", "updated_at": datetime.now(timezone.utc)})
        await repo.save_payout(failed)
        raise ConnectorCallError(f"Payout failed for deal {req.deal_id}: {exc}") from exc

    updated = payout_record.model_copy(update={
        "status": "PROCESSING",
        "ext_ref": result.get("ext_ref"),
        "provider_payload": result,
        "updated_at": datetime.now(timezone.utc),
    })
    await repo.save_payout(updated)
    await provider_connections.note_use("payoneer")

    # Legacy Stripe hold (no tranche ledger): the payout IS the release.
    # A staged escrow keeps its own tranche ledger — the hold status is driven
    # by tranche releases, never by a payout.
    if not hold.tranches:
        released_hold = hold.model_copy(update={
            "status": "RELEASED",
            "released_at": now,
            "updated_at": now,
        })
        await repo.save_hold(released_hold)

    await _emit(EventTopic.PAYOUT_REQUESTED, req.deal_id, {
        "payout_id": payout_id,
        "payee_id": req.payee_id,
        "amount": req.amount,
        "currency": req.currency,
        "kind": req.kind,
        "total_owed": req.total_owed,
        "available_before": available,
        "ext_ref": result.get("ext_ref"),
        "stub": result.get("stub", False),
    })

    logger.info("EscrowGuard: payout %s requested for deal %s (ext_ref=%s)", payout_id, req.deal_id, result.get("ext_ref"))
    return PayoutResponse.from_record(updated)


# ---------------------------------------------------------------------------
# Payout webhook
# ---------------------------------------------------------------------------

async def _payout_completed(payout: PayoutRecord, ext_ref: str, events: list[str]) -> PayoutRecord:
    """The supplier has this money: book it, close the deal when nothing is owed any more, tell the parties."""
    repo = get_repository()
    now = datetime.now(timezone.utc)
    updated = payout.model_copy(update={
        "status": "COMPLETED",
        "completed_at": now,
        "updated_at": now,
        "processed_events": events,
    })
    await repo.save_payout(updated)

    # PAID means the supplier received everything they are owed — not
    # merely that *a* payout went through. Partial payouts (capped by the
    # escrow releases) leave the deal CLEARED until the balance is paid.
    owed = await _owed_now(payout.deal_id, updated.total_owed)
    all_payouts = await repo.list_payouts_by_deal(payout.deal_id)
    completed, pending = _payout_totals(all_payouts)
    fully_paid = owed is None or completed >= owed - _FUNDING_TOLERANCE
    try:  # a multi-supplier deal is PAID only when every leg is paid in full (todo 13.4)
        from shared.orchestration import supplier_legs
        _deal = await _fetch_deal(payout.deal_id)
        if fully_paid and supplier_legs.is_multi(_deal):
            fully_paid = supplier_legs.every_leg_paid(
                _deal, all_payouts, await supplier_legs.owed_by_leg(payout.deal_id, _deal), _FUNDING_TOLERANCE)
    except Exception as exc:  # noqa: BLE001
        logger.warning("EscrowGuard: leg payment check for %s failed: %s", payout.deal_id, exc)
    balance_due = round(owed - completed, 2) if owed is not None else None
    if fully_paid:
        if await _deal_status(payout.deal_id) != "PAID":
            try:
                await _transition_deal(payout.deal_id, "PAID", f"Payout completed — ref {ext_ref}")
            except Exception as exc:
                logger.error("EscrowGuard: PAID transition failed for deal %s: %s", payout.deal_id, exc)
    else:
        logger.info(
            "EscrowGuard: payout %s completed but supplier still owed %.2f of %.2f for deal %s — "
            "deal stays CLEARED until the balance is paid",
            payout.payout_id, balance_due or 0.0, owed or 0.0, payout.deal_id,
        )
    retained = 0.0
    if not fully_paid:
        try:
            hold = await repo.get_hold_by_deal(payout.deal_id)
            retained = _retained_until_acceptance(hold, owed) if hold else 0.0
        except Exception as exc:  # the notice still goes out, without the holdback line
            logger.warning("EscrowGuard: retention lookup failed for deal %s: %s", payout.deal_id, exc)
    await _emit(EventTopic.PAYOUT_COMPLETED, payout.deal_id, {
        "payout_id": payout.payout_id,
        "ext_ref": ext_ref,
        "amount": payout.amount,
        "currency": payout.currency,
        "kind": updated.kind,
        "fully_paid": fully_paid,
        "completed_total": completed,
        "pending_total": pending,
        "supplier_owed": owed,
        "balance_due": balance_due,
        "retained_until_acceptance": retained,
    })
    await _patch_deal_realized_margin(payout.deal_id)
    return updated


async def _mark_payout_gate(payout: PayoutRecord, state: str, why: str | None = None) -> None:
    """The approval of this payout counted as done when the payment was sent. How it really ended goes
    on the approval: FAILED lets staff run it again, DONE closes one that had failed first."""
    try:
        from services.hitl_approval.repository import get_repository as approvals
        for gate in await approvals().list_by_deal(payout.deal_id):
            if (gate.action == "RELEASE_SUPPLIER_PAYOUT" and gate.decision == "APPROVE"
                    and gate.callback_payload.get("idempotency_key") == payout.idempotency_key):
                await approvals().set_callback(gate.approval_id, state, why, None)
    except Exception as exc:  # noqa: BLE001 - the payout itself is recorded
        logger.error("EscrowGuard: approval of payout %s not updated: %s", payout.payout_id, exc)


PAYOUT_OUTCOMES = ("COMPLETED", "FAILED")


async def record_payout_by_hand(payout_id: str, *, outcome: str, reference: str, note: str, by: str) -> PayoutResponse:
    """A person looked the payment up, or made it by bank transfer, and records how it ended.

    For a payment rail without a webhook, one that refused the payout, or an answer that was lost. A
    payment recorded as made passes the same limits as one the platform sends; recorded as failed, the
    approved gate can send it again."""
    await _assert_platform_running(f"Recording payout {payout_id}")
    repo = get_repository()
    payout = await repo.get_payout(payout_id)
    if payout is None:
        raise PayoutNotFoundError(payout_id)
    if payout.status == "COMPLETED":
        raise InvalidDealState(payout.deal_id, f"payout {payout_id} is already completed", "a payout not completed yet")
    event = f"manual:{outcome}:{reference}"
    manual = {"provider_payload": {**payout.provider_payload, "recorded_by": by, "record_note": note,
                                   "bank_reference": reference}}
    if outcome == "COMPLETED":
        await _refuse_if_compliance_blocked(payout.deal_id)
        hold = await repo.get_hold_by_deal(payout.deal_id)
        if hold is None or hold.disputed:
            raise InvalidDealState(payout.deal_id, "escrow disputed" if hold else "no escrow", "a funded, undisputed escrow")
        await _assert_payout_room(hold, payout.amount, payout.total_owed, exclude=payout_id)
        ref = payout.ext_ref or reference
        updated = await _payout_completed(payout.model_copy(update={"ext_ref": ref, **manual}), ref,
                                          [*payout.processed_events, event])
        await _mark_payout_gate(updated, "DONE")
    else:
        updated = payout.model_copy(update={"status": "FAILED", "updated_at": datetime.now(timezone.utc),
                                            "processed_events": [*payout.processed_events, event], **manual})
        await repo.save_payout(updated)
        await _mark_payout_gate(updated, "FAILED", f"not paid ({reference}): {note}"[:500])
    return PayoutResponse.from_record(updated)


async def handle_payout_webhook(
    payload: PayoutWebhookPayload,
    raw_headers: dict[str, str],
    raw_body: bytes,
    *,
    require_signature: bool = False,
) -> dict[str, Any]:
    """Process Payoneer payout status webhook.

    COMPLETED → deal → PAID; emits payout.completed.
    FAILED    → emits deal.exception; deal remains CLEARED for retry.
    """
    repo = get_repository()

    payout = await repo.get_payout_by_ext_ref(payload.ext_ref)
    if payout is None:
        raise PayoutNotFoundError(payload.ext_ref)

    connector = PayoneerConnector()
    if not await signature_valid(connector, raw_headers, raw_body, require_signature=require_signature):
        raise WebhookVerifyError(f"Payout webhook signature invalid for ext_ref={payload.ext_ref}")

    # Replay protection
    if payload.event_id and payload.event_id in payout.processed_events:
        return {"status": "ok", "payout_id": payout.payout_id, "deal_id": payout.deal_id, "replayed": True}

    # Idempotent
    if payout.status == "COMPLETED" and payload.status == "COMPLETED":
        return {"status": "ok", "payout_id": payout.payout_id, "deal_id": payout.deal_id}

    now = datetime.now(timezone.utc)
    events = list(payout.processed_events) + ([payload.event_id] if payload.event_id else [])

    if payload.status == "COMPLETED":
        await _payout_completed(payout, payload.ext_ref, events)
    elif payload.status == "FAILED":
        updated = payout.model_copy(update={
            "status": "FAILED",
            "updated_at": now,
            "processed_events": events,
        })
        await repo.save_payout(updated)
        await _mark_payout_gate(updated, "FAILED", f"the provider reported the payment as failed: {payload.notes or 'no reason given'}"[:500])
        await _emit(EventTopic.DEAL_EXCEPTION, payout.deal_id, {
            "source": "escrow_guard",
            "payout_id": payout.payout_id,
            "ext_ref": payload.ext_ref,
            "notes": payload.notes,
            "action_required": "retry_payout_or_manual_intervention",
        })
    else:
        # PROCESSING update
        updated = payout.model_copy(update={
            "status": "PROCESSING",
            "updated_at": now,
            "processed_events": events,
        })
        await repo.save_payout(updated)

    logger.info("EscrowGuard: payout %s → %s for deal %s", payout.payout_id, payload.status, payout.deal_id)
    return {"status": "ok", "payout_id": payout.payout_id, "deal_id": payout.deal_id}


# ---------------------------------------------------------------------------
# Target model: neutral, staged-release escrow (Tazapay / Escrow.com)
# ---------------------------------------------------------------------------

def _build_tranches(amount: float, schedule: list[TrancheInput] | None) -> list[TrancheSpec]:
    src = schedule or [
        TrancheInput(tranche_id=t, trigger=trg, pct=pct) for (t, trg, pct) in DEFAULT_TRANCHES
    ]
    # Each tranche rounded to the cent, the last one takes the remainder — rounding every
    # tranche on its own could make them add up to a cent more or less than the principal
    # (1.25 split 50/50 → 0.62 + 0.62), so the escrow could never release exactly what came in.
    # Only for a schedule that is whole (shares add up to 100 %); a broken schedule keeps its
    # raw amounts so the over-release guard in release_tranche still stops it.
    amounts = [round(amount * t.pct, 2) for t in src]
    if amounts and abs(sum(t.pct for t in src) - 1.0) < 1e-6:
        amounts[-1] = round(round(amount, 2) - sum(amounts[:-1]), 2)
    return [
        TrancheSpec(tranche_id=t.tranche_id, trigger=t.trigger, pct=t.pct, amount=a)
        for t, a in zip(src, amounts)
    ]


async def resolve_provider(deal_id: str, requested: str | None = None) -> tuple[str, str]:
    """The escrow provider for a deal and where the choice came from.

    Order: the request → the PI the buyer accepted (``escrow_provider``) → the
    deal (the latest choice: the buyer's e-mail or an operator) → the
    negotiation session → ``ESCROW_DEFAULT_PROVIDER``.
    A provider that is not enabled (``ESCROW_PROVIDERS_ENABLED``) is skipped."""
    from shared.connectors.escrow import default_provider, enabled_providers, resolve_escrow_provider

    enabled = enabled_providers()
    candidates: list[tuple[str | None, str]] = [(requested, "request")]
    try:
        from services.dealmaker.repository import get_repository as _dm_repo  # type: ignore[import]
        pi = await _dm_repo().get_pi_by_deal(deal_id)
        candidates.append((getattr(pi, "escrow_provider", None) if pi else None, "pi"))
    except Exception:  # noqa: BLE001
        pass
    try:
        deal = await _fetch_deal(deal_id)
        candidates.append((getattr(deal, "escrow_provider", None),
                           getattr(deal, "escrow_provider_source", None) or "operator"))
    except Exception:  # noqa: BLE001
        pass
    try:
        from agents.negotiation_agent.repository import get_repository as _neg_repo  # type: ignore[import]
        session = await _neg_repo().get_session_by_deal(deal_id)
        candidates.append((getattr(session, "escrow_provider", None) if session else None, "buyer"))
    except Exception:  # noqa: BLE001
        pass
    for name, source in candidates:
        key = resolve_escrow_provider(name)
        if key and key in enabled:
            return key, source
    if escrow_provider_by_cost():
        cheapest = cheapest_provider(enabled)
        if cheapest:
            return cheapest, "cheapest"
    return default_provider(), "default"


def escrow_provider_by_cost() -> bool:
    """ESCROW_PROVIDER_BY_COST (default off): with no choice by the buyer or staff, take the
    enabled provider with the lowest fee instead of ESCROW_DEFAULT_PROVIDER."""
    return os.getenv("ESCROW_PROVIDER_BY_COST", "false").strip().lower() in ("1", "true", "yes", "on")


def provider_fee_pct(provider: str) -> float | None:
    from shared.connectors.escrow import ESCROW_PROVIDER_CATALOG
    entry = ESCROW_PROVIDER_CATALOG.get(provider) or {}
    env = os.getenv(f"{entry.get('env_prefix', provider.upper())}_FEE_PCT", "").strip()
    try:
        return float(env) if env else (float(entry["fee_pct"]) if entry.get("fee_pct") is not None else None)
    except (TypeError, ValueError):
        return None


def cheapest_provider(enabled: list[str] | set[str]) -> str | None:
    fees = [(provider_fee_pct(p), p) for p in enabled]
    fees = [(f, p) for f, p in fees if f is not None]
    return min(fees)[1] if fees else None


def _buyer_details(deal: Any) -> dict[str, Any]:
    """Name / e-mail / country of the deal's buyer, for the provider's customer record."""
    buyer = next((p for p in getattr(deal, "parties", None) or []
                  if str(getattr(getattr(p, "role", ""), "value", getattr(p, "role", ""))).upper() == "BUYER"), None)
    if buyer is None:
        return {}
    return {
        "name": getattr(buyer, "legal_name", None) or getattr(buyer, "name", None),
        "email": getattr(buyer, "email", None),
        "country": getattr(buyer, "country", None),
        "address": getattr(buyer, "address", None),
    }


def _never_opened(hold: EscrowHoldRecord) -> bool:
    """The provider refused it, or the server stopped before the answer: nothing the buyer can pay into."""
    cut_off = (hold.status == "PENDING" and not hold.ext_ref
               and datetime.now(timezone.utc) - hold.created_at > _PAYOUT_ANSWER_TIME)
    return hold.status == "FAILED" or cut_off


async def create_escrow(req: CreateEscrowRequest) -> EscrowResponse:
    """Open the escrow (see ``_create_escrow``). Two copies of the app never open two for one deal."""
    from shared import leader_lock
    async with leader_lock.one_at_a_time(f"escrow:{req.deal_id}"):
        return await _create_escrow(req)


async def _create_escrow(req: CreateEscrowRequest) -> EscrowResponse:
    """Open a neutral, staged-release escrow with the buyer's chosen provider.

    Pre-condition: deal in ``PI_ACCEPTED`` (opens escrow → ``ESCROW_PENDING``) or
    already ``ESCROW_PENDING``. Idempotent on ``idempotency_key`` and one active
    escrow per deal. The funds sit in the provider's segregated account — PortLess
    never holds the principal (see target spec §1, §5).
    """
    repo = get_repository()

    if req.idempotency_key:
        existing = await repo.get_hold_by_idempotency_key(req.idempotency_key)
        if existing is not None and _never_opened(existing):
            await repo.save_hold(existing.model_copy(update={
                "status": "FAILED", "idempotency_key": f"{req.idempotency_key}#failed-{existing.escrow_id}"}))
        elif existing is not None:
            return EscrowResponse.from_record(existing)

    existing_by_deal = await repo.get_hold_by_deal(req.deal_id)
    if existing_by_deal and not _never_opened(existing_by_deal):
        return EscrowResponse.from_record(existing_by_deal)

    deal = await _fetch_deal(req.deal_id)
    deal_status = deal.status.value if hasattr(deal.status, "value") else str(deal.status)
    if deal_status not in ("PI_ACCEPTED", "ESCROW_PENDING"):
        raise InvalidDealState(req.deal_id, deal_status, "PI_ACCEPTED")

    provider, chosen_by = await resolve_provider(req.deal_id, req.provider)
    now = datetime.now(timezone.utc)
    escrow_id = _new_escrow_id()
    tranches = _build_tranches(req.amount, req.tranche_schedule)

    # PENDING record before the connector call (crash-safe audit trace).
    record = EscrowHoldRecord(
        escrow_id=escrow_id,
        deal_id=req.deal_id,
        provider=provider,
        amount=req.amount,
        currency=req.currency.upper(),
        status="PENDING",
        idempotency_key=req.idempotency_key,
        payment_method=req.payment_method,
        qc_provider=req.qc_provider,
        tranches=tranches,
        fee_pct=await _provider_fee_pct(provider),
        provider_payload={"chosen_by": chosen_by},
        created_at=now,
        updated_at=now,
    )
    await repo.save_hold(record)

    connector = _payment_connector(provider)
    window_days = max(1, -(-int(settings.inspection_window_hours) // 24))
    from shared.orchestration import trade_brief
    escrow_note = trade_brief.note(await trade_brief.brief(req.deal_id), "escrow")
    try:
        result = await connector.book({
            "amount": req.amount,
            "currency": req.currency.upper(),
            "reference": escrow_id,
            "deal_id": req.deal_id,
            "escrow_id": escrow_id,
            "description": escrow_note,
            "note": escrow_note,
            "buyer": _buyer_details(deal),
            "tranches": [{"tranche_id": t.tranche_id, "trigger": t.trigger, "amount": t.amount} for t in tranches],
            "acceptance_window_days": window_days,
        })
    except ConnectorError as exc:
        failed = record.model_copy(update={"status": "FAILED", "updated_at": datetime.now(timezone.utc)})
        await repo.save_hold(failed)
        await _sync_status(req.deal_id)
        raise ConnectorCallError(f"Escrow open failed for deal {req.deal_id}: {exc}") from exc

    items = result.get("tranche_items") or {}
    updated = record.model_copy(update={
        "ext_ref": result.get("ext_ref"),
        "checkout_url": result.get("checkout_url"),
        "tranches": [t.model_copy(update={"provider_item_id": items.get(t.tranche_id)}) for t in tranches],
        "provider_status": result.get("payment_status") or result.get("status"),
        "provider_payload": {**result, "chosen_by": chosen_by},
        "updated_at": datetime.now(timezone.utc),
    })
    await repo.save_hold(updated)
    await provider_connections.note_use(provider)

    if deal_status == "PI_ACCEPTED":
        try:
            await _transition_deal(req.deal_id, "ESCROW_PENDING", f"Escrow opened with {provider}")
        except Exception as exc:
            logger.error("EscrowGuard: ESCROW_PENDING transition failed for deal %s: %s", req.deal_id, exc)
    await _sync_status(req.deal_id)

    logger.info(
        "EscrowGuard: escrow %s opened for deal %s via %s (%s's choice, ext_ref=%s)",
        escrow_id, req.deal_id, provider, chosen_by, updated.ext_ref,
    )
    return EscrowResponse.from_record(updated)


async def release_tranche(escrow_id: str, req: ReleaseTrancheRequest) -> EscrowResponse:
    """Hand one tranche's proof to the escrow provider, which pays it out.

    Pre-condition: escrow ``FUNDED``. Idempotent per tranche. The caller attaches
    the authenticated proof refs (CRF hash, shipping-bill no., BL). With a
    neutral provider the money does not move on PortLess's word: the tranche
    becomes ``SUBMITTED`` and counts as released only when the provider pays it
    out — Tazapay after verifying the documents, Escrow.com after the buyer
    accepts the milestone (``confirm_tranche_release``).

    While a refund, a payout or money back is being decided the stage waits for it (up to
    5 seconds, as those wait for each other), then checks everything again.
    """
    for _ in range(50):
        try:
            return await _release_tranche(escrow_id, req)
        except _MoneyClaimHeld:
            await asyncio.sleep(0.1)
    return await _release_tranche(escrow_id, req)


async def _release_tranche(escrow_id: str, req: ReleaseTrancheRequest) -> EscrowResponse:
    await _assert_platform_running(f"Tranche release from escrow {escrow_id}")
    repo = get_repository()
    hold = await repo.get_hold(escrow_id)
    if hold is None:
        raise HoldNotFoundError(escrow_id)
    if hold.status not in ("FUNDED", "RELEASED"):
        raise InvalidDealState(hold.deal_id, f"escrow={hold.status}", "escrow=FUNDED")
    if hold.disputed:
        raise InvalidDealState(hold.deal_id, "disputed", "not_disputed")

    idx = next((i for i, t in enumerate(hold.tranches) if t.tranche_id == req.tranche_id), None)
    if idx is None:
        raise HoldNotFoundError(f"{escrow_id}:tranche:{req.tranche_id}")
    tranche = hold.tranches[idx]
    if tranche.status in ("RELEASED", "SUBMITTED"):  # idempotent
        return EscrowResponse.from_record(hold)
    await _refuse_if_compliance_blocked(hold.deal_id)

    # A deal in dispute / cancelled / refunded keeps its money where it is.
    deal_status = await _deal_status(hold.deal_id)
    if deal_status in _RELEASE_BLOCKING_DEAL_STATUSES:
        raise InvalidDealState(hold.deal_id, deal_status, "deal not in DISPUTE/CANCELLED/REFUNDED/QC_FAILED")

    # Tranches release in schedule order: QC money never leaves before the PO
    # advance did (a rejected/failed earlier gate must be resolved first).
    earlier_pending = [t.tranche_id for t in hold.tranches[:idx] if t.status == "PENDING"]
    if earlier_pending:
        raise InvalidDealState(
            hold.deal_id,
            f"tranche {tranche.tranche_id} requested while {', '.join(earlier_pending)} still PENDING",
            "earlier tranches released first",
        )

    # Release authority: the final (ACCEPTED-trigger) tranche is NOT releasable by
    # a PortLess proof call — it needs buyer acceptance or an inspection-window
    # lapse (see accept_escrow / check_inspection_windows). This prevents PortLess
    # from self-releasing the last slice.
    if tranche.trigger == "ACCEPTED":
        raise InvalidDealState(
            hold.deal_id, "final tranche (ACCEPTED)", "buyer_accept_or_inspection_window"
        )

    amount = tranche.amount if tranche.amount is not None else round(hold.amount * tranche.pct, 2)

    # Reconciliation guard: never release more than the held principal
    # (money already with the provider for payout counts as gone).
    submitted = sum((t.amount or 0.0) for t in hold.tranches if t.status == "SUBMITTED")
    if round(hold.released_total + submitted + amount + hold.refunded_total, 2) > hold.amount + _FUNDING_TOLERANCE:
        raise InvalidDealState(
            hold.deal_id,
            f"release would over-disburse (released {hold.released_total} + {amount} + refunded {hold.refunded_total})",
            f"<= principal {hold.amount}",
        )

    _refuse_if_money_back_waits(hold, {tranche.tranche_id})

    # Claim the tranche before the provider is asked (DEF-13): two operators, two instances or
    # a retried callback releasing the same tranche at once — only one reaches the provider.
    repo = get_repository()
    token = f"{uuid4().hex[:12]}"
    if not await repo.claim_tranche(escrow_id, tranche.tranche_id, token):
        raise TrancheReleaseInProgress(hold.deal_id, tranche.tranche_id)
    hold = await repo.get_hold(escrow_id) or hold  # carries the claim; the saves below keep it consistent
    deciding = hold.money_claim and hold.money_claim_at and datetime.now(timezone.utc) - hold.money_claim_at <= CLAIM_LIFE
    if deciding or hold.disputed or hold.status not in ("FUNDED", "RELEASED"):  # another decision is running or just ran
        await repo.release_claim(escrow_id, tranche.tranche_id, token)
        if deciding:
            raise _MoneyClaimHeld(hold.deal_id)
        raise InvalidDealState(hold.deal_id, f"escrow={hold.status}, disputed={hold.disputed}", "escrow=FUNDED")
    try:  # what that decision left behind
        _refuse_if_money_back_waits(hold, {tranche.tranche_id})
    except MoneyBackWaits:
        await repo.release_claim(escrow_id, tranche.tranche_id, token)
        raise
    connector = _payment_connector(hold.provider)
    try:
        result = await connector.release({  # type: ignore[union-attr]
            "ext_ref": hold.ext_ref,
            "amount": amount,
            "currency": hold.currency,
            "tranche_id": tranche.tranche_id,
            "trigger": tranche.trigger,
            "item_id": tranche.provider_item_id,
            "proof_refs": req.proof_refs,
            "documents": release_documents(hold, tranche, req.proof_refs),
            "note": await _release_note(hold, tranche),
        })
    except ConnectorError as exc:
        await repo.release_claim(escrow_id, tranche.tranche_id, token)
        raise ConnectorCallError(
            f"Tranche release failed for {escrow_id}/{req.tranche_id}: {exc}"
        ) from exc
    except BaseException:
        await repo.release_claim(escrow_id, tranche.tranche_id, token)
        raise

    if str(result.get("status", "")).upper() == "SUBMITTED":
        updated = await _mark_submitted(hold, [tranche.tranche_id], result, req.proof_refs)
        return EscrowResponse.from_record(updated)
    updated = await _apply_tranche_release(
        hold, tranche.tranche_id, ext_ref=result.get("ext_ref") or result.get("tranche_id"),
        proof_refs=req.proof_refs, source="provider",
    )
    return EscrowResponse.from_record(updated)


def _refuse_if_money_back_waits(hold: EscrowHoldRecord, releasing: set[str]) -> None:
    waiting = round(sum(m.amount for m in hold.money_back
                        if m.status in ("AGREED", "PAYING") or (m.kind == "short_loaded" and m.status == "ASKED")), 2)
    left = sum(t.amount if t.amount is not None else hold.amount * t.pct
               for t in hold.tranches if t.status == "PENDING" and t.tranche_id not in releasing)
    if waiting and left < waiting - _FUNDING_TOLERANCE:
        raise MoneyBackWaits(hold.deal_id, waiting)


async def _release_note(hold: EscrowHoldRecord, tranche: TrancheSpec) -> str:
    from shared.orchestration import trade_brief
    return trade_brief.note(await trade_brief.brief(hold.deal_id), "escrow",
                            extra=f"release {tranche.tranche_id} ({tranche.trigger}, {int(round(tranche.pct * 100))}%)")


async def _payout_note(req: PayoutRequest) -> str:
    from shared.orchestration import trade_brief
    kind = "balance" if req.kind == "supplier_balance" else "payment"
    return trade_brief.note(await trade_brief.brief(req.deal_id), "payout", extra=f"supplier {kind} from escrow")[:500]


def release_documents(hold: EscrowHoldRecord, tranche: TrancheSpec, proof_refs: list[str]) -> list[dict[str, Any]]:
    """The documents a provider gets for a tranche: a link to PortLess's signed
    proof sheet (every proof ref + document hash, readable without a sign-in for
    ``ESCROW_PROOF_LINK_DAYS``) plus any proof that is itself a URL (QC report,
    tracking page). Without ``PORTLESS_PUBLIC_BASE_URL`` only the URL proofs go."""
    from shared.orchestration import escrow_proof
    docs: list[dict[str, Any]] = []
    link = escrow_proof.signed_url(hold.escrow_id, tranche.tranche_id)
    if link:
        docs.append({"url": link, "name": f"{tranche.tranche_id} proof sheet"})
    for ref in proof_refs or []:
        if isinstance(ref, str) and ref.startswith(("https://", "http://")):
            docs.append({"url": ref, "name": ref.rsplit("/", 1)[-1][:80] or "proof"})
    return docs


async def _mark_submitted(hold: EscrowHoldRecord, tranche_ids: list[str], result: dict[str, Any],
                          proof_refs: list[str] | None = None) -> EscrowHoldRecord:
    """The provider has the proof; the money is still in the escrow."""
    repo = get_repository()
    now = datetime.now(timezone.utc)
    new_tranches = []
    for t in hold.tranches:
        if t.tranche_id in tranche_ids and t.status == "PENDING":
            t = t.model_copy(update={
                "status": "SUBMITTED",
                "claim": None,
                "submitted_at": now,
                "proof_refs": proof_refs or t.proof_refs,
                "provider_documents": [d for d in result.get("documents") or [] if d],
                "provider_item_id": result.get("item_id") or t.provider_item_id,
            })
        new_tranches.append(t)
    updated = hold.model_copy(update={"tranches": new_tranches, "updated_at": now})
    await repo.save_hold(updated)
    for tid in tranche_ids:
        t = next(x for x in new_tranches if x.tranche_id == tid)
        await _emit(EventTopic.ESCROW_TRANCHE_SUBMITTED, hold.deal_id, {
            "escrow_id": hold.escrow_id, "tranche_id": tid, "trigger": t.trigger, "amount": t.amount,
            "provider": hold.provider, "currency": hold.currency, "proof_refs": t.proof_refs,
            "provider_documents": t.provider_documents,
        })
    logger.info("EscrowGuard: %s submitted to %s for escrow %s (deal %s) — waiting for its payout",
                ", ".join(tranche_ids), hold.provider, hold.escrow_id, hold.deal_id)
    # The provider may already have paid it out (sandbox auto-confirm, an
    # instant verification): read it once now; the watcher keeps reading.
    try:
        return await poll_provider(hold.escrow_id, source="poll")
    except Exception as exc:  # noqa: BLE001
        logger.info("EscrowGuard: provider read after submit failed for %s: %s", hold.escrow_id, exc)
        return updated


async def _apply_tranche_release(
    hold: EscrowHoldRecord, tranche_id: str, *, ext_ref: str | None, proof_refs: list[str] | None,
    source: str,
) -> EscrowHoldRecord:
    """Book one proof-gated tranche as paid out of the escrow (ledger, window, event, settlement)."""
    repo = get_repository()
    escrow_id = hold.escrow_id
    idx = next(i for i, t in enumerate(hold.tranches) if t.tranche_id == tranche_id)
    tranche = hold.tranches[idx]
    amount = tranche.amount if tranche.amount is not None else round(hold.amount * tranche.pct, 2)
    now = datetime.now(timezone.utc)
    new_tranches = list(hold.tranches)
    new_tranches[idx] = tranche.model_copy(update={
        "status": "RELEASED",
        "claim": None,
        "proof_refs": proof_refs or tranche.proof_refs,
        "ext_ref": ext_ref or tranche.ext_ref,
        "released_at": now,
        "release_source": source,
    })
    released_total = round(sum(t.amount or 0.0 for t in new_tranches if t.status == "RELEASED"), 2)
    all_released = all(t.status == "RELEASED" for t in new_tranches)

    # Open the buyer-acceptance window once the only remaining tranches are the
    # final ACCEPTED-trigger ones (all proof-gated tranches released) AND the
    # trigger is met: legacy "proof" mode opens it here; "delivery" mode only
    # when the goods were already confirmed delivered (otherwise
    # open_inspection_window opens it on the DELIVERED milestone).
    inspection_deadline = hold.inspection_deadline
    remaining_pending = [t for t in new_tranches if t.status == "PENDING"]
    proof_tranches_open = any(t.status != "RELEASED" and t.trigger != "ACCEPTED" for t in new_tranches)
    window_opened = False
    trigger_met = _window_trigger() == "proof" or hold.delivery_confirmed_at is not None
    if (remaining_pending and all(t.trigger == "ACCEPTED" for t in remaining_pending)
            and not proof_tranches_open and inspection_deadline is None and trigger_met):
        inspection_deadline = now + timedelta(hours=settings.inspection_window_hours)
        window_opened = True

    updated = hold.model_copy(update={
        "tranches": new_tranches,
        "released_total": released_total,
        "fees_total": round(hold.fees_total + _fee_on(hold, amount), 2),
        "status": "RELEASED" if all_released else hold.status,
        "released_at": now if all_released else hold.released_at,
        "inspection_deadline": inspection_deadline,
        "inspection_opened_at": now if window_opened else hold.inspection_opened_at,
        "inspection_trigger": ("delivery" if hold.delivery_confirmed_at else "proof") if window_opened else hold.inspection_trigger,
        "updated_at": now,
    })
    await repo.save_hold(updated)

    next_pending = remaining_pending[0] if remaining_pending else None
    await _emit(EventTopic.ESCROW_TRANCHE_RELEASED, hold.deal_id, {
        "escrow_id": escrow_id,
        "tranche_id": tranche.tranche_id,
        "trigger": tranche.trigger,
        "amount": amount,
        "released_total": released_total,
        "fees_total": updated.fees_total,
        "all_released": all_released,
        "next_pending_tranche": next_pending.tranche_id if next_pending else None,
        "next_pending_trigger": next_pending.trigger if next_pending else None,
        "inspection_window_opened": window_opened,
        "inspection_deadline": inspection_deadline.isoformat() if inspection_deadline else None,
        "provider": hold.provider,
        "proof_refs": proof_refs or tranche.proof_refs,
        "currency": hold.currency,
        "release_source": source,
    })
    logger.info(
        "EscrowGuard: released tranche %s (%.2f %s) for deal %s (escrow=%s, total=%.2f, by %s)",
        tranche.tranche_id, amount, hold.currency, hold.deal_id, escrow_id, released_total, source,
    )
    if window_opened and buyer_accepts_at_provider(hold.provider):
        updated = await _submit_final_to_provider(updated, "inspection window opened")
    return await _settle_if_complete(updated, now)


def _undisbursed_or_refuse(hold: EscrowHoldRecord) -> float:
    if hold.status not in ("FUNDED", "RELEASED", "PARTIALLY_FUNDED"):
        raise InvalidDealState(hold.deal_id, f"escrow={hold.status}", "escrow=FUNDED")
    received = (hold.funded_amount if hold.funded_amount is not None else hold.amount) - hold.excess_refunded
    # A stage the provider is paying out right now is not there to give back; under a dispute the
    # provider holds it.
    leaving = 0.0 if hold.disputed else sum((t.amount or 0.0) for t in hold.tranches if t.status == "SUBMITTED")
    undisbursed = round(received - hold.released_total - hold.refunded_total - leaving, 2)
    if undisbursed <= _FUNDING_TOLERANCE:
        raise InvalidDealState(
            hold.deal_id,
            f"nothing left to refund (received {received:.2f}, released {hold.released_total:.2f})",
            "undisbursed > 0",
        )
    return undisbursed


def _excess_or_refuse(hold: EscrowHoldRecord) -> float:
    if not hold.overpaid or hold.overpaid <= _FUNDING_TOLERANCE:
        raise InvalidDealState(hold.deal_id, "no overpayment left to return", "overpaid > 0")
    return round(hold.overpaid, 2)


async def request_refund(escrow_id: str, req: RefundRequest, *, note: str = "") -> dict[str, Any]:
    """Open the REFUND_ESCROW gate for an operator's refund request. Reuses a
    gate that is already waiting. Never auto-approved by a value threshold."""
    hold = await get_repository().get_hold(escrow_id)
    if hold is None:
        raise HoldNotFoundError(escrow_id)
    undisbursed = _excess_or_refuse(hold) if req.excess_only else _undisbursed_or_refuse(hold)

    from services.hitl_approval.schemas import CreateApprovalRequest  # type: ignore[import]
    from services.hitl_approval.service import create_approval, list_approvals  # type: ignore[import]
    from shared.orchestration.autonomy_policy import resolve_gate

    waiting = [a for a in await list_approvals(status="PENDING", deal_id=hold.deal_id)
               if a.action == "REFUND_ESCROW" and not (a.callback_payload or {}).get("money_back_id")]
    if waiting:
        return {"approval_id": waiting[0].approval_id, "status": waiting[0].status,
                "deal_id": hold.deal_id, "escrow_id": escrow_id}
    spec = resolve_gate("REFUND_ESCROW", amount=undisbursed, conditions_ok=False)
    approval = await create_approval(CreateApprovalRequest(
        deal_id=hold.deal_id,
        action="REFUND_ESCROW",
        summary=(f"{req.requested_by or 'An operator'} asks to refund {undisbursed:,.2f} {hold.currency} "
                 f"of escrow {escrow_id} to the buyer. Reason: {req.reason[:300]}" + (f". {note}" if note else "")),
        financial_impact_usd=undisbursed,
        risk_flags=["money_movement", "refund_of_overpayment" if req.excess_only else "refund_requested_by_operator"],
        autonomy_level=spec.level,
        expires_at=spec.expires_at_iso(),
        default_on_timeout=spec.default_on_timeout,
        callback_payload={"deal_id": hold.deal_id, "escrow_id": escrow_id, "reason": req.reason,
                          "requested_by": req.requested_by, "excess_only": req.excess_only},
        idempotency_key=f"refund-request-{escrow_id}-{uuid4().hex[:8]}",
    ))
    return {"approval_id": approval.approval_id, "status": approval.status,
            "deal_id": hold.deal_id, "escrow_id": escrow_id}


async def refund(escrow_id: str, req: RefundRequest) -> EscrowResponse:
    """Refund the **undisbursed** balance to the buyer (dispute / failure path).

    Already-released tranches cannot be clawed back — only ``amount -
    released_total`` is refundable (target spec §6.4).
    """
    await _assert_platform_running(f"Refund of escrow {escrow_id}")
    repo = get_repository()
    hold = await repo.get_hold(escrow_id)
    if hold is None:
        raise HoldNotFoundError(escrow_id)
    if hold.status == "REFUNDED":  # idempotent
        return EscrowResponse.from_record(hold)
    async with _money_claim(hold):
        hold = await repo.get_hold(escrow_id) or hold
        if hold.status == "REFUNDED":  # the other of two refunds asked for at once
            return EscrowResponse.from_record(hold)
        running = [t.tranche_id for t in hold.tranches if t.status == "PENDING" and t.claim and t.claim_at
                   and datetime.now(timezone.utc) - t.claim_at < CLAIM_LIFE]
        if running:
            raise TrancheReleaseInProgress(hold.deal_id, ", ".join(running))
        if any(m.status == "PAYING" for m in hold.money_back):
            raise InvalidDealState(hold.deal_id, "a partial refund was started and not confirmed",
                                   "record how it ended on the deal page")
        if req.excess_only:
            return await _refund_excess(hold, req)
        return await _refund_undisbursed(hold, req)


async def _refund_excess(hold: EscrowHoldRecord, req: RefundRequest) -> EscrowResponse:
    """What the buyer paid above the invoice goes back; the order keeps its money and goes on."""
    excess = _excess_or_refuse(hold)
    try:
        result = await _payment_connector(hold.provider).refund_part({  # type: ignore[union-attr]
            "ext_ref": hold.ext_ref, "amount": excess, "currency": hold.currency, "reason": req.reason})
    except ConnectorError as exc:
        raise ConnectorCallError(f"Refund of the overpayment failed for {hold.escrow_id}: {exc}") from exc
    updated = hold.model_copy(update={
        "overpaid": None, "excess_refunded": round(hold.excess_refunded + excess, 2), "updated_at": datetime.now(timezone.utc),
        "provider_payload": {**hold.provider_payload, "excess_refund": result}})
    await get_repository().save_hold(updated)
    logger.info("EscrowGuard: returned the overpayment of %.2f %s for deal %s", excess, hold.currency, hold.deal_id)
    return EscrowResponse.from_record(updated)


async def _refund_undisbursed(hold: EscrowHoldRecord, req: RefundRequest) -> EscrowResponse:
    repo = get_repository()
    escrow_id = hold.escrow_id
    undisbursed = _undisbursed_or_refuse(hold)
    connector = _payment_connector(hold.provider)
    try:
        result = await connector.refund({  # type: ignore[union-attr]
            "ext_ref": hold.ext_ref,
            "amount": undisbursed,
            "currency": hold.currency,
            "reason": req.reason,
        })
    except ConnectorError as exc:
        raise ConnectorCallError(f"Escrow refund failed for {escrow_id}: {exc}") from exc

    now = datetime.now(timezone.utc)
    updated = hold.model_copy(update={
        "status": "REFUNDED",
        "refunded_total": round(hold.refunded_total + undisbursed, 2),
        "updated_at": now,
        "provider_payload": {**hold.provider_payload, "refund": result},
    })
    await repo.save_hold(updated)
    if updated.money_back:
        from . import money_back
        updated = await money_back.close_open(updated, "the whole escrow went back to the buyer")

    # A refund closes the dispute path: DISPUTE → REFUNDED (terminal). Any other
    # deal status is left alone — the refund is recorded on the hold either way.
    deal = None
    deal_status = ""
    try:
        deal = await _fetch_deal(hold.deal_id)
        deal_status = deal.status.value if hasattr(deal.status, "value") else str(deal.status)
        if deal_status == "DISPUTE":
            await _transition_deal(
                hold.deal_id, "REFUNDED",
                f"Escrow {escrow_id} refunded {undisbursed:.2f} {hold.currency} to buyer",
            )
    except Exception as exc:  # noqa: BLE001 — the refund itself already committed
        logger.error("EscrowGuard: REFUNDED transition failed for deal %s: %s", hold.deal_id, exc)

    # Tell the buyer — except on the unfunded-deal cancellation path (the
    # playbook's own cancellation notice already names the refund).
    if deal is not None and deal_status not in _REFUND_NOTICED_BY_CANCELLATION and undisbursed > 0:
        try:
            from shared.orchestration import notifications
            await notifications.notify_escrow_refunded(deal, escrow_id, undisbursed, hold.currency, req.reason)
        except Exception as exc:  # noqa: BLE001
            logger.error("EscrowGuard: refund notice failed for deal %s: %s", hold.deal_id, exc)
    try:  # undisbursed > 0 here: _undisbursed_or_refuse refused a refund of nothing
        from shared.orchestration.continuations import _issue_document
        await _issue_document(hold.deal_id, "CREDIT_NOTE", suffix=escrow_id,
                              refund_amount=round(undisbursed, 2), refund_reason=req.reason)
    except Exception as exc:  # noqa: BLE001
        logger.error("EscrowGuard: credit note failed for deal %s: %s", hold.deal_id, exc)

    await _emit(EventTopic.DEAL_EXCEPTION, hold.deal_id, {
        "source": "escrow_guard",
        "escrow_id": escrow_id,
        "refunded_amount": undisbursed,
        "reason": req.reason,
        "action_required": "escrow_refunded_to_buyer",
    })
    logger.info(
        "EscrowGuard: refunded %.2f (undisbursed) for deal %s (escrow=%s)",
        undisbursed, hold.deal_id, escrow_id,
    )
    return EscrowResponse.from_record(updated)


# ---------------------------------------------------------------------------
# Inspection window trigger (delivery) + dispute clearing
# ---------------------------------------------------------------------------

def _window_trigger() -> str:
    raw = (getattr(settings, "inspection_window_trigger", "delivery") or "delivery").strip().lower()
    return "proof" if raw == "proof" else "delivery"


def _final_amount(hold: EscrowHoldRecord) -> float:
    return round(sum(
        (t.amount if t.amount is not None else hold.amount * t.pct)
        for t in hold.tranches if t.trigger == "ACCEPTED" and t.status == "PENDING"
    ), 2)


async def open_inspection_window(
    escrow_id: str, *, reason: str = "delivery confirmed", trigger: str = "delivery",
    now: datetime | None = None,
) -> EscrowResponse:
    """The goods reached the buyer: start the acceptance window for the final
    tranche(s). Idempotent. If a proof-gated tranche is still PENDING the
    delivery is recorded and the window opens when that tranche releases
    (``release_tranche``)."""
    repo = get_repository()
    hold = await repo.get_hold(escrow_id)
    if hold is None:
        raise HoldNotFoundError(escrow_id)
    now = now or datetime.now(timezone.utc)
    if hold.inspection_deadline is not None:
        return EscrowResponse.from_record(hold)
    if hold.status not in ("FUNDED", "RELEASED"):
        raise InvalidDealState(hold.deal_id, f"escrow={hold.status}", "escrow=FUNDED")
    pending_final = [t for t in hold.tranches if t.trigger == "ACCEPTED" and t.status == "PENDING"]
    if not pending_final:
        return EscrowResponse.from_record(hold)  # nothing left to accept

    earlier_pending = [t.tranche_id for t in hold.tranches if t.trigger != "ACCEPTED" and t.status != "RELEASED"]
    if earlier_pending:
        updated = hold.model_copy(update={
            "delivery_confirmed_at": hold.delivery_confirmed_at or now, "updated_at": now,
        })
        await repo.save_hold(updated)
        logger.info(
            "EscrowGuard: delivery recorded for %s (deal %s) — window opens once %s release(s)",
            escrow_id, hold.deal_id, ", ".join(earlier_pending),
        )
        return EscrowResponse.from_record(updated)

    deadline = now + timedelta(hours=settings.inspection_window_hours)
    updated = hold.model_copy(update={
        "delivery_confirmed_at": hold.delivery_confirmed_at or (now if trigger == "delivery" else None),
        "inspection_deadline": deadline,
        "inspection_opened_at": now,
        "inspection_trigger": trigger,
        "updated_at": now,
    })
    await repo.save_hold(updated)
    await _emit(EventTopic.ESCROW_INSPECTION_OPENED, hold.deal_id, {
        "escrow_id": escrow_id,
        "trigger": trigger,
        "reason": reason,
        "deadline": deadline.isoformat(),
        "final_amount": _final_amount(hold),
        "currency": hold.currency,
        "provider": hold.provider,
    })
    logger.info("EscrowGuard: inspection window opened for %s (deal %s, %s) until %s",
                escrow_id, hold.deal_id, trigger, deadline.isoformat())
    if buyer_accepts_at_provider(hold.provider):
        updated = await _submit_final_to_provider(updated, reason)
    return EscrowResponse.from_record(updated)


async def clear_dispute(escrow_id: str, *, reason: str = "resolved") -> EscrowResponse:
    """Operator / playbook lifts a buyer dispute (e.g. a re-inspection was agreed)."""
    repo = get_repository()
    hold = await repo.get_hold(escrow_id)
    if hold is None:
        raise HoldNotFoundError(escrow_id)
    if not hold.disputed:
        return EscrowResponse.from_record(hold)
    now = datetime.now(timezone.utc)
    updated = hold.model_copy(update={
        "disputed": False, "updated_at": now,
        "provider_payload": {**hold.provider_payload, "dispute_cleared": {"at": now.isoformat(), "reason": reason}},
    })
    await repo.save_hold(updated)
    if updated.money_back:
        from . import money_back
        updated = await money_back.close_open(updated, f"the dispute was closed: {reason}"[:200])
    logger.info("EscrowGuard: dispute cleared on %s (deal %s): %s", escrow_id, hold.deal_id, reason)
    return EscrowResponse.from_record(updated)


# ---------------------------------------------------------------------------
# Final-tranche release authority: buyer acceptance + inspection window
# ---------------------------------------------------------------------------

async def _release_final_tranches(hold: EscrowHoldRecord, note: str) -> tuple[list[TrancheSpec], float, bool]:
    """Ask the provider to pay out every PENDING ``ACCEPTED``-trigger tranche.
    Returns (new_tranches, released_total, all_released). A provider that pays
    out only after its own check answers SUBMITTED — those tranches are left
    ``SUBMITTED`` and confirmed later (``confirm_tranche_release``). Raises
    ConnectorCallError on provider failure."""
    _refuse_if_money_back_waits(hold, {t.tranche_id for t in hold.tranches if t.trigger == "ACCEPTED"})
    connector = _payment_connector(hold.provider)
    now = datetime.now(timezone.utc)
    new_tranches = list(hold.tranches)
    for i, t in enumerate(new_tranches):
        if t.trigger == "ACCEPTED" and t.status == "PENDING":
            amount = t.amount if t.amount is not None else round(hold.amount * t.pct, 2)
            # The buyer's acceptance and the lapsed window can meet here: one of them asks the provider.
            token = uuid4().hex[:12]
            if not await get_repository().claim_tranche(hold.escrow_id, t.tranche_id, token):
                raise TrancheReleaseInProgress(hold.deal_id, t.tranche_id)
            try:
                result = await connector.release({  # type: ignore[union-attr]
                    "ext_ref": hold.ext_ref,
                    "amount": amount,
                    "currency": hold.currency,
                    "tranche_id": t.tranche_id,
                    "trigger": t.trigger,
                    "item_id": t.provider_item_id,
                    "proof_refs": t.proof_refs,
                    "documents": release_documents(hold, t, t.proof_refs),
                    "note": note,
                })
            except ConnectorError as exc:
                await get_repository().release_claim(hold.escrow_id, t.tranche_id, token)
                raise ConnectorCallError(
                    f"Final release failed for {hold.escrow_id}/{t.tranche_id}: {exc}"
                ) from exc
            if str(result.get("status", "")).upper() == "SUBMITTED":
                new_tranches[i] = t.model_copy(update={
                    "status": "SUBMITTED", "submitted_at": now,
                    "provider_documents": [d for d in result.get("documents") or [] if d],
                })
                continue
            new_tranches[i] = t.model_copy(update={
                "status": "RELEASED",
                "ext_ref": result.get("ext_ref") or result.get("tranche_id"),
                "released_at": now,
                "release_source": "provider",
            })
    released_total = round(sum((t.amount or 0.0) for t in new_tranches if t.status == "RELEASED"), 2)
    all_released = all(t.status == "RELEASED" for t in new_tranches)
    return new_tranches, released_total, all_released


async def _submit_final_to_provider(hold: EscrowHoldRecord, reason: str) -> EscrowHoldRecord:
    """Escrow.com: deliver the final milestone as soon as the acceptance window
    opens, so the buyer accepts (or its inspection period lapses) on Escrow.com
    itself. Never raises; a failure is retried by acceptance / the window watcher."""
    if not any(t.trigger == "ACCEPTED" and t.status == "PENDING" for t in hold.tranches):
        return hold
    try:
        new_tranches, released_total, _ = await _release_final_tranches(
            hold, f"Goods delivered — buyer to accept on {hold.provider} ({reason})")
    except (ConnectorCallError, TrancheReleaseInProgress, MoneyBackWaits) as exc:
        logger.warning("EscrowGuard: final milestone not delivered to %s for %s: %s", hold.provider, hold.escrow_id, exc)
        return hold
    if released_total > hold.released_total + _FUNDING_TOLERANCE:
        # The provider paid at once — book it through the normal acceptance path.
        return await _apply_final_release(hold, [t.tranche_id for t in hold.tranches if t.trigger == "ACCEPTED"
                                                 and t.status == "PENDING"], event="provider_accepted",
                                          source="provider", accepted_by=None)
    submitted = [t.tranche_id for t in new_tranches if t.status == "SUBMITTED"
                 and next(o for o in hold.tranches if o.tranche_id == t.tranche_id).status == "PENDING"]
    if not submitted:
        return hold
    updated = hold.model_copy(update={"tranches": new_tranches, "updated_at": datetime.now(timezone.utc)})
    await get_repository().save_hold(updated)
    for tid in submitted:
        t = next(x for x in new_tranches if x.tranche_id == tid)
        await _emit(EventTopic.ESCROW_TRANCHE_SUBMITTED, hold.deal_id, {
            "escrow_id": hold.escrow_id, "tranche_id": tid, "trigger": t.trigger, "amount": t.amount,
            "provider": hold.provider, "currency": hold.currency, "reason": reason,
        })
    return updated


async def _apply_final_release(
    hold: EscrowHoldRecord, tranche_ids: list[str], *, event: str, source: str,
    accepted_by: str | None = None, now: datetime | None = None,
) -> EscrowHoldRecord:
    """Book the final ``ACCEPTED``-trigger tranche(s) as paid out of the escrow."""
    now = now or datetime.now(timezone.utc)
    new_tranches = [
        t.model_copy(update={"status": "RELEASED", "released_at": now, "release_source": source})
        if t.tranche_id in tranche_ids and t.status != "RELEASED" else t
        for t in hold.tranches
    ]
    released_total = round(sum((t.amount or 0.0) for t in new_tranches if t.status == "RELEASED"), 2)
    all_released = all(t.status == "RELEASED" for t in new_tranches)
    final_amount = round(released_total - hold.released_total, 2)
    updated = hold.model_copy(update={
        "tranches": new_tranches,
        "released_total": released_total,
        "fees_total": round(hold.fees_total + _fee_on(hold, final_amount), 2),
        "status": "RELEASED" if all_released else hold.status,
        "released_at": now if all_released else hold.released_at,
        "buyer_accepted_at": hold.buyer_accepted_at or now,
        "updated_at": now,
    })
    await get_repository().save_hold(updated)
    payload = {
        "escrow_id": hold.escrow_id,
        "tranche_id": "FINAL",
        "trigger": "ACCEPTED",
        "event": event,
        "amount": final_amount,
        "released_total": released_total,
        "fees_total": updated.fees_total,
        "all_released": all_released,
        "provider": hold.provider,
        "currency": hold.currency,
        "release_source": source,
    }
    if event == "buyer_accepted" or accepted_by is not None:
        payload["accepted_by"] = accepted_by
    await _emit(EventTopic.ESCROW_TRANCHE_RELEASED, hold.deal_id, payload)
    logger.info("EscrowGuard: final tranche of escrow %s (deal %s) paid out (%s); released_total=%.2f",
                hold.escrow_id, hold.deal_id, event, released_total)
    return await _settle_if_complete(updated, now)


async def accept_escrow(escrow_id: str, req: AcceptEscrowRequest) -> EscrowResponse:
    """Buyer acceptance → releases the final ``ACCEPTED``-trigger tranche(s).

    This is the authority for the last slice — PortLess cannot release it via
    ``release_tranche``. Escrow must be FUNDED and not under dispute. Idempotent
    once accepted. With Tazapay the acceptance goes to Tazapay as the delivery
    document; with Escrow.com the buyer accepts on Escrow.com itself (a partner
    cannot accept for the buyer), so this only records what the buyer told us.
    """
    await _assert_platform_running(f"Acceptance release from escrow {escrow_id}")
    repo = get_repository()
    hold = await repo.get_hold(escrow_id)
    if hold is None:
        raise HoldNotFoundError(escrow_id)
    if hold.disputed:
        raise InvalidDealState(hold.deal_id, "disputed", "not_disputed")
    if hold.status not in ("FUNDED", "RELEASED"):
        raise InvalidDealState(hold.deal_id, f"escrow={hold.status}", "escrow=FUNDED")

    pending_final = [t for t in hold.tranches if t.trigger == "ACCEPTED" and t.status == "PENDING"]
    if not pending_final and hold.buyer_accepted_at is not None:  # idempotent
        return EscrowResponse.from_record(hold)
    await _refuse_if_compliance_blocked(hold.deal_id)

    now = datetime.now(timezone.utc)
    if not pending_final and any(t.trigger == "ACCEPTED" and t.status == "SUBMITTED" for t in hold.tranches):
        # Already with the provider (Escrow.com milestone delivered): record it, read the provider.
        noted = hold.model_copy(update={"buyer_accepted_at": now, "updated_at": now})
        await repo.save_hold(noted)
        return EscrowResponse.from_record(await poll_provider(escrow_id, source="poll"))

    new_tranches, released_total, all_released = await _release_final_tranches(
        hold, f"Buyer acceptance ({req.accepted_by or 'buyer'}) for deal {hold.deal_id}"
    )
    final_amount = round(released_total - hold.released_total, 2)
    if final_amount <= _FUNDING_TOLERANCE and any(t.status == "SUBMITTED" for t in new_tranches):
        submitted = hold.model_copy(update={"tranches": new_tranches, "buyer_accepted_at": now, "updated_at": now})
        await repo.save_hold(submitted)
        for t in new_tranches:
            if t.trigger == "ACCEPTED" and t.status == "SUBMITTED":
                await _emit(EventTopic.ESCROW_TRANCHE_SUBMITTED, hold.deal_id, {
                    "escrow_id": escrow_id, "tranche_id": t.tranche_id, "trigger": t.trigger, "amount": t.amount,
                    "provider": hold.provider, "currency": hold.currency, "accepted_by": req.accepted_by,
                })
        return EscrowResponse.from_record(await poll_provider(escrow_id, source="poll"))

    updated = await _apply_final_release(
        hold, [t.tranche_id for t in pending_final], event="buyer_accepted", source="provider",
        accepted_by=req.accepted_by, now=now,
    )
    logger.info("EscrowGuard: buyer accepted escrow %s (deal %s); released_total=%.2f",
                escrow_id, hold.deal_id, updated.released_total)
    return EscrowResponse.from_record(updated)


def not_delivered_flags(hold: EscrowHoldRecord) -> list[str]:
    """The buyer accepts goods nobody has reported as delivered: a person looks before the last money goes."""
    return [] if hold.inspection_deadline is not None else ["not_delivered"]


async def request_buyer_acceptance(escrow_id: str, req: AcceptEscrowRequest, *,
                                   by_buyer: bool = False) -> dict[str, Any]:
    """Open the CONFIRM_BUYER_ACCEPTANCE gate for an acceptance an operator is relaying (phone), or
    the buyer gave on its private page (``by_buyer``). Reuses a gate that is already waiting."""
    hold = await get_repository().get_hold(escrow_id)
    if hold is None:
        raise HoldNotFoundError(escrow_id)
    if hold.disputed:
        raise InvalidDealState(hold.deal_id, "disputed", "not_disputed")
    if hold.status not in ("FUNDED", "RELEASED"):
        raise InvalidDealState(hold.deal_id, f"escrow={hold.status}", "escrow=FUNDED")
    final = [t for t in hold.tranches if t.trigger == "ACCEPTED" and t.status == "PENDING"]
    if not final:
        raise InvalidDealState(hold.deal_id, "no pending final tranche", "final tranche pending")

    from services.hitl_approval.schemas import CreateApprovalRequest  # type: ignore[import]
    from services.hitl_approval.service import create_approval, list_approvals  # type: ignore[import]
    from shared.orchestration.autonomy_policy import resolve_gate

    waiting = [a for a in await list_approvals(status="PENDING", deal_id=hold.deal_id)
               if a.action == "CONFIRM_BUYER_ACCEPTANCE"]
    if waiting:
        return {"approval_id": waiting[0].approval_id, "status": waiting[0].status,
                "deal_id": hold.deal_id, "escrow_id": escrow_id}
    amount = round(sum((t.amount or 0.0) for t in final), 2)
    early = not_delivered_flags(hold)
    spec = resolve_gate("CONFIRM_BUYER_ACCEPTANCE", amount=amount, conditions_ok=not early)
    approval = await create_approval(CreateApprovalRequest(
        deal_id=hold.deal_id,
        action="CONFIRM_BUYER_ACCEPTANCE",
        summary=((f"The buyer accepted the goods on its private page ({req.accepted_by}) — release the final "
                  if by_buyer else
                  f"{req.accepted_by or 'An operator'} reports the buyer accepted the goods — release the final ")
                 +
                 f"tranche {amount:,.2f} {hold.currency} of escrow {escrow_id}."
                 + (f" Note: {req.notes[:200]}" if req.notes else "")),
        financial_impact_usd=amount,
        risk_flags=["money_movement", "buyer_acceptance_detected" if by_buyer else "buyer_acceptance_relayed_by_operator", *early],
        autonomy_level="L0" if early else spec.level,
        expires_at=spec.expires_at_iso(),
        default_on_timeout=spec.default_on_timeout,
        callback_payload={"deal_id": hold.deal_id, "escrow_id": escrow_id,
                          "accepted_by": req.accepted_by, "notes": req.notes},
        idempotency_key=f"buyer-accept-relay-{escrow_id}-{uuid4().hex[:8]}",
    ))
    return {"approval_id": approval.approval_id, "status": approval.status,
            "deal_id": hold.deal_id, "escrow_id": escrow_id}


async def dispute_escrow(escrow_id: str, req: DisputeEscrowRequest, *, category: str | None = None,
                         announce: bool = True) -> EscrowResponse:
    """Buyer raises a dispute within the window — blocks any auto/manual release.

    Resolution then proceeds via ``refund`` (undisbursed → buyer) or, once
    resolved in PortLess's favour, ``accept_escrow`` after the flag is cleared.
    ``announce=False``: the money is held, but nobody is called (a claim PortLess handles itself).
    """
    repo = get_repository()
    hold = await repo.get_hold(escrow_id)
    if hold is None:
        raise HoldNotFoundError(escrow_id)
    if hold.status not in ("FUNDED", "RELEASED"):
        raise InvalidDealState(hold.deal_id, f"escrow={hold.status}", "escrow=FUNDED")

    now = datetime.now(timezone.utc)
    updated = hold.model_copy(update={"disputed": True, "disputed_at": now, "updated_at": now})
    await repo.save_hold(updated)
    if not announce:
        await _sync_status(hold.deal_id)
        return EscrowResponse.from_record(updated)

    await _emit(EventTopic.DEAL_EXCEPTION, hold.deal_id, {
        "source": "escrow_guard",
        "escrow_id": escrow_id,
        "reason": req.reason,
        "raised_by": req.raised_by,
        **({"category": category} if category else {}),
        "action_required": "resolve_dispute_then_refund_or_release",
    })
    logger.info("EscrowGuard: dispute raised on escrow %s (deal %s): %s",
                escrow_id, hold.deal_id, req.reason)
    return EscrowResponse.from_record(updated)


async def check_inspection_windows(now: datetime | None = None) -> int:
    """Auto-release final tranches whose inspection window has lapsed with no
    dispute (silence = consent). Returns the number of escrows auto-released.
    Safe to call repeatedly (idempotent per escrow)."""
    from shared.orchestration import kill_switch
    if await kill_switch.is_paused():
        return 0
    repo = get_repository()
    now = now or datetime.now(timezone.utc)
    released = 0
    for hold in await repo.list_holds():
        if hold.status != "FUNDED" or hold.disputed or not hold.inspection_deadline:
            continue
        deadline = hold.inspection_deadline
        if deadline.tzinfo is None:
            deadline = deadline.replace(tzinfo=timezone.utc)
        if deadline > now:
            continue
        if not any(t.trigger == "ACCEPTED" and t.status == "PENDING" for t in hold.tranches):
            continue
        try:
            await _refuse_if_compliance_blocked(hold.deal_id)
        except InvalidDealState as exc:  # retried on the next tick
            logger.warning("EscrowGuard: window auto-release held for %s: %s", hold.escrow_id, exc)
            continue
        try:
            new_tranches, released_total, all_released = await _release_final_tranches(
                hold, f"Auto-release: inspection window lapsed for deal {hold.deal_id}"
            )
        except (ConnectorCallError, TrancheReleaseInProgress, MoneyBackWaits) as exc:
            logger.warning("EscrowGuard: window auto-release failed for %s: %s", hold.escrow_id, exc)
            continue
        final_amount = round(released_total - hold.released_total, 2)
        if final_amount <= _FUNDING_TOLERANCE and any(t.status == "SUBMITTED" for t in new_tranches):
            # The provider pays out after its own check — record and wait for it.
            await repo.save_hold(hold.model_copy(update={"tranches": new_tranches, "updated_at": now}))
            await _emit(EventTopic.ESCROW_TRANCHE_SUBMITTED, hold.deal_id, {
                "escrow_id": hold.escrow_id, "tranche_id": "FINAL", "trigger": "ACCEPTED",
                "event": "window_lapsed", "provider": hold.provider, "currency": hold.currency,
            })
            continue
        await _apply_final_release(
            hold, [t.tranche_id for t in hold.tranches if t.trigger == "ACCEPTED" and t.status == "PENDING"],
            event="auto_release_window_lapsed", source="provider", now=now,
        )
        logger.info("EscrowGuard: auto-released final tranche for %s (deal %s) — window lapsed",
                    hold.escrow_id, hold.deal_id)
        released += 1
    return released


async def watch_once() -> dict[str, Any]:
    """One pass: lapsed acceptance windows, what the providers did, the books, the daily comparison."""
    from shared.orchestration import provider_reconciliation

    from . import failed_goods, money_back
    return {
        "claims": await money_back.sweep(),
        "choices": await failed_goods.sweep(),
        "windows": await check_inspection_windows(),
        "polled": await poll_open_escrows(),
        "unreconciled": await check_reconciliation(),
        "daily": bool(await provider_reconciliation.due_daily()),
    }


async def run_inspection_watcher() -> None:
    """Background loop: each tick (a) auto-releases final tranches whose inspection
    window lapsed, and (b) sweeps every hold for ledger-reconciliation breaches.

    Started from the service lifespan; cancelled on shutdown.
    """
    interval = settings.inspection_watcher_interval_seconds
    logger.info("EscrowGuard: escrow watcher started (every %ss)", interval)
    while True:
        try:
            await asyncio.sleep(interval)
            from shared import leader_lock
            if not await leader_lock.acquire("escrow_watcher", ttl_seconds=interval * 3):
                continue  # another instance runs the auto-release and reconciliation
            await watch_once()
            from shared import heartbeat
            await heartbeat.beat("escrow_watcher", interval)
        except asyncio.CancelledError:
            logger.info("EscrowGuard: escrow watcher stopped")
            break
        except Exception as exc:  # never let the watcher die on a transient error
            logger.warning("EscrowGuard: watcher tick failed: %s", exc)


# ---------------------------------------------------------------------------
# Read helpers
# ---------------------------------------------------------------------------

async def get_hold(escrow_id: str) -> EscrowResponse:
    repo = get_repository()
    hold = await repo.get_hold(escrow_id)
    if hold is None:
        raise HoldNotFoundError(escrow_id)
    return EscrowResponse.from_record(hold)


async def get_hold_by_deal(deal_id: str) -> EscrowResponse:
    repo = get_repository()
    hold = await repo.get_hold_by_deal(deal_id)
    if hold is None:
        raise HoldNotFoundError(f"deal:{deal_id}")
    return EscrowResponse.from_record(hold)


async def get_payout(payout_id: str) -> PayoutResponse:
    repo = get_repository()
    payout = await repo.get_payout(payout_id)
    if payout is None:
        raise PayoutNotFoundError(payout_id)
    return PayoutResponse.from_record(payout)


async def get_deal_summary(deal_id: str) -> DealEscrowSummary:
    repo = get_repository()
    hold = await repo.get_hold_by_deal(deal_id)
    payouts = await repo.list_payouts_by_deal(deal_id)
    return DealEscrowSummary(
        deal_id=deal_id,
        hold=EscrowResponse.from_record(hold) if hold else None,
        payouts=[PayoutResponse.from_record(p) for p in payouts],
    )


def _ledger_issues(hold: EscrowHoldRecord) -> tuple[float, list[str]]:
    """Return (outstanding, issues) for a hold's money ledger. ``issues`` is empty
    when the hold reconciles. Shared by ``get_deal_ledger`` and the sweep."""
    outstanding = round(hold.amount - hold.released_total - hold.refunded_total, 2)
    issues: list[str] = []
    if hold.released_total + hold.refunded_total > hold.amount + _FUNDING_TOLERANCE:
        issues.append(
            f"over-disbursed: released {hold.released_total} + refunded {hold.refunded_total} "
            f"> principal {hold.amount}"
        )
    if outstanding < -_FUNDING_TOLERANCE:
        issues.append(f"negative outstanding balance: {outstanding}")
    if hold.funded_amount is not None and abs(hold.funded_amount - getattr(hold, "excess_refunded", 0.0) - hold.amount) > _FUNDING_TOLERANCE:
        issues.append(f"funded {hold.funded_amount} != principal {hold.amount}")
    tranche_sum = round(sum((t.amount or 0.0) for t in hold.tranches if t.status == "RELEASED"), 2)
    if abs(tranche_sum - hold.released_total) > _FUNDING_TOLERANCE:
        issues.append(f"released tranche sum {tranche_sum} != released_total {hold.released_total}")
    if hold.fees_total < -_FUNDING_TOLERANCE or hold.fees_total > hold.released_total + _FUNDING_TOLERANCE:
        issues.append(f"fees_total {hold.fees_total} inconsistent with released_total {hold.released_total}")
    return outstanding, issues


def _payout_issues(hold: EscrowHoldRecord, payouts: list[PayoutRecord]) -> list[str]:
    """Supplier payouts may never exceed what PortLess received from the escrow."""
    completed, pending = _payout_totals(payouts)
    received = _net_received(hold)
    if completed + pending > received + _FUNDING_TOLERANCE:
        return [f"payouts {completed + pending:.2f} exceed net funds received from escrow {received:.2f}"]
    return []


async def _fx_gain_loss(deal_id: str, payouts: list[Any]) -> float:
    """Exchange gain (+) / loss (−) of the completed payouts against the PO rate (review board
    B-22): the journal already posts it; the realised margin and everything that learns from
    it (deal board, accuracy) include it too. 0 without both rates. Never raises."""
    try:
        from shared.orchestration import fx_book
        return float((await fx_book.summary(deal_id, payouts=payouts))["gain_loss_usd"])
    except Exception as exc:  # noqa: BLE001
        logger.debug("EscrowGuard: FX of %s unavailable: %s", deal_id, exc)
        return 0.0


async def _interest_income(deal_id: str) -> float:
    """Interest on escrow funds that is PortLess's own (escrow_interest.py). 0 when none. Never raises."""
    try:
        from shared.orchestration import escrow_interest
        return await escrow_interest.income(deal_id)
    except Exception as exc:  # noqa: BLE001
        logger.debug("EscrowGuard: interest of %s unavailable: %s", deal_id, exc)
        return 0.0


async def _patch_deal_realized_margin(deal_id: str) -> None:
    """Write realized_margin_usd onto the deal when a supplier payout completes.

    Realized margin = what the buyer funded into escrow − everything paid out
    to the supplier. Fills the Deal Board's "Realized Margin" metric card,
    which otherwise stays empty even on PAID deals. Best-effort: a failure
    here must never affect the payout webhook's own processing."""
    try:
        repo = get_repository()
        hold = await repo.get_hold_by_deal(deal_id)
        if hold is None:
            return
        payouts = await repo.list_payouts_by_deal(deal_id)
        payouts_total, _ = _payout_totals(payouts)
        # Realised margin = cash actually received from the escrow (released
        # tranches net of provider fees; the funded principal for a legacy
        # Stripe hold) minus everything paid to the supplier, minus PortLess's
        # own costs (freight, inspection, insurance, customs, documents).
        costs, _basis = await _portless_costs(deal_id, hold.amount, fees_estimated=hold.fees_total)
        fx = await _fx_gain_loss(deal_id, payouts)
        interest = await _interest_income(deal_id)
        realized = round(_net_received(hold) - payouts_total - sum(costs.values()) + fx + interest, 2)
        # As a % of what the buyer pays (the escrow principal = the PI total).
        sold = hold.amount - sum(m.amount for m in hold.money_back if m.status == "PAID")
        pct = round(realized / sold * 100.0, 2) if sold > 0 else None

        from services.deals.schemas import UpdateFinancialsRequest  # type: ignore[import]
        from services.deals.service import update_financials  # type: ignore[import]

        await update_financials(deal_id, UpdateFinancialsRequest(realized_margin_usd=realized, realized_margin_pct=pct))
        logger.info("EscrowGuard: realized_margin_usd=%.2f patched onto deal %s", realized, deal_id)
        await _check_closed_margin(deal_id, hold, payouts, realized, pct, costs)
    except Exception as exc:
        logger.warning(
            "EscrowGuard: could not patch realized margin for deal %s: %s", deal_id, exc
        )


_margin_alerted: set[str] = set()
"""Deals whose below-floor realised margin was already reported by this process."""


async def _check_closed_margin(deal_id: str, hold: EscrowHoldRecord, payouts: list[PayoutRecord],
                               realized: float, pct: float | None, costs: dict[str, float]) -> bool:
    """A closed deal (every tranche released and the supplier paid in full) whose
    realised margin is below the deal's margin floor raises ``deal.exception``
    (category MARGIN_BREACH) once, with the estimate beside it so the operator
    sees where the money went. Mid-deal figures are never judged: before the
    last tranche the received cash is still incomplete. Returns True when raised."""
    if deal_id in _margin_alerted or pct is None:
        return False
    if not hold.tranches or not all(t.status == "RELEASED" for t in hold.tranches):
        return False
    owed = next((p.total_owed for p in payouts if p.total_owed is not None), None)
    owed = await _owed_now(deal_id, owed)
    completed, _pending = _payout_totals(payouts)
    if owed is None or completed < owed - _FUNDING_TOLERANCE:
        return False
    floor, est_pct, est_usd = None, None, None
    try:
        from services.deals.service import get_deal  # type: ignore[import]
        deal = await get_deal(deal_id)
        floor = getattr(deal, "margin_floor_pct", None)
        est_pct, est_usd = getattr(deal, "est_margin_pct", None), getattr(deal, "est_margin_usd", None)
    except Exception as exc:  # noqa: BLE001
        logger.debug("EscrowGuard: deal lookup for the margin check failed for %s: %s", deal_id, exc)
    if floor is None:
        from shared.orchestration import landed_cost
        floor = landed_cost.default_margin_floor_pct()
    if pct >= float(floor):
        return False
    _margin_alerted.add(deal_id)
    await _emit(EventTopic.DEAL_EXCEPTION, deal_id, {
        "source": "escrow_guard",
        "stage": "PAID:margin_below_floor",
        "category": "MARGIN_BREACH",
        "error": (f"realised margin {pct:.2f}% (USD {realized:,.2f}) on the closed deal is below the "
                  f"margin floor {float(floor):.2f}%"
                  + (f"; estimated {est_pct:.2f}%" if est_pct is not None else "")),
        "action_required": "review_costs_and_pricing",
        "realized_margin_usd": realized,
        "realized_margin_pct": pct,
        "margin_floor_pct": float(floor),
        "est_margin_pct": est_pct,
        "est_margin_usd": est_usd,
        "net_received": _net_received(hold),
        "supplier_paid": completed,
        "portless_costs": costs,
    })
    logger.warning("EscrowGuard: deal %s closed at %.2f%% margin, below the %.2f%% floor", deal_id, pct, float(floor))
    return True


# Cost lines that become real when a provider order exists for the deal.
_COSTS_BY_ORDER = {
    "QC": ("inspection",),
    "FREIGHT": ("ocean_freight", "marine_insurance"),
    "CHA": ("customs_agent", "export_documents"),
}
# The fee the provider order itself reports, when it does (else the cost sheet's estimate).
_ORDER_FEE_KEYS = {"inspection": ("fee_usd", "total_usd"), "ocean_freight": ("total_freight_usd", "total_usd", "amount_usd"),
                   "customs_agent": ("fee_usd", "total_usd")}


async def _portless_costs(deal_id: str, principal: float, *, fees_estimated: float = 0.0) -> tuple[dict[str, float], dict[str, str]]:
    """PortLess's own costs for the deal so far: each cost-sheet line once its
    provider order exists, at the order's reported fee or the sheet's estimate.
    The escrow fee is excluded (already in ``fees_total``) and so is the
    contingency (a pricing buffer, not a cost). Fees recorded from statements count
    whether or not the deal has a cost sheet. Never raises."""
    costs, basis = await _order_costs(deal_id, principal)
    await _recorded_fees(deal_id, fees_estimated, costs, basis)
    return costs, basis


async def _insurance_premium(deal_id: str) -> float | None:
    """What the insurer really charged, once known. An unreadable deal keeps the estimate and every other cost."""
    try:
        from services.deals.repository import get_repository as _deals_repo  # type: ignore[import]
        declared = (getattr(await _deals_repo().get(deal_id), "insurance", None) or {}).get("declaration") or {}
        return None if declared.get("premium_usd") is None else float(declared["premium_usd"])
    except Exception as exc:  # noqa: BLE001
        logger.warning("Insurance premium of %s could not be read, the estimate stays: %s", deal_id, exc)
        return None


async def _order_costs(deal_id: str, principal: float) -> tuple[dict[str, float], dict[str, str]]:
    costs: dict[str, float] = {}
    basis: dict[str, str] = {}
    try:
        from agents.negotiation_agent.repository import get_repository as _neg_repo  # type: ignore[import]
        session = await _neg_repo().get_session_by_deal(deal_id)
        sheet = getattr(session, "cost_sheet", None) if session is not None else None
        if not sheet:
            return costs, basis
        qty = float(getattr(session, "quantity_mt", None) or sheet.get("quantity_mt") or 0.0)
        if qty <= 0:
            return costs, basis
        from shared.orchestration import trade_costs
        per_line = trade_costs.cost_usd(sheet, principal / qty, qty)
        incurred: set[str] = set()
        fees: dict[str, float] = {}
        qc_orders = qc_without_fee = 0
        try:
            from services.shield_link.service import list_deal_orders  # type: ignore[import]
            for order in (await list_deal_orders(deal_id)).orders:
                wasted = bool((getattr(order, "provider_payload", None) or {}).get("wasted_visit"))
                if order.order_type.upper() == "SPACE" and (paid := (order.provider_payload or {}).get("cancel_fee_usd")):
                    costs["ship_space_cancelled"] = round(costs.get("ship_space_cancelled", 0.0) + float(paid), 2)
                    basis["ship_space_cancelled"] = "actual"
                if order.status in ("FAILED", "CANCELLED") and not wasted:
                    continue  # an inspector who came for nothing is still paid
                if order.order_type.upper() == "QC":
                    qc_orders += 1
                for key in _COSTS_BY_ORDER.get(order.order_type.upper(), ()):
                    incurred.add(key)
                    payload = getattr(order, "provider_payload", None) or {}
                    for fk in _ORDER_FEE_KEYS.get(key, ()):
                        if isinstance(payload.get(fk), (int, float)) and payload[fk] > 0:
                            fees[key] = fees.get(key, 0.0) + float(payload[fk])
                            break
                    else:
                        qc_without_fee += key == "inspection"
        except Exception as exc:  # noqa: BLE001
            logger.debug("EscrowGuard: provider orders for %s unavailable: %s", deal_id, exc)
        from services.dealmaker.repository import get_repository as _dm_repo  # type: ignore[import]
        if await _dm_repo().get_po_by_deal(deal_id) is not None:
            incurred.update({"inland_transport", "origin_handling"})
        premium = await _insurance_premium(deal_id)
        if premium is not None:
            fees["marine_insurance"] = premium
        phases = max(1, int(sheet.get("inspection_phases") or 1))
        for key, usd in per_line.items():
            if key in ("escrow_fee", "contingency", "fx_buffer", "value_added_services", "export_incentive") or key not in incurred:
                continue
            if key in fees:
                # an inspection whose fee is not known yet still costs its estimate
                rest = usd / phases * qc_without_fee if key == "inspection" else 0.0
                costs[key], basis[key] = round(fees[key] + rest, 2), "estimate" if rest else "actual"
            elif key == "inspection" and qc_orders:
                # the sheet prices the planned phases; book each QC order actually placed
                costs[key], basis[key] = round(usd / phases * qc_orders, 2), "estimate"
            else:
                costs[key], basis[key] = usd, "estimate"
    except Exception as exc:  # noqa: BLE001
        logger.warning("EscrowGuard: PortLess costs for %s not computed: %s", deal_id, exc)
    return costs, basis


async def _recorded_fees(deal_id: str, fees_estimated: float, costs: dict[str, float], basis: dict[str, str]) -> None:
    """Fees staff recorded from the provider / bank statements (fee_check): bank charges and
    payout fees are actual costs; an escrow fee above the provider's estimate (``fees_total``)
    is booked as the difference. So the ledger, the realised margin and the journal follow the
    statements (review board B-05). Never raises."""
    try:
        from shared.orchestration import fee_check
        rows = await fee_check.recorded(deal_id)
    except Exception as exc:  # noqa: BLE001
        logger.debug("EscrowGuard: recorded fees of %s unavailable: %s", deal_id, exc)
        return
    sums = {k: round(sum(r["amount_usd"] for r in rows if r["kind"] == k), 2) for k in ("escrow", "payout", "bank")}
    if sums["bank"] > 0:
        costs["bank_charges"], basis["bank_charges"] = sums["bank"], "actual"
    if sums["payout"] > 0:
        costs["payout_fees"], basis["payout_fees"] = sums["payout"], "actual"
    extra = round(sums["escrow"] - fees_estimated, 2)
    if sums["escrow"] > 0 and extra > 0:
        costs["escrow_fee_above_estimate"], basis["escrow_fee_above_estimate"] = extra, "actual"


async def get_deal_ledger(deal_id: str) -> DealLedger:
    """Money ledger for one trade + a reconciliation check.

    Verifies: released + refunded do not exceed the principal, the outstanding
    balance is non-negative, released tranche amounts sum to ``released_total``,
    and (if known) the funded amount matches the principal. Any breach lands in
    ``issues`` and flips ``reconciled`` to False.
    """
    repo = get_repository()
    hold = await repo.get_hold_by_deal(deal_id)
    payouts = await repo.list_payouts_by_deal(deal_id)
    if hold is None:
        payouts_total, _ = _payout_totals(payouts)
        return DealLedger(
            deal_id=deal_id, currency="", payouts_total=payouts_total, reconciled=True,
            payouts=[PayoutResponse.from_record(p) for p in payouts],
        )
    return await _ledger_for(hold, payouts)


async def _ledger_for(hold: EscrowHoldRecord, payouts: list[PayoutRecord]) -> DealLedger:
    outstanding, issues = _ledger_issues(hold)
    issues = issues + _payout_issues(hold, payouts)
    completed, pending = _payout_totals(payouts)
    net = _net_received(hold)
    owed = next((p.total_owed for p in payouts if p.total_owed is not None), None)
    owed = await _owed_now(hold.deal_id, owed)
    retained = _retained_until_acceptance(hold, owed)
    payable_ceiling = min(net, owed - retained) if owed is not None and retained else net
    costs, basis = await _portless_costs(hold.deal_id, hold.amount, fees_estimated=hold.fees_total)
    costs_total = round(sum(costs.values()), 2)
    fx_gl = await _fx_gain_loss(hold.deal_id, payouts)
    interest = await _interest_income(hold.deal_id)
    has_margin = bool((hold.tranches and hold.released_total) or completed)
    return DealLedger(
        deal_id=hold.deal_id,
        currency=hold.currency,
        provider=hold.provider,
        escrow_id=hold.escrow_id,
        status=hold.status,
        principal=hold.amount,
        funded_amount=hold.funded_amount,
        shortfall=hold.shortfall,
        released_total=hold.released_total,
        refunded_total=hold.refunded_total,
        outstanding=outstanding,
        fees_total=hold.fees_total,
        net_to_portless=net,
        payouts_total=completed,
        payouts_pending=pending,
        available_for_payout=round(max(payable_ceiling - completed - pending, 0.0), 2),
        retained_until_acceptance=retained,
        supplier_owed=owed,
        supplier_balance_due=(round(owed - completed, 2) if owed is not None else None),
        portless_costs=costs,
        portless_costs_basis=basis,
        portless_costs_total=costs_total,
        margin_before_costs=round(net - completed, 2) if has_margin else None,
        realized_margin=round(net - completed - costs_total + fx_gl + interest, 2) if has_margin else None,
        fx_gain_loss_usd=fx_gl,
        interest_income_usd=interest,
        tranches=hold.tranches,
        payouts=[PayoutResponse.from_record(p) for p in payouts],
        inspection_deadline=hold.inspection_deadline,
        disputed=hold.disputed,
        settled=hold.settled_at is not None,
        reconciled=(len(issues) == 0),
        issues=issues,
    )


async def list_deal_ledgers() -> list[DealLedger]:
    """One ledger per escrow — the Money & Margin page's escrow view."""
    from shared.reading import one_reading, side_by_side
    repo = get_repository()

    async def ledger(hold: EscrowHoldRecord) -> DealLedger:
        return await _ledger_for(hold, await repo.list_payouts_by_deal(hold.deal_id))
    with one_reading():
        return await side_by_side(ledger, sorted(await repo.list_holds(), key=lambda h: h.created_at, reverse=True))


async def check_reconciliation() -> int:
    """Sweep every hold and emit a `deal.exception` **once** for any that fails its
    ledger invariant; reset the flag when a hold reconciles again. Returns the
    number newly flagged this pass. Safe to call repeatedly (idempotent)."""
    repo = get_repository()
    now = datetime.now(timezone.utc)
    flagged = 0
    for hold in await repo.list_holds():
        # Payouts first, then the escrow again: a stage released since the list was read is money the
        # payouts already rest on, and an older copy would report a breach that does not exist.
        payouts = await repo.list_payouts_by_deal(hold.deal_id)
        if _ledger_issues(hold)[1] or _payout_issues(hold, payouts):
            hold = await repo.get_hold(hold.escrow_id) or hold
        issues = _ledger_issues(hold)[1] + _payout_issues(hold, payouts)
        if issues and not hold.reconciliation_flagged:
            await repo.save_hold(hold.model_copy(update={
                "reconciliation_flagged": True, "updated_at": now,
            }))
            await _emit(EventTopic.DEAL_EXCEPTION, hold.deal_id, {
                "source": "escrow_guard",
                "escrow_id": hold.escrow_id,
                "reason": "ledger_unreconciled",
                "issues": issues,
                "action_required": "review_escrow_ledger",
            })
            logger.warning(
                "EscrowGuard: unreconciled ledger for deal %s (escrow=%s): %s",
                hold.deal_id, hold.escrow_id, issues,
            )
            flagged += 1
        elif not issues and hold.reconciliation_flagged:
            await repo.save_hold(hold.model_copy(update={
                "reconciliation_flagged": False, "updated_at": now,
            }))
    return flagged


# ---------------------------------------------------------------------------
# Reading the provider — funding and payouts are the provider's word
# ---------------------------------------------------------------------------

NEUTRAL_PROVIDERS = ("tazapay", "escrow_com")


async def poll_provider(escrow_id: str, *, event: dict[str, Any] | None = None,
                        source: str = "poll") -> EscrowHoldRecord:
    """Read the escrow on the provider and apply what changed: the buyer's
    payment (FUNDED / shortfall), tranches the provider paid out, a milestone
    the buyer rejected (dispute), an escrow closed before anyone paid.

    Used by both provider webhooks (the payload is never trusted on its own —
    the escrow is fetched), by the escrow watcher and right after a submit."""
    repo = get_repository()
    hold = await repo.get_hold(escrow_id)
    if hold is None:
        raise HoldNotFoundError(escrow_id)
    if hold.provider not in NEUTRAL_PROVIDERS or not hold.ext_ref:
        return hold
    connector = _payment_connector(hold.provider)
    try:
        body = await connector.status(hold.ext_ref)  # type: ignore[union-attr]
    except ConnectorError as exc:
        raise ConnectorCallError(f"Escrow status read failed for {escrow_id}: {exc}") from exc
    view = connector.interpret_status(body, hold.tranches, event)  # type: ignore[union-attr]
    now = datetime.now(timezone.utc)
    hold = hold.model_copy(update={
        "provider_status": view.get("provider_status") or hold.provider_status,
        "provider_checked_at": now,
    })
    await repo.save_hold(hold)

    # 1. The buyer's payment.
    paid_in = str(view.get("currency") or hold.currency).upper()
    if view.get("funded") and hold.status in ("PENDING", "PARTIALLY_FUNDED") and paid_in != hold.currency.upper():
        if (hold.provider_payload or {}).get("currency_alert") != paid_in:
            hold = hold.model_copy(update={"provider_payload": {**(hold.provider_payload or {}), "currency_alert": paid_in}})
            await repo.save_hold(hold)
            await _funding_currency_mismatch(hold, view.get("funded_amount"), paid_in)
    elif view.get("funded") and hold.status in ("PENDING", "PARTIALLY_FUNDED"):
        amount = view.get("funded_amount")
        amount = hold.amount if amount is None else float(amount)
        changed = hold.status == "PENDING" or hold.funded_amount is None or abs(amount - hold.funded_amount) > _FUNDING_TOLERANCE
        if changed:
            payer = _payer_from_provider(hold, await _deal_or_none(hold.deal_id))
            await _apply_funding(
                hold, funded_amount=amount, event_id=f"{hold.provider}:funded:{amount:.2f}", ext_ref=hold.ext_ref,
                payer_name=payer.get("payer_name"), payer_country=payer.get("payer_country"),
                event_payload={"source": source, "provider": hold.provider, "amount": amount,
                               "provider_status": view.get("provider_status"), **payer},
            )
            hold = await repo.get_hold(escrow_id) or hold

    # 2. Tranches the provider paid out.
    for tid in view.get("released") or []:
        current = next((t for t in hold.tranches if t.tranche_id == tid), None)
        if current is None or current.status == "RELEASED":
            continue
        if current.status == "PENDING" and not current.claim:
            # The provider says it paid out a stage PortLess never submitted (DEF-15): not booked —
            # the books follow what PortLess asked for; a person checks with the provider.
            alerted = set((hold.provider_payload or {}).get("unsubmitted_payout_alerts") or [])
            if tid not in alerted:
                await _emit(EventTopic.DEAL_EXCEPTION, hold.deal_id, {
                    "source": "escrow_guard", "escrow_id": hold.escrow_id, "reason": "payout_never_submitted",
                    "category": "PAYMENT_FAILED", "tranche_id": tid, "provider": hold.provider,
                    "action_required": "check_with_the_provider_why_it_paid_a_stage_portless_did_not_submit",
                })
                hold = hold.model_copy(update={"provider_payload": {
                    **(hold.provider_payload or {}), "unsubmitted_payout_alerts": sorted(alerted | {tid})}})
                await repo.save_hold(hold)
            continue
        hold = await confirm_tranche_release(escrow_id, tid, source=source)

    # 3. The buyer rejected a milestone on the provider → dispute.
    rejected = [tid for tid in view.get("rejected") or []
                if any(t.tranche_id == tid and t.status != "RELEASED" for t in hold.tranches)]
    if rejected and not hold.disputed and hold.status in ("FUNDED", "RELEASED"):
        await dispute_escrow(escrow_id, DisputeEscrowRequest(
            reason=(f"{display_name(hold.provider)} reports the buyer rejected {', '.join(rejected)}"
                    if buyer_accepts_at_provider(hold.provider) else
                    f"{display_name(hold.provider)} refused the release document of {', '.join(rejected)}"),
            raised_by=f"{hold.provider}:{source}",
        ), category="PAYMENT_FAILED")
        hold = await repo.get_hold(escrow_id) or hold

    # 4. Closed before anyone paid.
    if view.get("cancelled") and hold.status == "PENDING":
        hold = hold.model_copy(update={"status": "FAILED", "updated_at": now})
        await repo.save_hold(hold)
        await _emit(EventTopic.DEAL_EXCEPTION, hold.deal_id, {
            "source": "escrow_guard", "escrow_id": escrow_id, "category": "PAYMENT_FAILED",
            "reason": "escrow_closed_unfunded", "provider": hold.provider,
            "action_required": "reopen_escrow_or_cancel_deal",
        })
    else:
        await _sync_status(hold.deal_id)
    return hold


async def _deal_or_none(deal_id: str) -> Any:
    try:
        return await _fetch_deal(deal_id)
    except Exception:  # noqa: BLE001
        return None


def _payer_from_provider(hold: EscrowHoldRecord, deal: Any) -> dict[str, Any]:
    """Who paid, as far as the provider tells us. Escrow.com takes the money only
    from the transaction's buyer account (identity-checked by Escrow.com), so the
    buyer party is the payer; Tazapay's escrow does not report the paying
    account, so the payer stays unknown and the compliance check asks a person."""
    if hold.provider == "escrow_com" and deal is not None:
        buyer = _buyer_details(deal)
        if buyer.get("name"):
            return {"payer_name": buyer["name"], "payer_country": buyer.get("country"),
                    "payer_source": "escrow_com_buyer_account"}
    return {}


async def confirm_tranche_release(escrow_id: str, tranche_id: str, *, source: str,
                                  provider_ref: str | None = None) -> EscrowHoldRecord:
    """The provider paid this tranche out of the escrow — book it. Idempotent."""
    repo = get_repository()
    hold = await repo.get_hold(escrow_id)
    if hold is None:
        raise HoldNotFoundError(escrow_id)
    tranche = next((t for t in hold.tranches if t.tranche_id == tranche_id), None)
    if tranche is None:
        raise HoldNotFoundError(f"{escrow_id}:tranche:{tranche_id}")
    if tranche.status == "RELEASED":
        return hold
    if tranche.trigger == "ACCEPTED":
        return await _apply_final_release(
            hold, [tranche_id],
            event="buyer_accepted_at_provider" if buyer_accepts_at_provider(hold.provider) else "provider_released",
            source=source,
        )
    return await _apply_tranche_release(hold, tranche_id, ext_ref=provider_ref, proof_refs=None, source=source)


async def confirm_release_by_staff(escrow_id: str, tranche_id: str, *, provider_ref: str, reason: str,
                                   confirmed_by: str | None) -> EscrowResponse:
    """A person saw the payout on the provider's dashboard and records it.

    Only a tranche whose proof already went to the provider (SUBMITTED) can be
    confirmed this way — this relays the provider's payout, it never replaces it."""
    repo = get_repository()
    hold = await repo.get_hold(escrow_id)
    if hold is None:
        raise HoldNotFoundError(escrow_id)
    tranche = next((t for t in hold.tranches if t.tranche_id == tranche_id), None)
    if tranche is None:
        raise HoldNotFoundError(f"{escrow_id}:tranche:{tranche_id}")
    if tranche.status == "RELEASED":
        return EscrowResponse.from_record(hold)
    if tranche.status != "SUBMITTED":
        raise InvalidDealState(hold.deal_id, f"tranche {tranche_id} is {tranche.status}",
                               "SUBMITTED to the provider first")
    noted = hold.model_copy(update={"provider_payload": {
        **hold.provider_payload,
        "staff_confirmations": [*(hold.provider_payload.get("staff_confirmations") or []), {
            "tranche_id": tranche_id, "provider_ref": provider_ref, "reason": reason,
            "confirmed_by": confirmed_by, "at": datetime.now(timezone.utc).isoformat(),
        }],
    }})
    await repo.save_hold(noted)
    updated = await confirm_tranche_release(escrow_id, tranche_id, source="staff", provider_ref=provider_ref)
    from shared import audit_log
    await audit_log.record("escrow.release_relayed_by_staff", confirmed_by, hold.deal_id,
                           {"escrow_id": escrow_id, "tranche_id": tranche_id, "provider_ref": provider_ref,
                            "reason": reason})
    return EscrowResponse.from_record(updated)


async def handle_provider_webhook(provider: str, headers: dict[str, str], raw_body: bytes, *,
                                  require_signature: bool = False) -> dict[str, Any]:
    """Tazapay / Escrow.com webhook: verify, find the escrow, then read the
    escrow on the provider (``poll_provider``) — the payload alone moves nothing."""
    import json as _json
    if provider not in NEUTRAL_PROVIDERS:
        raise HoldNotFoundError(provider)
    connector = _payment_connector(provider)
    if not await signature_valid(connector, headers, raw_body, require_signature=require_signature):
        raise WebhookVerifyError(f"{provider} webhook signature invalid")
    try:
        body = _json.loads(raw_body or b"{}")
    except ValueError as exc:
        raise WebhookVerifyError(f"{provider} webhook body is not JSON") from exc
    ref = connector.event_reference(body)  # type: ignore[union-attr]
    hold = await get_repository().get_hold_by_ext_ref(str(ref)) if ref else None
    if hold is None:
        raise HoldNotFoundError(str(ref or "?"))
    event_id = str(body.get("id") or "") if provider == "tazapay" else ""
    if event_id and event_id in hold.processed_events:
        return {"status": "ok", "escrow_id": hold.escrow_id, "deal_id": hold.deal_id, "replayed": True}
    updated = await poll_provider(hold.escrow_id, event=body, source="webhook")
    if event_id:
        latest = await get_repository().get_hold(hold.escrow_id) or updated
        await get_repository().save_hold(latest.model_copy(update={
            "processed_events": [*latest.processed_events, event_id]}))
    return {"status": "ok", "escrow_id": hold.escrow_id, "deal_id": hold.deal_id,
            "escrow_status": updated.status,
            "tranches": {t.tranche_id: t.status for t in updated.tranches}}


async def poll_open_escrows(now: datetime | None = None) -> int:
    """Watcher sweep: read every neutral escrow that waits on its provider
    (unpaid, part-paid, or a tranche SUBMITTED) at most every ``ESCROW_POLL_MINUTES``."""
    now = now or datetime.now(timezone.utc)
    every = timedelta(minutes=max(1, int(os.getenv("ESCROW_POLL_MINUTES", "30") or 30)))
    read = 0
    for hold in await get_repository().list_holds():
        if hold.provider not in NEUTRAL_PROVIDERS or not hold.ext_ref:
            continue
        # A claimed stage was being released when the app stopped: the provider may have paid it.
        waiting = hold.status in ("PENDING", "PARTIALLY_FUNDED") or any(
            t.status == "SUBMITTED" or (t.status == "PENDING" and t.claim) for t in hold.tranches)
        if not waiting:
            continue
        last = hold.provider_checked_at
        if last is not None:
            last = last if last.tzinfo else last.replace(tzinfo=timezone.utc)
            if now - last < every:
                continue
        try:
            await poll_provider(hold.escrow_id, source="poll")
            read += 1
        except Exception as exc:  # noqa: BLE001 — one provider outage never stops the sweep
            logger.warning("EscrowGuard: provider read failed for %s: %s", hold.escrow_id, exc)
    return read


async def list_escrow_providers() -> list[dict[str, Any]]:
    """The neutral-escrow providers a buyer can choose, what each does, and the
    configured default (``ESCROW_DEFAULT_PROVIDER``). Disabled ones are listed
    with ``enabled: false``."""
    from shared.connectors.escrow import ESCROW_PROVIDER_CATALOG, default_provider, enabled_providers
    from shared.integration_mode import configured

    enabled = enabled_providers()
    creds = {"tazapay": ("TAZAPAY_API_KEY", "TAZAPAY_API_SECRET"), "escrow_com": ("ESCROW_COM_API_KEY", "ESCROW_COM_EMAIL")}
    out: list[dict[str, Any]] = []
    for name, meta in ESCROW_PROVIDER_CATALOG.items():
        conn = _payment_connector(name)
        out.append({
            "provider": name,
            "display_name": meta["display_name"],
            "payment_methods": await conn.list_payment_methods(),  # type: ignore[union-attr]
            "release_authority": meta["release_authority"],
            "buyer_pays_by": meta["buyer_pays_by"],
            "buyer_accepts_at_provider": meta["buyer_accepts_at_provider"],
            "fee_pct": await _provider_fee_pct(name),
            "enabled": name in enabled,
            "configured": configured(*creds[name]),
            "default": name == default_provider(),
        })
    return out
