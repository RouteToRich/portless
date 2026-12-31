"""A deal whose records are ahead of its status, or whose next step was never started.

Every step writes its record first (invoice, escrow, order, inspection result), then moves the deal,
then publishes the event that starts the next step. A server stopped between two of these leaves a
deal that waits for ever for something that has already happened. This finds such deals:

- the record is there, the status is not → the deal is moved (``fact_ahead``);
- the status is there, its event was never stored → the step is run (``resume._step``);
- escrow money or a supplier payment is booked, its event was never stored → published.

Only facts at least ``AFTER`` old (the first try may still be at work) and at most ``WITHIN`` old.
Nothing is booked, paid or approved here: the records were made by the step that was cut off.
"""
from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone
from typing import Any

from shared.domain.enums import DealStatus as S
from shared.domain.events import DomainEvent, EventTopic

logger = logging.getLogger(__name__)

AFTER = timedelta(minutes=15)
WITHIN = timedelta(days=2)
_MONTH = 30 * 86400.0
_STATUSES = (S.NEGOTIATING, S.NEGOTIATION_AGREED, S.PI_SENT, S.PI_ACCEPTED, S.ESCROW_PENDING, S.ESCROW_FUNDED,
             S.PO_ISSUED, S.SUPPLIER_DISPATCH_READY, S.QC_PASSED, S.IN_TRANSIT, S.CLEARED)


def _aware(dt: Any) -> datetime | None:
    if not isinstance(dt, datetime):
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def since(deal: Any) -> datetime | None:
    """When the deal reached its present status."""
    history = getattr(deal, "status_history", None) or []
    return _aware(history[-1].transitioned_at if history else getattr(deal, "created_at", None))


async def fact_ahead(deal: Any) -> tuple[S, str, datetime | None] | None:
    """The status the deal's own records already prove, why, and when that happened."""
    from services.dealmaker.repository import get_repository as papers
    from services.escrow_guard.repository import get_repository as escrows
    from services.shield_link.repository import get_repository as orders
    status, deal_id = S(deal.status), deal.deal_id
    if status in (S.NEGOTIATION_AGREED, S.PI_SENT):
        pi = await papers().get_pi_by_deal(deal_id)
        if pi is None:
            return None
        if status == S.NEGOTIATION_AGREED and pi.status == "SENT":
            return S.PI_SENT, f"proforma invoice {pi.pi_id} was issued", pi.issued_at
        if status == S.PI_SENT and pi.status == "ACCEPTED":
            return S.PI_ACCEPTED, f"proforma invoice {pi.pi_id} was accepted", pi.accepted_at
    elif status in (S.PI_ACCEPTED, S.ESCROW_PENDING):
        hold = await escrows().get_hold_by_deal(deal_id)
        if hold is None:
            return None
        if status == S.PI_ACCEPTED and hold.status == "PENDING" and hold.ext_ref:
            return S.ESCROW_PENDING, f"escrow {hold.escrow_id} was opened", hold.updated_at
        if status == S.ESCROW_PENDING and hold.status == "FUNDED":
            return S.ESCROW_FUNDED, f"escrow {hold.escrow_id} was funded", hold.funded_at
    elif status == S.ESCROW_FUNDED:
        po = await papers().get_po_by_deal(deal_id)
        if po is not None and po.status == "ISSUED":
            return S.PO_ISSUED, f"purchase order {po.po_id} was issued", po.issued_at
    elif status in (S.PO_ISSUED, S.SUPPLIER_DISPATCH_READY):
        done = [o for o in await orders().list_by_deal(deal_id)
                if o.order_type == "QC" and not o.superseded and (o.inspection_type or "PSI") == "PSI"]
        if status == S.PO_ISSUED:
            booked = [o for o in done if o.status in ("BOOKED", "IN_PROGRESS", "COMPLETED")]
            if booked:
                return S.SUPPLIER_DISPATCH_READY, "the inspection was booked", booked[-1].created_at
        elif not any(o.leg_id for o in done):  # several suppliers: supplier_legs decides when the deal has passed
            latest = max(done, key=lambda o: o.created_at, default=None)
            if latest is not None and latest.qc_result == "PASS":
                return S.QC_PASSED, "the inspection passed", latest.qc_completed_at
            if latest is not None and latest.qc_result == "FAIL":
                return S.QC_FAILED, "the inspection failed", latest.qc_completed_at
    elif status in (S.QC_PASSED, S.IN_TRANSIT):
        freight = [o for o in await orders().list_by_deal(deal_id) if o.order_type == "FREIGHT"
                   and o.status in ("BOOKED", "IN_PROGRESS", "COMPLETED")]
        if status == S.QC_PASSED and freight:
            return S.IN_TRANSIT, "the freight was booked", freight[-1].created_at
        arrived = [o for o in freight if o.last_milestone in ("ARRIVED", "CLEARED", "DELIVERED")]
        if status == S.IN_TRANSIT and arrived:
            return S.CLEARED, f"the cargo is {arrived[-1].last_milestone}", arrived[-1].last_milestone_at
    return None


def _due(at: datetime | None, now: datetime) -> bool:
    return at is not None and AFTER <= now - at <= WITHIN


async def _deal(deal: Any, now: datetime, seen: Any) -> bool:
    from shared import leader_lock
    reached = since(deal)
    ahead = await fact_ahead(deal)
    if ahead is not None:
        target, why, at = ahead
        at = _aware(at)
        # A fact from before the present status belongs to an earlier round (a re-inspection).
        if not _due(at, now) or (reached and at < reached):
            return False
        from services.deals.schemas import UpdateStatusRequest
        from services.deals.service import update_status
        logger.warning("Catch-up: deal %s %s → %s: %s", deal.deal_id, deal.status, target.value, why)
        await update_status(deal.deal_id, UpdateStatusRequest(
            target_status=target, reason=f"{why}; the server had stopped before the status was saved"))
        if target == S.IN_TRANSIT:  # the one move here without an event of its own
            await _step_again(await _read(deal.deal_id))
        return True
    from services.deals.service import _STATUS_TO_EVENT
    topic = _STATUS_TO_EVENT.get(S(deal.status))
    if topic is None or not _due(reached, now) or await seen(deal.deal_id, topic, since=reached - timedelta(minutes=1)):
        return False
    if not await leader_lock.once(f"catchup:{deal.deal_id}:{deal.status}:{reached:%Y%m%d%H%M%S}", _MONTH):
        return False
    logger.warning("Catch-up: deal %s is %s and its next step was never started", deal.deal_id, deal.status)
    await _step_again(deal)
    return True


async def _read(deal_id: str) -> Any:
    from services.deals.service import get_deal
    return await get_deal(deal_id)


async def _step_again(deal: Any) -> None:
    from shared.orchestration import resume
    try:
        await resume._step(deal, S(deal.status).value)
    except ValueError as exc:
        logger.info("Catch-up: deal %s: %s", deal.deal_id, exc)


async def _money(now: datetime, seen: Any) -> int:
    """Money that was booked without telling the next step."""
    from services.escrow_guard import service as escrow
    from services.escrow_guard.repository import get_repository
    from shared.bus import get_publisher
    repo = get_repository()
    n = 0
    for hold in await repo.list_holds():
        for t in hold.tranches:
            at = _aware(t.released_at)
            topic = EventTopic.ESCROW_TRANCHE_RELEASED
            if t.status != "RELEASED" or not _due(at, now) or await seen(hold.deal_id, topic, since=at - timedelta(minutes=1)):
                continue
            left = [x for x in hold.tranches if x.status == "PENDING"]
            await get_publisher().publish(DomainEvent(topic=topic, deal_id=hold.deal_id, payload={
                "escrow_id": hold.escrow_id, "tranche_id": t.tranche_id, "trigger": t.trigger, "amount": t.amount,
                "released_total": hold.released_total, "fees_total": hold.fees_total, "all_released": not left,
                "next_pending_tranche": left[0].tranche_id if left else None,
                "next_pending_trigger": left[0].trigger if left else None,
                "provider": hold.provider, "currency": hold.currency, "release_source": "catch_up"}))
            n += 1
        await escrow._settle_if_complete(hold, now)
    for p in await repo.list_payouts():
        at = _aware(p.completed_at)
        if p.status == "COMPLETED" and _due(at, now) and not await seen(
                p.deal_id, EventTopic.PAYOUT_COMPLETED, since=at - timedelta(minutes=1), ref=p.payout_id):
            await escrow._payout_completed(p, p.ext_ref or p.payout_id, list(p.processed_events))
            n += 1
    return n


async def sweep(now: datetime) -> int:
    """Without the event store nobody knows what was started: then only the moves are made up for."""
    from services.deals.repository import get_repository
    from shared.bus import get_publisher
    from shared.orchestration import kill_switch
    if await kill_switch.is_paused():
        return 0
    seen = getattr(get_publisher(), "seen", None)

    async def started(*_a: Any, **_k: Any) -> bool:
        return True
    n = 0
    for status in _STATUSES:
        for deal in await get_repository().list_active(limit=500, status=status):
            try:
                n += await _deal(deal, now, seen or started)
            except Exception as exc:  # noqa: BLE001 - the other deals still count
                logger.error("Catch-up: deal %s: %s", deal.deal_id, exc)
    if seen:
        n += await _money(now, seen)
    return n
