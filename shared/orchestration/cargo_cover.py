"""The insurer knows about every shipment PortLess insures, before the ship leaves.

Runs once the goods are booked on a ship (``freight.booked``), for the sale terms under which PortLess
insures (CIF, CIP, DAP, DPU, DDP). Two ways (``INSURANCE_PROVIDER``, default ``email``):

* **email**: the shipment is declared under our own open policy to ``INSURER_DECLARATION_EMAIL``
  (insurer or broker; ``PORTLESS_MARINE_POLICY`` is needed too). The insurer's reply on the
  ``[INS:<deal>]`` thread that names a certificate number is recorded by itself.
* **redkik**: cover for this one shipment is priced and bought through the API
  (shared/connectors/redkik.py). It is bought without a click only while it costs no more than the price
  of the order allowed for insurance (``INSURANCE_MAX_PREMIUM_PCT`` of the insured value, default
  ``LANDED_INSURANCE_PCT``) and somebody has checked the policy (``REDKIK_POLICY_CHECKED``). Otherwise a
  person sees the price on the daily list and decides; a cover the insurer wants changed, a weaker cover
  than Clauses (A) and a ship that has already left are never bought.

One cover per booking: another ship means a new declaration and the old cover is cancelled. The state is
``DealRecord.insurance["cover"]`` (declared → waits for the certificate, pending → the insurer still has
to confirm, waiting → a person decides, failed → tried again, insured). Nothing here stops a shipment;
without a certificate the original bill of lading stays with us (bill_of_lading.py).
"""
from __future__ import annotations

import logging
import os
import re
from datetime import date, datetime, timedelta, timezone
from typing import Any

from shared.orchestration import cargo_insurance

logger = logging.getLogger(__name__)

TRIES = 3
_TOKEN = re.compile(r"\[INS:([A-Z0-9-]{3,30})\]", re.IGNORECASE)
_CERTIFICATE = re.compile(r"\bcertificate\s*(?:no\.?|number|#|ref(?:erence)?\.?)\s*(?:is\s+)?[:\-#]?\s*([A-Z0-9][A-Z0-9/\-]{3,39})", re.IGNORECASE)


def channel() -> str:
    return (os.getenv("INSURANCE_PROVIDER", "") or "email").strip().lower()


def _insurer_address() -> str:
    from shared.integration_mode import is_placeholder
    value = os.getenv("INSURER_DECLARATION_EMAIL", "").strip()
    return "" if is_placeholder(value) or "@" not in value else value


def not_ready() -> str | None:
    """What is missing before a shipment can be declared by itself."""
    from shared.connectors import redkik
    from shared.integration_mode import configured
    if channel() == "redkik":
        if redkik.in_simulator() or configured("REDKIK_CLIENT_ID", "REDKIK_CLIENT_SECRET"):
            return None
        return "set REDKIK_CLIENT_ID and REDKIK_CLIENT_SECRET"
    if channel() != "email":
        return f"INSURANCE_PROVIDER={channel()} is not known (email or redkik)"
    missing = [n for n, ok in (("INSURER_DECLARATION_EMAIL", _insurer_address()),
                               ("PORTLESS_MARINE_POLICY", os.getenv("PORTLESS_MARINE_POLICY", "").strip())) if not ok]
    return f"set {' and '.join(missing)}" if missing else None


def premium_limit(sum_insured: float) -> float:
    """What the price of the order allowed for insurance."""
    from shared.orchestration import landed_cost
    return round(sum_insured * cargo_insurance._f("INSURANCE_MAX_PREMIUM_PCT", landed_cost.insurance_pct()) / 100.0, 2)


def policy_checked() -> bool:
    from shared.connectors import redkik
    return redkik.in_simulator() or os.getenv("REDKIK_POLICY_CHECKED", "").strip().lower() in ("1", "true", "yes", "on")


def _now() -> datetime:
    return datetime.now(timezone.utc)


async def _ship(deal_id: str) -> Any | None:
    from shared.orchestration import bill_of_lading
    return await bill_of_lading._freight(deal_id)


async def shipment(deal_id: str) -> dict[str, Any] | None:
    """The facts an insurer asks for; None while nothing is on a ship or the buyer insures."""
    from shared.documents.facts import deal_facts
    from shared.orchestration import landed_cost
    order = await _ship(deal_id)
    if order is None:
        return None
    f = await deal_facts(deal_id)
    if landed_cost.term(f["incoterm"]) not in cargo_insurance.INSURED_BY_SELLER:
        return None
    invoice = round(float(f["unit_price"] or 0) * f["shipped_quantity_mt"], 2)
    return {**f, "ship": order.tpo_id, "departed": bool(order.last_milestone),
            "vessel": order.vessel, "voyage": order.voyage, "etd": order.etd, "eta": order.eta, "invoice_value": invoice,
            "booking_ref": order.ext_ref, "sum_insured": round(invoice * cargo_insurance.insured_value_pct() / 100.0, 2)}


async def _keep(deal_id: str, **fields: Any) -> dict[str, Any]:
    """Change the cover only; a claim or certificate written meanwhile stays."""
    deal = await cargo_insurance._deal(deal_id)
    ins = dict(getattr(deal, "insurance", None) or {})
    ins["cover"] = {**(ins.get("cover") or {}), **fields, "at": _now().isoformat()}
    await cargo_insurance._save(deal_id, ins)
    return ins["cover"]


# ── the one entry: once per booking ─────────────────────────────────────────

async def arrange(deal_id: str, *, by: str = "system", again: bool = False, max_premium_usd: float | None = None) -> dict[str, Any] | None:
    """Declare or insure the shipment. Safe to call again: a shipment already declared is left alone unless
    ``again`` (staff). ``max_premium_usd``: a person accepted this price. Returns the cover, or None when
    there is nothing to insure or no way is set up."""
    from shared import leader_lock
    async with leader_lock.one_at_a_time(f"insure:{deal_id}"):
        s = await shipment(deal_id)
        if s is None:
            return None
        ins = await _for_this_ship(deal_id, s)
        cover = ins.get("cover") or {}
        if (ins.get("declaration") or {}).get("certificate_no") or not_ready():
            return cover or None
        if cover.get("status") in ("declared", "waiting") and not again:
            return cover
        from shared.orchestration import kill_switch
        if await kill_switch.is_paused():
            return cover or None
        if s["invoice_value"] <= 0 or s["currency"] != "USD":
            return await _keep(deal_id, channel=channel(), ship=s["ship"], status="waiting",
                               problem="the invoice value in USD is not known")
        try:
            if cover.get("booking_id"):
                return await _confirmed(deal_id, s, cover)
            if channel() == "redkik":
                return await _buy(deal_id, s, cover, by, max_premium_usd)
            return await _declare(deal_id, s, by)
        except Exception as exc:  # noqa: BLE001 - told on the daily list and tried again
            logger.warning("CargoCover: %s not insured: %s", deal_id, exc)
            return await _keep(deal_id, channel=channel(), ship=s["ship"], sum_insured_usd=s["sum_insured"], status="failed",
                               tries=int(cover.get("tries") or 0) + 1, problem=str(exc)[:300])


async def _for_this_ship(deal_id: str, s: dict[str, Any]) -> dict[str, Any]:
    """Goods moved to another booking: what was declared for the old one no longer counts."""
    deal = await cargo_insurance._deal(deal_id)
    ins = dict(getattr(deal, "insurance", None) or {})
    old = {k: ins[k] for k in ("cover", "declaration") if ins.get(k)}
    named = {v.get("ship") for v in old.values() if v.get("ship")}
    if not named or s["ship"] in named:
        return ins
    booking = (old.get("cover") or {}).get("booking_id")
    if booking:
        from shared.connectors.redkik import RedkikConnector
        try:
            await RedkikConnector().cancel(booking)
            old["cover"] = {**old["cover"], "cancelled": True}
        except Exception as exc:  # noqa: BLE001
            old["cover"] = {**old["cover"], "cancelled": False}
            await _tell(deal_id, "INSURANCE:old_cover_not_cancelled",
                        f"The goods moved to another ship and the cover {old['cover'].get('reference')} was not cancelled: {exc}")
    ins = {k: v for k, v in ins.items() if k not in old}
    ins["earlier"] = [*(ins.get("earlier") or []), old]
    await cargo_insurance._save(deal_id, ins)
    from shared.orchestration import export_certs
    await export_certs.forget(deal_id, "insurance")
    return ins


async def _tell(deal_id: str, stage: str, error: str) -> None:
    from shared.bus import get_publisher
    from shared.domain.events import DomainEvent, EventTopic
    await get_publisher().publish(DomainEvent(topic=EventTopic.DEAL_EXCEPTION, deal_id=deal_id, payload={
        "source": "cargo_cover", "stage": stage, "category": "CONNECTOR_ERROR", "error": error[:400],
        "action_required": "settle_it_with_the_insurer"}))


# ── by e-mail, under our own policy ─────────────────────────────────────────

def letter(s: dict[str, Any], *, replaces: bool = False) -> tuple[str, str]:
    """Pure: subject and text of the declaration. No purchase price and no supplier in it."""
    from shared import company_profile
    from shared.documents.render import icc_clause
    day = str(s["etd"])[:10] if s["etd"] else "to be confirmed"
    vessel = " / ".join(x for x in (s["vessel"], s["voyage"]) if x) or "as booked"
    rows = [("Open policy", os.getenv("PORTLESS_MARINE_POLICY", "").strip()), ("Goods", f"{s['product']}, HS {s['hs_code']}"),
            ("Quantity", f"{s['shipped_quantity_mt']:g} MT"), ("Containers", ", ".join(s["container_numbers"]) or "to follow"),
            ("From", s["port_of_loading"] or "to be confirmed"), ("To", s["port_of_destination"] or "to be confirmed"),
            ("Sale term", f"{s['incoterm']}, Incoterms 2020"), ("Vessel / voyage", vessel), ("Carrier booking", s["booking_ref"] or "to follow"),
            ("Sailing", day), ("Invoice value", f"USD {s['invoice_value']:,.2f}"),
            ("Sum insured", f"USD {s['sum_insured']:,.2f} ({cargo_insurance.insured_value_pct():g} % of the invoice value)"),
            ("Cover", f"{icc_clause(s['incoterm'])}, warehouse to warehouse, with Institute War and Strikes Clauses (Cargo)"),
            ("Claims payable to", f"{s['buyer'].get('legal_name') or 'the buyer'}, {s['buyer'].get('country') or s['market']}")]
    first = "This replaces our earlier declaration for the same order: the goods were moved to another ship.\n\n" if replaces else ""
    left = "The ship has already left. Please confirm that the cover still holds.\n\n" if s["departed"] else ""
    body = (f"Dear Sir or Madam,\n\n{first}{left}we declare this shipment under our open policy:\n\n"
            + "\n".join(f"{k}: {v}" for k, v in rows)
            + "\n\nPlease send the insurance certificate before the ship sails. Reply to this e-mail and write "
              "\"Certificate number:\" with the number, and attach the certificate.")
    return f"Shipment declaration {s['deal_id']} [INS:{s['deal_id']}]", company_profile.with_signature(body)


async def _declare(deal_id: str, s: dict[str, Any], by: str) -> dict[str, Any]:
    from services.email_gateway.schemas import SendEmailRequest  # type: ignore[import]
    from services.email_gateway.sender import send_email  # type: ignore[import]
    deal = await cargo_insurance._deal(deal_id)
    subject, body = letter(s, replaces=bool((deal.insurance or {}).get("earlier")))
    to = _insurer_address()
    sent = await send_email(SendEmailRequest(to_address=to, subject=subject, body=body, email_id=f"INS{deal_id.replace('-', '')[-10:]}"))
    if sent.outcome.value != "sent":
        raise RuntimeError("the e-mail to the insurer was not sent: no mailbox is connected")
    return await _keep(deal_id, channel="email", ship=s["ship"], status="declared", sent_to=to, sum_insured_usd=s["sum_insured"],
                       problem=None, by=by)


def parse_token(subject: str | None) -> str | None:
    m = _TOKEN.search(subject or "")
    return m.group(1).upper() if m else None


async def handle_reply(deal_id: str, from_address: str, body: str | None) -> dict[str, Any]:
    """The insurer answers the declaration. Only its own address counts, only a number it names."""
    deal = await cargo_insurance._deal(deal_id)
    cover = (deal.insurance or {}).get("cover") or {}
    sender, sent_to = (from_address or "").strip().lower(), str(cover.get("sent_to") or "").lower()
    from services.trade_min.relationships import _FREE_MAIL  # type: ignore[import]
    domain = sent_to.split("@")[-1]
    if not sent_to or not (sender == sent_to or (domain not in _FREE_MAIL and sender.split("@")[-1] == domain)):
        return {"handled": False, "reason": "the sender is not the insurer this shipment was declared to"}
    new = "\n".join(line for line in (body or "").splitlines() if not line.lstrip().startswith(">"))
    m = _CERTIFICATE.search(new)
    if not m or not any(ch.isdigit() for ch in m.group(1)):
        return {"handled": False, "reason": "the insurer's reply names no certificate number"}
    row = await cargo_insurance.record_declaration(deal_id, certificate_no=m.group(1), insurer=domain,
                                                   sum_insured_usd=cover.get("sum_insured_usd"), by=f"insurer:{sender}")
    await _keep(deal_id, status="insured", problem=None)
    return {"handled": True, "certificate_no": row["certificate_no"]}


# ── through the API ─────────────────────────────────────────────────────────

def quote_request(s: dict[str, Any], commodity_id: str) -> dict[str, Any]:
    """Pure: the insurer's quote request for this shipment."""
    from shared import company_profile
    from shared.orchestration.trade_brief import unlocode
    start = _now()
    try:
        arrival = date.fromisoformat(str(s["eta"])[:10])
    except ValueError:
        arrival = start.date() + timedelta(days=45)
    end = max(arrival, start.date()) + timedelta(days=int(cargo_insurance._f("INSURANCE_DAYS_AFTER_ARRIVAL", 30)))
    ours = {"type": "BUSINESS", "businessName": company_profile.legal_name(), "reference": s["deal_id"],
            "address": {"formatted": os.getenv("PORTLESS_ADDRESS", "").strip() or "India"}}
    theirs = {"type": "BUSINESS", "businessName": s["buyer"].get("legal_name") or "Buyer",
              "address": {"formatted": ", ".join(x for x in (s["buyer"].get("address"), s["buyer"].get("country") or s["market"]) if x)}}
    out = {"commodities": [{"commodityId": commodity_id, "insuredValue": s["sum_insured"], "currencyId": "USD"}],
           "commodityDescription": f"{s['product']}, HS {s['hs_code']}, {s['shipped_quantity_mt']:g} MT, containers "
                                   + (", ".join(s["container_numbers"]) or "to follow"),
           "trackingCode": s["booking_ref"], "voyageNumber": s["voyage"], "conveyanceType": "SEA",
           "conveyanceDescriptor": "redkik:conveyanceDescriptors.sea.fcl",
           "origin": {"formatted": s["port_of_loading"]}, "destination": {"formatted": s["port_of_destination"]},
           "startDate": start.strftime("%Y-%m-%dT%H:%M:%SZ"), "endDate": f"{end.isoformat()}T23:59:59Z",
           "customer": ours, "consignee": theirs, "beneficiary": theirs["businessName"],
           "policyId": os.getenv("REDKIK_POLICY_ID", "").strip(), "coverType": os.getenv("REDKIK_COVER_TYPE", "").strip()}
    for side, port in (("loading", s["port_of_loading"]), ("discharge", s["port_of_destination"])):
        if code := unlocode(port):
            out.update({f"{side}Space": code, f"{side}SpaceType": "PORT_LOCODE"})
    if s["vessel"]:  # we know the name, not the IMO number the look-up wants
        out.update(unableToFindVessel=True, customVesselName=s["vessel"])
    return {k: v for k, v in out.items() if v}


def objections(offer: dict[str, Any], s: dict[str, Any], max_premium: float | None) -> tuple[list[str], list[str]]:
    """Pure: (never bought, a person may accept)."""
    never, ask = [], []
    if not offer["accepted"]:
        never.append("the insurer wants changes first: " + (", ".join(a.split(".")[-1] for a in offer["amendments"]) or "no reason given"))
    if offer["currency"] != "USD":
        never.append(f"the price is in {offer['currency'] or 'an unknown currency'}, not in USD")
    from shared.documents.render import icc_clause
    promised = icc_clause(s["incoterm"]) or ""
    if promised.endswith("(A)") and any(re.search(r"\((B|C)\)", c) for c in offer["clauses"]):
        never.append(f"it is a weaker cover than the {promised} the buyer was promised")
    limit = premium_limit(s["sum_insured"])
    if offer["cost"] > (limit if max_premium is None else max_premium):
        ask.append(f"it costs USD {offer['cost']:,.2f}; the price of the order allowed USD {limit:,.2f}")
    if max_premium is None and not policy_checked():
        ask.append("nobody has confirmed yet that the insurer behind this policy is accepted in India (REDKIK_POLICY_CHECKED)")
    return never, ask


async def _buy(deal_id: str, s: dict[str, Any], cover: dict[str, Any], by: str, max_premium: float | None) -> dict[str, Any]:
    from shared.connectors import redkik
    c = redkik.RedkikConnector()
    base = {"channel": "redkik", "ship": s["ship"], "sum_insured_usd": s["sum_insured"], "by": by}
    if cover.get("asked"):  # a purchase was started and never answered: did it go through?
        done = await c.booking_of(cover["asked"])
        if done:
            return await _booked(deal_id, s, done, float(cover["premium_usd"]))
    if s["departed"]:
        return await _keep(deal_id, **base, status="waiting", can_accept=False,
                           problem="the ship has already left; ask the insurer whether it still covers these goods")
    commodity = redkik.commodity_for(s["hs_code"], s["product"], (await c.setup()).get("commodities") or [])
    if not commodity:
        return await _keep(deal_id, **base, status="waiting", can_accept=False,
                           problem=f"the insurer's list has no clear match for HS {s['hs_code']}: set REDKIK_COMMODITY_IDS")
    offer = await c.quote(quote_request(s, commodity))
    never, ask = objections(offer, s, max_premium)
    facts = {**base, "premium_usd": offer["cost"], "limit_usd": premium_limit(s["sum_insured"]), "clauses": offer["clauses"]}
    if never or ask:
        return await _keep(deal_id, **facts, status="waiting", can_accept=not never, problem="; ".join(never + ask))
    await _keep(deal_id, **facts, status="buying", asked=offer["offer_id"], problem=None, can_accept=False)
    booking = await c.purchase(offer["offer_id"], {"deal_id": deal_id})
    return await _booked(deal_id, s, booking, offer["cost"])


async def _booked(deal_id: str, s: dict[str, Any], booking: dict[str, Any], premium: float) -> dict[str, Any]:
    status = str(booking.get("status") or "").upper()
    facts = {"booking_id": booking["id"], "reference": booking.get("reference"), "premium_usd": premium, "can_accept": False}
    if status not in ("ACTIVE", "COMPLETE"):
        over = status in ("CANCELLED", "PAYMENT_FAILED")
        return await _keep(deal_id, **facts, status="waiting" if over else "pending",
                           problem=f"the insurer says {status.replace('_', ' ').lower() or 'nothing'} for the cover {booking.get('reference')}")
    await cargo_insurance.record_declaration(
        deal_id, certificate_no=str(booking.get("reference") or booking["id"]), insurer="Redkik", sum_insured_usd=s["sum_insured"],
        by="system:redkik", premium_usd=premium, policy=f"Redkik {booking.get('reference')}")
    from shared import provider_connections
    await provider_connections.note_use("redkik")
    return await _keep(deal_id, **facts, status="insured", problem=None)


async def _confirmed(deal_id: str, s: dict[str, Any], cover: dict[str, Any]) -> dict[str, Any]:
    from shared.connectors.redkik import RedkikConnector
    return await _booked(deal_id, s, await RedkikConnector().booking(cover["booking_id"]), float(cover.get("premium_usd") or 0))


# ── what is open ────────────────────────────────────────────────────────────

async def sweep(deals: list[Any]) -> int:
    """Deal watcher: declarations that failed or never ran, and covers the insurer still has to confirm."""
    from shared import leader_lock
    done = 0
    for deal in deals:
        ins = getattr(deal, "insurance", None) or {}
        cover = ins.get("cover") or {}
        if str(getattr(deal.status, "value", deal.status)) != "IN_TRANSIT" or (ins.get("declaration") or {}).get("certificate_no") \
                or cover.get("status") in ("declared", "waiting") or int(cover.get("tries") or 0) >= TRIES or not_ready():
            continue
        if await leader_lock.once(f"insure:{deal.deal_id}", 3500.0):
            result = await arrange(deal.deal_id)
            done += bool(result and result.get("status") in ("insured", "declared"))
    return done


def todo(deal: Any) -> str | None:
    """Pure: what a person does for a shipment without a certificate (daily list, deal page)."""
    cover = (getattr(deal, "insurance", None) or {}).get("cover") or {}
    status, problem = cover.get("status"), cover.get("problem")
    if status == "declared":
        return f"It was declared to {cover['sent_to']} on {cover['at'][:10]}. Ask for the certificate and record its number on the deal page."
    if status == "waiting" and cover.get("can_accept"):
        return f"The cover was not bought: {problem}. Buy it on the deal page, or insure the goods elsewhere and record the certificate."
    if status == "pending":
        return f"Wait or ask: {problem}."
    if status in ("waiting", "failed"):
        return f"{problem[:1].upper()}{problem[1:]}. Tell the insurer yourself and record the certificate number on the deal page."
    return None


async def view(deal: Any) -> dict[str, Any]:
    """For the deal page."""
    try:
        s = await shipment(deal.deal_id)
    except Exception as exc:  # noqa: BLE001 - the recorded certificate and claims are still shown
        logger.warning("CargoCover: shipment of %s not read: %s", deal.deal_id, exc)
        s = None
    return {"needed": s is not None, "channel": channel(), "not_ready": not_ready(), "todo": todo(deal) if s else None,
            "sum_insured_usd": s["sum_insured"] if s else None}
