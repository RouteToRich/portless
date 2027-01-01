"""The pages of the two companies that move the goods: the customs agent and the freight forwarder.

The agent sees what it files with (the commercial invoice names the buyer and the invoice value,
customs needs both), never the supplier or what PortLess earns. The forwarder sees the shipment and
its own rates, never a price of the goods. What they enter is their own statement and is checked:
the checklist against our papers and then by a person, the booking by the same rules as one entered
by staff. A delivery starts the buyer's last payment clock, so it goes to a person.
"""
from __future__ import annotations

import logging
from datetime import UTC, date, datetime, timedelta
from typing import Any

from . import actions, facts, links
from .actions import Form, Refused, _audit, _need, _to_a_person
from .facts import day, money
from .links import Page

logger = logging.getLogger(__name__)

SCHEMES = {"rodtep": "RoDTEP", "rosctl": "RoSCTL", "drawback": "Duty drawback"}
_AGENT_DOCS = {"CI": "Commercial invoice", "PL": "Packing list", "SDF": "SDF / FEMA declaration",
               "SHIPPING_BILL": "Shipping Bill data sheet", "CoO": "Certificate of origin (application)",
               "INSURANCE_DECLARATION": "Insurance declaration"}
_FORWARDER_DOCS = {"SHIPPING_INSTRUCTIONS": "Shipping instructions", "PL": "Packing list"}
_GATE = "APPROVE_SB_CHECKLIST"


def _number(form: Form, name: str, what: str, *, needed: bool = True, most: float = 1e8) -> float | None:
    raw = form.get(name, "").replace(",", "").strip()
    if not raw and not needed:
        return None
    try:
        value = float(raw)
    except ValueError:
        value = 0.0
    _need(0 < value <= most, f"Please check: {what}.")
    return value


def _day(form: Form, name: str, what: str, *, needed: bool = True, back: int = 60, ahead: int = 120) -> str | None:
    raw = form.get(name, "").strip()
    if not raw and not needed:
        return None
    try:
        d = date.fromisoformat(raw)
    except ValueError as exc:
        raise Refused(f"Please check: {what}.") from exc
    today = datetime.now(UTC).date()
    _need(today - timedelta(days=back) <= d <= today + timedelta(days=ahead), f"Please check: {what}.")
    return d.isoformat()


def _text(form: Form, name: str, what: str, *, needed: bool = True, most: int = 60) -> str | None:
    value = " ".join(form.get(name, "").split())[:most]
    _need(value or not needed, f"Please check: {what}.")
    return value or None


async def _goods(page: Page) -> dict[str, Any]:
    from shared.documents.facts import deal_facts
    return await deal_facts(page.deal_id, page.deal)


def _start(page: Page, state: dict[str, Any], f: dict[str, Any], company: str) -> dict[str, Any]:
    from shared.orchestration import order_lines
    return {**facts._common(page, state), "company": company, "quantity_mt": f["shipped_quantity_mt"],
            "hs_code": ", ".join(order_lines.codes(page.deal)), "containers": f["container_numbers"], "seals": f["seal_numbers"],
            "from": f["port_of_loading"], "to": f["port_of_destination"] or f["market"]}


# -- customs agent -------------------------------------------------------------

async def _papers_say(f: dict[str, Any]) -> dict[str, Any]:
    from services.docugen.service import _freight_split  # type: ignore[import]
    from shared.catalogue import line_for
    from shared.orchestration import order_lines
    value = round(float(f["unit_price"] or 0) * f["shipped_quantity_mt"], 2)
    if f["order_lines"]:
        value = order_lines.amount(order_lines.at_loading(f["order_lines"], f["loading"]))
    fob = _freight_split(f, value)[2] if value else None
    hs = []
    for code in order_lines.codes(f["deal"]):
        line = line_for(code)
        hs += (line.hs8_codes if line else None) or [code]
    return {"value": value, "fob": fob, "hs": hs}


async def customs(page: Page, state: dict[str, Any]) -> dict[str, Any]:
    from shared.documents import issuer
    f, rec = await _goods(page), page.deal.cha
    says, own = await _papers_say(f), issuer.exporter()
    v = _start(page, state, f, rec.get("agent_firm") or "")
    waiting = any(a.action == _GATE and a.status == "PENDING" for a in await facts._approvals(page.deal_id))
    bill, status, open_ = rec.get("shipping_bill"), rec.get("status"), v["status"] in ("QC_PASSED", "IN_TRANSIT", "CLEARED")
    approved = bool(rec.get("checklist_approved_at"))
    v.update({
        "exporter": {k: own[k] for k in ("name", "address", "iec", "gstin", "pan", "ad_code", "lut_arn") if own.get(k)},
        "invoice_value": money(says["value"], f["currency"]) if says["value"] else None,
        "fob_value": money(says["fob"], f["currency"]) if says["fob"] else None, "currency": f["currency"],
        "incoterm": f["incoterm"], "declare": [SCHEMES.get(s, s.upper()) for s in rec.get("incentives_to_declare") or []],
        "schemes": SCHEMES, "waiting": waiting, "approved": approved, "bill": bill,
        "bill_day": day((bill or {}).get("date")), "leo_day": day((bill or {}).get("leo_date")),
        "can_send_checklist": open_ and not waiting and not approved, "can_file": open_ and approved and status != "leo",
        "charges": rec.get("invoice"), "can_charge": bool(bill) and not rec.get("invoice"),
        "documents": await facts._documents(page.deal_id, _AGENT_DOCS)})
    v["steps"] = facts._steps({"Checklist sent": waiting or approved, "Checklist approved": approved,
                               "Shipping Bill filed": bool(bill), "Goods may leave (LEO)": status == "leo"})
    return v


def _declared(form: Form) -> list[str]:
    return [k for k in SCHEMES if form.get(k) == "yes"]


async def send_checklist(page: Page, form: Form) -> str:
    from shared.orchestration import cha
    v = await customs(page, {})
    if v["waiting"]:
        return "checklist_sent"
    _need(v["can_send_checklist"])
    name = actions._name(form)
    hs = "".join(ch for ch in form.get("hs_code", "") if ch.isdigit())
    _need(len(hs) in (6, 8), "Please check: HS code (8 digits).")
    fob = _number(form, "fob_value", "FOB value")
    assert fob is not None
    declared, says = _declared(form), await _papers_say(await _goods(page))
    diffs = []
    if not any(hs.startswith(x) or x.startswith(hs) for x in says["hs"]):
        diffs.append(f"HS code {hs} instead of {' or '.join(says['hs'])}")
    if not says["fob"]:
        diffs.append("we have no FOB value to compare")
    elif abs(fob - says["fob"]) / says["fob"] > 0.01:
        diffs.append(f"FOB value {money(fob, v['currency'])} instead of {v['fob_value']}")
    diffs += [f"{SCHEMES.get(s, s)} is not declared" for s in page.deal.cha.get("incentives_to_declare") or [] if s not in declared]
    note = form.get("text", "").strip()[:1000]
    body = "\n".join([f"Checklist from {name} on the private page", f"HS code {hs}", f"FOB value {money(fob, v['currency'])}",
                      "Declared: " + (", ".join(SCHEMES[s] for s in declared) or "nothing"), *([f"Note: {note}"] if note else [])])
    await cha.open_checklist_gate(page.deal, dict(page.deal.cha), body, differences=diffs)
    await _audit(page, "checklist_sent", name=name, hs_code=hs, fob_value=fob, declared=declared, differences=diffs)
    return "checklist_sent"


async def save_bill(page: Page, form: Form) -> str:
    """The Shipping Bill number, and the Let Export Order when customs gives it: now or later."""
    from services.hitl_approval.service import withdraw_pending  # type: ignore[import]
    from services.shield_link.service import record_manual_customs  # type: ignore[import]
    from shared.orchestration import cha
    v = await customs(page, {})
    _need(v["can_file"], "Please send the checklist first and wait for our approval before you file.")
    number = "".join(form.get("number", "").split())
    _need(number.isdigit() and 6 <= len(number) <= 8, "Please check: Shipping Bill number (6 to 8 digits).")
    before = v["bill"] or {}
    _need(before.get("number") in (None, number), "Another Shipping Bill number is recorded. Please write to us to change it.")
    filed = _day(form, "date", "Shipping Bill date", ahead=0)
    leo = _day(form, "leo_date", "Let Export Order date", needed=False, ahead=0)
    _need(not leo or leo >= str(filed), "Please check: Let Export Order date.")
    port = (_text(form, "port_code", "port code", needed=False, most=6) or "").upper() or None
    by = f"cha:{page.email}"
    row = {"number": number, "date": filed, "leo_date": leo, "port_code": port, "declared": _declared(form) or before.get("declared") or []}
    if {k: before.get(k) for k in row} == row:
        return "bill_saved"
    await cha.record_shipping_bill(page.deal_id, row, by=by)
    if leo:
        await record_manual_customs(page.deal_id, shipping_bill_number=number, shipping_bill_date=str(filed),
                                    let_export_order_date=leo, port=port, by=by, evidence="entered by the customs agent on its page")
        await withdraw_pending(page.deal_id, {"FILE_CUSTOMS"}, f"filed by the customs agent: Shipping Bill {number}")
    await _audit(page, "shipping_bill", number=number, leo_date=leo)
    return "bill_saved"


async def save_charges(page: Page, form: Form) -> str:
    from shared.currency import usd_rate
    from shared.orchestration import cha
    v = await customs(page, {})
    if v["charges"]:
        return "charges_saved"
    _need(v["can_charge"])
    amount, currency = _number(form, "amount", "amount"), "USD" if form.get("currency") == "USD" else "INR"
    rate = await usd_rate(currency)
    assert amount is not None
    _need(rate, "We could not convert this amount now. Please try again later.")
    assert rate is not None
    await cha.record_invoice(page.deal_id, amount_usd=round(amount / rate, 2), items={f"{currency} as billed": amount},
                             by=f"cha:{page.email}")
    await _audit(page, "charges", amount=amount, currency=currency)
    return "charges_saved"


# -- forwarder -----------------------------------------------------------------

_BOXES = {"20GP": "20' container", "40GP": "40' container", "40HC": "40' high cube", "20RF": "20' reefer", "40RF": "40' reefer"}


async def freight(page: Page, state: dict[str, Any]) -> dict[str, Any]:
    from shared.orchestration import freight_procurement as fp
    f, rfq = await _goods(page), page.deal.freight_rfq
    me = next(r for r in rfq["requests"] if r["forwarder_id"] == page.forwarder_id)
    v = _start(page, state, f, me["name"])
    chosen = rfq.get("chosen") or {}
    mine = next((q for q in rfq.get("quotes") or [] if q["forwarder_id"] == page.forwarder_id), None)
    booked = next((o for o in reversed(await facts._orders(page.deal_id)) if o.order_type == "FREIGHT"
                   and o.status not in ("FAILED", "CANCELLED")), None)
    from services.shield_link import space  # type: ignore[import]
    held = await space.live(page.deal_id) if booked is None else None
    booked = booked or held
    early = await space.expected(page.deal)
    got_it = chosen.get("forwarder_id") == page.forwarder_id
    ours = booked is not None and got_it and booked.provider == "manual"
    boxes = rfq.get("boxes") or {"40HC": 1}
    v.update({
        "boxes": [{"code": c, "name": _BOXES.get(c, c), "count": n, "rate": ((mine or {}).get("rates") or {}).get(c)} for c, n in boxes.items()],
        "ready": day(rfq.get("ready_date")), "quote": mine, "quote_total": money(mine["total_usd"]) if mine and mine.get("total_usd") else None,
        "valid_until": day((mine or {}).get("valid_until")), "today": datetime.now(UTC).date().isoformat(),
        "can_quote": not chosen and booked is None and v["status"] in fp._STARTED,
        "lost": bool(chosen or booked) and not (got_it and (booked is None or ours)),
        "chosen": got_it, "agreed": money(chosen["total_usd"]) if got_it else None,
        "can_book": got_it and booked is None and (v["status"] == "QC_PASSED" or early is not None),
        "leaves_from": day(early.isoformat()) if early else None,
        "booking": {"number": booked.ext_ref, "order_id": booked.tpo_id, "carrier": booked.carrier, "vessel": booked.vessel, "etd": day(booked.etd),
                    "eta": day(booked.eta), "bill_of_lading": booked.transport_document_reference,
                    "last": booked.last_milestone} if ours and booked else None,
        "documents": await facts._documents(page.deal_id, _FORWARDER_DOCS) if got_it else []})
    last = booked.last_milestone if ours and booked else None
    v["can_tell"] = [] if not v["booking"] or held else [
        (k, label) for k, label in (("DEPARTED", "The ship has left"), ("ARRIVED", "The goods arrived at the port"),
                                    ("DELIVERED", "The goods were delivered"))
        if last not in {"DEPARTED": ("DEPARTED", "ARRIVED", "CLEARED", "DELIVERED"), "ARRIVED": ("ARRIVED", "CLEARED", "DELIVERED"),
                        "DELIVERED": ("DELIVERED",)}[k]]
    v["steps"] = facts._steps({"Rates sent": mine is not None, "Booked with you": got_it, "Booking entered": v["booking"] is not None,
                               "Ship left": last in ("DEPARTED", "ARRIVED", "CLEARED", "DELIVERED"),
                               "Delivered": last == "DELIVERED"}) if not v["lost"] else []
    return v


def _by(page: Page) -> str:
    return f"forwarder:{page.forwarder_id}"


async def send_quote(page: Page, form: Form) -> str:
    from shared.orchestration import freight_procurement as fp
    v = await freight(page, {})
    _need(v["can_quote"], "The rates for this shipment are closed. Please write to us if something changed.")
    rates = {b["code"]: r for b in v["boxes"] if (r := _number(form, f"rate_{b['code']}", b["name"], most=100_000)) is not None}
    free, transit = (_number(form, k, what, needed=False, most=90) for k, what in (("free_days", "free days"), ("transit_days", "days at sea")))
    quote = {"rates": rates, "lump_sum_usd": None, "free_days": int(free) if free else None, "transit_days": int(transit) if transit else None,
             "valid_until": _day(form, "valid_until", "valid until", back=0, ahead=180),
             "sailing": _day(form, "sailing", "next sailing", needed=False, back=0, ahead=180)}
    asked = next(r for r in page.deal.freight_rfq["requests"] if r["forwarder_id"] == page.forwarder_id)
    await fp.record_quote(page.deal, asked, quote)
    await _audit(page, "freight_quote", rates=rates, valid_until=quote["valid_until"])
    return "quote_saved"


async def save_booking(page: Page, form: Form) -> str:
    from services.shield_link.schemas import ManualFreightRequest  # type: ignore[import]
    from services.shield_link.service import InvalidDealState, book_freight_by_hand  # type: ignore[import]
    v = await freight(page, {})
    if v["booking"]:
        return "booking_saved"
    _need(v["can_book"])
    etd = _day(form, "etd", "departure date", back=14)
    eta = _day(form, "eta", "arrival date", ahead=200)
    _need(str(eta) > str(etd), "Please check: arrival date.")
    carrier, number = _text(form, "carrier", "shipping line", most=80), _text(form, "booking_reference", "booking number")
    _need(len(carrier or "") >= 2 and len(number or "") >= 3, "Please check: booking number.")
    req = ManualFreightRequest(
        carrier=str(carrier), booking_reference=str(number), vessel=_text(form, "vessel", "vessel", needed=False, most=80),
        voyage=_text(form, "voyage", "voyage", needed=False, most=40), etd=etd, eta=eta,  # type: ignore[arg-type]
        bill_of_lading=_text(form, "bill_of_lading", "bill of lading", needed=False),
        cost_usd=page.deal.freight_rfq["chosen"]["total_usd"], evidence=f"entered by {v['company']} on its private page"[:300])
    try:
        if v["leaves_from"]:
            from services.shield_link import space  # type: ignore[import]
            await space.reserve_by_hand(page.deal_id, req, by=_by(page))
        else:
            await book_freight_by_hand(page.deal_id, req, by=_by(page))
    except InvalidDealState as exc:
        logger.warning("Portal: booking of %s refused: %s", page.deal_id, exc)
        raise Refused("We cannot take the booking yet: a check on our side is open. We will write to you.") from exc
    await _audit(page, "freight_booked", booking=req.booking_reference, carrier=req.carrier)
    return "booking_saved"


async def tell_news(page: Page, form: Form) -> str:
    from services.shield_link.schemas import RecordMilestoneRequest  # type: ignore[import]
    from services.shield_link.service import record_milestone  # type: ignore[import]
    v, what = await freight(page, {}), form.get("what", "")
    label = dict(v["can_tell"]).get(what)
    _need(label)
    on = _day(form, "date", "date", ahead=0)
    if what == "DELIVERED":
        await _to_a_person(page, "The forwarder reports the delivery. Check it and record it on the deal: the buyer's days to "
                           "check the goods start then", f"{label} on {on}.", key=f"delivered-{on}")
    else:
        await record_milestone(v["booking"]["order_id"], RecordMilestoneRequest(
            milestone=what, timestamp=f"{on}T12:00:00+00:00", source=_by(page), notes="entered by the forwarder on its page"))
    await _audit(page, "freight_news", what=what, date=on)
    return "news_saved"


ACTIONS = {links.CUSTOMS: {"checklist": send_checklist, "shipping-bill": save_bill, "charges": save_charges},
           links.FREIGHT: {"quote": send_quote, "booking": save_booking, "news": tell_news}}
