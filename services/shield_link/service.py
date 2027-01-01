"""Shield-Link service — business logic.

Orchestrates third-party physical-inspection and logistics providers:

  book_qc()              PO_ISSUED → SUPPLIER_DISPATCH_READY
                         Books SGS/Intertek inspection; emits qc.booked.

  handle_qc_result()     SUPPLIER_DISPATCH_READY → QC_PASSED | QC_FAILED
                         Inbound provider webhook; transitions deal; emits
                         qc.passed or qc.failed.

  book_freight()         QC_PASSED → IN_TRANSIT
                         Books Cogoport/Freightos container; emits freight.booked.

  handle_freight_milestone()
                         Updates TPO on each milestone; transitions deal →
                         CLEARED when milestone == "ARRIVED"/"CLEARED".
                         Emits freight.milestone.

  file_cha()             Submits customs docs to ICEGATE via registered CHA.
                         Emits customs.filed (complementary to DocuGen).

All mutating paths:
  • Idempotency key deduplication
  • Deal state validation via can_transition()
  • Connector call with graceful stub fallback (no API key → stub response)
  • Persist ThirdPartyOrderRecord
  • Transition deal status
  • Emit domain event

Exceptions
----------
DealNotFoundError     404 — unknown deal_id
InvalidDealState      422 — deal not in required state
TpoNotFoundError      404 — unknown tpo_id
ConnectorCallError    502 — provider returned error
WebhookVerifyError    401 — webhook signature invalid
"""
from __future__ import annotations

import logging
import os
import re
from datetime import datetime, timedelta, timezone
from typing import Any
from uuid import uuid4

from shared import provider_connections
from shared.bus import get_publisher
from shared.connectors.qc_providers import (
    QC_PROVIDER_CATALOG,
    bookable_qc_provider,
    cheapest_qc_provider,
    enabled_qc_catalog,
    enabled_qc_providers,
    get_qc_connector,
    qc_provider_enabled,
    resolve_qc_provider,
)
from shared.connectors.shields import (
    ConnectorError,
    get_freight_connector,
)
from shared.domain.events import DomainEvent, EventTopic
from shared.domain.state_machine import can_transition
from shared.webhooks import signature_valid

from .config import settings
from .repository import get_repository
from .schemas import (
    ManualFreightRequest,
    ChaFilingRequest,
    DealOrdersResponse,
    FreightBookingRequest,
    FreightMilestonePayload,
    FreightQuoteRequest,
    FreightQuoteResponse,
    LoadingRecordRequest,
    QcBookingRequest,
    QcProviderInfo,
    QcProvidersResponse,
    QcQuoteRequest,
    QcQuoteResponse,
    QcWebhookPayload,
    RecordMilestoneRequest,
    ThirdPartyOrderRecord,
    ThirdPartyOrderResponse,
)

logger = logging.getLogger(__name__)

_MILESTONE_ORDER = ["DEPARTED", "IN_TRANSIT", "ARRIVED", "CLEARED", "DELIVERED"]


# ---------------------------------------------------------------------------
# Custom exceptions
# ---------------------------------------------------------------------------

class DealNotFoundError(Exception):
    def __init__(self, deal_id: str) -> None:
        super().__init__(f"Deal {deal_id!r} not found")
        self.deal_id = deal_id


class InvalidDealState(Exception):
    def __init__(self, deal_id: str, current: str, required: str) -> None:
        super().__init__(f"Deal {deal_id!r} is {current!r}; required {required!r}")
        self.deal_id = deal_id
        self.current = current
        self.required = required


class TpoNotFoundError(Exception):
    def __init__(self, tpo_id: str) -> None:
        super().__init__(f"Third-party order {tpo_id!r} not found")


class SharedBookingError(Exception):
    """News about one order came with a booking number that several orders share."""

    def __init__(self, orders: list[Any], milestone: str) -> None:
        super().__init__(f"this booking carries the orders {', '.join(o.deal_id for o in orders)}: say which one is "
                         f"{milestone.lower()}, by its container number or its own order id")


class ConnectorCallError(Exception):
    """Provider returned a non-retryable error."""


class WebhookVerifyError(Exception):
    """Inbound webhook signature verification failed."""


class UnknownQcProviderError(Exception):
    def __init__(self, provider: str) -> None:
        supported = ", ".join(enabled_qc_providers())
        super().__init__(f"QC provider {provider!r} is not supported; supported: {supported} (QC_PROVIDERS_ENABLED)")
        self.provider = provider


def _default_qc_provider() -> str:
    d = resolve_qc_provider(settings.default_qc_provider)
    return d if qc_provider_enabled(d) else cheapest_qc_provider()


# ---------------------------------------------------------------------------
# ID generator
# ---------------------------------------------------------------------------

def _new_tpo_id(order_type: str) -> str:
    return f"TPO-{order_type}-{uuid4().hex[:10].upper()}"


# ---------------------------------------------------------------------------
# Deal bridge
# ---------------------------------------------------------------------------

CUSTOMS_FILING_STATUSES = frozenset({"QC_PASSED", "IN_TRANSIT", "CLEARED"})


async def _assert_platform_running(what: str) -> None:
    from shared.orchestration import kill_switch
    await kill_switch.assert_running(what)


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
        from shared.domain.enums import DealStatus
        await update_status(deal_id, UpdateStatusRequest(target_status=DealStatus(target), reason=reason))
    except Exception as exc:
        logger.error("ShieldLink: deal transition %s→%s failed: %s", deal_id, target, exc)
        raise


# ---------------------------------------------------------------------------
# Event helper
# ---------------------------------------------------------------------------

async def _emit(topic: EventTopic, deal_id: str, payload: dict) -> None:
    try:
        await get_publisher().publish(DomainEvent(topic=topic, deal_id=deal_id, payload=payload))
    except Exception as exc:
        logger.warning("ShieldLink: emit %s failed: %s", topic, exc)


# ---------------------------------------------------------------------------
# QC provider catalog + quoting
# ---------------------------------------------------------------------------

def list_qc_providers() -> QcProvidersResponse:
    """Supported QC inspection providers — the buyer-facing catalog."""
    return QcProvidersResponse(
        default_provider=_default_qc_provider(),
        providers=[QcProviderInfo(**meta) for meta in enabled_qc_catalog().values()],
    )


async def quote_qc(req: QcQuoteRequest) -> QcQuoteResponse:
    """Quote the inspection cost for one provider (read-only, no TPO written).

    Called before/at negotiation start so the QC cost of the buyer's opted
    provider is baked into the CIF price floor.
    """
    provider = resolve_qc_provider(req.provider) if req.provider else _default_qc_provider()
    if provider is None or not qc_provider_enabled(provider):
        raise UnknownQcProviderError(str(req.provider))

    connector = get_qc_connector(provider)
    try:
        result = await connector.quote({
            "deal_id": req.deal_id or "",
            "location": req.location or "",
            "hs_code": req.hs_code or "",
            "quantity_mt": req.quantity_mt or 0.0,
        })
    except ConnectorError as exc:
        raise ConnectorCallError(f"QC quote failed for provider {provider}: {exc}") from exc

    meta = QC_PROVIDER_CATALOG[provider]
    fee = float(result.get("fee_usd") or meta["indicative_fee_usd"])
    per_unit = result.get("qc_cost_per_unit_usd")
    if per_unit is None and req.quantity_mt:
        per_unit = round(fee / req.quantity_mt, 4)
    return QcQuoteResponse(
        provider=provider,
        display_name=meta["display_name"],
        available=bool(result.get("available", True)),
        inspection_date=result.get("inspection_date"),
        fee_usd=fee,
        qc_cost_per_unit_usd=per_unit,
        currency=str(result.get("currency", "USD")),
        evidence=result.get("evidence") or meta["evidence"],
        stub=bool(result.get("stub", False)),
    )


async def _buyer_packing(deal_id: str) -> dict[str, Any] | None:
    """The buyer's packing requirements from the negotiation — the inspector checks them."""
    try:
        from agents.negotiation_agent.repository import get_repository as _neg_repo  # type: ignore[import]
        session = await _neg_repo().get_session_by_deal(deal_id)
        return getattr(session, "packing", None) if session else None
    except Exception as exc:  # noqa: BLE001
        logger.debug("ShieldLink: packing for %s unavailable: %s", deal_id, exc)
        return None


async def _buyer_opted_qc_provider(deal_id: str) -> str | None:
    """Buyer's opted QC provider captured during negotiation, if any."""
    try:
        from agents.negotiation_agent.repository import get_repository as _neg_repo  # type: ignore[import]
        session = await _neg_repo().get_session_by_deal(deal_id)
        return resolve_qc_provider(getattr(session, "qc_provider", None)) if session else None
    except Exception as exc:
        logger.debug("ShieldLink: could not read negotiation qc_provider for %s: %s", deal_id, exc)
        return None


# ---------------------------------------------------------------------------
# QC booking
# ---------------------------------------------------------------------------

def _supplier_facts(deal: Any) -> dict[str, Any]:
    """The inspection site: the supplier party of the deal."""
    for p in getattr(deal, "parties", None) or []:
        role = getattr(p, "role", "")
        if (getattr(role, "value", role) or "").lower() == "supplier":
            address = getattr(p, "address", None) or ""
            parts = [s.strip() for s in address.split(",") if s.strip()]
            pin = next(iter(re.findall(r"\b\d{6}\b", address)), None)
            return {
                "name": getattr(p, "legal_name", None), "contact_name": getattr(p, "legal_name", None),
                "email": getattr(p, "email", None), "phone": getattr(p, "phone", None), "address": address or None,
                "city": parts[-2] if len(parts) >= 2 else None, "postcode": pin,
                "country_code": (getattr(p, "country", None) or "IN").upper()[:2],
            }
    return {"country_code": "IN"}


async def _po_number(deal_id: str) -> str | None:
    try:
        from services.dealmaker.repository import get_repository as _dm_repo  # type: ignore[import]
        po = await _dm_repo().get_po_by_deal(deal_id)
        return po.po_id if po else None
    except Exception:  # noqa: BLE001
        return None


def _product_name(hs_code: str | None) -> str:
    try:
        from shared.documents.facts import product_name
        return product_name(hs_code or "") or f"HS {hs_code}"
    except Exception:  # noqa: BLE001
        return f"HS {hs_code}"


async def _email_booking_desk(connector: Any, tpo_id: str, deal_id: str, booking: dict[str, Any]) -> dict[str, Any]:
    """Portal providers: the booking request goes to the provider's booking desk
    (``<PREFIX>_BOOKING_EMAIL``). Without one an operator enters it on the portal."""
    to = getattr(connector, "booking_email", "")
    if not to:
        return {"outcome": "operator", "detail": f"no {connector.env_prefix}_BOOKING_EMAIL — enter the request on {connector.portal_name}"}
    site = booking.get("inspection_site") or {}
    product = booking.get("product") or {}
    sampling = booking.get("sampling") or {}
    body = (
        f"Dear {connector.display_name} booking team,\n\n"
        f"Please book the inspection below and confirm the date and your job number by reply, quoting "
        f"our reference {booking['portless_ref']}.\n\n"
        f"  Our reference      : {booking['portless_ref']} (deal {deal_id}, PO {booking.get('po_number') or '-'})\n"
        f"  Services           : {', '.join(booking.get('services') or [])}\n"
        f"  Inspection date    : {booking.get('inspection_date')}\n"
        f"  Goods ready        : {booking.get('goods_ready_date') or booking.get('inspection_date')}\n"
        f"  Product            : {product.get('description')} (HS {product.get('hs_code')}), {product.get('quantity_mt')} MT\n"
        f"  Inspection site    : {site.get('company')}, {site.get('address') or '-'}, {site.get('country') or ''}\n"
        f"  Site contact       : {site.get('contact') or '-'} {site.get('phone') or ''} {site.get('email') or ''}\n"
        f"  Sampling           : {sampling.get('standard')} level {sampling.get('level')}, AQL critical "
        f"{sampling.get('aql_critical')} / major {sampling.get('aql_major')} / minor {sampling.get('aql_minor')}\n"
        f"  Readiness          : 100% produced, at least {(booking.get('readiness') or {}).get('packed_pct_min', 80)}% packed\n\n"
        "Please send the report (PDF with photos) and, for loading supervision, the container and seal numbers "
        "and the empty-container survey of each box before stuffing (CSC plate, no holes / light, dry, clean, "
        "odour-free, no residue; reefer pre-trip inspection) to this address.\n\nPortLess Trade Desk"
    )
    try:
        from services.email_gateway.schemas import SendEmailRequest  # type: ignore[import]
        from services.email_gateway.sender import send_email  # type: ignore[import]
        res = await send_email(SendEmailRequest(
            to_address=to, subject=f"Inspection booking request {booking['portless_ref']} — {product.get('description')}",
            body=body, email_id=f"QC-{tpo_id}",
        ))
        return {"outcome": str(getattr(res.outcome, "value", res.outcome)), "to": to, "message_id": res.message_id}
    except Exception as exc:  # noqa: BLE001 — the booking is recorded; an operator re-sends it
        logger.error("ShieldLink: booking request e-mail to %s failed (deal %s): %s", to, deal_id, exc)
        return {"outcome": "failed", "to": to, "detail": str(exc)}


def _one_order(req: Any, kind: str) -> Any:
    """Looking for an earlier order and placing this one is one step, also across copies of the app."""
    from shared import leader_lock
    return leader_lock.one_at_a_time(f"order:{getattr(req, 'idempotency_key', None) or f'{req.deal_id}:{kind}'}")


async def _earlier_order(key: str) -> ThirdPartyOrderRecord | None:
    """The order already made under this key. One that failed, or that the server left without an
    answer, does not count: it keeps its record under another key and the action can be run again."""
    repo = get_repository()
    existing = await repo.get_by_idempotency_key(key)
    if existing is None:
        return None
    cut_off = (existing.status == "PENDING" and not existing.ext_ref
               and datetime.now(timezone.utc) - existing.created_at > timedelta(minutes=15))
    if existing.status == "FAILED" or cut_off:
        await repo.save(existing.model_copy(update={"status": "FAILED", "idempotency_key": f"{key}#failed-{existing.tpo_id}"}))
        return None
    return existing


async def book_qc(req: QcBookingRequest, *, reinspection: bool = False,
                  previous: ThirdPartyOrderRecord | None = None) -> ThirdPartyOrderResponse:
    """Book the inspection (see ``_book_qc``); the deal's QC status line is
    recomputed whatever the outcome — booked, refused or failed."""
    from shared.orchestration import qc_status
    try:
        async with _one_order(req, f"qc:{(req.inspection_type or 'PSI').upper()}:{req.leg_id or ''}"):
            return await _book_qc(req, reinspection=reinspection, previous=previous)
    finally:
        await qc_status.sync(req.deal_id)


async def _being_corrected(deal_id: str) -> bool:
    from shared.orchestration import rework, supplier_commitment
    return rework.is_open(await supplier_commitment.get(deal_id))


async def _book_qc(req: QcBookingRequest, *, reinspection: bool = False,
                   previous: ThirdPartyOrderRecord | None = None) -> ThirdPartyOrderResponse:
    """Book a QC inspection with the configured provider.

    Pre-condition: deal must be in ``PO_ISSUED`` state.
    Post: deal → ``SUPPLIER_DISPATCH_READY``, emits ``qc.booked``.

    The inspection day is the supplier's goods-ready date (``goods_ready_date``)
    or an explicit ``inspection_date``, never earlier than the agency's lead
    time (``shared.orchestration.qc_schedule``).

    ``reinspection=True`` (QC_FAILED playbook, or a reschedule): the deal
    already sits in ``SUPPLIER_DISPATCH_READY`` — a fresh booking is made
    without a deal transition.
    """
    await _assert_platform_running(f"QC booking for deal {req.deal_id}")
    repo = get_repository()

    if req.idempotency_key:
        existing = await _earlier_order(req.idempotency_key)
        if existing is not None:
            return ThirdPartyOrderResponse.from_record(existing)

    deal = await _fetch_deal(req.deal_id)
    deal_status = deal.status.value if hasattr(deal.status, "value") else str(deal.status)
    from shared.domain.enums import DealStatus
    from shared.orchestration import inspection_plan
    phase = (req.inspection_type or "PSI").upper()
    if phase not in inspection_plan.ORDER:
        raise InvalidDealState(req.deal_id, f"inspection type {phase}", "DUPRO / PSI / PEO")
    if phase == "DUPRO":
        if deal_status not in ("PO_ISSUED", "SUPPLIER_DISPATCH_READY"):
            raise InvalidDealState(req.deal_id, deal_status, "PO_ISSUED (production under way)")
    elif phase == "PEO":
        if deal_status not in ("QC_PASSED", "IN_TRANSIT"):
            raise InvalidDealState(req.deal_id, deal_status, "QC_PASSED (goods passed the PSI, before customs)")
    elif await _being_corrected(req.deal_id):
        raise InvalidDealState(req.deal_id, "goods that failed the inspection during production",
                               "the extra inspection during production to pass first")
    elif reinspection:
        if deal_status != "SUPPLIER_DISPATCH_READY":
            raise InvalidDealState(req.deal_id, deal_status, "SUPPLIER_DISPATCH_READY")
    elif req.leg_id and deal_status == "SUPPLIER_DISPATCH_READY":
        pass  # a further leg of a multi-supplier deal: the first leg's booking moved the deal already
    else:
        if deal_status != "PO_ISSUED":
            raise InvalidDealState(req.deal_id, deal_status, "PO_ISSUED")
        if not can_transition(DealStatus(deal_status), DealStatus.SUPPLIER_DISPATCH_READY):
            raise InvalidDealState(req.deal_id, deal_status, "PO_ISSUED")

    # Provider resolution: explicit request → buyer-opted (from the deal's
    # negotiation session) → fallback strategy ("cheapest" catalog provider by
    # default — a buyer who never opted gets the most economical inspector;
    # "default" books settings.default_qc_provider instead).
    # Only enabled providers are booked (QC_PROVIDERS_ENABLED, default QIMA):
    # an explicit request for another is refused; a buyer's earlier choice of
    # a provider that is not enabled books the enabled one instead.
    if req.provider:
        provider = resolve_qc_provider(req.provider)
        if provider is None or not qc_provider_enabled(provider):
            raise UnknownQcProviderError(req.provider)
    else:
        opted = await _buyer_opted_qc_provider(req.deal_id)
        if opted is not None and not qc_provider_enabled(opted):
            logger.info("ShieldLink: buyer opted %s for deal %s, which is not enabled — booking %s",
                        opted, req.deal_id, bookable_qc_provider(opted))
            opted = bookable_qc_provider(opted)
        provider = opted
        if provider is None:
            provider = (
                cheapest_qc_provider()
                if settings.qc_fallback_strategy == "cheapest"
                else _default_qc_provider()
            )
    from shared.orchestration import qc_schedule
    now = datetime.now(timezone.utc)
    tpo_id = _new_tpo_id("QC")
    requested = qc_schedule.to_date(req.inspection_date)
    earliest = qc_schedule.earliest_inspection_date()
    if requested and requested >= earliest:
        inspection = qc_schedule.next_business_day(requested)
    elif phase == "DUPRO":
        inspection = inspection_plan.dupro_date(req.goods_ready_date) or earliest
    elif phase == "PEO":
        inspection = inspection_plan.peo_date()
    else:
        inspection = qc_schedule.inspection_date_for(req.goods_ready_date)
    from shared.orchestration import trade_brief
    brief = await trade_brief.brief(req.deal_id)
    from shared.orchestration import samples as _samples
    sample_ref = _samples.approved_ref(deal) if deal is not None else None
    from shared.orchestration import refusals as _refusals
    from shared.orchestration import order_lines
    lab = list(dict.fromkeys(t for c in order_lines.codes(deal) for t in _refusals.tests_for(
        c or None, getattr(deal, "market", None)))) if deal is not None else []
    note = trade_brief.note({**brief, "inspection_types": [phase]}, "inspector",
                            extra=f"{inspection_plan.label(phase)}: {inspection_plan.META[phase]['when']}"
                            + (f"; quality {sample_ref}" if sample_ref else "")
                            + (f"; lab tests for {', '.join(lab)} (recent import refusals in the destination)" if lab else ""))
    hs_code = req.hs_code or getattr(deal, "hs_code", "")
    supplier = _supplier_facts(deal)
    if req.leg_id:
        from shared.orchestration import supplier_legs
        supplier = supplier_legs.site_facts(deal, req.leg_id) or supplier
    connector = get_qc_connector(provider)

    # Create PENDING record first for crash-safety
    record = ThirdPartyOrderRecord(
        tpo_id=tpo_id,
        deal_id=req.deal_id,
        order_type="QC",
        provider=provider,
        status="PENDING",
        channel=connector.channel,
        pickup_ready_at=req.pickup_ready_at,
        goods_ready_date=req.goods_ready_date,
        inspection_date=inspection.isoformat(),
        inspection_type=phase,
        note=note,
        idempotency_key=req.idempotency_key,
        leg_id=req.leg_id,
        created_at=now,
        updated_at=now,
    )
    await repo.save(record)

    # Call connector
    try:
        result = await connector.book({
            "deal_id": req.deal_id,
            "tpo_id": tpo_id,
            "po_number": await _po_number(req.deal_id),
            "location": req.location or supplier.get("address") or "",
            "pickup_ready_at": req.pickup_ready_at or "",
            "goods_ready_date": req.goods_ready_date,
            "inspection_date": inspection.isoformat(),
            "ship_date": qc_schedule.ship_date_for(inspection).isoformat(),
            "hs_code": hs_code,
            "product_name": order_lines.names(deal) or _product_name(hs_code),
            "products": [x.model_dump(exclude={"buyer_price", "supplier_price"}) for x in order_lines.lines_of(deal)],
            "quantity_mt": req.quantity_mt or 0.0,
            "supplier": supplier,
            "min_packed_pct": qc_schedule.min_packed_pct(),
            "previous_order_number": previous.provider_order_number if previous else None,
            "packing": await _buyer_packing(req.deal_id),
            # Pre-shipment inspection AND supervision of the container
            # stuffing + sealing, so what was inspected is what ships.
            "services": _qc_services(phase),
            "inspection_type": phase,
            "expected_finished_pct": inspection_plan.production_pct(phase),
            "note": note,
        })
    except ConnectorError as exc:
        failed = record.model_copy(update={"status": "FAILED", "updated_at": datetime.now(timezone.utc)})
        await repo.save(failed)
        raise ConnectorCallError(f"QC booking failed for deal {req.deal_id}: {exc}") from exc

    provider_status = result.get("provider_status") or "REQUESTED"
    if result.get("channel") == "portal" and result.get("booking_request"):
        # Live portal booking: the request must reach the provider's booking
        # desk, or nothing is booked — fail loudly instead of a silent "requested".
        outcome = await _email_booking_desk(connector, tpo_id, req.deal_id, result["booking_request"])
        result["booking_email_outcome"] = outcome
        if outcome.get("outcome") != "sent":
            failed = record.model_copy(update={"status": "FAILED", "provider_payload": result,
                                               "updated_at": datetime.now(timezone.utc)})
            await repo.save(failed)
            raise ConnectorCallError(
                f"QC booking request for deal {req.deal_id} did not reach the {connector.display_name} booking desk "
                f"({outcome.get('outcome')}: {outcome.get('detail') or outcome.get('to')}) — send it or enter it on "
                f"{connector.portal_name}, then record the booking")
    updated = record.model_copy(update={
        "status": "BOOKED",
        "ext_ref": result.get("ext_ref"),
        "channel": result.get("channel") or connector.channel,
        "provider_order_number": result.get("provider_order_number"),
        "provider_status": provider_status,
        "provider_status_code": result.get("provider_status_code"),
        "provider_status_text": result.get("provider_status_text"),
        "inspection_date": result.get("inspection_date") or inspection.isoformat(),
        "provider_payload": result,
        "status_history": [{"at": datetime.now(timezone.utc).isoformat(), "status": provider_status, "source": "booking",
                            "inspection_date": result.get("inspection_date") or inspection.isoformat()}],
        "updated_at": datetime.now(timezone.utc),
    })
    await repo.save(updated)
    await provider_connections.note_use(provider)
    if req.leg_id:
        from shared.orchestration import supplier_legs
        await supplier_legs.add_qc_order(req.deal_id, req.leg_id, tpo_id)

    if not reinspection and phase == "PSI" and deal_status == "PO_ISSUED":
        await _transition_deal(req.deal_id, "SUPPLIER_DISPATCH_READY", f"QC booked — ref {result.get('ext_ref')}")
    await _emit(EventTopic.QC_BOOKED, req.deal_id, {
        "tpo_id": tpo_id,
        "inspection_type": phase,
        "provider": provider,
        "ext_ref": result.get("ext_ref"),
        "provider_order_number": updated.provider_order_number,
        "channel": updated.channel,
        "inspection_date": updated.inspection_date,
        "goods_ready_date": req.goods_ready_date,
        "loading_supervision": "LOADING_SUPERVISION" in _qc_services(phase),
        "stub": result.get("stub", False),
        "reinspection": reinspection,
        "rescheduled_from": previous.tpo_id if previous else None,
    })

    logger.info("ShieldLink: QC booked %s for deal %s (ref=%s)", tpo_id, req.deal_id, result.get("ext_ref"))
    return ThirdPartyOrderResponse.from_record(updated)


# ---------------------------------------------------------------------------
# QC result webhook
# ---------------------------------------------------------------------------

async def handle_qc_result(
    ext_ref: str,
    payload: QcWebhookPayload,
    raw_headers: dict[str, str],
    raw_body: bytes,
    *,
    require_signature: bool = False,
) -> dict[str, str]:
    """Process a QC provider webhook: a status update (CONFIRMED date,
    INSPECTED …) and / or the result.

    Verifies the provider signature, then hands over to
    ``qc.apply_update``: PASS → QC_PASSED, FAIL → QC_FAILED (once), report
    files listed in ``documents`` are downloaded and kept.
    """
    repo = get_repository()

    # Locate the TPO by ext_ref
    tpo = await repo.get_by_ext_ref(ext_ref)
    if tpo is None:
        raise TpoNotFoundError(ext_ref)

    # Verify webhook signature
    connector = get_qc_connector(tpo.provider)
    if not await signature_valid(connector, raw_headers, raw_body, require_signature=require_signature):
        raise WebhookVerifyError(f"QC webhook signature invalid for ext_ref={ext_ref}")

    from . import qc
    if payload.result is None and payload.status is None:
        raise InvalidDealState(tpo.deal_id, "webhook without result or status", "result or status")
    return await qc.apply_update(
        tpo, source="webhook", status=payload.status, result=payload.result,
        provider_order_number=payload.provider_order_number, inspection_date=payload.inspection_date,
        report_url=payload.report_url, crf_hash=payload.crf_hash, notes=payload.notes,
        documents=[d.model_dump() for d in payload.documents], defects=payload.defects or None,
        loading=qc.loading_from_payload(payload),
    )


# ---------------------------------------------------------------------------
# Freight quoting (read-only — no booking, no TPO)
# ---------------------------------------------------------------------------

_MT_PER_CONTAINER = 25.0
"""Working assumption for a 40HC of typical bulk commodity — used only to
convert a per-container rate into a per-unit cost for pricing. Real container
plans come from the booked provider at freight time."""


async def quote_freight(req: FreightQuoteRequest) -> FreightQuoteResponse:
    """Quote the lane's freight cost for one provider (read-only).

    Called at negotiation start so the ocean-freight component of a CIF price
    is priced into the margin floor before the first offer.
    """
    import math

    provider = (req.provider or settings.freight_quote_provider).lower()
    connector = get_freight_connector(provider)
    try:
        result = await connector.quote({
            "deal_id": req.deal_id or "",
            "origin_port": req.origin_port or "",
            "destination_port": req.destination_port or "",
            "container_type": req.container_type,
            "hs_code": req.hs_code or "",
            "quantity_mt": req.quantity_mt or 0.0,
            "incoterm": req.incoterm,
        })
    except ConnectorError as exc:
        raise ConnectorCallError(f"Freight quote failed for provider {provider}: {exc}") from exc

    rate = float(result.get("rate_usd") or 0.0)
    qty = float(req.quantity_mt or 0.0)
    containers = max(1, math.ceil(qty / _MT_PER_CONTAINER)) if qty > 0 else 1
    total = round(rate * containers, 2)
    per_unit = round(total / qty, 4) if qty > 0 else None
    return FreightQuoteResponse(
        provider=str(result.get("provider", provider)),
        origin=result.get("origin") or req.origin_port,
        destination=result.get("destination") or req.destination_port,
        container_type=str(result.get("container_type", req.container_type)),
        rate_usd_per_container=rate,
        containers=containers,
        total_freight_usd=total,
        logistics_cost_per_unit_usd=per_unit,
        transit_days=result.get("transit_days"),
        valid_until=result.get("valid_until"),
        stub=bool(result.get("stub", False)),
    )


# ---------------------------------------------------------------------------
# Freight booking
# ---------------------------------------------------------------------------

async def book_freight(req: FreightBookingRequest) -> ThirdPartyOrderResponse:
    """Book the container (see ``_book_freight``), one booking at a time per order."""
    async with _one_order(req, "freight"):
        return await _book_freight(req)


async def _book_freight(req: FreightBookingRequest) -> ThirdPartyOrderResponse:
    """Book a freight container with the configured provider.

    Pre-condition: deal must be in ``QC_PASSED`` state.
    Post: deal → ``IN_TRANSIT``, emits ``freight.booked``.
    """
    await _assert_platform_running(f"Freight booking for deal {req.deal_id}")
    repo = get_repository()

    if req.idempotency_key:
        existing = await _earlier_order(req.idempotency_key)
        if existing is not None:
            return ThirdPartyOrderResponse.from_record(existing)

    deal = await _fetch_deal(req.deal_id)
    deal_status = deal.status.value if hasattr(deal.status, "value") else str(deal.status)
    if deal_status != "QC_PASSED":
        raise InvalidDealState(req.deal_id, deal_status, "QC_PASSED")

    if req.space_tpo_id:
        from . import space
        updated = await space.take(req)
    else:
        updated = await order_ship(req, deal, "FREIGHT")
    result = updated.provider_payload
    from . import freight as freight_mod
    if freight_mod.is_carrier(updated) and not result.get("stub"):
        await freight_mod.sync_shipment(updated, source="booking")
        updated = await repo.get(updated.tpo_id) or updated
    else:
        from shared.orchestration import freight_status
        await freight_status.sync(req.deal_id)

    await _transition_deal(req.deal_id, "IN_TRANSIT", f"Freight booked — ref {updated.ext_ref}")
    await _emit(EventTopic.FREIGHT_BOOKED, req.deal_id, {
        "tpo_id": updated.tpo_id,
        "provider": updated.carrier if updated.provider == "manual" else updated.provider,
        "ext_ref": updated.ext_ref,
        "vessel": updated.vessel or result.get("vessel"),
        "voyage": updated.voyage or result.get("voyage"),
        "etd": updated.etd or result.get("etd"),
        "eta": updated.eta or result.get("eta"),
        "booking_status": updated.booking_status,
        "containers": [c.get("equipment_reference") for c in updated.containers],
        "stub": result.get("stub", False),
    })

    logger.info("ShieldLink: freight booked %s for deal %s (ref=%s)", updated.tpo_id, req.deal_id, updated.ext_ref)
    return ThirdPartyOrderResponse.from_record(updated)


async def order_ship(req: FreightBookingRequest, deal: Any, order_type: str) -> ThirdPartyOrderRecord:
    """Order the containers at the carrier and store the order: the freight booking itself, or (SPACE)
    a reservation made before the goods are loaded. The deal does not move here."""
    repo = get_repository()
    provider = (req.provider or settings.default_freight_provider).lower()
    now = datetime.now(timezone.utc)
    tpo_id = _new_tpo_id("FRT")
    from shared.orchestration import trade_brief
    brief = await trade_brief.brief(req.deal_id)
    origin = req.origin_port or brief.get("port_of_loading")
    destination = req.destination_port or brief.get("port_of_destination")
    note = trade_brief.note(brief, "carrier")

    record = ThirdPartyOrderRecord(
        tpo_id=tpo_id,
        deal_id=req.deal_id,
        order_type=order_type,
        provider=provider,
        status="PENDING",
        incoterm=req.incoterm,
        origin_port=origin,
        destination_port=destination,
        note=note,
        idempotency_key=req.idempotency_key,
        created_at=now,
        updated_at=now,
    )
    await repo.save(record)

    connector = get_freight_connector(provider)
    hs_code = req.hs_code or getattr(deal, "hs_code", "")
    quantity = req.quantity_mt or brief.get("quantity_mt") or getattr(deal, "quantity_mt", None) or 0.0
    from shared import company_profile
    from shared.orchestration import order_lines
    try:
        result = await connector.book({
            "deal_id": req.deal_id,
            "po_number": brief.get("po_id"),
            "origin_port": origin or "",
            "destination_port": destination or "",
            "origin_unlocode": trade_brief.unlocode(origin),
            "destination_unlocode": trade_brief.unlocode(destination),
            "container_type": _iso_equipment(req.container_type),
            "container_numbers": req.container_numbers,
            **_box_plan(req, hs_code, quantity),
            "hs_code": hs_code,
            "hs_codes": order_lines.codes(deal),
            "commodity": brief.get("product"),
            "quantity_mt": quantity,
            **(await _cargo_measure(req.deal_id, hs_code, quantity)),
            "incoterm": req.incoterm,
            "expected_departure_date": req.expected_departure_date,
            "note": note,
            "brief": brief,
            "contacts": [{"name": company_profile.legal_name(),
                          "email": os.getenv("PORTLESS_CONTACT_EMAIL", "").strip(),
                          "phone": os.getenv("PORTLESS_PHONE", "").strip()}],
        })
    except ConnectorError as exc:
        failed = record.model_copy(update={"status": "FAILED", "updated_at": datetime.now(timezone.utc)})
        await repo.save(failed)
        raise ConnectorCallError(f"Freight booking failed for deal {req.deal_id}: {exc}") from exc

    updated = record.model_copy(update={
        "status": "BOOKED",
        "ext_ref": result.get("ext_ref"),
        "carrier": result.get("carrier"),
        "booking_status": result.get("booking_status"),
        "vessel": result.get("vessel"),
        "voyage": result.get("voyage"),
        "container_number": result.get("container_number"),
        "etd": result.get("etd"),
        "eta": result.get("eta"),
        "provider_payload": result,
        "updated_at": datetime.now(timezone.utc),
    })
    await repo.save(updated)
    await provider_connections.note_use(provider)
    return updated


async def book_freight_by_hand(deal_id: str, req: ManualFreightRequest, *, by: str) -> ThirdPartyOrderResponse:
    """Record a booking made outside the platform (forwarder, carrier website) while no carrier account
    is connected. Same conditions and same effect as a booking through the carrier's API: the freight
    gate must be open, which means the container and seal check has passed."""
    await _assert_platform_running(f"Freight booking for deal {deal_id}")
    from services.hitl_approval.service import list_approvals, withdraw_pending
    from shared.orchestration import compliance
    repo = get_repository()
    key = f"manual-freight-{deal_id}-{req.booking_reference}"
    existing = await repo.get_by_idempotency_key(key)
    if existing is not None:
        return ThirdPartyOrderResponse.from_record(existing)
    deal = await _fetch_deal(deal_id)
    deal_status = deal.status.value if hasattr(deal.status, "value") else str(deal.status)
    if deal_status != "QC_PASSED":
        raise InvalidDealState(deal_id, deal_status, "QC_PASSED")
    gates = [a for a in await list_approvals(deal_id=deal_id) if a.action == "BOOK_FREIGHT"]
    usable = [a for a in gates if a.status in ("PENDING", "APPROVED", "AUTO_APPROVED")]
    if not usable:
        raise InvalidDealState(deal_id, "no open BOOK_FREIGHT approval",
                               "the container and seal of the supervised loading on record")
    pending = [a for a in usable if a.status == "PENDING"]
    if len(pending) == len(usable) and any(f.startswith("compliance:") for a in pending for f in a.risk_flags):
        raise InvalidDealState(deal_id, "compliance findings on the BOOK_FREIGHT approval",
                               "that approval decided first")
    blocks = await compliance.open_blocks(deal_id)
    if blocks:
        raise InvalidDealState(deal_id, f"compliance holds: {', '.join(blocks)}", "no open compliance block")
    from shared.orchestration import trade_brief
    brief = await trade_brief.brief(deal_id)
    loading = (await compliance.get_record(deal_id)).loading if compliance.enabled() else None
    boxes = req.container_numbers or (list(loading.container_numbers) if loading else [])
    seals = list(loading.seal_numbers) if loading else []
    etd, eta = (d.isoformat() if d else None for d in (req.etd, req.eta))
    now = datetime.now(timezone.utc)
    record = ThirdPartyOrderRecord(
        tpo_id=_new_tpo_id("FRT"), deal_id=deal_id, order_type="FREIGHT", provider="manual", status="BOOKED",
        ext_ref=req.booking_reference, carrier=req.carrier, vessel=req.vessel, voyage=req.voyage,
        etd=etd, eta=eta, incoterm=brief.get("incoterm") or "FOB",
        origin_port=req.origin_port or brief.get("port_of_loading"),
        destination_port=req.destination_port or brief.get("port_of_destination"),
        container_number=boxes[0] if boxes else None,
        containers=[{"equipment_reference": c, "seal": seals[i] if i < len(seals) else None}
                    for i, c in enumerate(boxes)],
        transport_document_reference=req.bill_of_lading,
        ebl_status="ISSUED" if req.bill_of_lading else None,
        provider_payload={"booked_by": by, "evidence": req.evidence,
                          **({"total_usd": req.cost_usd} if req.cost_usd is not None else {})},
        idempotency_key=key, created_at=now, updated_at=now,
    )
    await repo.save(record)
    await withdraw_pending(deal_id, {"BOOK_FREIGHT"}, f"booked by hand by {by}: {req.carrier} {req.booking_reference}")
    from . import space
    await space.release(deal_id, f"the goods travel with {req.carrier}, booking {req.booking_reference}", keep=req.booking_reference)
    from shared.orchestration import freight_status
    await freight_status.sync(deal_id)
    await _transition_deal(deal_id, "IN_TRANSIT", f"Freight booked by hand: {req.carrier} {req.booking_reference}")
    await _emit(EventTopic.FREIGHT_BOOKED, deal_id, {
        "tpo_id": record.tpo_id, "provider": req.carrier, "ext_ref": req.booking_reference, "vessel": req.vessel,
        "voyage": req.voyage, "etd": etd, "eta": eta, "containers": boxes, "manual": True,
    })
    logger.info("ShieldLink: freight for deal %s booked by hand (%s) by %s", deal_id, req.booking_reference, by)
    return ThirdPartyOrderResponse.from_record(record)


_ISO_EQUIPMENT = {"20GP": "22GP", "20DV": "22GP", "20": "22GP", "40GP": "42GP", "40DV": "42GP", "40": "42GP",
                  "40HC": "45G1", "40HQ": "45G1", "20RF": "22R1", "40RF": "45R1"}


def _box_plan(req: Any, hs_code: str | None, quantity: float) -> dict[str, Any]:
    """How many boxes to book (todo 13.5: a container plan, not a fixed 25 MT per box): the
    stuffed containers when loading was recorded, else the cost sheet's plan for the lot with the
    product's MT per 20' (catalogue). The equipment follows the plan unless the request names one."""
    if req.container_numbers:
        return {"containers": len(req.container_numbers)}
    if not quantity:
        return {}
    from shared.orchestration.trade_costs import container_plan
    try:
        from shared import catalogue
        mt20, kind = catalogue.container_for(hs_code or "")
    except Exception:  # noqa: BLE001
        mt20, kind = None, None
    plan = container_plan(float(quantity), mt20)
    n20, n40 = int(plan["containers_20"]), int(plan["containers_40"])
    out: dict[str, Any] = {"containers": max(1, n20 + n40), "container_plan": plan}
    if not req.container_type:
        reefer = (kind or "").lower() == "reefer"
        size = "40" if n40 >= n20 else "20"
        out["container_type"] = _iso_equipment(f"{size}{'RF' if reefer else ('HC' if size == '40' else 'GP')}")
    return out


def _iso_equipment(container_type: str | None) -> str:
    """Trade names (40HC, 20GP …) → ISO 6346 size-type codes the carrier expects."""
    value = (container_type or "").upper().replace("'", "").replace(" ", "")
    return _ISO_EQUIPMENT.get(value, value or os.getenv("MAERSK_DEFAULT_EQUIPMENT", "42GP"))


# ---------------------------------------------------------------------------
# Freight milestone webhook
# ---------------------------------------------------------------------------

async def handle_freight_milestone(
    ext_ref: str,
    payload: FreightMilestonePayload,
    raw_headers: dict[str, str],
    raw_body: bytes,
    *,
    require_signature: bool = False,
) -> dict[str, str]:
    """Process freight milestone webhook (DEPARTED / IN_TRANSIT / ARRIVED /
    CLEARED / DELIVERED).

    Transitions deal → CLEARED when milestone is ARRIVED or CLEARED (or
    DELIVERED while the deal is still IN_TRANSIT). Emits freight.milestone for
    all milestones; DELIVERED opens the buyer's acceptance window (escrow).
    """
    repo = get_repository()

    orders = [o for o in await repo.list_by_ext_ref(ext_ref) if o.order_type != "SPACE"]  # reserved only: no goods of ours on that ship yet
    orders = _travelling(orders)
    if not orders:
        raise TpoNotFoundError(ext_ref)
    tpo = orders[0]

    connector = get_freight_connector(tpo.provider)
    if not await signature_valid(connector, raw_headers, raw_body, require_signature=require_signature):
        raise WebhookVerifyError(f"Freight webhook signature invalid for ext_ref={ext_ref}")

    return await _apply_to_booking(
        orders, payload.milestone, location=payload.location, timestamp=payload.timestamp,
        notes=payload.notes, source="webhook",
        seal_numbers=payload.seal_numbers, container_number=payload.container_number,
    )


_SHIP_NEWS = ("DEPARTED", "IN_TRANSIT", "ARRIVED")
"""What happens to the ship happens to every order booked on it together; clearance and delivery do not."""


def _travelling(orders: list[ThirdPartyOrderRecord]) -> list[ThirdPartyOrderRecord]:
    """Without the ones taken out of the booking, when others are still in it."""
    return [o for o in orders if o.status not in ("FAILED", "CANCELLED")] or orders[:1]


def _boxes_of(order: ThirdPartyOrderRecord) -> set[str]:
    return {str(x).replace(" ", "").upper() for x in (order.container_number, *(c.get("equipment_reference") for c in order.containers)) if x}


async def _apply_to_booking(
    orders: list[ThirdPartyOrderRecord], milestone: str, *, named: ThirdPartyOrderRecord | None = None,
    seal_numbers: list[str] | None = None, container_number: str | None = None, **news: Any,
) -> dict[str, str]:
    """One piece of carrier news for the orders under one booking number (``shared_booking``). ``named`` is the
    order the news was given for. A box or seal belongs to one order only; clearance and delivery start one
    buyer's days to check the goods, so they never spread to the others."""
    box = (container_number or "").replace(" ", "").upper()
    owner = named or next((o for o in orders if box and box in _boxes_of(o)), None) or (orders[0] if len(orders) == 1 else None)
    if milestone not in _SHIP_NEWS:
        if owner is None:
            raise SharedBookingError(orders, milestone)
        orders = [owner]
    done = [await _apply_milestone(o, milestone, **news, seal_numbers=seal_numbers if o is owner else None,
                                   container_number=container_number if o is owner else None) for o in orders]
    mine = next((d for d in done if owner is not None and d["deal_id"] == owner.deal_id), done[0])
    return {**mine, **({"also": ", ".join(d["deal_id"] for d in done if d is not mine)} if len(done) > 1 else {})}


async def _apply_milestone(
    tpo: ThirdPartyOrderRecord,
    milestone: str,
    *,
    location: str | None = None,
    timestamp: str | None = None,
    notes: str | None = None,
    source: str = "webhook",
    seal_numbers: list[str] | None = None,
    container_number: str | None = None,
) -> dict[str, str]:
    """Record one carrier milestone on the freight order (webhook, tracking
    poll or operator) and move the deal: ARRIVED/CLEARED → CLEARED; DELIVERED
    → CLEARED if still at sea, then ``freight.milestone`` lets the escrow open
    the buyer's acceptance window."""
    repo = get_repository()
    now = datetime.now(timezone.utc)
    ext_ref = tpo.ext_ref or tpo.tpo_id
    prev = tpo.last_milestone
    advance = prev is None or _MILESTONE_ORDER.index(milestone) >= _MILESTONE_ORDER.index(prev)
    if not advance:
        logger.info("ShieldLink: milestone %s for deal %s ignored (already at %s)", milestone, tpo.deal_id, prev)
        return {"status": "ignored", "milestone": milestone, "deal_id": tpo.deal_id, "last_milestone": prev or ""}

    new_status = "IN_PROGRESS" if milestone in ("DEPARTED", "IN_TRANSIT") else "COMPLETED"
    updated = tpo.model_copy(update={
        "status": new_status,
        "last_milestone": milestone,
        "last_milestone_at": now,
        "last_milestone_source": source,
        "delivered_at": now if milestone == "DELIVERED" and tpo.delivered_at is None else tpo.delivered_at,
        "container_number": container_number or tpo.container_number,
        "updated_at": now,
    })
    await repo.save(updated)

    await _emit(EventTopic.FREIGHT_MILESTONE, tpo.deal_id, {
        "tpo_id": tpo.tpo_id,
        "ext_ref": ext_ref,
        "milestone": milestone,
        "location": location,
        "timestamp": timestamp,
        "notes": notes,
        "source": source,
        "delivered_at": updated.delivered_at.isoformat() if updated.delivered_at else None,
        "seal_numbers": list(seal_numbers or []),
        "container_number": container_number,
    })

    if milestone in ("ARRIVED", "CLEARED"):
        try:
            await _transition_deal(tpo.deal_id, "CLEARED", f"Cargo {milestone} — ref {ext_ref}")
            await _emit(EventTopic.CUSTOMS_CLEARED, tpo.deal_id, {
                "tpo_id": tpo.tpo_id,
                "ext_ref": ext_ref,
                "milestone": milestone,
            })
        except Exception as exc:
            logger.error("ShieldLink: CLEARED transition failed for deal %s: %s", tpo.deal_id, exc)
    elif milestone == "DELIVERED":
        # Delivery without an earlier ARRIVED/CLEARED event (tracking actors
        # often report only the latest state): clear the deal first.
        try:
            deal = await _fetch_deal(tpo.deal_id)
            deal_status = deal.status.value if hasattr(deal.status, "value") else str(deal.status)
            if deal_status == "IN_TRANSIT":
                await _transition_deal(tpo.deal_id, "CLEARED", f"Cargo DELIVERED — ref {ext_ref}")
                await _emit(EventTopic.CUSTOMS_CLEARED, tpo.deal_id, {
                    "tpo_id": tpo.tpo_id, "ext_ref": ext_ref, "milestone": milestone,
                })
        except Exception as exc:
            logger.error("ShieldLink: CLEARED-on-delivery transition failed for deal %s: %s", tpo.deal_id, exc)

    from shared.orchestration import freight_status
    await freight_status.sync(tpo.deal_id)
    logger.info("ShieldLink: milestone %s (%s) for deal %s", milestone, source, tpo.deal_id)
    return {"status": "ok", "milestone": milestone, "deal_id": tpo.deal_id}


async def record_milestone(ref: str, req: RecordMilestoneRequest) -> dict[str, str]:
    """Operator / tracking-poll milestone by TPO id or carrier reference (no
    provider signature — the caller is already authenticated)."""
    repo = get_repository()
    named = await repo.get(ref)
    orders = [o for o in await repo.list_by_ext_ref((named.ext_ref or "") if named else ref) if o.order_type == "FREIGHT"] if (
        named is None or named.ext_ref) else []
    orders = _travelling(orders)
    if named is not None:   # the others of its booking: same number at the same line, entered by hand
        orders = [named, *(o for o in orders if o.tpo_id != named.tpo_id and named.provider == "manual" == o.provider
                           and (o.carrier or "").lower() == (named.carrier or "").lower())]
    if not orders or orders[0].order_type != "FREIGHT":
        raise TpoNotFoundError(ref)
    return await _apply_to_booking(
        orders, req.milestone, named=named, location=req.location, timestamp=req.timestamp, notes=req.notes, source=req.source,
        seal_numbers=req.seal_numbers, container_number=req.container_number,
    )


async def _cargo_measure(deal_id: str, hs_code: str, quantity: float) -> dict[str, Any]:
    """Packages, gross kg and CBM from the agreed packing spec (cbm.py) for the carrier booking."""
    try:
        from agents.negotiation_agent.repository import get_repository as neg_repo  # type: ignore[import]
        from shared import catalogue
        from shared.orchestration import cbm
        session = await neg_repo().get_session_by_deal(deal_id)
        line = catalogue.line_for(hs_code or "")
        calc = cbm.shipment(getattr(session, "packing", None), quantity, getattr(line, "m3_per_mt", None) if line else None)
        return {k: calc[k] for k in ("packages", "gross_kg", "cbm") if calc.get(k)}
    except Exception:  # noqa: BLE001
        return {}


_PHASE_SERVICE = {"DUPRO": "DURING_PRODUCTION_INSPECTION", "PSI": "PRE_SHIPMENT_INSPECTION",
                  "PEO": "PRE_CUSTOMS_CLEARANCE_INSPECTION"}


def _qc_services(phase: str = "PSI") -> list[str]:
    """The services booked for a phase; the PSI also supervises the stuffing and sealing."""
    from shared.orchestration.compliance import loading_check_required
    services = [_PHASE_SERVICE.get(phase, "PRE_SHIPMENT_INSPECTION")]
    if phase == "PSI" and loading_check_required():
        services.append("LOADING_SUPERVISION")
    return services


async def record_loading(deal_id: str, req: LoadingRecordRequest) -> dict[str, Any]:
    """Store the supervised-loading record (container, seal, loaded quantity)
    and emit ``shipment.loading_recorded`` — the shipment compliance check then
    decides whether the QC tranche and the freight booking go ahead."""
    from shared.orchestration import compliance, order_lines
    deal = await _fetch_deal(deal_id)
    lines = order_lines.loaded_lines(deal, [x.model_dump() for x in req.lines]) if req.lines else []
    if lines:
        req = req.model_copy(update={"loaded_quantity_mt": round(sum(x["loaded_mt"] for x in lines), 3)})
    rec = await compliance.record_loading(deal_id, compliance.LoadingRecord(
        container_numbers=req.container_numbers, seal_numbers=req.seal_numbers,
        loaded_quantity_mt=req.loaded_quantity_mt, lines=lines, hs_code=req.hs_code,
        goods_description=req.goods_description, inspector_ref=req.inspector_ref,
        photos=req.photos, container_surveys=req.container_surveys, source=req.source,
    ))
    await _emit(EventTopic.LOADING_RECORDED, deal_id, {
        "container_numbers": rec.loading.container_numbers if rec.loading else [],
        "seal_numbers": rec.loading.seal_numbers if rec.loading else [],
        "source": req.source,
    })
    logger.info("ShieldLink: loading recorded for deal %s (seals %s)", deal_id,
                rec.loading.seal_numbers if rec.loading else [])
    return {"status": "ok", "deal_id": deal_id,
            "loading": rec.loading.model_dump(mode="json") if rec.loading else None}


TRACKING_STAFF_ONLY = "tracking: staff milestones only"


async def _note_staff_milestones_only(deal_id: str, why: str = "") -> None:
    """Say on the deal that (and why) its box is not tracked, so milestones come from staff
    (``POST /shield-link/freight/{ref}/milestone``) or the forwarder webhook. Never raises."""
    try:
        from services.deals.repository import get_repository as deals_repo  # type: ignore[import]
        await deals_repo().set_fields(deal_id, {"freight_status_detail": TRACKING_STAFF_ONLY + (f" ({why})" if why else "")})
    except Exception as exc:  # noqa: BLE001
        logger.debug("ShieldLink: tracking note not written for %s: %s", deal_id, exc)


async def poll_tracking(deal_id: str) -> dict[str, Any]:
    """Ask the carrier-tracking actor where the deal's container is and record
    the latest milestone. Returns ``{"status": ...}`` — ``no_booking`` /
    ``no_reference`` / ``stub`` (actor not configured) / ``source_refused`` (the
    tracker refused the run) / ``not_tracked`` (this shipping line needs its free key, or is not read
    yet) / ``no_event`` / ``unchanged`` / ``ok``.
    Never raises: a tracking failure must not break the watcher sweep."""
    repo = get_repository()
    orders = await repo.list_by_deal(deal_id)
    tpo = next((o for o in reversed(orders) if o.order_type == "FREIGHT" and o.status not in ("FAILED", "CANCELLED")), None)
    if tpo is None:
        return {"status": "no_booking", "deal_id": deal_id}
    if not (tpo.container_number or tpo.ext_ref):
        return {"status": "no_reference", "deal_id": deal_id, "tpo_id": tpo.tpo_id}
    from . import freight as freight_mod
    if freight_mod.is_carrier(tpo):  # the carrier's own Track & Trace API
        result = await freight_mod.sync_shipment(tpo, source="poll")
        return {**result, "tpo_id": tpo.tpo_id, "status": result.get("status") if not result.get("milestone") else "ok"}
    try:
        from shared.connectors.registry import get_connector
        connector = get_connector("apify_carrier_tracking")
        result = await connector.quote({
            "container_number": tpo.container_number,
            "booking_ref": tpo.ext_ref,
            "carrier": tpo.provider_payload.get("carrier") or tpo.provider,
            "reference": deal_id,
        })
    except Exception as exc:  # noqa: BLE001
        logger.warning("ShieldLink: tracking poll failed for deal %s: %s", deal_id, exc)
        return {"status": "error", "deal_id": deal_id, "error": str(exc)}
    if result.get("stub"):
        return {"status": "stub", "deal_id": deal_id, "tpo_id": tpo.tpo_id}
    if result.get("source_refused"):
        await _note_staff_milestones_only(deal_id)
        return {"status": "source_refused", "deal_id": deal_id, "tpo_id": tpo.tpo_id,
                "detail": result.get("detail"), "paused": bool(result.get("paused"))}
    shipment = next((s for s in result.get("shipments") or [] if s.get("milestone")), None)
    if shipment is None:
        unread = next((n for n in result.get("not_tracked") or [] if n.get("problem") in ("needs_key", "by_hand")), None)
        if unread:  # this line gives no automatic answer: staff read on the order what to do
            await _note_staff_milestones_only(deal_id, unread["detail"])
            return {"status": "not_tracked", "deal_id": deal_id, "tpo_id": tpo.tpo_id, "detail": unread["detail"]}
        return {"status": "no_event", "deal_id": deal_id, "tpo_id": tpo.tpo_id,
                **({"detail": result["not_tracked"][0].get("detail")} if result.get("not_tracked") else {})}
    await provider_connections.note_use("carrier_tracking")
    milestone = shipment["milestone"]
    if tpo.last_milestone == milestone:
        return {"status": "unchanged", "deal_id": deal_id, "milestone": milestone}
    applied = await _apply_milestone(
        tpo, milestone, location=shipment.get("location"), timestamp=shipment.get("timestamp"),
        notes=shipment.get("raw_status"), source="tracking",
    )
    return {**applied, "tpo_id": tpo.tpo_id}


# ---------------------------------------------------------------------------
# CHA filing
# ---------------------------------------------------------------------------

async def file_cha(req: ChaFilingRequest) -> ThirdPartyOrderResponse:
    """File at customs (see ``_file_cha``), one filing at a time per order."""
    async with _one_order(req, "customs"):
        return await _file_cha(req)


async def _file_cha(req: ChaFilingRequest) -> ThirdPartyOrderResponse:
    """Submit customs docs to ICEGATE via registered CHA.

    Only for goods that passed QC and have not finished their journey
    (``CUSTOMS_FILING_STATUSES``); it can run alongside freight booking.
    Emits customs.filed.
    """
    await _assert_platform_running(f"Customs filing for deal {req.deal_id}")
    repo = get_repository()

    if req.idempotency_key:
        existing = await _earlier_order(req.idempotency_key)
        if existing is not None:
            return ThirdPartyOrderResponse.from_record(existing)

    deal = await _fetch_deal(req.deal_id)
    deal_status = deal.status.value if hasattr(deal.status, "value") else str(deal.status)
    if deal_status not in CUSTOMS_FILING_STATUSES:
        raise InvalidDealState(req.deal_id, deal_status, " or ".join(sorted(CUSTOMS_FILING_STATUSES)))
    now = datetime.now(timezone.utc)
    tpo_id = _new_tpo_id("CHA")

    record = ThirdPartyOrderRecord(
        tpo_id=tpo_id,
        deal_id=req.deal_id,
        order_type="CHA",
        provider=req.provider,
        status="PENDING",
        idempotency_key=req.idempotency_key,
        created_at=now,
        updated_at=now,
    )
    await repo.save(record)

    from shared.connectors.shields import IcegateConnector
    connector = IcegateConnector()
    try:
        from shared.orchestration import order_lines, trade_brief
        result = await connector.book({
            "deal_id": req.deal_id,
            "documents": req.documents,
            "rodtep_declaration": req.rodtep_declaration,
            "hs_code": getattr(deal, "hs_code", ""),
            "items": [x.model_dump(include={"line_no", "product", "hs_code", "quantity_mt"}) for x in order_lines.lines_of(deal)],
            "note": trade_brief.note(await trade_brief.brief(req.deal_id), "customs"),
        })
    except ConnectorError as exc:
        failed = record.model_copy(update={"status": "FAILED", "updated_at": datetime.now(timezone.utc)})
        await repo.save(failed)
        raise ConnectorCallError(f"CHA filing failed for deal {req.deal_id}: {exc}") from exc

    updated = record.model_copy(update={
        "status": "COMPLETED",
        "ext_ref": result.get("shipping_bill_number"),
        "provider_payload": result,
        "updated_at": datetime.now(timezone.utc),
    })
    await repo.save(updated)
    await provider_connections.note_use("icegate")

    await _emit(EventTopic.CUSTOMS_FILED, req.deal_id, {
        "tpo_id": tpo_id,
        "shipping_bill_number": result.get("shipping_bill_number"),
        "let_export_order": result.get("let_export_order"),
        "stub": result.get("stub", False),
    })

    logger.info("ShieldLink: CHA filed %s for deal %s", tpo_id, req.deal_id)
    return ThirdPartyOrderResponse.from_record(updated)


async def record_manual_customs(deal_id: str, *, shipping_bill_number: str, shipping_bill_date: str,
                                let_export_order_date: str | None, port: str | None, by: str,
                                evidence: str | None = None) -> ThirdPartyOrderResponse:
    """The customs broker (CHA) filed the Shipping Bill by hand while ICEGATE is not connected:
    staff record its number, date, the Let Export Order date and the evidence (todo: manual CHA
    process). Same effect as an ICEGATE filing — ``customs.filed`` — and the realisation clock
    for the export proceeds starts from the Shipping Bill date (realisation.py)."""
    repo = get_repository()
    key = f"manual-cha-{deal_id}-{shipping_bill_number}"
    existing = await repo.get_by_idempotency_key(key)
    if existing is not None:
        return ThirdPartyOrderResponse.from_record(existing)
    deal = await _fetch_deal(deal_id)
    deal_status = deal.status.value if hasattr(deal.status, "value") else str(deal.status)
    if deal_status not in CUSTOMS_FILING_STATUSES and deal_status != "PAID":
        raise InvalidDealState(deal_id, deal_status, " or ".join(sorted(CUSTOMS_FILING_STATUSES)))
    now = datetime.now(timezone.utc)
    payload = {"shipping_bill_number": shipping_bill_number, "shipping_bill_date": shipping_bill_date,
               "let_export_order_date": let_export_order_date, "port": port, "evidence": evidence,
               "filed_by": "cha_manual", "recorded_by": by}
    record = ThirdPartyOrderRecord(
        tpo_id=_new_tpo_id("CHA"), deal_id=deal_id, order_type="CHA", provider="cha_manual", status="COMPLETED",
        ext_ref=shipping_bill_number, provider_payload=payload, idempotency_key=key, created_at=now, updated_at=now,
    )
    await repo.save(record)
    await _emit(EventTopic.CUSTOMS_FILED, deal_id, {
        "tpo_id": record.tpo_id, "shipping_bill_number": shipping_bill_number,
        "let_export_order": let_export_order_date, "manual": True,
    })
    logger.info("ShieldLink: manual CHA filing %s recorded for deal %s by %s", shipping_bill_number, deal_id, by)
    return ThirdPartyOrderResponse.from_record(record)


# ---------------------------------------------------------------------------
# Read helpers
# ---------------------------------------------------------------------------

async def get_tpo(tpo_id: str) -> ThirdPartyOrderResponse:
    repo = get_repository()
    tpo = await repo.get(tpo_id)
    if tpo is None:
        raise TpoNotFoundError(tpo_id)
    return ThirdPartyOrderResponse.from_record(tpo)


async def list_deal_orders(deal_id: str) -> DealOrdersResponse:
    repo = get_repository()
    orders = await repo.list_by_deal(deal_id)
    return DealOrdersResponse(
        deal_id=deal_id,
        orders=[ThirdPartyOrderResponse.from_record(o) for o in orders],
    )
