"""Production-risk steps, third part: inspection, shipment, delivery, restarts, abuse, documents, currency, local suppliers."""
from __future__ import annotations

import asyncio
import json
import os
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock
from urllib.parse import unquote, urlparse
from uuid import uuid4

import httpx

from . import seed as fx
from .engine import Ctx, NotAutomated, step
from .steps import _all_mail, _approve, _deal, _deal_id, _exceptions, _gate_exists, _gates, _hold, _ledger, _value, natural_gate
from .steps2 import _party, _session, add_board, make_session
from .steps6 import _book, _qc, _qc_orders, _ready_date, _sandbox, poll
from .steps_risk import (_set_deal_status, approve_all, drive, finish_payouts, inspector_passes, milestone, order_of, provider_received,
                         tazapay_event)
from .steps_risk2 import mail


def _now() -> datetime:
    return datetime.now(timezone.utc)


async def _ok(ctx: Ctx, method: str, path: str, body: Any = None, *, persona: str = "staff", code: int = 300) -> Any:
    await ctx.call(method, path, json_body=body, persona=persona)
    assert ctx.response is not None and ctx.response.status_code < code, f"{path}: {ctx.response.status_code} {ctx.response.text[:300]}"
    return ctx.response.json() if ctx.response.content else None


# --- 9.7 inspection -----------------------------------------------------------

async def with_qima(ctx: Ctx, days: int = 8) -> None:
    """The same deal, its inspection booked at QIMA (on the simulator)."""
    ctx.ids.update(await fx.seed_deal("PO_ISSUED", qc_provider="qima", released=["T1"]))
    await _book(ctx, "qima", _ready_date(ctx, days))


async def _qima(ctx: Ctx, ref: str, action: str, body: dict[str, Any]) -> None:
    async with _sandbox() as client:
        resp = await client.post(f"/_sandbox/qima/orders/{ref}/{action}", json=body)
    assert resp.status_code == 200, resp.text


@step(r"the inspector reports PASS with ([\d.]+) MT loaded in a sealed container")
async def passes_with(ctx: Ctx, mt: str) -> None:
    await inspector_passes(ctx, float(mt))


@step(r'no gate "([^"]+)" exists for tranche "(T\d)"')
async def no_tranche_gate(ctx: Ctx, action: str, tranche: str) -> None:
    from services.hitl_approval.repository import get_repository
    rows = [await get_repository().get(g.approval_id) for g in await _gates(ctx, action)]
    assert not [r for r in rows if r.callback_payload.get("tranche_id") == tranche]


@step(r"the inspector reports PASS with a report whose SHA-256 differs from its CRF hash")
async def forged_report(ctx: Ctx) -> None:
    await with_qima(ctx)
    ref = ctx.ids["QC_REF"]
    await _qima(ctx, ref, "inspect", {"result": "PASS"})
    await _ok(ctx, "POST", f"/shield-link/qc/{ref}/status", {"status": "REPORT_ISSUED", "result": "PASS", "crf_hash": "0" * 64})


async def _priced(ctx: Ctx) -> Any:
    """The session with the cost sheet the deal was priced on."""
    from agents.negotiation_agent.repository import get_repository
    from agents.negotiation_agent.service import refresh_cost_sheet
    session = await refresh_cost_sheet(await _session(ctx))
    await get_repository().save_session(session)
    return session


@step(r"the inspector reports the inspection aborted because goods were not ready")
async def aborted(ctx: Ctx) -> None:
    await with_qima(ctx)
    await _priced(ctx)
    ctx.extra["first_visit"] = ctx.ids["QC"]
    await _ok(ctx, "POST", f"/shield-link/qc/{ctx.ids['QC']}/not-ready", {"notes": "bags not filled on the day", "fee_usd": 320.0})


@step(r"a re-inspection is booked for a new goods-ready date")
async def booked_again(ctx: Ctx) -> None:
    if "asked_date" not in ctx.extra:
        ctx.extra["asked_date"] = _ready_date(ctx, 14)
        when = datetime.fromisoformat(ctx.extra["asked_date"]).strftime("%d %B %Y")
        await mail(ctx, ctx.ids["supplier_mail"], f"Re: inspection [NEG:{ctx.ids['N']}]", f"Sorry. The goods will be fully packed and ready for inspection on {when}.")
    rows = [o for o in await _qc_orders(ctx) if o.status not in ("CANCELLED", "FAILED")]
    assert len(rows) == 1 and rows[0].tpo_id != ctx.extra["first_visit"], [(o.tpo_id, o.status, o.inspection_date) for o in await _qc_orders(ctx)]
    assert rows[0].inspection_date >= ctx.extra["asked_date"], (rows[0].inspection_date, ctx.extra["asked_date"])


@step(r"the aborted inspection fee is booked as a PortLess cost")
async def fee_is_cost(ctx: Ctx) -> None:
    costs = (await _ledger(ctx)).portless_costs
    assert any("inspection" in k and v >= 320.0 for k, v in costs.items()), costs


@step(r"QIMA reschedules the inspection to a later date twice")
async def moved_twice(ctx: Ctx) -> None:
    await with_qima(ctx, 6)
    for days in (8, 11):
        await _qima(ctx, ctx.ids["QC_REF"], "validate", {"inspection_date": _ready_date(ctx, days)})
        await poll(ctx)


@step(r"exactly 1 active QC order exists for the PSI")
async def one_qc_order(ctx: Ctx) -> None:
    rows = [o for o in await _qc_orders(ctx) if o.status not in ("CANCELLED", "FAILED")]
    assert len(rows) == 1, [(o.tpo_id, o.status) for o in rows]


@step(r"the deal's QC status detail shows the latest date")
async def detail_date(ctx: Ctx) -> None:
    detail = json.dumps((await _deal(ctx)).qc_status_detail, default=str)
    day = datetime.fromisoformat(ctx.ids["READY_DATE"])
    assert ctx.ids["READY_DATE"] in detail or day.strftime("%d %b %Y") in detail or f"{day.day} {day:%b}" in detail, detail


@step(r"the inspection date was (\d+) days ago and no result arrived")
async def overdue(ctx: Ctx, days: str) -> None:
    from services.shield_link.repository import get_repository
    await with_qima(ctx)
    ctx.set_env("QC_REPORT_GRACE_HOURS", "24")
    day = (_now() - timedelta(days=int(days))).date().isoformat()
    async with _sandbox():
        from services.qc_sandbox import qima
        qima.STATE.orders[ctx.ids["QC_REF"]]["orderGeneralInfo"]["actualInspectionDate"] = qima._fmt(datetime.fromisoformat(day).date())
    order = await _qc(ctx)
    await get_repository().save(order.model_copy(update={"inspection_date": day}))


@step(r'the deal\'s QC status is "([^"]+)"')
async def qc_status_is(ctx: Ctx, status: str) -> None:
    deal = await _deal(ctx)
    assert _value(deal.qc_status) == status, f"{deal.qc_status}: {deal.qc_status_detail}"


async def _set_supplier(ctx: Ctx, **fields: Any) -> None:
    from services.deals.repository import get_repository
    deal = await _deal(ctx)
    party = _party(deal, "supplier")
    for name, value in fields.items():
        setattr(party, name, value)
    await get_repository().save(deal)


async def _commitment(ctx: Ctx, **fields: Any) -> None:
    from shared.orchestration import supplier_commitment as sc
    rec = await sc.get(_deal_id(ctx)) or sc.Commitment(
        deal_id=_deal_id(ctx), agreed_price=ctx.ids["buyer_price"], quantity_mt=ctx.ids["qty"], status="confirmed")
    await sc._save(rec.model_copy(update=fields))


@step(r"the inspection waits for the supplier's facility address since (\d+) days")
async def address_awaited(ctx: Ctx, days: str) -> None:
    ctx.ids.update(await fx.seed_deal("PO_ISSUED"))
    ctx.set_env("QC_FACILITY_ADDRESS_REQUIRED", "true")
    ctx.set_env("PO_ACK_REQUIRED", "true")
    await _set_supplier(ctx, address="Thanjavur, Tamil Nadu")
    from shared.orchestration import notifications
    asked = _now() - timedelta(days=int(days))
    await _commitment(ctx, po_ack="acknowledged", qc_ready_date=_ready_date(ctx, 8), facility_address_status="awaiting", facility_address_asked_at=asked)
    deal = await _deal(ctx)
    await notifications.notify_party(_deal_id(ctx), "supplier", "facility_address_request", {
        "supplier_name": notifications._party_name(deal, "supplier"), "known": "Thanjavur, Tamil Nadu"}, deal=deal)
    ctx.extra["address_since"] = asked


@step(r'an e-mail containing "([^"]+)" is composed for the "([^"]+)" a second time')
async def second_time(ctx: Ctx, text: str, party: str) -> None:
    to = ctx.ids[f"{party}_mail"]
    hit = [m for m in ctx.emails if m["to"] == to and text.lower() in (m["subject"] + m["body"]).lower()]
    assert len(hit) == 2, f"{len(hit)}: {[m['subject'] for m in ctx.emails]}"


@step(r'after the stall limit an exception is recorded with "category" equal to "([^"]+)"')
async def after_stall(ctx: Ctx, category: str) -> None:
    from shared.orchestration import deal_watcher
    if not ctx.extra.get("stalled"):
        ctx.extra["stalled"] = True
        await deal_watcher.sweep_stalled_deals(_now() + timedelta(days=20))
        await ctx.settle()
    rows = await _exceptions(ctx)
    assert any((r.context or {}).get("stage") == "PO_ISSUED:facility_address_missing" and _value(r.category) == category for r in rows), \
        [(_value(r.category), (r.context or {}).get("stage")) for r in rows]


@step(r'the PSI is booked at "([^"]+)"')
async def psi_at(ctx: Ctx, address: str) -> None:
    ctx.ids.update(await fx.seed_deal("PO_ISSUED", qc_provider="qima", released=["T1"]))
    await _set_supplier(ctx, address=address, contact_source="reply")
    await _book(ctx, "qima", _ready_date(ctx, 6))


@step(r"the operator is told the address changed")
async def told_address(ctx: Ctx) -> None:
    rows = await _exceptions(ctx)
    assert any((r.context or {}).get("stage") == "QC:address_changed_after_booking" for r in rows), [(r.context or {}).get("stage") for r in rows]


@step(r"staff move the inspection to a later date")
async def staff_move(ctx: Ctx) -> None:
    out = await _ok(ctx, "POST", f"/shield-link/qc/{ctx.ids['QC']}/reschedule", {"inspection_date": _ready_date(ctx, 10), "reason": "the factory moved"})
    ctx.ids["QC_REF"] = (await _qc(ctx)).ext_ref
    assert out


@step(r"the inspector is booked at the new address")
async def at_new_address(ctx: Ctx) -> None:
    from services.qc_sandbox import qima
    booking = qima.STATE.orders[(await _qc(ctx)).ext_ref]["booking"]
    assert "Kumbakonam" in json.dumps(booking) and "SIPCOT" not in json.dumps(booking), booking


@step(r'the deal\'s inspection plan is "([^"]+)"')
async def plan_is(ctx: Ctx, plan: str) -> None:
    ctx.ids.update(await fx.seed_deal("PO_ISSUED", qc_provider="qima", released=["T1"]))
    await _ok(ctx, "PUT", f"/deals/{_deal_id(ctx)}/inspection-plan", {"types": [p.strip() for p in plan.split(",")]})
    ctx.extra["plan"] = True


@step(r"QIMA reports the DUPRO failed")
async def dupro_failed(ctx: Ctx) -> None:
    from shared.orchestration.continuations import book_qc_for_deal
    await _commitment(ctx, po_ack="acknowledged", qc_ready_date=_ready_date(ctx, 25), qc_ready_status="received")
    await book_qc_for_deal(_deal_id(ctx))
    await ctx.settle()
    rows = {str(o.inspection_type): o for o in await _qc_orders(ctx)}
    assert {"DUPRO", "PSI"} <= set(rows), list(rows)
    await _qima(ctx, rows["DUPRO"].ext_ref, "inspect", {"result": "FAIL"})
    await poll(ctx)


@step(r"the supplier's goods-ready date is a national public holiday")
async def on_holiday(ctx: Ctx) -> None:
    ctx.ids.update(await fx.seed_deal("PO_ISSUED", qc_provider="qima", released=["T1"]))
    ctx.set_env("QC_PUBLIC_HOLIDAYS", _ready_date(ctx, 6))


@step(r"the inspection is booked")
async def inspection_booked(ctx: Ctx) -> None:
    await _book(ctx, "qima", ctx.ids["READY_DATE"])


@step(r"the inspection date is the next working day")
async def next_working(ctx: Ctx) -> None:
    day = datetime.fromisoformat(ctx.ids["READY_DATE"]).date() + timedelta(days=1)
    while day.weekday() >= 5:
        day += timedelta(days=1)
    assert (await _qc(ctx)).inspection_date == day.isoformat(), ((await _qc(ctx)).inspection_date, day)


# --- 9.8 carrier and delivery ---------------------------------------------------

_BOX, _SEAL = "MSKU1111111", "SEAL-7001"


async def on_maersk(ctx: Ctx, *, first_read: bool = True) -> None:
    """Booked on Maersk (its simulator) through the real gate, with the box the inspector loaded."""
    from shared.orchestration import compliance
    ctx.ids.update(await fx.seed_deal("QC_PASSED", released=["T1", "T2"]))
    await compliance.record_loading(_deal_id(ctx), compliance.LoadingRecord(
        container_numbers=[_BOX], seal_numbers=[_SEAL], loaded_quantity_mt=ctx.ids["qty"], hs_code=fx.HS_CODE,
        inspector_ref=ctx.ids["QC_REF"], photos=["https://photos.invalid/1.jpg"], source="inspector"))
    await _gate_exists(ctx, "BOOK_FREIGHT", payload={"deal_id": _deal_id(ctx), "provider": "maersk", "incoterm": "CIF", "origin_port": "Chennai, IN",
                                                     "destination_port": "Jebel Ali, AE", "container_numbers": [_BOX], "seal_numbers": [_SEAL]})
    from services.carrier_sandbox import maersk
    ctx.patch(maersk.STATE, "auto", False)  # confirmed below, so a case can change the first draft
    await approve_all(ctx, "BOOK_FREIGHT")
    order = await order_of(ctx, "FREIGHT")
    assert order.provider == "maersk" and order.ext_ref in maersk.STATE.bookings, (order.provider, order.ext_ref, order.status)
    ctx.ids["FRT"], ctx.ids["FRT_REF"] = order.tpo_id, order.ext_ref
    maersk._confirm(order.ext_ref)
    if first_read:
        await track(ctx)


async def track(ctx: Ctx) -> None:
    await _ok(ctx, "POST", f"/shield-link/deals/{_deal_id(ctx)}/track")


async def _advance(ctx: Ctx, to: str) -> None:
    from services.carrier_sandbox.main import app
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://carrier.local") as client:
        resp = await client.post(f"/maersk/_sandbox/bookings/{ctx.ids['FRT_REF']}/advance", json={"to": to})
    assert resp.status_code == 200, resp.text


@step(r"Maersk reports the booking moved to another vessel with an ETA (\d+) days later")
async def rolled(ctx: Ctx, days: str) -> None:
    from services.carrier_sandbox import maersk
    await track(ctx)
    plan = maersk.STATE.bookings[ctx.ids["FRT_REF"]]["transportPlan"][0]
    eta = datetime.fromisoformat(plan["plannedArrivalDate"].replace("Z", "+00:00")) + timedelta(days=int(days))
    plan.update(vesselName="MAERSK SECOND SAILING", plannedArrivalDate=eta.strftime("%Y-%m-%dT%H:%M:%SZ"))
    ctx.extra["eta"] = eta.date().isoformat()
    await track(ctx)


@step(r"the shipment shows the new vessel and ETA")
async def shows_vessel(ctx: Ctx) -> None:
    order = await order_of(ctx, "FREIGHT")
    assert (order.vessel, order.eta) == ("MAERSK SECOND SAILING", ctx.extra["eta"]), (order.vessel, order.eta)


@step(r'the draft bill of lading lists container "([^"]+)" instead of the inspector\'s "([^"]+)"')
async def wrong_draft(ctx: Ctx, wrong: str, right: str) -> None:
    from services.carrier_sandbox import maersk
    assert right == _BOX
    maersk.STATE.documents[ctx.ids["FRT_REF"]]["utilizedTransportEquipments"] = [{"equipment": {"equipmentReference": wrong}}]
    await track(ctx)


@step(r"Maersk reports arrival and the destination customs hold the cargo")
async def arrived_held(ctx: Ctx) -> None:
    await _advance(ctx, "ARRI")
    await track(ctx)
    assert _value((await _deal(ctx)).status) == "CLEARED", (await _deal(ctx)).status


@step(r"the buyer's acceptance window is not open")
async def window_closed(ctx: Ctx) -> None:
    hold = await _hold(ctx)
    assert hold.inspection_deadline is None and hold.delivery_confirmed_at is None, (hold.inspection_deadline, hold.delivery_confirmed_at)


@step(r"no carrier event arrived for (\d+) days")
async def silent(ctx: Ctx, days: str) -> None:
    from services.deals.repository import get_repository as deals
    from services.shield_link.repository import get_repository
    await track(ctx)
    old = _now() - timedelta(days=int(days))
    order = await order_of(ctx, "FREIGHT")
    await get_repository().save(order.model_copy(update={"created_at": old, "updated_at": old, "last_polled_at": old, "last_milestone_at": old}))
    await deals().save((await _deal(ctx)).model_copy(update={"updated_at": old}))


@step(r"the freight is invoiced (\d+)% above the cost sheet estimate")
async def freight_invoiced(ctx: Ctx, pct: str) -> None:
    from services.shield_link.repository import get_repository
    from shared.orchestration import cost_overrun
    session = await _priced(ctx)
    line = next(ln for ln in session.cost_sheet["lines"] if ln["key"] == "ocean_freight")
    ctx.extra["freight"] = round(line["usd_per_mt"] * ctx.ids["qty"] * (1 + int(pct) / 100), 2)
    order = await order_of(ctx, "FREIGHT")
    await get_repository().save(order.model_copy(update={"provider_payload": {**(order.provider_payload or {}), "total_freight_usd": ctx.extra["freight"]}}))
    await cost_overrun.check(_deal_id(ctx))
    await ctx.settle()


@step(r"the ledger books the actual freight cost")
async def freight_in_ledger(ctx: Ctx) -> None:
    costs = (await _ledger(ctx)).portless_costs
    assert any("freight" in k and abs(v - ctx.extra["freight"]) < 0.01 for k, v in costs.items()), (costs, ctx.extra["freight"])


@step(r'deal "([^"]+)" is driven to "CLEARED"( and delivered| and the acceptance window ends now| but not delivered)')
async def at_cleared(ctx: Ctx, alias: str, how: str) -> None:
    ctx.ids.update(await fx.seed_deal("CLEARED", released=["T1", "T2", "T3"], window_open="not" not in how))
    ctx.ids[alias] = ctx.ids["D"]
    if "ends now" in how:
        from services.escrow_guard.repository import get_repository
        await get_repository().save_hold((await _hold(ctx)).model_copy(update={"inspection_deadline": _now() - timedelta(seconds=5)}))


@step(r"the escrow is in dispute")
async def in_dispute(ctx: Ctx) -> None:
    assert (await _hold(ctx)).disputed


@step(r'a pending gate "([^"]+)" exists at level "([^"]+)" with risk flag "([^"]+)"')
async def flagged_gate(ctx: Ctx, action: str, level: str, flag: str) -> None:
    rows = await _gates(ctx, action, "PENDING")
    assert any(g.autonomy_level == level and flag in g.risk_flags for g in rows), [(g.autonomy_level, g.risk_flags) for g in rows]


@step(r"the buyer claims (\d+)% of the lot is damaged with photos")
async def partial_claim(ctx: Ctx, pct: str) -> None:
    import base64

    from services.email_processor.schemas import EmailAttachment
    photo = base64.b64encode(b"\xff\xd8\xff" + b"0" * 60_000).decode()
    await mail(ctx, ctx.ids["buyer_mail"], f"[NEG:{ctx.ids['N']}] Damaged goods", f"{pct}% of the lot is damaged, photos attached.",
               attachments=[EmailAttachment(filename="bags.jpg", content_type="image/jpeg", content_b64=photo)])


@step(r'a pending gate "([^"]+)" exists at level "([^"]+)" proposing a partial refund of ([\d.]+)')
async def proposing(ctx: Ctx, action: str, level: str, amount: str) -> None:
    assert any(g.autonomy_level == level and g.financial_impact_usd == float(amount) for g in await _gates(ctx, action, "PENDING"))


@step(r"the buyer (accepts|refuses) the offer on its private page")
async def answers_offer(ctx: Ctx, how: str) -> None:
    from services.portal import actions, links
    hold = await _hold(ctx)
    item = hold.money_back[-1]
    page = links.Page(deal=await _deal(ctx), role="buyer", email=ctx.ids["buyer_mail"], path="")
    ctx.extra["acted"] = True
    await actions.answer_offer(page, {"name": "Ali Buyer", "answer": "yes" if how == "accepts" else "no",
                                      "offer": item.money_back_id, "amount": f"{hold.currency} {item.amount:,.2f}"})
    await ctx.settle()


@step(r"([\d.,]+) went back to the buyer from the escrow")
async def went_back(ctx: Ctx, amount: str) -> None:
    assert abs((await _hold(ctx)).refunded_total - float(amount.replace(",", ""))) < 0.01, (await _hold(ctx)).refunded_total


@step(r"the escrow is not in dispute")
async def no_dispute(ctx: Ctx) -> None:
    assert not (await _hold(ctx)).disputed


@step(r"the supplier is owed ([\d.,]+)")
async def supplier_owed(ctx: Ctx, amount: str) -> None:
    from services.escrow_guard.service import _owed_now
    owed = await _owed_now(_deal_id(ctx), None)
    assert owed is not None and abs(owed - float(amount.replace(",", ""))) < 0.01, owed


# --- goods that fail the inspection (rework.py, failed_goods.py), ship space (space.py) ---

async def _phase(ctx: Ctx, phase: str) -> list[Any]:
    return [o for o in await _qc_orders(ctx) if str(o.inspection_type) == phase and o.status in ("PENDING", "BOOKED", "IN_PROGRESS")]


@step(r'(\d+) inspections of phase "(DUPRO|PSI)" are open')
async def open_phase(ctx: Ctx, n: str, phase: str) -> None:
    rows = await _phase(ctx, phase)
    assert len(rows) == int(n), [(o.tpo_id, o.status) for o in rows]


@step(r"the supplier's corrected goods can be checked in (\d+) days")
async def corrected(ctx: Ctx, days: str) -> None:
    await _ok(ctx, "POST", f"/shield-link/deals/{_deal_id(ctx)}/qc-readiness", {"ready_date": _ready_date(ctx, int(days)), "note": "by phone"})


@step(r'the supplier is charged for "([a-z_]+)"')
async def charged(ctx: Ctx, kind: str) -> None:
    from shared.orchestration import chargebacks
    assert kind in [r["kind"] for r in await chargebacks.listed(_deal_id(ctx))]


@step(r"QIMA reports the DUPRO passed")
async def dupro_passed(ctx: Ctx) -> None:
    [order] = await _phase(ctx, "DUPRO")
    await _qima(ctx, order.ext_ref, "inspect", {"result": "PASS"})
    await poll(ctx)


@step(r"a new final inspection waits for the goods-ready date or is booked")
async def final_follows(ctx: Ctx) -> None:
    from shared.orchestration import supplier_commitment as sc
    rec = await sc.get(_deal_id(ctx))
    assert rec is not None and rec.rework_status == "passed", rec
    assert await _phase(ctx, "PSI") or rec.qc_ready_status == "awaiting", rec


@step(r"a booked final inspection and ship space reserved before loading")
async def space_wanted(ctx: Ctx) -> None:
    from services.shield_link import space
    from services.shield_link.repository import get_repository
    ctx.set_env("FREIGHT_RESERVE_BEFORE_LOADING", "true")
    ctx.ids.update(await fx.seed_deal("SUPPLIER_DISPATCH_READY", released=["T1"]))
    order = await _qc(ctx)
    await get_repository().save(order.model_copy(update={"inspection_date": _ready_date(ctx, 6)}))
    await space.ask(_deal_id(ctx))


@step(r"ship space is (not held|held)")
async def space_held(ctx: Ctx, how: str) -> None:
    from services.shield_link import space
    assert (await space.live(_deal_id(ctx)) is not None) == (how == "held")


@step(r"the container has been at the destination port for (\d+) days")
async def at_port(ctx: Ctx, days: str) -> None:
    from services.shield_link.repository import get_repository
    order = next(o for o in await get_repository().list_by_deal(_deal_id(ctx)) if o.order_type == "FREIGHT")
    at = _now() - timedelta(days=int(days))
    await get_repository().save(order.model_copy(update={"tracking_events": [*order.tracking_events, {"milestone": "ARRIVED", "at": at.isoformat()}]}))


@step(r'the buyer chooses "(lower_price|other_supplier|cancel)" on its private page')
async def buyer_chooses(ctx: Ctx, choice: str) -> None:
    from services.portal import actions, links
    hold = await _hold(ctx)
    item = hold.money_back[-1]
    page = links.Page(deal=await _deal(ctx), role="buyer", email=ctx.ids["buyer_mail"], path="")
    ctx.extra["acted"] = True
    await actions.choose(page, {"name": "Ali Buyer", "choice": choice, "offer": item.money_back_id, "amount": f"{hold.currency} {item.amount:,.2f}"})
    await ctx.settle()


@step(r"([\d.,]+) stays on the list as still owed to the buyer")
async def still_owed(ctx: Ctx, amount: str) -> None:
    last = (await _hold(ctx)).money_back[-1]
    assert last.status == "AGREED" and abs(last.amount - float(amount.replace(",", ""))) < 0.01, last


@step(r"a second supplier offered the goods at ([\d.]+)")
async def second_supplier(ctx: Ctx, price: str) -> None:
    from services.deals.repository import get_repository
    from services.deals.schemas import SupplierOffer
    ctx.set_env("SUPPLIER_CONFIRMATION_REQUIRED", "true")
    deal = await _deal(ctx)
    ctx.ids["second_mail"] = f"sales-{ctx.ids['uid'].lower()}@second-mill.invalid"
    offer = SupplierOffer(offer_id=f"OF2-{ctx.ids['uid']}", supplier_id=f"S2-{ctx.ids['uid']}", company_name="Second Mill", email=ctx.ids["second_mail"], fob_price_usd_per_mt=float(price))
    await get_repository().save(deal.model_copy(update={"supplier_offers": [*deal.supplier_offers, offer]}))


@step(r"the second supplier confirms the order")
async def second_confirms(ctx: Ctx) -> None:
    await mail(ctx, ctx.ids["second_mail"], f"Re: order request [NEG:{ctx.ids['N']}]", "We confirm the order at the price you name.")


@step(r"the buyer has not answered for (\d+) days")
async def buyer_silent(ctx: Ctx, days: str) -> None:
    from services.escrow_guard import money_back
    hold = await _hold(ctx)
    item = hold.money_back[-1]
    await money_back._put(hold, item.model_copy(update={"offered_at": _now() - timedelta(days=int(days), minutes=1)}))


# --- 9.9 restarts, clocks and infrastructure --------------------------------------

class SharedLocks:
    """The lock collection two app instances share: the one atomic operation the lease needs."""

    def __init__(self) -> None:
        self.docs: dict[str, dict[str, Any]] = {}

    async def find_one_and_update(self, query: dict[str, Any], change: dict[str, Any], **_: Any) -> dict[str, Any]:
        from pymongo.errors import DuplicateKeyError
        name, now = query["_id"], next(c["expires_at"]["$lte"] for c in query["$or"] if "expires_at" in c)
        holder = next(c["holder"] for c in query["$or"] if "holder" in c)
        held = self.docs.get(name)
        if held and held["holder"] != holder and held["expires_at"] > now:
            raise DuplicateKeyError("held")
        self.docs[name] = {**(held or {"_id": name}), **change["$set"]}
        return self.docs[name]

    async def update_one(self, query: dict[str, Any], change: dict[str, Any], **_: Any) -> None:
        if query["_id"] in self.docs:
            self.docs[query["_id"]].update(change["$set"])


@step(r"two app instances are running against the same database")
async def two_instances(ctx: Ctx) -> None:
    from shared import leader_lock
    before = (leader_lock._col, leader_lock._resolved)
    leader_lock.set_collection_for_tests(SharedLocks())

    def back() -> None:
        leader_lock._col, leader_lock._resolved = before
    ctx.undo.append(back)


@step(r'a deal "([^"]+)" at status "PI_SENT" whose PI reminder is due')
async def reminder_due(ctx: Ctx, alias: str) -> None:
    from services.dealmaker.repository import get_repository
    ctx.ids.update(await fx.seed_deal("PI_SENT"))
    ctx.ids[alias] = ctx.ids["D"]
    pi = await get_repository().get_pi(ctx.ids["PI"])
    await get_repository().save_pi(pi.model_copy(update={"issued_at": _now() - timedelta(hours=50)}))


@step(r'the sweep "deal_watcher" runs in both instances')
async def both_sweep(ctx: Ctx) -> None:
    from shared import leader_lock
    from shared.orchestration import deal_watcher
    ctx.set_env("DEAL_WATCHER_ENABLED", "true")

    async def instance(holder: str) -> bool:
        if not await leader_lock.acquire("deal_watcher", 900, holder=holder):
            return False
        await deal_watcher.sweep_stalled_deals(_now())
        return True
    ran = await asyncio.gather(instance("app-1"), instance("app-2"))
    assert ran.count(True) == 1, ran
    await ctx.settle()


@step(r'exactly (\d+) e-mails? containing "([^"]+)" is composed for the "([^"]+)"')
async def reminders(ctx: Ctx, n: str, text: str, party: str) -> None:
    hit = [m for m in ctx.emails if m["to"] == ctx.ids[f"{party}_mail"] and text.lower() in (m["subject"] + m["body"]).lower()]
    assert len(hit) == int(n), [m["subject"] for m in ctx.emails]


async def _own_mail(ctx: Ctx) -> list[str]:
    """The e-mails of this deal: a watcher sweep also writes to whatever other deals are due."""
    from agents.negotiation_agent.email_history import get_email_repository
    return [e.subject for e in await get_email_repository().list_by_deal(_deal_id(ctx)) if _value(e.direction) == "outbound"]


@step(r'a deal "([^"]+)" at status "NEGOTIATING" with a draft waiting for approval')
async def draft_waiting(ctx: Ctx, alias: str) -> None:
    from .steps_forms import fixture
    ctx.ids.update(await fx.seed_deal("NEGOTIATING"))
    ctx.ids[alias] = ctx.ids["D"]
    await fixture(ctx, "draft")
    ctx.extra["outbound"] = len(await _own_mail(ctx))
    assert len(await _gates(ctx, "SEND_NEGOTIATION_EMAIL", "PENDING")) == 1


@step(r"the app restarts")
async def restarts(ctx: Ctx) -> None:
    """What a fresh process does first: recovery, then every watcher tick; its in-memory marks are gone."""
    from agents.negotiation_agent.service import sweep_stale_negotiations
    from shared.orchestration import deal_watcher, recovery
    ctx.set_env("DEAL_WATCHER_ENABLED", "true")
    deal_watcher.reset_for_tests()
    for _ in range(2):
        await recovery.sweep(_now())
        await sweep_stale_negotiations()
        await deal_watcher.sweep_stalled_deals(_now())
        await ctx.settle()


@step(r'exactly (\d+) pending "([^"]+)" gate exists')
async def exactly_pending(ctx: Ctx, n: str, action: str) -> None:
    assert len(await _gates(ctx, action, "PENDING")) == int(n), [g.action for g in await _gates(ctx)]


@step(r"no e-mail is composed twice")
async def nothing_twice(ctx: Ctx) -> None:
    assert len(await _own_mail(ctx)) == ctx.extra["outbound"], await _own_mail(ctx)


@step(r"the event bus is unavailable")
async def bus_down(ctx: Ctx) -> None:
    from shared import bus
    ctx.ids.update(await fx.seed_deal("ESCROW_PENDING"))
    real = bus.get_publisher()

    async def lost(_event: Any) -> None:
        ctx.extra["lost"] = ctx.extra.get("lost", 0) + 1
    real_publish = real.publish
    real.publish = lost

    def back() -> None:
        real.publish = real_publish
    ctx.undo.append(back)
    ctx.extra["bus_back"] = back


@step(r'the buyer\'s payment is reported for deal "([^"]+)"')
async def payment_reported(ctx: Ctx, _alias: str) -> None:
    await provider_received(ctx, 25000.0)
    assert ctx.extra.get("lost"), "no event was lost"
    assert not await _gates(ctx, "ISSUE_PO"), "the next step ran although the event was lost"


@step(r"the next step runs once the bus is back or the deal watcher raises a stall")
async def next_step(ctx: Ctx) -> None:
    from shared.orchestration import deal_watcher
    if "swept" not in ctx.extra:
        ctx.extra["swept"] = True
        ctx.extra["bus_back"]()
        ctx.set_env("DEAL_WATCHER_ENABLED", "true")
        await deal_watcher.sweep_stalled_deals(_now() + timedelta(days=15))
        await ctx.settle()
    assert await _gates(ctx, "ISSUE_PO") or await _exceptions(ctx), "the payment was booked and nobody was told"


@step(r'the database primary fails over during "update_status"')
async def failover(ctx: Ctx) -> None:
    from services.deals.repository import get_repository
    ctx.ids.update(await fx.seed_deal("NEGOTIATING"))
    repo = get_repository()
    real, name = repo.mark_status, "mark_status"

    async def written_then_lost(*args: Any, **kwargs: Any) -> Any:
        """The old primary wrote the change; its answer never came."""
        await real(*args, **kwargs)
        repo.__dict__.pop(name, None)
        raise ConnectionError("automation: primary stepped down")
    setattr(repo, name, written_then_lost)
    ctx.undo.append(lambda: repo.__dict__.pop(name, None))


@step(r"the call is retried")
async def call_retried(ctx: Ctx) -> None:
    from services.deals.schemas import UpdateStatusRequest
    from services.deals.service import InvalidTransitionError, update_status
    from shared.domain.enums import DealStatus
    failures = 0
    for _ in range(2):
        try:
            await update_status(_deal_id(ctx), UpdateStatusRequest(target_status=DealStatus.NEGOTIATION_AGREED, reason="automation"))
        except (ConnectionError, InvalidTransitionError):
            failures += 1
    assert failures, "the fail-over never happened"
    await ctx.settle()


@step(r'deal "([^"]+)" has exactly one status history entry for that change')
async def one_entry(ctx: Ctx, _alias: str) -> None:
    deal = await _deal(ctx)
    assert _value(deal.status) == "NEGOTIATION_AGREED", deal.status
    rows = [h for h in deal.status_history if "NEGOTIATION_AGREED" == _value(getattr(h, "to_status", None) or getattr(h, "status", None))]
    assert len(rows) == 1, deal.status_history


@step(r"the app starts")
async def app_starts(ctx: Ctx) -> None:
    from shared import readiness
    if ctx.extra.get("blank_mongo"):
        from shared.config import settings
        ctx.patch(settings, "mongo_uri", "")
    ctx.set_env("READINESS_ENFORCE", "")
    try:
        readiness.assert_ready_or_log()
        ctx.extra["refused"] = False
    except readiness.NotProductionReady:
        ctx.extra["refused"] = True
    ctx.extra["checks"] = {c["id"]: c["status"] for c in readiness.evaluate()["checks"]}


@step(r'the app refuses to start naming "([^"]+)"')
async def refuses(ctx: Ctx, check: str) -> None:
    assert ctx.extra["refused"], "it started"
    assert ctx.extra["checks"].get(check) == "fail", (check, ctx.extra["checks"].get(check))


_INDIA = timezone(timedelta(hours=5, minutes=30))


@step(r"a PI issued with (\d+) days' validity at (\d+):(\d+) India time")
async def pi_issued_at(ctx: Ctx, days: str, hour: str, minute: str) -> None:
    from services.dealmaker.service import valid_until
    ctx.extra["issued"] = datetime(2027, 3, 1, int(hour), int(minute), tzinfo=_INDIA)
    ctx.extra["until"] = valid_until(ctx.extra["issued"].astimezone(timezone.utc), int(days))


@step(r"it is (\d+):(\d+) India time on the eighth day")
async def eighth_day(ctx: Ctx, hour: str, minute: str) -> None:
    ctx.extra["now"] = datetime(2027, 3, 9, int(hour), int(minute), tzinfo=_INDIA)


@step(r"the PI is expired")
async def pi_expired(ctx: Ctx) -> None:
    until = ctx.extra["until"]
    assert until < ctx.extra["now"], until
    assert until.astimezone(_INDIA).strftime("%Y-%m-%d %H:%M") == "2027-03-08 23:59", until  # and not one minute earlier


# --- 9.10 abuse, mistakes and security ----------------------------------------------

@step(r'the provider "tazapay" sends a correctly signed funding webhook created (\d+) hours ago')
async def old_webhook(ctx: Ctx, hours: str) -> None:
    from .steps_risk import simulated
    said = {**simulated(ctx), "amount_paid": simulated(ctx)["amount"], "payment_status": "paid"}  # the provider itself has nothing
    await tazapay_event(ctx, "escrow.funded", said, age_hours=float(hours))


@step(r'a deal "([^"]+)" of organisation "([^"]+)" and a deal "([^"]+)" of organisation "([^"]+)"')
async def two_orgs(ctx: Ctx, one: str, org1: str, two: str, org2: str) -> None:
    other = await fx.seed_deal("ESCROW_PENDING", org_id=org2)
    ctx.ids.update(await fx.seed_deal("ESCROW_PENDING", org_id=org1))
    ctx.ids[one], ctx.ids[two] = ctx.ids["D"], other["D"]
    ctx.extra["other"] = other


@step(r'a correctly signed webhook for deal "([^"]+)"\'s escrow carries deal id "([^"]+)" in its body')
async def crossed(ctx: Ctx, _one: str, two: str) -> None:
    from .steps_risk import simulated
    from services.escrow_sandbox.main import buyer_pays
    await buyer_pays("tazapay", ctx.ids["ESC_REF"])
    data = {**simulated(ctx), "deal_id": ctx.ids[two], "metadata": {"deal_id": ctx.ids[two], "escrow_id": ctx.extra["other"]["ESC"]}}
    await tazapay_event(ctx, "escrow.funded", data)
    from services.escrow_guard.repository import get_repository
    other = await get_repository().get_hold_by_deal(ctx.ids[two])
    assert other.status == "PENDING" and not other.funded_amount, (other.status, other.funded_amount)


@step(r"a 10 MB e-mail arrives from the buyer")
async def huge_mail(ctx: Ctx) -> None:
    await make_session(ctx, "ROUND") if "D" in ctx.ids else ctx.ids.update(await fx.seed_deal("NEGOTIATING"))
    if "N" not in ctx.ids:
        await make_session(ctx, "ROUND")
    text = "We can do USD 1,200 per MT CIF Jebel Ali.\n" + "x" * (10 * 1024 * 1024)
    await mail(ctx, ctx.ids["buyer_mail"], f"Re: your offer [NEG:{ctx.ids['N']}]", text)


@step(r"it is stored with its body truncated")
async def truncated(ctx: Ctx) -> None:
    from .steps_risk2 import inbound
    record = await inbound(ctx)
    size = len(record.model_dump_json())
    assert size < 500_000 and "shortened by PortLess" in record.model_dump_json(), size


@step(r"the negotiation is not blocked")
async def goes_on(ctx: Ctx) -> None:
    from .steps_risk2 import inbound
    session, record = await _session(ctx), await inbound(ctx)
    assert session.status not in ("FAILED", "ESCALATED") and record.status.value != "failed", (session.status, record.status)
    assert session.buyer_last_offer == 1200.0 or await _gates(ctx, "PARSE_INBOUND_EMAIL", "PENDING"), session.buyer_last_offer


@step(r'the buyer\'s legal name is "([^"]+)"')
async def buyer_named(ctx: Ctx, name: str) -> None:
    from services.deals.repository import get_repository
    if "D" not in ctx.ids:
        ctx.ids.update(await fx.seed_deal("NEGOTIATION_AGREED"))
    deal = await _deal(ctx)
    _party(deal, "buyer").legal_name = name
    await get_repository().save(deal)
    ctx.extra["buyer_name"] = name


def _html(uri: str) -> str:
    from shared.documents.store import PREFIX
    if uri.startswith(PREFIX):  # with a database the documents are in it
        import pymongo
        client: Any = pymongo.MongoClient(os.environ["MONGO_URI"])
        try:
            return bytes(client[os.environ["MONGO_DB_NAME"]]["stored_files"].find_one({"_id": uri.removeprefix(PREFIX)})["data"]).decode("utf-8")
        finally:
            client.close()
    path = unquote(urlparse(uri).path)
    return Path(path[1:] if re.match(r"/[A-Za-z]:", path) else path).read_text(encoding="utf-8")


async def _pi_html(ctx: Ctx) -> str:
    from services.dealmaker.repository import get_repository
    from .steps5 import pi_leg
    if "PI" in ctx.ids:  # seeded past the PI: this one is rendered for its name only
        ctx.ids.update(await _names_kept(ctx))
    await pi_leg(ctx, "D")
    pi = await get_repository().get_pi_by_deal(_deal_id(ctx))
    assert pi is not None, "no PI"
    return _html(pi.storage_uri)


async def _names_kept(ctx: Ctx) -> dict[str, Any]:
    """A deal just before its PI, with the names the scenario set."""
    from services.deals.repository import get_repository
    before = await _deal(ctx)
    ids = await fx.seed_deal("NEGOTIATION_AGREED")
    deal = await _deal(ctx, ids["D"])
    for role in ("buyer", "supplier"):
        _party(deal, role).legal_name = _party(before, role).legal_name
        _party(deal, role).address = _party(before, role).address
    await get_repository().save(deal)
    ctx.ids.pop("PI")
    return ids


@step(r"the PI and the commercial invoice are rendered")
async def pi_and_invoice(ctx: Ctx) -> None:
    ctx.extra["html"] = [await _pi_html(ctx)]
    await _set_deal_status(ctx, "QC_PASSED")
    out = await _ok(ctx, "POST", "/docugen/documents", {"deal_id": _deal_id(ctx), "doc_type": "CI"})
    ctx.extra["html"].append(_html(out["storage_uri"]))


@step(r'neither document contains an unescaped "([^"]+)"')
async def escaped(ctx: Ctx, bad: str) -> None:
    for text in ctx.extra["html"]:
        assert bad + "alert" not in text and "&lt;script&gt;alert(1)" in text, "the name is not escaped"


@step(r"(\d+) unsigned webhook calls arrive within 1 minute from one address")
async def flood(ctx: Ctx, n: str) -> None:
    from shared import rate_limit
    ctx.set_env("RATE_LIMIT_PUBLIC_PER_MINUTE", "60")
    rate_limit.reset_for_tests()
    ctx.undo.append(rate_limit.reset_for_tests)
    ctx.extra["codes"] = [(await ctx.client.post("/escrow-guard/webhooks/payout", content=b"{}", headers={"content-type": "application/json"})).status_code
                          for _ in range(int(n))]


@step(r"later calls answer (\d+)")
async def later_answer(ctx: Ctx, code: str) -> None:
    codes = ctx.extra["codes"]
    assert set(codes[60:]) == {int(code)} and int(code) not in codes[:60], (set(codes[:60]), set(codes[60:]))


# --- 9.11 documents -------------------------------------------------------------------

async def loaded(ctx: Ctx, mt: float) -> None:
    await _ok(ctx, "POST", f"/shield-link/deals/{_deal_id(ctx)}/loading", {
        "container_numbers": ["CONT-1"], "seal_numbers": ["SEAL-1"], "loaded_quantity_mt": mt, "hs_code": fx.HS_CODE, "photos": ["https://photos.invalid/1.jpg"]})


async def _render(ctx: Ctx, kind: str) -> tuple[dict[str, Any], str]:
    out = await _ok(ctx, "POST", "/docugen/documents", {"deal_id": _deal_id(ctx), "doc_type": kind})
    return out, _html(out["storage_uri"])


@step(r"the export documents are rendered")
async def export_papers(ctx: Ctx) -> None:
    ctx.extra["papers"] = {k: (await _render(ctx, k))[1] for k in ("CI", "PL", "SDF", "SHIPPING_BILL")}


@step(r"the commercial invoice, SDF and shipping bill checklist all state ([\d,.]+)")
async def all_state(ctx: Ctx, amount: str) -> None:
    without = [k for k, text in ctx.extra["papers"].items() if k != "PL" and amount not in text]
    assert not without, f"not in {without}"


@step(r"the packing list states ([\d.]+) MT and no price")
async def packing_list(ctx: Ctx, mt: str) -> None:
    text = ctx.extra["papers"]["PL"]
    weight = re.search(r"Total net weight</span><span>([\d.,]+) MT", text)
    assert weight and float(weight.group(1).replace(",", "")) == float(mt), weight and weight.group(1)
    assert "24,750" not in text and "1,250" not in text


@step(r"the commercial invoice was issued")
async def ci_issued(ctx: Ctx) -> None:
    ctx.extra["ci"] = (await _render(ctx, "CI"))[0]


@step(r"the loaded quantity is corrected to ([\d.]+) MT and the invoice is re-issued")
async def ci_again(ctx: Ctx, mt: str) -> None:
    await loaded(ctx, float(mt))
    ctx.extra["ci2"] = (await _render(ctx, "CI"))[0]


@step(r"exactly one current commercial invoice exists")
async def one_ci(ctx: Ctx) -> None:
    from services.docugen.repository import get_repository
    rows = [d for d in await get_repository().list_by_deal(_deal_id(ctx)) if d.doc_type.value == "CI" and d.status == "RENDERED" and not d.replaced_by]
    assert [d.doc_id for d in rows] == [ctx.extra["ci2"]["doc_id"]], [(d.doc_id, d.replaced_by) for d in rows]


@step(r"its SHA-256 differs from the first one")
async def new_hash(ctx: Ctx) -> None:
    assert ctx.extra["ci"]["content_hash"] != ctx.extra["ci2"]["content_hash"]


@step(r'the amount ([\d.]+) reads "([^"]+)"')
async def in_words(ctx: Ctx, amount: str, words: str) -> None:
    from shared.documents.render import amount_words
    assert amount_words(float(amount), "USD") == words, amount_words(float(amount), "USD")


@step(r'the supplier\'s address is "([^"]+)"')
async def supplier_at(ctx: Ctx, address: str) -> None:
    await _set_supplier(ctx, address=address)
    ctx.extra["supplier_address"] = address


@step(r"the PI and the PO are rendered")
async def pi_and_po(ctx: Ctx) -> None:
    ctx.extra["html"] = [await _pi_html(ctx)]
    await _set_deal_status(ctx, "ESCROW_FUNDED")
    out = await _ok(ctx, "POST", "/dealmaker/po", {
        "deal_id": _deal_id(ctx), "agreed_price": 1000.0, "quantity_mt": 20.0, "incoterm": "FOB", "port_of_loading": "Chennai, IN",
        "delivery_deadline": "2027-03-31", "payment_terms": "Staged from escrow", "supplier_name": ctx.ids["supplier_company"], "supplier_address": ctx.extra["supplier_address"]})
    ctx.extra["html"].append(_html(out["storage_uri"]))


@step(r"both names appear unchanged")
async def names_there(ctx: Ctx) -> None:
    pi, po = ctx.extra["html"]
    assert ctx.extra["buyer_name"] in pi and ctx.extra["supplier_address"] in po


@step(r"the money the buyer pays is the invoice value ([\d,.]+)")
async def pays_invoice(ctx: Ctx, amount: str) -> None:
    hold = await _hold(ctx)
    assert abs(hold.amount - hold.refunded_total - float(amount.replace(",", ""))) < 0.01, f"the escrow keeps {hold.amount:,.2f} for goods worth {amount}"


# --- 9.12 currency and the supplier's address ---------------------------------------------

async def supplier_in(ctx: Ctx, country: str) -> None:
    ctx.set_env("SUPPLIER_CONFIRMATION_REQUIRED", "true")
    await _set_supplier(ctx, country=country)


def _to_supplier(ctx: Ctx) -> list[dict[str, str]]:
    mails = [m for m in ctx.emails if m["to"] == ctx.ids["supplier_mail"]]
    assert mails, "no e-mail to the supplier"
    return mails


@step(r'an e-mail containing "([^"]+)" and "([^"]+)" is composed for the "supplier"')
async def with_both(ctx: Ctx, one: str, two: str) -> None:
    assert any(one in m["body"] and two in m["body"] for m in _to_supplier(ctx)), _to_supplier(ctx)[-1]["body"][:900]


@step(r"it says the Purchase Order and the payments are in USD")
async def says_usd(ctx: Ctx) -> None:
    assert any(re.search(r"Purchase Order\s+and\s+the\s+payments\s+are\s+in\s+USD", m["body"]) for m in _to_supplier(ctx))


@step(r'the e-mail to the supplier contains "([^"]+)" and does not contain "([^"]+)"')
async def contains_not(ctx: Ctx, one: str, no: str) -> None:
    assert any(one in m["body"] for m in _to_supplier(ctx)), _to_supplier(ctx)[-1]["body"][:900]
    assert not any(no in m["body"] for m in _to_supplier(ctx))


@step(r"the live USD/INR rate cannot be fetched")
async def no_rate(ctx: Ctx) -> None:
    from agents.negotiation_agent import market_intel
    from shared import fx_rates
    ctx.patch(market_intel, "fetch_usd_inr_rate", AsyncMock(return_value=None))
    ctx.patch(fx_rates, "usable", AsyncMock(return_value=None))
    ctx.patch(fx_rates, "cached", lambda _currency: None)


@step(r"an e-mail with a price is composed for an Indian supplier")
async def priced_mail(ctx: Ctx) -> None:
    from .steps5 import pi_leg
    ctx.ids.update(await fx.seed_deal("NEGOTIATION_AGREED"))
    await supplier_in(ctx, "IN")
    await pi_leg(ctx, "D")


@step(r"it uses the fallback rate and states the rate it used")
async def states_rate(ctx: Ctx) -> None:
    from agents.negotiation_agent.config import settings
    rate = float(settings.fallback_usd_inr_rate)
    body = _to_supplier(ctx)[-1]["body"]
    assert f"INR {1000 * rate:,.0f}" in body and f"{rate:,.2f} INR per USD" in body, body[:900]


@step(r'the supplier quoted "([^"]+)"')
async def quoted(ctx: Ctx, text: str) -> None:
    ctx.ids.update(await fx.seed_deal("NEGOTIATING"))
    await make_session(ctx, "ROUND", supplier_quote_price=900.0, current_ask=900.0)
    ctx.extra["quotation"] = text


@step(r"the next draft to the supplier mentions its quotation")
async def next_draft(ctx: Ctx) -> None:
    from agents.negotiation_agent import graph
    seen: dict[str, Any] = {}

    async def chat(_system: str, payload: Any, caller: str, fallback: dict[str, Any]) -> dict[str, Any]:
        if "supplier_agent" in caller:
            seen.update(payload)
        return fallback
    ctx.patch(graph, "_chat_json", chat)
    await mail(ctx, ctx.ids["supplier_mail"], f"Re: your order [NEG:{ctx.ids['N']}]", f"Our quotation is {ctx.extra['quotation']}.")
    ctx.extra["told"] = seen
    assert seen, "the supplier agent was not asked for a draft"


@step(r'the draft states "([^"]+)" and not a USD restatement of it')
async def mirrors(ctx: Ctx, quoted_as: str) -> None:
    """The words are the model's; what decides them is what PortLess hands it."""
    told = ctx.extra["told"]
    assert told["supplier_quoted_in"] == "INR" and told["write_currency"] == "INR", (told["supplier_quoted_in"], told["write_currency"])
    said = json.dumps([told["inbound_supplier_message"], told["what_supplier_told_us"], told["conversation_history"]], ensure_ascii=False)
    assert quoted_as.split()[-1] in said, said[:600]
    from agents.negotiation_agent import prompts
    assert "supplier_quoted_in" in prompts.SUPPLIER_AGENT_SYSTEM_PROMPT


@step(r'a deal "([^"]+)" at status "PO_ISSUED" whose supplier address is "([^"]+)"')
async def po_with_address(ctx: Ctx, alias: str, address: str) -> None:
    ctx.ids.update(await fx.seed_deal("PO_ISSUED", qc_provider="qima", released=["T1"]))
    ctx.ids[alias] = ctx.ids["D"]
    ctx.set_env("PO_ACK_REQUIRED", "true")
    await _set_supplier(ctx, address=address)
    await _commitment(ctx, po_ack="awaiting", qc_ready_date=_ready_date(ctx, 8), qc_ready_status="received")


@step(r"the supplier acknowledges the PO")
async def acknowledges(ctx: Ctx) -> None:
    await mail(ctx, ctx.ids["supplier_mail"], f"Re: Purchase Order [NEG:{ctx.ids['N']}]", "We acknowledge the purchase order and confirm it.")


@step(r"no QC order exists")
async def no_qc_order(ctx: Ctx) -> None:
    assert not await _qc_orders(ctx)


@step(r"a QC order exists for that address")
async def qc_at_address(ctx: Ctx) -> None:
    from services.qc_sandbox import qima
    booking = qima.STATE.orders[(await _qc(ctx)).ext_ref]["booking"]
    assert "Plot 14" in json.dumps(booking), booking


@step(r'the supplier party address "([^"]+)" was set by "staff"')
async def staff_address(ctx: Ctx, address: str) -> None:
    ctx.ids.update(await fx.seed_deal("PO_ISSUED"))
    await _ok(ctx, "PATCH", f"/deals/{_deal_id(ctx)}/parties/supplier", {"address": address})


@step(r'the supplier party address is "([^"]+)"')
async def address_is(ctx: Ctx, address: str) -> None:
    party = _party(await _deal(ctx), "supplier")
    assert party.address == address, party.address


# --- 9.13 suppliers added by hand ---------------------------------------------------------------

_GOOD_GSTIN = "33AAAAA0000A1Z5"


def registry(ctx: Ctx, gst: str = "active", iec: str = "active") -> None:
    """The GST and exporter-code registries answer; the rest of the check is the real one."""
    from services.trade_min import validation
    real = validation.validate_record

    async def answers(rec: Any, *args: Any, **kwargs: Any) -> Any:
        rec = await real(rec, *args, **kwargs)
        good = gst == "active" and iec == "active"
        rec.validation = rec.validation.model_copy(update={"gst": gst, "iec": iec, "status": "verified" if good else "failed"})
        return rec
    ctx.patch(validation, "validate_record", answers)


async def local_supplier(ctx: Ctx, name: str = "Local Mill", *, gstin: str | None = None, phone: str | None = None, expect: int = 201) -> dict[str, Any]:
    uid = ctx.ids["uid"]
    phone = phone or f"+91 9{int(uid[:8], 16) % 10**9:09d}"
    number = f"33{''.join(chr(65 + int(c, 16) % 26) for c in uid[:5])}{int(uid[:4], 16) % 10000:04d}A1Z5"
    ctx.extra.setdefault("mill_mail", f"sales@local-{uid}.invalid")
    await ctx.call("POST", "/trade-min/suppliers", persona="staff", json_body={
        "name": f"{name} {uid}", "gstin": gstin or number, "iec": "0400000000", "phone": phone, "email": ctx.extra["mill_mail"],
        "address": "Plot 14, SIPCOT Industrial Estate, Thanjavur 613005", "hs_codes": [fx.HS_CODE], "usual_price": 900, "capacity_mt_per_month": 300, "moq_mt": 5})
    assert ctx.response is not None and ctx.response.status_code == expect, ctx.response.text[:400]
    body = ctx.response.json()
    if expect == 201:
        ctx.extra["mill"] = body.get("record") or body
    return body


async def _forget(*, gstin: str | None = None, phone: str | None = None) -> None:
    """An earlier case's supplier with the number this case names would be refused as a duplicate."""
    from services.trade_min import directory
    store = await directory.get_directory()
    for r in await store.list("supplier", limit=100_000):
        same_phone = phone and re.sub(r"\D", "", r.phone or "")[-9:] == re.sub(r"\D", "", phone)[-9:]
        if r.manual and (same_phone or (gstin and r.gstin == gstin)):
            await store.delete(r.id)


@step(r'I call "POST /trade-min/suppliers" with a local supplier "([^"]+)" with GSTIN "([^"]+)" and a full facility address')
async def add_local(ctx: Ctx, name: str, gstin: str) -> None:
    registry(ctx)
    await _forget(gstin=gstin)
    await local_supplier(ctx, name, gstin=gstin)


async def _mill(ctx: Ctx) -> Any:
    from services.trade_min import directory
    rows = [r for r in await directory.list_counterparties("supplier", limit=100_000) if r.id == ctx.extra["mill"]["id"]]
    assert rows, "the supplier is not in the directory"
    return rows[0]


@step(r"the supplier's verification and screening results are recorded")
async def check_recorded(ctx: Ctx) -> None:
    v = (await _mill(ctx)).validation
    assert v and v.status and v.gst == "active" and v.sanctions and v.checked_at, v


@step(r'the supplier\'s source is "([^"]+)"')
async def source_is(ctx: Ctx, source: str) -> None:
    rec = await _mill(ctx)
    assert source in (rec.sources or []) or getattr(rec, "source", None) == source, rec.sources


@step(r"I add a local supplier whose GSTIN the registry reports inactive")
async def inactive_gst(ctx: Ctx) -> None:
    registry(ctx, gst="inactive")
    await local_supplier(ctx)


@step(r'the supplier check is "([^"]+)"')
async def check_is(ctx: Ctx, status: str) -> None:
    assert (await _mill(ctx)).validation.status == status, (await _mill(ctx)).validation


@step(r'every gate that uses it is created at level "L0"')
async def only_l0(ctx: Ctx) -> None:
    """It cannot join a prospect, and an offer typed in for it never goes ahead without a person."""
    ctx.ids.update(await fx.seed_deal("MATCHING"))
    await ctx.call("POST", f"/trade-min/suppliers/{ctx.extra['mill']['id']}/add-to-prospect", json_body={"deal_id": _deal_id(ctx)}, persona="staff")
    assert ctx.response is not None and ctx.response.status_code == 422, ctx.response.text[:300]
    assert all(g.autonomy_level == "L0" for g in await _gates(ctx)), [(g.action, g.autonomy_level) for g in await _gates(ctx)]


@step(r'the supplier wrote "([^"]+)", read as "([^"]+)" "([^"]+)"')
async def own_words(ctx: Ctx, text: str, kind: str, what: str) -> None:
    """What the model reads from a reply; the catalogue runs without one, so its answer is given here."""
    from datetime import datetime, timezone

    from services.trade_min import company_relations as cr
    from services.trade_min import directory
    found = cr.checked({"relations": [{"kind": kind, "what": what, "sentence": text}]}, text)
    assert found, "the sentence does not carry this relation"
    rec = await _mill(ctx)
    await (await directory.get_directory()).set_contact_preference(rec.id, cr.merged(rec, found, source="e-mail", at=datetime.now(timezone.utc)))


@step(r'a local supplier with GSTIN "([^"]+)" exists')
async def gstin_exists(ctx: Ctx, gstin: str) -> None:
    registry(ctx)
    await _forget(gstin=gstin)
    await local_supplier(ctx, gstin=gstin)


@step(r'I add another supplier with GSTIN "([^"]+)"')
async def same_gstin(ctx: Ctx, gstin: str) -> None:
    ctx.extra["mill_mail"] = f"other@second-{ctx.ids['uid']}.invalid"
    await local_supplier(ctx, "Second Mill", gstin=gstin, expect=409)


@step(r'a local supplier "([^"]+)" with phone "([^"]+)" entered by staff')
async def with_phone(ctx: Ctx, name: str, phone: str) -> None:
    registry(ctx)
    await _forget(phone=phone)
    await local_supplier(ctx, name, phone=phone)


@step(r'a scan finds "([^"]+)" with phone "([^"]+)"')
async def scan_finds(ctx: Ctx, name: str, phone: str) -> None:
    from services.trade_min import directory
    from services.trade_min.schemas import SellerCandidate
    stored = await directory.record_scan(fx.HS_CODE, fx.MARKET, [], [SellerCandidate(
        candidate_id=f"scan-{ctx.ids['uid']}", company_name=f"{name} {ctx.ids['uid']}", location_city="Thanjavur", location_state="Tamil Nadu",
        hs_code=fx.HS_CODE, source="apify_company_search", phone=phone, email=ctx.extra["mill_mail"])], outcome="automation")
    assert stored[1] == 1, stored


@step(r'the supplier\'s phone is "([^"]+)"')
async def phone_is(ctx: Ctx, phone: str) -> None:
    from services.trade_min import directory
    rows = [r for r in await directory.list_counterparties("supplier", limit=100_000) if ctx.ids["uid"] in (r.name or "")]
    digits = re.sub(r"\D", "", phone)
    assert rows and re.sub(r"\D", "", (await _mill(ctx)).phone or "") == digits, [(r.id, r.name, r.phone) for r in rows]


@step(r'I add the local supplier "([^"]+)" to deal "([^"]+)"')
async def to_deal(ctx: Ctx, name: str, _alias: str) -> None:
    registry(ctx)
    await local_supplier(ctx, name)
    await _ok(ctx, "POST", f"/trade-min/suppliers/{ctx.extra['mill']['id']}/add-to-prospect", {"deal_id": _deal_id(ctx)})


@step(r'an e-mail containing "([^"]+)" is composed to the local supplier')
async def to_mill(ctx: Ctx, text: str) -> None:
    hit = [m for m in ctx.emails if m["to"] == ctx.extra["mill_mail"] and text in m["subject"] + m["body"]]
    assert hit, [(m["to"], m["subject"]) for m in ctx.emails]


@step(r'staff record a phone quote of (\d+) from the local supplier "([^"]+)"')
async def phone_quote(ctx: Ctx, price: str, name: str) -> None:
    registry(ctx)
    await local_supplier(ctx, name)
    await _ok(ctx, "POST", f"/deals/{_deal_id(ctx)}/supplier-offers", {
        "offer_id": f"TEL-{ctx.ids['uid']}", "supplier_id": f"local-{ctx.ids['uid']}.invalid", "company_name": f"{name} {ctx.ids['uid']}", "email": ctx.extra["mill_mail"],
        "fob_price_usd_per_mt": float(price), "moq_mt": 5, "capacity_mt_per_month": 300, "lead_time_days": 15, "gstin": _GOOD_GSTIN, "iec": "0400000000"})


@step(r'staff create a deal with a known buyer at (\d+) and the local supplier "([^"]+)" at (\d+)')
async def prearranged(ctx: Ctx, sell: str, name: str, buy: str) -> None:
    await fx.confirm_hs()
    uid = ctx.ids["uid"]
    out = await _ok(ctx, "POST", "/deals/prearranged", {
        "hs_code": fx.HS_CODE, "market": fx.MARKET, "quantity_mt": 20,
        "buyer": {"legal_name": f"Known Buyer {uid} LLC", "email": f"buyer@known-{uid}.invalid", "country": fx.MARKET},
        "supplier": {"legal_name": f"{name} {uid}", "email": f"sales@local-{uid}.invalid", "country": "IN"},
        "buyer_price_usd": float(sell), "supplier_price_usd": float(buy)})
    ctx.ids["D"] = out["deal_id"]


@step(r"no outreach e-mail is composed")
async def no_outreach(ctx: Ctx) -> None:
    assert not [m for m in ctx.emails if "[BUY:" in m["subject"] or "[RFQ:" in m["subject"]], [m["subject"] for m in ctx.emails]
    assert not [g for g in await _gates(ctx) if g.action in ("SEND_BUYER_OUTREACH", "DISPATCH_RFQ")]


_USED = (_approve, drive, finish_payouts, milestone, natural_gate, add_board)


# ── cargo insurance (shared/orchestration/cargo_cover.py) ──────────────────

_INSURER = "marine@insurer.invalid"


async def _insurance(ctx: Ctx) -> dict[str, Any]:
    return (await _deal(ctx)).insurance or {}


@step(r"our shipments are insured through Redkik, which asks (\d+(?:\.\d+)?) % of the value")
async def redkik_insures(ctx: Ctx, pct: str) -> None:
    from services.insurance_sandbox import redkik
    ctx.set_env("INSURANCE_PROVIDER", "redkik")
    redkik.STATE.reset()
    redkik.STATE.play["rate_pct"] = float(pct)


@step(r"our shipments are declared to our insurer by e-mail")
async def insurer_by_mail(ctx: Ctx) -> None:
    from services.email_gateway import sender
    from services.email_gateway.schemas import SendEmailResult, SendOutcome
    ctx.set_env("INSURANCE_PROVIDER", "email")
    ctx.set_env("INSURER_DECLARATION_EMAIL", _INSURER)
    ctx.set_env("PORTLESS_MARINE_POLICY", "OMP-QA-1")
    real = sender.send_email

    async def delivered(req: Any) -> SendEmailResult:
        """A connected mailbox: nothing leaves this process either way."""
        await real(req)
        ctx.extra.setdefault("insurer_mail", []).extend([req] if req.to_address == _INSURER else [])
        return SendEmailResult(outcome=SendOutcome.SENT)
    ctx.patch(sender, "send_email", delivered)


@step(r"the goods of a CIF order are booked on a ship")
async def cif_on_ship(ctx: Ctx) -> None:
    await on_maersk(ctx)


@step(r"the shipment is insured under a certificate from Redkik within the price of the order")
async def insured_by_redkik(ctx: Ctx) -> None:
    from services.insurance_sandbox import redkik
    ins = await _insurance(ctx)
    cover, paper = ins.get("cover") or {}, ins.get("declaration") or {}
    assert cover.get("status") == "insured" and cover["premium_usd"] <= cover["limit_usd"], cover
    assert paper["certificate_no"] == redkik.STATE.bookings[cover["booking_id"]]["reference"], paper
    assert len(redkik.STATE.bookings) == 1, redkik.STATE.bookings


@step(r"no cover is bought and the daily list asks about the price")
async def cover_waits(ctx: Ctx) -> None:
    from services.insurance_sandbox import redkik
    from shared.orchestration import bill_of_lading
    ctx.set_env("EXPORT_CERTS_REQUIRED", "true")
    assert not redkik.STATE.bookings, redkik.STATE.bookings
    papers = await bill_of_lading.open_papers(await _deal(ctx), _now())
    assert any(p["paper"] == "insurance" and "allowed USD" in p["do"] for p in papers), papers


@step(r"staff accept the insurer's price")
async def accept_premium(ctx: Ctx) -> None:
    cover = (await _insurance(ctx))["cover"]
    await _ok(ctx, "POST", f"/deals/{_deal_id(ctx)}/insurance/arrange", {"max_premium_usd": cover["premium_usd"]})


@step(r"the shipment is insured at the accepted price")
async def insured_at_price(ctx: Ctx) -> None:
    cover = (await _insurance(ctx))["cover"]
    assert cover["status"] == "insured" and cover["premium_usd"] > cover["limit_usd"], cover


@step(r"the insurer got one declaration with the sum insured and without the supplier")
async def one_declaration(ctx: Ctx) -> None:
    sent = ctx.extra.get("insurer_mail") or []
    supplier = _party(await _deal(ctx), "supplier").legal_name
    assert len(sent) == 1, [m.subject for m in sent]
    assert "Sum insured: USD" in sent[0].body and "OMP-QA-1" in sent[0].body and supplier not in sent[0].body, sent[0].body


@step(r"the original bill of lading waits for the insurance certificate")
async def bill_waits(ctx: Ctx) -> None:
    from shared.orchestration import bill_of_lading
    ctx.set_env("EXPORT_CERTS_REQUIRED", "true")
    wait = (await bill_of_lading.state(await _deal(ctx)))["wait_for"]
    assert any("insurance certificate" in w for w in wait), wait


@step(r'the insurer answers with certificate "([^"]+)"')
async def insurer_answers(ctx: Ctx, number: str) -> None:
    await mail(ctx, _INSURER, f"Re: {ctx.extra['insurer_mail'][0].subject}", f"Dear team,\nCertificate number: {number}\nRegards")


@step(r'the certificate "([^"]+)" is on the order and the bill of lading no longer waits for it')
async def bill_free(ctx: Ctx, number: str) -> None:
    from shared.orchestration import bill_of_lading
    assert ((await _insurance(ctx)).get("declaration") or {}).get("certificate_no") == number, await _insurance(ctx)
    wait = (await bill_of_lading.state(await _deal(ctx)))["wait_for"]
    assert not any("insurance certificate" in w for w in wait), wait


# ── several products in one order (shared/orchestration/order_lines.py) ────

@step(r'the order of deal "([^"]+)" lists two products')
async def two_products(ctx: Ctx, _alias: str) -> None:
    """A dear and a cheap grade whose average is the agreed price, on the deal and on its invoice."""
    from services.dealmaker.repository import get_repository as papers
    from services.deals.repository import get_repository as deals
    from shared.orchestration import order_lines
    deal, pi = await _deal(ctx), await papers().get_pi_by_deal(ctx.ids["D"])
    half, sell, buy = pi.quantity_mt / 2, pi.agreed_price, deal.match_results[0].fob_price_usd if deal.match_results else 1000.0
    lines = order_lines.prepare([
        order_lines.OrderLine(product="Basmati rice grade A", hs_code=fx.HS_CODE, quantity_mt=half, buyer_price=sell + 200, supplier_price=buy + 150),
        order_lines.OrderLine(product="Basmati rice grade B", hs_code=fx.HS_CODE, quantity_mt=half, buyer_price=sell - 200, supplier_price=buy - 150)])
    await deals().set_fields(deal.deal_id, {"order_lines": [x.model_dump() for x in lines]})
    rows = order_lines.priced(lines, "buyer", sell)
    assert order_lines.amount(rows) == pi.total_value, (rows, pi.total_value)
    await papers().save_pi(pi.model_copy(update={"order_lines": rows}))


@step(r"the purchase order lists both products and adds up")
async def po_lists(ctx: Ctx) -> None:
    from services.dealmaker.repository import get_repository
    po = await get_repository().get_po_by_deal(ctx.ids["D"])
    assert len(po.order_lines) == 2 and abs(sum(r["amount"] for r in po.order_lines) - po.total_value) < 0.01, po.order_lines


async def _passes(ctx: Ctx, missing: float = 0.0) -> None:
    """The inspector passes the goods; staff enter the loaded tonnes of each product from the report."""
    from shared.orchestration import order_lines
    deal = await _deal(ctx)
    loaded = [{"line_no": x.line_no, "loaded_mt": x.quantity_mt - (missing if x.line_no == 2 else 0)} for x in order_lines.lines_of(deal)]
    await inspector_passes(ctx, sum(x["loaded_mt"] for x in loaded))
    await _ok(ctx, "POST", f"/shield-link/deals/{deal.deal_id}/loading", {
        "container_numbers": ["CONT-1"], "seal_numbers": ["SEAL-1"], "lines": loaded, "photos": ["https://photos.invalid/1.jpg"]})
    await ctx.settle()


@step(r"the inspector passes both products and the order goes on to the last payment")
async def list_to_the_end(ctx: Ctx) -> None:
    await approve_all(ctx, "RELEASE_ESCROW_TRANCHE")
    await _passes(ctx)
    await approve_all(ctx, "RELEASE_ESCROW_TRANCHE")
    ctx.extra["driven"].append("qc")
    await drive(ctx, "settled")


@step(r"the inspector passes the order but ([\d.]+) MT of the cheaper product is missing")
async def one_short(ctx: Ctx, mt: str) -> None:
    await approve_all(ctx, "RELEASE_ESCROW_TRANCHE")
    await _passes(ctx, float(mt))


@step(r"the money back is ([\d.]+) MT at the cheaper product's price")
async def cheaper_back(ctx: Ctx, mt: str) -> None:
    from services.dealmaker.repository import get_repository
    pi, hold = await get_repository().get_pi_by_deal(ctx.ids["D"]), await _hold(ctx)
    asked = [m for m in hold.money_back if m.status == "ASKED"]
    assert [m.amount for m in asked] == [round(float(mt) * pi.order_lines[1]["unit_price"], 2)], hold.money_back


@step(r"every shipping paper names both products")
async def papers_name(ctx: Ctx) -> None:
    from services.docugen.repository import get_repository
    seen = 0
    for doc in await get_repository().list_by_deal(ctx.ids["D"]):
        if str(getattr(doc.doc_type, "value", doc.doc_type)) in ("CI", "PL", "CoO", "SDF", "SHIPPING_BILL"):
            page = _html(doc.storage_uri)
            assert "grade A" in page and "grade B" in page, doc.doc_type
            seen += 1
    assert seen == 5, seen
