"""What each private page shows. The buyer's page never names the supplier, its town or its price;
the supplier's page never names the buyer or what it pays."""
from __future__ import annotations

import logging
from typing import Any

from . import i18n, reader
from .i18n import day
from .links import BUYER, CUSTOMS, FREIGHT, SUPPLIER, Page

logger = logging.getLogger(__name__)

_BUYER_DOCS = {"SALES_CONTRACT": "Sales contract", "CI": "Commercial invoice", "PL": "Packing list",
               "CoO": "Certificate of origin", "ACCEPTANCE_CERTIFICATE": "Delivery and acceptance certificate",
               "SETTLEMENT_STATEMENT": "Statement of account", "CREDIT_NOTE": "Credit note"}
_SUPPLIER_DOCS = {"REMITTANCE_ADVICE": "Payment advice"}
_AFTER_PI = ("PI_ACCEPTED", "ESCROW_PENDING", "ESCROW_FUNDED", "PO_ISSUED", "SUPPLIER_DISPATCH_READY", "QC_PASSED",
             "QC_FAILED", "IN_TRANSIT", "CLEARED", "PAID", "DISPUTE", "REFUNDED")
OVER = ("PAID", "CANCELLED", "REFUNDED", "NEGOTIATION_FAILED")
BEFORE_PRICE = ("DRAFT", "MATCHING", "NEGOTIATING")


def text_of(x: Any) -> str:
    return str(getattr(x, "value", x) or "")


def money(amount: Any, currency: str = "USD") -> str:
    return f"{currency} {float(amount):,.2f}"


async def _orders(deal_id: str) -> list[Any]:
    from services.shield_link.repository import get_repository  # type: ignore[import]
    return await get_repository().list_by_deal(deal_id)


async def _approvals(deal_id: str) -> list[Any]:
    from services.hitl_approval.service import list_approvals  # type: ignore[import]
    return await list_approvals(deal_id=deal_id)


def being_checked(approvals: list[Any], action: str, leg_id: str | None = None) -> bool:
    """The party has answered and the answer is waiting for us or being carried out."""
    return any(a.action == action and (a.callback_payload or {}).get("leg_id") == leg_id
               and a.status in ("PENDING", "APPROVED", "AUTO_APPROVED") for a in approvals)


async def _documents(deal_id: str, titles: dict[str, str]) -> list[dict[str, str]]:
    from services.docugen.service import list_deal_documents  # type: ignore[import]
    rows = (await list_deal_documents(deal_id)).documents
    return [{"id": d.doc_id, "title": titles[text_of(d.doc_type)], "date": day(d.rendered_at or d.created_at)}
            for d in rows if text_of(d.doc_type) in titles and d.status == "RENDERED" and not d.draft and not d.replaced_by]


def _inspections(orders: list[Any], leg_id: str | None) -> list[dict[str, str]]:
    from shared.orchestration import inspection_plan
    out = []
    for o in orders:
        if o.order_type != "QC" or o.superseded or o.status in ("FAILED", "CANCELLED") or (leg_id and o.leg_id != leg_id):
            continue
        result = {"PASS": "passed", "FAIL": "not passed"}.get(o.qc_result or "")
        out.append({"label": inspection_plan.label(o.inspection_type), "date": day(o.inspection_date),
                    "result": result or ("done, report on its way" if o.provider_status == "INSPECTED" else "planned")})
    return out


_VOYAGE = {"DEPARTED": "Left port", "ARRIVED": "Arrived at port", "DISCHARGED": "Unloaded from the ship",
           "DELIVERED": "Delivered", "EMPTY_RETURNED": "Empty container returned"}


def _voyage(events: list[dict[str, Any]]) -> list[dict[str, str]]:
    """The sea journey, newest first. What happened before the ship left would show where the
    goods were loaded, so it is left out."""
    out: list[dict[str, str]] = []
    for e in reversed(events):
        what = _VOYAGE.get(str(e.get("milestone")))
        place = e.get("location") or {}
        row = {"what": what or "", "date": day(e.get("at")),
               "where": str((place.get("name") or place.get("unlocode") or "") if isinstance(place, dict) else place)}
        if what and row not in out:  # one line for many containers
            out.append(row)
    return out


def _released(deal: Any) -> dict[str, str] | None:
    """How the buyer gets the bill of lading, once we handed it over."""
    h = getattr(deal, "bl_handover", None) or {}
    if not h.get("form"):
        return None
    return {"form": h["form"], "sent": day(h.get("sent_on")), "courier": h.get("courier") or "", "tracking": h.get("tracking") or "",
            "received": day(h.get("received_on"))}


def _product(deal: Any) -> str:
    """The product in the reader's language when staff entered that name in the catalogue."""
    from shared import catalogue
    from shared.product_label import product_title
    from shared.orchestration import order_lines
    if order_lines.lines_of(deal):
        return order_lines.names(deal) or ""
    line = catalogue.line_for(deal.hs_code)
    return (line.local_names.get(i18n.current()) if line else None) or product_title(deal.hs_code)


def files_of(state: dict[str, Any], email: str) -> list[dict[str, Any]]:
    """Only what this company sent: a replaced supplier's files are not shown to the next one."""
    return [f for f in state.get("files", []) if f.get("by") == email]


def _file_rows(mine: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """What the sender sees of its own files, with what does not match the order."""
    from .files import sentence
    still_open = {f["id"] for f in reader.open_points(mine)}
    return [{"name": f["name"], "date": day(f["at"]), "fits": (f.get("reading") or {}).get("status") == "fits",
             "differences": [sentence(d, i18n.current()) for d in (f.get("reading") or {}).get("differences") or []
                             if f["id"] in still_open and not d.get("staff_only")]} for f in mine]


def _lines(rows: Any, currency: str = "USD") -> list[dict[str, str]]:
    """Several products, each with the reader's own price."""
    return [{"product": r["product"], "quantity": f"{r['quantity_mt']:g} MT", "price": money(r["unit_price"], currency)} for r in rows or []]


def _common(page: Page, state: dict[str, Any]) -> dict[str, Any]:
    from services.portal import whatsapp
    from shared import company_profile
    status = text_of(page.deal.status)
    consent = state.get("whatsapp") or {}
    return {"side": page.side, "deal_id": page.deal_id, "brand": company_profile.brand(), "status": status,
            "over": status in OVER, "stopped": status in ("CANCELLED", "REFUNDED", "NEGOTIATION_FAILED"),
            "product": _product(page.deal), "path": page.path,
            "files": _file_rows(files_of(state, page.email)),
            "contact": company_profile.contact_lines(), "whatsapp_on": whatsapp.enabled(),
            "whatsapp_number": consent.get("number") if consent.get("email") == page.email else None}


# -- buyer --------------------------------------------------------------------

def _steps(done: dict[str, bool]) -> list[dict[str, Any]]:
    """The order as a list of steps; the first one not done is the current one."""
    out, current = [], True
    for label, ok in done.items():
        out.append({"label": label, "state": "done" if ok else "now" if current else "later"})
        current = current and ok
    return out


_RHYTHM = {("week", 1): "every week", ("month", 1): "every month"}


async def _contract(deal_id: str) -> dict[str, Any] | None:
    from shared.orchestration import contracts
    c = await contracts.for_page(deal_id)
    if c is None:
        return None
    rhythm = i18n.t(_RHYTHM[(c.every, 1)]) if c.interval == 1 else \
        i18n.t("every {n} weeks" if c.every == "week" else "every {n} months", n=c.interval)
    return {"id": c.contract_id, "hash": c.document_hash, "quantity_mt": c.quantity_mt, "rhythm": rhythm, "start": day(c.start),
            "end": day(c.end), "price": money(c.base_price_usd, c.currency), "incoterm": c.incoterm, "indexed": c.rule == "indexed",
            "index_name": contracts.index_label(c, c.hs_code), "share": f"{c.share_pct:g}", "low": money(c.floor_usd or 0, c.currency),
            "high": money(c.ceiling_usd or 0, c.currency), "can_accept": contracts.can_accept(c),
            "accepted": day(c.accepted_at) if c.status == "accepted" else None}


def _choice(hold: Any) -> dict[str, Any] | None:
    """The goods failed the final inspection again: what the buyer can choose, or chose."""
    from services.escrow_guard import failed_goods  # type: ignore[import]
    item = failed_goods.item_of(hold)
    if item is None or item.status in ("ASKED", "WITHDRAWN"):
        return None
    return {"id": item.money_back_id, "open": failed_goods.open_choices(item) if item.status == "OFFERED" else [], "made": item.choice,
            "amount": money(item.amount, hold.currency), "still": money(failed_goods.still_in_escrow(hold), hold.currency),
            "released": money(hold.released_total, hold.currency) if hold.released_total else None,
            "found": item.reason, "until": day(failed_goods.deadline(item))}


async def buyer(page: Page, state: dict[str, Any]) -> dict[str, Any]:
    from services.dealmaker.repository import get_repository as dm_repo  # type: ignore[import]
    from services.dealmaker.service import is_pi_expired, pi_expiry  # type: ignore[import]
    from services.escrow_guard.repository import get_repository as eg_repo  # type: ignore[import]
    from shared.connectors.escrow import enabled_providers
    from shared.orchestration import inspection_plan

    deal, v = page.deal, _common(page, state)
    pi = await dm_repo().get_pi_by_deal(page.deal_id)
    hold = await eg_repo().get_hold_by_deal(page.deal_id)
    if hold is not None and hold.status == "FAILED":
        hold = None
    orders, approvals = await _orders(page.deal_id), await _approvals(page.deal_id)
    from .links import party
    me = party(deal, BUYER)
    v["company"] = getattr(pi, "buyer_name", None) or getattr(me, "legal_name", None) or ""
    v["quantity_mt"] = getattr(pi, "quantity_mt", None) or deal.quantity_mt

    v["invoice"] = None
    if pi is not None and pi.status in ("SENT", "ACCEPTED"):
        expired = pi.status == "SENT" and is_pi_expired(pi)
        waiting = pi.status == "SENT" and being_checked(approvals, "CONFIRM_PI_ACCEPTANCE")
        v["invoice"] = {
            "id": pi.pi_id, "hash": pi.content_hash, "price": money(pi.agreed_price, pi.currency),
            "total": money(pi.total_value, pi.currency), "terms": f"{pi.incoterm} {pi.port_of_destination}",
            "lines": _lines(pi.order_lines, pi.currency),
            "packing": pi.packing_spec, "valid_until": day(pi_expiry(pi)), "accepted": pi.status == "ACCEPTED",
            "accepted_on": day(pi.accepted_at), "expired": expired, "waiting": waiting,
            "can_accept": pi.status == "SENT" and not expired and not waiting and v["status"] == "PI_SENT"}

    names = {"tazapay": "Tazapay", "escrow_com": "Escrow.com"}
    chosen = (hold.provider if hold else None) or getattr(pi, "escrow_provider", None) or deal.escrow_provider
    v["escrow"] = {"chosen": chosen, "name": names.get(str(chosen), str(chosen or "").title()),
                   "options": [{"key": k, "name": names.get(k, k.title())} for k in enabled_providers()],
                   "can_choose": bool(v["invoice"] and v["invoice"]["can_accept"]) and hold is None}

    v["payment"] = None
    if hold is not None:
        url = str(hold.checkout_url or "")
        due = hold.shortfall if hold.status == "PARTIALLY_FUNDED" else hold.amount
        v["payment"] = {"paid": hold.status in ("FUNDED", "RELEASED"), "partly": hold.status == "PARTIALLY_FUNDED",
                        "refunded": hold.status == "REFUNDED", "due": money(due or 0, hold.currency),
                        "received": money(hold.funded_amount or 0, hold.currency),
                        "returned": [{"amount": money(m.amount, hold.currency), "date": day(m.paid_at), "kind": m.kind}
                                     for m in hold.money_back if m.status == "PAID"],
                        "url": url if url.startswith("https://") and hold.status in ("PENDING", "PARTIALLY_FUNDED") else None}

    plan = await inspection_plan.plan_for(page.deal_id)
    words = "; ".join(f"{i18n.t(m['label'])} ({i18n.t(m['when'])})" for m in (inspection_plan.META[t] for t in plan))
    v["inspection"] = {"plan": words, "types": plan, "rows": _inspections(orders, None),
                       "all": [{"key": t, "label": inspection_plan.label(t)} for t in inspection_plan.ORDER],
                       "can_change": pi is None and v["status"] in BEFORE_PRICE,
                       "can_ask": bool(v["invoice"] and v["invoice"]["can_accept"])}

    freight = next((o for o in reversed(orders) if o.order_type == "FREIGHT" and o.status not in ("FAILED", "CANCELLED")), None)
    v["shipment"] = None
    if freight is not None:
        v["shipment"] = {
            "carrier": freight.carrier or freight.provider.title(), "vessel": freight.vessel, "from": freight.origin_port,
            "to": freight.destination_port, "etd": day(freight.etd), "eta": day(freight.eta),
            "bill_of_lading": freight.transport_document_reference, "released": _released(deal), "delivered": day(freight.delivered_at),
            "containers": [c.get("equipment_reference") for c in freight.containers if c.get("equipment_reference")]
            or ([freight.container_number] if freight.container_number else []),
            "events": _voyage(freight.tracking_events)}

    goods = None
    if hold is not None and hold.inspection_opened_at:
        checking = any(a.action == "CONFIRM_BUYER_ACCEPTANCE" and a.status == "PENDING" for a in approvals)
        from services.escrow_guard import money_back  # type: ignore[import]
        claim = money_back.claim_of(hold)
        goods = {"accepted": day(hold.buyer_accepted_at), "disputed": hold.disputed, "waiting": checking,
                 "claim": claim and {"id": claim.money_back_id, "status": claim.status, "total": f"{claim.loaded_mt:g}",
                                     "quantity": f"{claim.quantity_mt:g}" if claim.quantity_mt else None,
                                     "amount": money(claim.amount, hold.currency)},
                 "until": day(hold.inspection_deadline),
                 "open": hold.status in ("FUNDED", "RELEASED") and not hold.buyer_accepted_at and not hold.disputed
                 and not checking and any(t.trigger == "ACCEPTED" and t.status == "PENDING" for t in hold.tranches)}
    v["goods"] = goods
    v["choice"] = _choice(hold) if v["status"] == "DISPUTE" else None
    v["contract"] = await _contract(page.deal_id)

    status = v["status"]
    v["steps"] = _steps({
        "Invoice accepted": bool(v["invoice"] and v["invoice"]["accepted"]),
        "Payment in escrow": bool(v["payment"] and v["payment"]["paid"]),
        "Goods inspected": status in ("QC_PASSED", "IN_TRANSIT", "CLEARED", "PAID"),
        "On the way": status in ("IN_TRANSIT", "CLEARED", "PAID"),
        "Delivered": bool(goods or (freight and freight.delivered_at)),
        "Goods accepted": bool(goods and goods["accepted"]) or status == "PAID"})
    v["documents"] = await _documents(page.deal_id, _BUYER_DOCS) if status in _AFTER_PI else []
    return v


# -- supplier -----------------------------------------------------------------

async def supplier(page: Page, state: dict[str, Any]) -> dict[str, Any]:
    from services.dealmaker.repository import get_repository as dm_repo  # type: ignore[import]
    from services.escrow_guard.repository import get_repository as eg_repo  # type: ignore[import]
    from shared.orchestration import packing, qc_schedule, supplier_address, supplier_commitment, supplier_legs

    from .links import _session, party
    deal, v = page.deal, _common(page, state)
    leg = supplier_legs.leg(deal, page.leg_id) if page.leg_id else None
    me = party(deal, SUPPLIER)
    session = await _session(page.deal_id)
    rec = None if leg else await supplier_commitment.get(page.deal_id)
    approvals, orders = await _approvals(page.deal_id), await _orders(page.deal_id)
    status = v["status"]

    order: dict[str, Any] | None = None
    if leg is not None:
        order = {"price": leg.price_usd_per_mt, "quantity_mt": leg.quantity_mt, "terms": f"{leg.incoterm} {leg.port_of_loading or ''}".strip(),
                 "ref": f"{leg.leg_id}:{leg.price_usd_per_mt:g}:{leg.quantity_mt:g}", "answer": leg.status}
    elif rec is not None and rec.current is not None:
        cur = rec.current
        order = {"price": cur.price_usd_per_mt, "quantity_mt": rec.quantity_mt, "terms": "FOB Indian port of loading",
                 "ref": f"{len(rec.attempts)}:{cur.price_usd_per_mt:g}:{rec.quantity_mt:g}",
                 "answer": "confirmed" if rec.status == "confirmed" else cur.outcome}
    if order is not None:
        from shared.orchestration import order_lines
        rows = order_lines.priced(order_lines.lines_of(deal), "supplier", order["price"])
        order["lines"] = _lines(rows)
        order["total"] = money(order_lines.amount(rows) if rows else order["price"] * order["quantity_mt"])
        order["price"] = money(order["price"])
        order["packing"] = packing.describe(getattr(session, "packing", None)) if session else None
        order["waiting"] = order["answer"] == "requested" and being_checked(approvals, "CONFIRM_SUPPLIER_ORDER", page.leg_id)
        order["open"] = (order["answer"] == "requested" and not order["waiting"]
                         and status == ("NEGOTIATING" if leg else "DISPUTE" if rec.round else "NEGOTIATION_AGREED"))
        order["hours"] = f"{supplier_commitment.confirm_hours():g}"
    v["order"] = order
    v["company"] = (leg.company_name if leg else getattr(me, "legal_name", None)) or ""
    v["quantity_mt"] = order["quantity_mt"] if order else deal.quantity_mt

    po = (await dm_repo().get_po(leg.po_id) if leg.po_id else None) if leg else await dm_repo().get_po_by_deal(page.deal_id)
    acknowledged = (leg.po_ack if leg else getattr(rec, "po_ack", None)) == "acknowledged"
    v["po"] = None if po is None else {
        "id": po.po_id, "total": money(po.total_value, po.currency), "quantity_mt": po.quantity_mt,
        "deadline": day(po.delivery_deadline), "port": po.port_of_loading, "packing": po.packing_spec,
        "acknowledged": acknowledged, "open": not acknowledged and status == "PO_ISSUED"}

    booked = [o for o in orders if o.order_type == "QC" and not o.superseded and o.status not in ("FAILED", "CANCELLED")
              and (not page.leg_id or o.leg_id == page.leg_id) and not (o.inspection_type == "DUPRO" and o.qc_result)]
    correct = not leg and getattr(rec, "rework_status", None) == "awaiting"  # faults found during production
    address = (leg.facility_address if leg else getattr(me, "address", None)) or ""
    by_us = not leg and getattr(me, "contact_source", None) == "operator" and supplier_address.is_complete(address, getattr(me, "country", None))
    ready = leg.ready_date if leg else getattr(rec, "qc_ready_date", None)
    v["site"] = {
        "address": address, "ready_date": "" if correct else str(ready or "")[:10], "ready": None if correct else day(ready), "correct": correct, "booked": bool(booked),
        "complete": supplier_address.is_complete(address, getattr(me, "country", None) or "IN"),
        "min_packed_pct": f"{qc_schedule.min_packed_pct():g}", "address_fixed": by_us,
        # once an inspector is on the way, a change is a call and not a form
        "open": bool(order and order["answer"] == "confirmed" or po) and not booked and not v["over"]}
    v["inspection"] = {"rows": _inspections(orders, page.leg_id)}

    payee = leg.supplier_id if leg else None
    v["payments"] = [{"amount": money(p.amount, p.currency), "date": day(p.completed_at), "ref": p.ext_ref}
                     for p in await eg_repo().list_payouts_by_deal(page.deal_id)
                     if p.status == "COMPLETED" and p.kind.startswith("supplier") and payee in (None, p.payee_id)]
    shipped = status in ("IN_TRANSIT", "CLEARED", "PAID")
    v["steps"] = _steps({"Order confirmed": bool(order and order["answer"] == "confirmed" or po),
                         "Purchase order accepted": acknowledged or (po is not None and status != "PO_ISSUED"),
                         "Goods inspected": shipped or status == "QC_PASSED" or bool(leg and leg.qc_result == "PASS"),
                         "Goods shipped": shipped, "Paid in full": status == "PAID"})
    v["documents"] = await _documents(page.deal_id, _SUPPLIER_DOCS) if not leg else []
    return v


async def view(page: Page, state: dict[str, Any]) -> dict[str, Any]:
    from . import outside
    make = {BUYER: buyer, SUPPLIER: supplier, CUSTOMS: outside.customs, FREIGHT: outside.freight}
    return await make[page.side](page, state)
