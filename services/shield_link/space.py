"""Ship space reserved before the goods are loaded (owner's rule 2027-01-01).

Booking a ship only after the inspection costs a week or two of waiting for the next free one. So once
the inspection date is fixed, a person is asked to reserve space for the days after it:

  ``ask``       the pre-shipment inspection is booked (every supplier's, for a several-suppliers order)
                → ``RESERVE_SHIP_SPACE`` (L0): route, dates, cheapest quote
  ``reserve``   approved → booked at the carrier, kept as an order of type ``SPACE``. The deal does not
                move and nothing that reads freight orders sees it. The supplier gets the booking number
  ``take``      the goods passed and are sealed in their containers → the same order becomes the
                ``FREIGHT`` order (``BOOK_FREIGHT`` with ``space_tpo_id``)
  ``release``   the inspection failed, the order ended or the goods travel another way → cancelled at the
                carrier; what that costs is entered by staff and counted in the deal's costs
  ``check``     deal watcher: reads the carrier, asks to move the space when the inspection is later than
                the ship, warns before a ship leaves without the goods

A no to the question costs nothing: the freight is then booked after the loading, as before.
``FREIGHT_RESERVE_BEFORE_LOADING`` switches it off.
"""
from __future__ import annotations

import logging
import os
from datetime import UTC, date, datetime, timedelta
from typing import Any

from shared.domain.events import EventTopic

from .repository import get_repository
from .schemas import FreightBookingRequest, ManualFreightRequest, ThirdPartyOrderRecord, ThirdPartyOrderResponse

logger = logging.getLogger(__name__)

ACTION = "RESERVE_SHIP_SPACE"
ORDER = "SPACE"
_OPEN = ("BOOKED", "IN_PROGRESS")
_WAITING = "SUPPLIER_DISPATCH_READY"


def enabled() -> bool:
    return os.getenv("FREIGHT_RESERVE_BEFORE_LOADING", "true").strip().lower() not in ("0", "false", "no", "off")


def _days(name: str, default: int) -> int:
    try:
        return max(0, int(os.getenv(name, "") or default))
    except ValueError:
        return default


def days_after_inspection() -> int:
    """Days from the inspection to the ship: the report, the loading, customs and the port's closing day."""
    return _days("FREIGHT_SPACE_DAYS_AFTER_INSPECTION", 7)


def least_days() -> int:
    """A ship that leaves sooner than this after the inspection cannot be caught."""
    return _days("FREIGHT_SPACE_MIN_DAYS", 3)


def _now() -> datetime:
    return datetime.now(UTC)


def _status(deal: Any) -> str:
    return str(getattr(deal.status, "value", deal.status))


def _date(value: Any) -> date | None:
    try:
        return date.fromisoformat(str(value)[:10]) if value else None
    except ValueError:
        return None


async def _deal(deal_id: str) -> Any:
    from services.deals.service import get_deal  # type: ignore[import]
    return await get_deal(deal_id)


async def live(deal_id: str) -> ThirdPartyOrderRecord | None:
    """The space held for this deal, or None."""
    rows = [o for o in await get_repository().list_by_deal(deal_id) if o.order_type == ORDER and o.status in _OPEN]
    return max(rows, key=lambda o: o.created_at) if rows else None


async def inspection(deal: Any) -> tuple[date, str] | None:
    """The day the last supplier's goods are inspected and that order's id. None while one is not booked."""
    from shared.orchestration import supplier_legs
    rows = [o for o in await get_repository().list_by_deal(deal.deal_id)
            if o.order_type == "QC" and (o.inspection_type or "PSI") == "PSI" and o.status in ("BOOKED", "IN_PROGRESS", "COMPLETED")
            and _date(o.inspection_date)]
    if supplier_legs.is_multi(deal):
        legs = {x.leg_id for x in supplier_legs.active_legs(deal)}
        rows = [o for o in rows if o.leg_id in legs]
        if {o.leg_id for o in rows} != legs:
            return None
    if not rows:
        return None
    last = max(rows, key=lambda o: str(o.inspection_date))
    return _date(last.inspection_date), last.tpo_id  # type: ignore[return-value]


async def expected(deal: Any) -> date | None:
    """Goods not loaded yet but with a fixed inspection: the first day a ship is wanted. None otherwise."""
    if not enabled() or _status(deal) != _WAITING:
        return None
    found = await inspection(deal)
    return found[0] + timedelta(days=days_after_inspection()) if found else None


def too_early(order: ThirdPartyOrderRecord, inspected: date) -> bool:
    """Pure: the reserved ship leaves before these goods can be on it."""
    leaves = _date(order.etd)
    return leaves is not None and leaves < inspected + timedelta(days=least_days())


# -- ask --------------------------------------------------------------------------

async def ask(deal_id: str) -> Any | None:
    """Ask a person to reserve space for the inspected goods, once per inspection date."""
    if not enabled():
        return None
    deal = await _deal(deal_id)
    if _status(deal) != _WAITING:
        return None
    found = await inspection(deal)
    if found is None:
        return None
    day, qc_id = found
    held = await live(deal_id)
    from services.hitl_approval.service import withdraw_pending  # type: ignore[import]
    from shared.orchestration import continuations
    if held is not None and not too_early(held, day):
        return None
    key = f"auto-space-gate-{qc_id}-{day.isoformat()}"
    await withdraw_pending(deal_id, {ACTION}, "the inspection has another date now",
                           only={a.approval_id for a in await _pending(deal_id) if a.idempotency_key != key})
    leaves = day + timedelta(days=days_after_inspection())
    offer = await continuations.freight_offer(deal)
    price = offer.get("freight_cost_usd")
    moved = (f" The space held now ({held.carrier or held.provider}, booking {held.ext_ref}, leaves {held.etd}) is too early: it is "
             "cancelled, which can cost a fee.") if held else ""
    return await continuations._create_gate(
        deal_id, ACTION,
        summary=(f"{'Move the' if held else 'Reserve'} space on a ship for deal {deal_id}: {offer.get('origin_port')} to "
                 f"{offer.get('destination_port') or 'the port the buyer names'}, leaving on or after {leaves.isoformat()}. "
                 f"The inspection is on {day.isoformat()}"
                 + (f"; cheapest quote {offer['provider']} USD {price:,.0f}" if price else "")
                 + ". The goods are loaded only after they pass; if they fail, giving the space back can cost a fee." + moved),
        financial_impact_usd=price,
        callback_payload={**offer, "deal_id": deal_id, "incoterm": "FOB", "expected_departure_date": leaves.isoformat(),
                          "inspection_date": day.isoformat(), "idempotency_key": f"auto-space-{qc_id}-{day.isoformat()}"},
        idempotency_key=key, deal=deal,
        risk_flags=["email_quote_cheaper"] if offer.get("email_quote_cheaper") else None,
    )


async def _pending(deal_id: str) -> list[Any]:
    from services.hitl_approval.repository import get_repository as approvals  # type: ignore[import]
    return [a for a in await approvals().list_by_deal(deal_id) if a.action == ACTION and a.status == "PENDING"]


# -- reserve ------------------------------------------------------------------------

async def reserve(payload: dict[str, Any]) -> ThirdPartyOrderResponse:
    """``RESERVE_SHIP_SPACE`` approved → hold the space at the carrier."""
    from shared import leader_lock

    from . import service as sl
    req = FreightBookingRequest(**payload)
    await sl._assert_platform_running(f"Ship space for deal {req.deal_id}")
    async with leader_lock.one_at_a_time(f"space:{req.deal_id}"):
        if req.idempotency_key and (done := await sl._earlier_order(req.idempotency_key)) is not None:
            return ThirdPartyOrderResponse.from_record(done)
        deal = await _deal(req.deal_id)
        if _status(deal) != _WAITING:
            raise sl.InvalidDealState(req.deal_id, _status(deal), "an inspection that is booked and not done")
        held = await live(req.deal_id)
        order = await sl.order_ship(req, deal, ORDER)
        if held is not None:  # the new space is certain before the old one is given back
            await _give_back(held, "the inspection has another date now")
    order = await _read(order) or order
    await _tell_supplier(deal, order)
    logger.info("ShipSpace: %s reserved for deal %s (%s)", order.ext_ref, req.deal_id, order.etd)
    return ThirdPartyOrderResponse.from_record(order)


async def reserve_by_hand(deal_id: str, req: ManualFreightRequest, *, by: str) -> ThirdPartyOrderResponse:
    """Space reserved with a forwarder or on the carrier's website, entered by staff or by the forwarder."""
    from services.hitl_approval.service import withdraw_pending  # type: ignore[import]
    from shared import leader_lock
    from shared.orchestration import trade_brief

    from . import service as sl
    await sl._assert_platform_running(f"Ship space for deal {deal_id}")
    repo, key = get_repository(), f"manual-space-{deal_id}-{req.booking_reference}"
    async with leader_lock.one_at_a_time(f"space:{deal_id}"):
        if (done := await repo.get_by_idempotency_key(key)) is not None:
            return ThirdPartyOrderResponse.from_record(done)
        deal = await _deal(deal_id)
        if _status(deal) != _WAITING:
            raise sl.InvalidDealState(deal_id, _status(deal), "an inspection that is booked and not done")
        brief, now = await trade_brief.brief(deal_id), _now()
        held = await live(deal_id)
        order = ThirdPartyOrderRecord(
            tpo_id=sl._new_tpo_id("FRT"), deal_id=deal_id, order_type=ORDER, provider="manual", status="BOOKED",
            ext_ref=req.booking_reference, carrier=req.carrier, vessel=req.vessel, voyage=req.voyage,
            etd=req.etd.isoformat() if req.etd else None, eta=req.eta.isoformat() if req.eta else None,
            incoterm=brief.get("incoterm") or "FOB", origin_port=req.origin_port or brief.get("port_of_loading"),
            destination_port=req.destination_port or brief.get("port_of_destination"),
            containers=[{"equipment_reference": c} for c in req.container_numbers],
            provider_payload={"booked_by": by, "evidence": req.evidence,
                              **({"total_usd": req.cost_usd} if req.cost_usd is not None else {})},
            idempotency_key=key, created_at=now, updated_at=now)
        await repo.save(order)
        if held is not None:
            await _give_back(held, f"space is held with {req.carrier} now")
    await withdraw_pending(deal_id, {ACTION}, f"reserved by {by}: {req.carrier} {req.booking_reference}")
    await _tell_supplier(deal, order)
    return ThirdPartyOrderResponse.from_record(order)


# -- take: the goods travel in it -----------------------------------------------------

def usable(order: ThirdPartyOrderRecord | None, today: date | None = None) -> bool:
    """Pure: this space can still carry the goods."""
    if order is None or order.booking_status in ("REJECTED", "CANCELLED"):
        return False
    leaves = _date(order.etd)
    return leaves is None or leaves >= (today or _now().date())


async def for_loaded_goods(deal: Any) -> ThirdPartyOrderRecord | None:
    """The goods have passed: the space to use, read afresh. One that is gone is given back."""
    from services.hitl_approval.service import withdraw_pending  # type: ignore[import]
    held = await live(deal.deal_id)
    if held is None and not enabled():
        return None
    await withdraw_pending(deal.deal_id, {ACTION}, "the goods have passed the inspection: the freight is booked now")
    if held is None:
        return None
    held = await _read(held)
    if usable(held):
        return held
    await release(deal.deal_id, "the ship left before the goods were loaded")
    return None


async def take(req: FreightBookingRequest) -> ThirdPartyOrderRecord:
    """The reserved order becomes the freight booking of the loaded and sealed containers."""
    from .service import InvalidDealState
    held = await live(req.deal_id)
    if held is None or held.tpo_id != req.space_tpo_id or not usable(held):
        raise InvalidDealState(req.deal_id, "the reserved ship space is gone", "space that is still held: press Continue deal to book again")
    known = {c.get("equipment_reference"): c for c in held.containers}
    boxes = [{**known.get(c, {}), "equipment_reference": c, "seal": req.seal_numbers[i] if i < len(req.seal_numbers) else None}
             for i, c in enumerate(req.container_numbers)] or held.containers
    order = held.model_copy(update={
        "order_type": "FREIGHT", "containers": boxes, "container_number": boxes[0]["equipment_reference"] if boxes else held.container_number,
        "idempotency_key": req.idempotency_key or held.idempotency_key, "updated_at": _now()})
    await get_repository().save(order)
    return order


# -- release ----------------------------------------------------------------------------

async def release(deal_id: str, reason: str, *, keep: str | None = None) -> int:
    """Give back every space held for the deal and withdraw the open question. ``keep``: the booking
    number the goods do travel under."""
    from services.hitl_approval.service import withdraw_pending  # type: ignore[import]
    rows = [o for o in await get_repository().list_by_deal(deal_id) if o.order_type == ORDER and o.status in _OPEN]
    if any(await _pending(deal_id)):
        await withdraw_pending(deal_id, {ACTION}, reason)
    for order in rows:
        await _give_back(order, reason, at_carrier=order.ext_ref != keep)
    if rows and keep is None:
        await _tell_supplier(await _deal(deal_id), rows[-1], cancelled=True)
    return len(rows)


async def _give_back(order: ThirdPartyOrderRecord, reason: str, *, at_carrier: bool = True, fee_usd: float | None = None) -> None:
    from shared.connectors.payments import ConnectorError
    from shared.connectors.shields import get_freight_connector

    from . import service as sl
    problem = None
    others = sorted({o.deal_id for o in await get_repository().list_by_ext_ref(order.ext_ref or "") if o.deal_id != order.deal_id
                     and o.status not in ("FAILED", "CANCELLED")}) if order.ext_ref else []
    if at_carrier and others:   # booked together: the others keep their containers
        problem = f"the booking also carries {', '.join(others)}, so take out only the containers of this order"
    elif at_carrier:
        connector = get_freight_connector(order.provider) if order.provider != "manual" else None
        if connector is None or not hasattr(connector, "cancel"):
            problem = "it was not booked through the platform"
        else:
            try:
                await connector.cancel(order.ext_ref)
            except ConnectorError as exc:
                problem = str(exc)
    await get_repository().save(order.model_copy(update={
        "status": "CANCELLED", "updated_at": _now(),
        "provider_payload": {**order.provider_payload, "given_back": reason,
                             **({"tell_carrier": True} if problem else {}),
                             **({"cancel_fee_usd": fee_usd} if fee_usd is not None else {})}}))
    if problem:
        await sl._emit(EventTopic.DEAL_EXCEPTION, order.deal_id, {
            "stage": f"SHIP_SPACE:cancel_{order.tpo_id}", "category": "FREIGHT_DELAY",
            "error": f"Cancel booking {order.ext_ref} with {order.carrier or order.provider} yourself ({problem}). Reason: {reason}",
            "action_required": "cancel_the_ship_space_with_the_carrier", "tpo_id": order.tpo_id})


async def cancel_by_hand(deal_id: str, *, reason: str, fee_usd: float | None = None) -> dict[str, Any]:
    order = await live(deal_id)
    if order is None:
        raise LookupError("no ship space is held for this deal")
    await _give_back(order, reason, fee_usd=fee_usd)
    await _tell_supplier(await _deal(deal_id), order, cancelled=True)
    return await view(deal_id)


async def record_fee(deal_id: str, *, fee_usd: float, evidence: str) -> dict[str, Any]:
    """What the carrier charged for the space given back last."""
    rows = [o for o in await get_repository().list_by_deal(deal_id) if o.order_type == ORDER and o.status == "CANCELLED"]
    if not rows:
        raise LookupError("no ship space of this deal was given back")
    order = max(rows, key=lambda o: o.updated_at)
    await get_repository().save(order.model_copy(update={"updated_at": _now(), "provider_payload": {
        **order.provider_payload, "cancel_fee_usd": round(fee_usd, 2), "cancel_fee_evidence": evidence}}))
    return await view(deal_id)


# -- watch ---------------------------------------------------------------------------------

async def _read(order: ThirdPartyOrderRecord) -> ThirdPartyOrderRecord:
    """What the carrier says about the space. A carrier that does not answer changes nothing."""
    from shared.connectors.payments import ConnectorError
    from shared.connectors.shields import get_freight_connector

    from . import freight
    from . import service as sl
    if order.provider not in freight.CARRIER_PROVIDERS or not order.ext_ref:
        return order
    try:
        booking = await get_freight_connector(order.provider).status(order.ext_ref)
    except ConnectorError as exc:
        logger.warning("ShipSpace: %s of deal %s not read: %s", order.ext_ref, order.deal_id, exc)
        return order
    if booking.get("stub"):
        return order
    plan = (booking.get("transportPlan") or [{}])[0] or {}
    status = booking.get("bookingStatus") or order.booking_status
    refused = status in ("REJECTED", "CANCELLED")
    updated = order.model_copy(update={
        "booking_status": status, "carrier": booking.get("carrierCode") or order.carrier,
        "vessel": plan.get("vesselName") or order.vessel, "voyage": plan.get("carrierExportVoyageNumber") or order.voyage,
        "etd": (plan.get("plannedDepartureDate") or "")[:10] or order.etd, "eta": (plan.get("plannedArrivalDate") or "")[:10] or order.eta,
        "containers": freight._containers(booking, [], order.containers, {}),
        "status": "CANCELLED" if refused else order.status, "last_polled_at": _now(), "updated_at": _now()})
    await get_repository().save(updated)
    if refused:
        await sl._emit(EventTopic.DEAL_EXCEPTION, order.deal_id, {
            "stage": f"SHIP_SPACE:{status.lower()}", "category": "FREIGHT_DELAY",
            "error": f"{(order.carrier or order.provider).title()} {status.lower()} the reserved space {order.ext_ref}. "
                     "The freight is booked after the loading, or reserve another ship on the deal page",
            "action_required": "reserve_another_ship", "tpo_id": order.tpo_id})
    return updated


async def check(deal: Any, now: datetime | None = None, *, force: bool = False) -> str | None:
    """Deal watcher, while the goods are not loaded: keep the space and the inspection date together."""
    from . import freight
    from . import service as sl
    if not enabled() or _status(deal) not in (_WAITING, "QC_PASSED"):
        return None
    held = await live(deal.deal_id)
    if held is None:
        return "asked" if await ask(deal.deal_id) else None
    read_at = held.last_polled_at
    if read_at is not None and read_at.tzinfo is None:
        read_at = read_at.replace(tzinfo=UTC)
    if force or read_at is None or _now() - read_at >= timedelta(minutes=freight.poll_minutes()):
        before = (held.vessel, held.etd)
        held = await _read(held)
        if held.status not in _OPEN:
            return "refused"
        if (held.vessel, held.etd) != before:
            await _tell_supplier(deal, held)
    today, leaves = (now or _now()).date(), _date(held.etd)
    if leaves is not None and leaves < today:
        await release(deal.deal_id, "the ship left before the goods were loaded")
        return "missed"
    if await ask(deal.deal_id) is not None:
        return "asked"
    if leaves is not None and leaves <= today + timedelta(days=1) and held.provider_payload.get("said_leaving") != held.etd:
        await get_repository().save(held.model_copy(update={"provider_payload": {**held.provider_payload, "said_leaving": held.etd}}))
        await sl._emit(EventTopic.DEAL_EXCEPTION, deal.deal_id, {
            "stage": f"SHIP_SPACE:leaves_{leaves}", "category": "FREIGHT_DELAY",
            "error": f"The reserved ship {held.vessel or held.ext_ref} leaves on {leaves} and the goods are not loaded yet. "
                     "Ask the carrier for the next ship, or cancel the space on the deal page",
            "action_required": "move_or_cancel_the_ship_space", "tpo_id": held.tpo_id})
        return "leaves_soon"
    return None


# -- views and notices -------------------------------------------------------------------------

async def _tell_supplier(deal: Any, order: ThirdPartyOrderRecord, *, cancelled: bool = False) -> None:
    from shared.orchestration import notifications
    try:
        await notifications.notify_ship_space(deal, order, cancelled=cancelled)
    except Exception as exc:  # noqa: BLE001 - a notice never undoes a booking
        logger.error("ShipSpace: supplier of %s not told: %s", deal.deal_id, exc)


async def view(deal_id: str) -> dict[str, Any]:
    """For the shipment card: the space held, or the last one given back."""
    rows = sorted((o for o in await get_repository().list_by_deal(deal_id) if o.order_type == ORDER), key=lambda o: o.created_at)
    if not rows:
        return {"deal_id": deal_id, "space": None}
    order = next((o for o in reversed(rows) if o.status in _OPEN), rows[-1])
    kept = order.provider_payload or {}
    return {"deal_id": deal_id, "space": {
        "tpo_id": order.tpo_id, "held": order.status in _OPEN, "carrier": order.carrier or order.provider, "booking_reference": order.ext_ref,
        "booking_status": order.booking_status, "vessel": order.vessel, "voyage": order.voyage, "etd": order.etd, "eta": order.eta,
        "containers": [c.get("equipment_reference") for c in order.containers], "given_back": kept.get("given_back"),
        "tell_carrier": bool(kept.get("tell_carrier")), "cancel_fee_usd": kept.get("cancel_fee_usd")}}
