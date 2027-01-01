"""The inspection during production (DUPRO) found faults (owner's rule 2027-01-01: rework, inspect again).

  ``failed``   the final inspection is cancelled at the agency and the ship space given back. The supplier
               is told to correct the goods, that one extra inspection during production is at its cost,
               and to name the day they can be checked
  ``ready``    that day (reply, private page, staff) → the extra inspection is booked and charged
  ``passed``   → the final inspection is booked, for the ready date already known or a new one
  ``sweep``    deal watcher: reminds the supplier, then a person; finishes a step that was cut off

A second failure (more than ``QC_REINSPECTION_MAX``) goes to a person: give the supplier another day, or
end the order. The state is on the supplier commitment: ``awaiting`` (the supplier's day), ``booked``,
``decide`` (a person), ``passed``. While one of the first three is open no final inspection can be booked.
"""
from __future__ import annotations

import logging
import os
from datetime import datetime, timedelta
from typing import Any

logger = logging.getLogger(__name__)

OPEN = ("awaiting", "booked", "decide")


def is_open(rec: Any) -> bool:
    return getattr(rec, "rework_status", None) in OPEN


async def _inspections(deal_id: str, phase: str) -> list[Any]:
    from services.shield_link.repository import get_repository  # type: ignore[import]
    rows = [o for o in await get_repository().list_by_deal(deal_id) if o.order_type == "QC" and not o.superseded
            and (o.inspection_type or "PSI") == phase]
    return sorted(rows, key=lambda o: o.created_at)


async def _publish(deal_id: str, stage: str, error: str, action: str, **extra: Any) -> None:
    from shared.orchestration.continuations import _publish_exception
    await _publish_exception(deal_id, stage, error, {"category": "QC_FAILED", "action_required": action, **extra})


async def _charge(deal_id: str) -> float | None:
    from shared.orchestration import chargebacks
    return await chargebacks.reinspection_cost(deal_id) if chargebacks.reinspection_charged() else None


async def _tell(deal: Any, rec: Any, *, notes: str | None = None, reminder: int = 0) -> None:
    from shared.orchestration import notifications
    await notifications.notify_rework(deal, stage=rec.rework_status, notes=notes, charge_usd=await _charge(deal.deal_id),
                                      ref=f"{str(rec.rework_tpo)[-6:]}{f'r{reminder}' if reminder else ''}", reminder=bool(reminder))


async def _hold_final(deal_id: str) -> None:
    """No inspector travels to goods that are still being corrected."""
    from services.shield_link import qc  # type: ignore[import]
    for o in await _inspections(deal_id, "PSI"):
        if o.status in qc.TERMINAL:
            continue
        reason = "the goods failed the inspection during production and are being corrected"
        try:
            done = await qc.cancel_booking(o, reason, source="rework", mark={"held_for_rework": True})
            problem = None if done or not o.ext_ref else "the agency has no cancellation through the platform"
        except Exception as exc:  # noqa: BLE001 - our side is cancelled whatever the agency answered
            problem = str(exc)
        if problem:
            await _publish(deal_id, f"QC_CANCEL:{o.tpo_id}", f"Cancel the final inspection {o.provider_order_number or o.ext_ref} "
                           f"with {o.provider.upper()} yourself ({problem}): {reason}", "cancel_the_inspection_with_the_agency", tpo_id=o.tpo_id)


async def failed(deal: Any, payload: dict[str, Any]) -> bool:
    """A failed DUPRO. False when the order is past the point where it changes anything. Safe to repeat."""
    from services.shield_link import space  # type: ignore[import]
    from shared.orchestration import playbooks, supplier_commitment as sc, supplier_legs
    if supplier_legs.is_multi(deal) or str(getattr(deal.status, "value", deal.status)) not in ("PO_ISSUED", "SUPPLIER_DISPATCH_READY"):
        return False
    deal_id, tpo_id = deal.deal_id, payload.get("tpo_id") or ""
    rec = await sc.get(deal_id) or sc.Commitment(deal_id=deal_id, agreed_price=0.0, quantity_mt=0.0, status="confirmed")
    times = sum(1 for o in await _inspections(deal_id, "DUPRO") if o.qc_result == "FAIL")
    if rec.rework_tpo == tpo_id and rec.rework_status not in ("awaiting", "decide"):
        return True  # the news again, after the supplier has answered it
    if rec.rework_tpo != tpo_id:
        rec.rework_tpo, rec.rework_date, rec.rework_at = tpo_id, None, sc._now()
        rec.rework_status = "awaiting" if times <= playbooks.reinspection_max() else "decide"
        await sc._save(rec)
    await _hold_final(deal_id)
    await space.release(deal_id, "the goods failed the inspection during production")
    await _tell(deal, rec, notes=payload.get("notes"))
    if rec.rework_status == "decide":
        await _publish(deal_id, "DUPRO_FAILED_AGAIN",
                       f"The goods failed the inspection during production {times} times: {payload.get('notes') or 'see the report'}. Give the "
                       "supplier another day for a further inspection (Goods-ready date on the deal page), or end the order",
                       "give_another_day_or_end_the_order", tpo_id=tpo_id)
    logger.warning("Rework: deal %s failed during production (%d) — %s", deal_id, times, rec.rework_status)
    return True


async def ready(deal_id: str, day: str, *, by: str) -> dict[str, Any]:
    """The corrected goods can be checked from ``day``: book and charge the extra inspection."""
    from services.shield_link.schemas import QcBookingRequest  # type: ignore[import]
    from services.shield_link.service import book_qc  # type: ignore[import]
    from shared.orchestration import chargebacks, supplier_commitment as sc
    rec = await sc.get(deal_id)
    if rec is None or rec.rework_status not in ("awaiting", "decide"):
        return {"deal_id": deal_id, "status": "not_waiting"}
    rec.rework_date = day
    rec.rework_status = "awaiting"  # a person gave another day: the watcher books it if the agency fails now
    await sc._save(rec)
    last = next((o for o in reversed(await _inspections(deal_id, "DUPRO")) if o.tpo_id == rec.rework_tpo), None)
    order = await book_qc(QcBookingRequest(
        deal_id=deal_id, provider=last.provider if last else None, inspection_type="DUPRO", inspection_date=day,
        idempotency_key=f"rework-{deal_id}-{rec.rework_tpo}"), reinspection=True, previous=last)
    if chargebacks.reinspection_charged():
        await chargebacks.record(deal_id, "reinspection", await chargebacks.reinspection_cost(deal_id, order), ref=order.tpo_id,
                                 reason="extra inspection during production after the goods failed the first one")
    rec = await sc.must_get(deal_id)
    rec.rework_status = "booked"
    await sc._save(rec)
    logger.info("Rework: extra inspection %s of deal %s on %s (%s)", order.tpo_id, deal_id, order.inspection_date, by)
    return {"deal_id": deal_id, "status": "booked", "ready_date": day, "tpo_id": order.tpo_id, "provider": order.provider,
            "inspection_date": order.inspection_date, "inspection_type": "DUPRO"}


async def passed(deal_id: str) -> bool:
    """The corrected goods passed: on to the final inspection."""
    from shared.orchestration import supplier_commitment as sc
    rec = await sc.get(deal_id)
    if rec is None or not is_open(rec):
        return False
    rec.rework_status = "passed"
    await sc._save(rec)
    await _book_final(deal_id)
    return True


async def _book_final(deal_id: str) -> None:
    from services.deals.service import get_deal  # type: ignore[import]
    from shared.orchestration import qc_schedule, supplier_commitment as sc
    deal = await get_deal(deal_id)
    if str(getattr(deal.status, "value", deal.status)) == "PO_ISSUED":  # the final one had never been booked
        await sc.book_qc_when_ready(deal_id)
        return
    rec = await sc.must_get(deal_id)
    day = qc_schedule.to_date(rec.qc_ready_date)
    if day is not None and day < qc_schedule.earliest_inspection_date():
        day = None  # the correction took longer than the date given before it
    await sc.next_final_inspection(deal, rec, ref=rec.rework_tpo or "", known=day is not None, why="corrected")


async def missed(deal_id: str, tpo_id: str, day: str | None) -> dict[str, Any] | None:
    """The inspector came for the corrected goods and could not check them. None when this visit was not ours."""
    from services.deals.service import get_deal  # type: ignore[import]
    from shared.orchestration import supplier_commitment as sc
    rec = await sc.get(deal_id)
    if rec is None or rec.rework_status != "booked":
        return None
    rec.rework_status, rec.rework_tpo, rec.rework_date, rec.rework_at = "awaiting", tpo_id, None, sc._now()
    await sc._save(rec)
    if day:
        return await ready(deal_id, day, by="operator (goods were not ready)")
    await _tell(await get_deal(deal_id), rec, notes="the inspector came and the corrected goods were not ready")
    return {"status": "waiting_for_the_date"}


async def sweep(deal: Any, now: datetime, counts: dict[str, int]) -> bool:
    """True while the order waits here for the supplier or a person."""
    from shared.orchestration import deal_watcher as dw, supplier_commitment as sc
    rec = await sc.get(deal.deal_id)
    if rec is None:
        return False
    status = rec.rework_status
    if status == "passed" and rec.qc_ready_status != "awaiting":
        final = await _inspections(deal.deal_id, "PSI")
        if final and all(o.status in ("CANCELLED", "FAILED") and not o.qc_result for o in final):
            await _book_final(deal.deal_id)  # cut off after the pass, or the agency did not take the booking
            return True
    if status == "booked":
        extra = await _inspections(deal.deal_id, "DUPRO")
        if extra and extra[-1].status == "CANCELLED":
            await dw._emit_exception(deal.deal_id, f"DUPRO:cancelled:{extra[-1].tpo_id}",
                                     "the agency cancelled the extra inspection during production", {
                                         "category": "QC_FAILED", "action_required": "give_another_day_for_the_inspection"})
            rec.rework_status, rec.rework_tpo = "decide", extra[-1].tpo_id
            await sc._save(rec)
            return True
    if status == "awaiting" and rec.rework_date:  # the agency did not take the booking
        await ready(deal.deal_id, rec.rework_date, by="deal watcher")
        return True
    if status != "awaiting":
        return status == "decide"
    try:
        every = float(os.getenv("DEAL_QC_READINESS_REMINDER_AFTER_HOURS", "") or 72.0)
    except ValueError:
        every = 72.0
    since = sc._aware(rec.rework_at) or now
    due = int((now - since) / timedelta(hours=every)) if every > 0 else 0
    if 1 <= due <= dw._reminder_max():
        await _tell(deal, rec, reminder=due)
        counts["reminders"] += 1
    elif due > dw._reminder_max() and await dw._emit_exception(
            deal.deal_id, f"DUPRO:no_new_date:{rec.rework_tpo}",
            f"the goods failed the inspection during production and the supplier has not said for {(now - since).days} days when the "
            "corrected goods can be checked", {"category": "QC_FAILED", "action_required": "call_the_supplier_for_the_date"}):
        counts["exceptions"] += 1
    return True


def line(rec: Any, orders: list[Any]) -> tuple[Any, str] | None:
    """The deal's QC status while the correction is open."""
    from shared.domain.enums import QcStatus
    status = getattr(rec, "rework_status", None)
    if status == "awaiting":
        return QcStatus.AWAITING_READY_DATE, "Failed during production — the supplier corrects the goods and names the day for the extra inspection"
    if status == "decide":
        return QcStatus.RESULT_PENDING, "Failed during production again — give the supplier another day or end the order"
    if status == "booked":
        o = next((o for o in reversed(orders) if getattr(o, "inspection_type", None) == "DUPRO" and o.status != "CANCELLED"), None)
        return QcStatus.REINSPECTION, (f"Extra inspection during production{f' on {o.inspection_date}' if o else ''} — "
                                       "the final one is booked after it passes")
    return None
