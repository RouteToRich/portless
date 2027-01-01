"""Who hands the bill of lading to the buyer, and when (C15).

Whoever holds the original bill of lading can collect the goods. So it leaves us only when

* the buyer's whole payment sits in escrow and is not disputed,
* no compliance block is open,
* an insurance certificate is recorded, when we insure the goods, and
* the carrier has issued it,

and it must be with the buyer before the ship arrives, or the container waits at the port on somebody's
bill. Three ways: **original** (courier, tracking number), **telex_release** (the originals go back to
the carrier, which releases the goods at the port) and **sea_waybill** (no original exists).

The hand-over is recorded by staff on the deal page (``DealRecord.bl_handover``, audited), and the buyer
is told by e-mail and on its page. ``open_papers`` puts what is still to do on the daily list.
"""
from __future__ import annotations

import os
from datetime import date, datetime, timezone
from typing import Any

FORMS = ("original", "telex_release", "sea_waybill")


def _days_before() -> int:
    """Days before the arrival from which the daily list asks for the hand-over."""
    try:
        return int(os.getenv("BL_HANDOVER_DAYS_BEFORE_ARRIVAL", "") or 10)
    except ValueError:
        return 10


async def _freight(deal_id: str) -> Any | None:
    from services.shield_link.repository import get_repository  # type: ignore[import]
    rows = [o for o in await get_repository().list_by_deal(deal_id) if o.order_type == "FREIGHT" and o.status not in ("FAILED", "CANCELLED")]
    return rows[-1] if rows else None


def issued(order: Any | None) -> str | None:
    """Pure: the number of an issued bill. A forwarder's booking carries only the number."""
    if order is None or not order.transport_document_reference:
        return None
    return order.transport_document_reference if order.ebl_status in (None, "ISSUED", "SURRENDERED") else None


async def reasons_to_wait(deal: Any, order: Any | None) -> list[str]:
    """Why the buyer may not have it yet; empty when it may."""
    from services.escrow_guard.repository import get_repository  # type: ignore[import]
    from shared.orchestration import compliance, export_certs, kill_switch
    out = []
    if issued(order) is None:
        out.append("the carrier has not issued the bill of lading yet")
    hold = await get_repository().get_hold_by_deal(deal.deal_id)
    if hold is None or hold.status not in ("FUNDED", "RELEASED"):
        out.append("the buyer's payment is not complete in escrow")
    elif hold.disputed:
        out.append("the buyer has a dispute open")
    if await compliance.open_blocks(deal.deal_id):
        out.append("a compliance block is open")
    if order is not None and export_certs.enabled() and "insurance" in (await export_certs.status(deal))["missing"]:
        out.append("no insurance certificate is recorded, and we promised the buyer insured goods")
    if await kill_switch.is_paused():
        out.append("the platform is paused")
    return out


async def state(deal: Any) -> dict[str, Any]:
    order = await _freight(deal.deal_id)
    given = getattr(deal, "bl_handover", None) or {}
    return {"deal_id": deal.deal_id, "number": issued(order), "booked": order is not None, "eta": order.eta if order else None,
            "handover": given or None, "wait_for": [] if given else await reasons_to_wait(deal, order)}


def _day(value: str, what: str) -> str:
    try:
        day = date.fromisoformat(value)
    except ValueError as exc:
        raise ValueError(f"{what} is not a date (2027-01-31)") from exc
    if day > datetime.now(timezone.utc).date():
        raise ValueError(f"{what} lies in the future")
    return day.isoformat()


async def _save(deal: Any, handover: dict[str, Any]) -> dict[str, Any]:
    from services.deals.repository import get_repository  # type: ignore[import]
    await get_repository().set_fields(deal.deal_id, {"bl_handover": handover})
    deal.bl_handover = handover
    return await state(deal)


async def hand_over(deal: Any, *, form: str, sent_on: str, by: str, courier: str | None = None, tracking: str | None = None,
                    originals: int | None = None) -> dict[str, Any]:
    if form not in FORMS:
        raise ValueError(f"form must be one of {', '.join(FORMS)}")
    if getattr(deal, "bl_handover", None):
        raise ValueError("the bill of lading was handed over already")
    if form == "original" and not ((courier or "").strip() and (tracking or "").strip()):
        raise ValueError("originals travel by courier: give its name and the tracking number")
    order = await _freight(deal.deal_id)
    wait = await reasons_to_wait(deal, order)
    if wait:
        raise ValueError("not yet: " + "; ".join(wait))
    paper = form == "original"
    row = {"form": form, "sent_on": _day(sent_on, "the date"), "courier": courier.strip() if paper and courier else None,
           "tracking": tracking.strip() if paper and tracking else None, "originals": (originals or 3) if paper else None,
           "received_on": None, "by": by, "recorded_at": datetime.now(timezone.utc).isoformat()}
    out = await _save(deal, row)
    from shared.orchestration import notifications
    await notifications.notify_bill_released(deal, issued(order) or "", row)
    return out


async def received(deal: Any, received_on: str, *, by: str) -> dict[str, Any]:
    given = dict(getattr(deal, "bl_handover", None) or {})
    if given.get("form") != "original":
        raise ValueError("no original bill of lading is on its way")
    day = _day(received_on, "the date")
    if day < given["sent_on"]:
        raise ValueError("it cannot arrive before it was sent")
    return await _save(deal, {**given, "received_on": day, "received_by": by})


def _days_left(eta: Any, now: datetime) -> int | None:
    try:
        return (date.fromisoformat(str(eta)[:10]) - now.date()).days if eta else None
    except ValueError:
        return None


async def open_papers(deal: Any, now: datetime) -> list[dict[str, Any]]:
    """What is still to do for a ship at sea."""
    from shared.orchestration import cargo_cover, export_certs
    order = await _freight(deal.deal_id)
    if order is None:
        return []
    out = []
    left = _days_left(order.eta, now)
    if export_certs.enabled() and order.last_milestone in (None, "DEPARTED", "IN_TRANSIT") \
            and "insurance" in (await export_certs.status(deal))["missing"]:
        why = "The ship has left and no insurance certificate is recorded." if order.last_milestone else \
            f"The ship leaves on {str(order.etd)[:10]}." if order.etd else "The goods are booked on a ship."
        out.append({"paper": "insurance", "ready": True, "title": "Tell the insurer about this shipment", "why": why,
                    "do": cargo_cover.todo(deal) or "Declare it under your policy and record the certificate number on the deal page."})
    if not getattr(deal, "bl_handover", None) and (left is None or left <= _days_before()):
        wait = await reasons_to_wait(deal, order)
        if issued(order):
            when = "The arrival date is not known." if left is None else f"The ship arrives in {left} days." if left > 0 else "The ship has arrived."
            out.append({"paper": "bill_of_lading", "ready": not wait, "title": "Hand the bill of lading to the buyer",
                        "why": f"{when} Without it the buyer cannot collect the goods.",
                        "do": "First: " + "; ".join(wait) + "." if wait else
                        "Send the originals or ask the carrier for a telex release, then record it on the deal page."})
    return out
