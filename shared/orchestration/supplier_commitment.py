"""The supplier commits before PortLess commits to the buyer.

Before this module a buyer's agreement went straight to the Proforma Invoice:
the supplier's price was only something it had *offered* (and possibly
something our own counters had rejected), so PortLess could promise a buyer a
price and a delivery no manufacturer had confirmed. Now:

1. **Firm order request** — when the buyer agrees (``issue_pi_for_deal``), the
   supplier gets a templated order request at the price it itself stated
   (``supplier_last_quote``, else its RFQ quote). The PI waits.
2. **Confirmation** — the supplier's reply on the negotiation thread is read
   deterministically: a plain "we confirm" opens ``CONFIRM_SUPPLIER_ORDER``
   (policy default L0); APPROVE records the commitment and issues the PI. A
   decline moves to the next supplier; anything else (a new price, a question)
   goes to an operator.
3. **Standby supplier** — a decline, or no reply within
   ``SUPPLIER_CONFIRMATION_HOURS`` (default 24, deal watcher), sends the same
   firm request to the next-ranked supplier (Match Engine SOURCE results and
   received quotes, best first) whose own quoted price still clears the margin
   floor against the price the buyer agreed. Only one supplier at a time holds
   an open request, so two suppliers never both believe they have the order.
   When none is left → ``deal.exception`` (``SUPPLIER:no_confirmation``).
4. **PO acknowledgement** — after the PO, the inspection is booked only once the
   supplier acknowledges it (e-mail reply, or an operator recording it), so an
   inspector is never sent to a factory that has not accepted the order.
5. **Goods-ready date** — the inspection is booked for the day the supplier says
   the lot is 100 % produced and packed (``shared/orchestration/qc_schedule.py``).
   The date is read from the PO acknowledgement; without one the supplier is
   asked (``qc_readiness_request``) and its next reply naming a date books the
   inspection. ``POST /shield-link/deals/{id}/qc-readiness`` records a date an
   operator heard by phone.

Switches: ``SUPPLIER_CONFIRMATION_REQUIRED``, ``PO_ACK_REQUIRED`` and
``QC_READINESS_DATE_REQUIRED`` (default on; ``tests/conftest.py`` pins them off
for the older pipeline tests).
Storage: Mongo ``supplier_commitments`` when ``MONGO_URI`` is set, else in memory.
"""
from __future__ import annotations

import logging
import os
import re
from datetime import datetime, timedelta, timezone
from typing import Any

from pydantic import BaseModel, Field

from shared.record_merge import Remembering, load, merged, remember, save_document

logger = logging.getLogger(__name__)

ACTION = "CONFIRM_SUPPLIER_ORDER"
_COLLECTION = "supplier_commitments"


def _on(name: str, default: str = "true") -> bool:
    return os.getenv(name, default).strip().lower() not in ("0", "false", "no", "off")


def enabled() -> bool:
    return _on("SUPPLIER_CONFIRMATION_REQUIRED")


def po_ack_required() -> bool:
    return _on("PO_ACK_REQUIRED")


def confirm_hours() -> float:
    try:
        return float(os.getenv("SUPPLIER_CONFIRMATION_HOURS", "24"))
    except ValueError:
        return 24.0


# ---------------------------------------------------------------------------
# State
# ---------------------------------------------------------------------------

class Attempt(BaseModel):
    supplier_id: str
    company_name: str = ""
    email: str | None = None
    price_usd_per_mt: float
    requested_at: datetime
    outcome: str = "requested"
    """requested | confirmed | declined | no_reply | replaced | failed_inspection"""
    outcome_at: datetime | None = None
    note: str | None = None


class Commitment(Remembering):
    FINAL = {"status": frozenset(["confirmed"])}
    deal_id: str
    agreed_price: float
    quantity_mt: float
    market: str | None = None
    status: str = "requested"
    """requested | confirmed | exhausted"""
    attempts: list[Attempt] = Field(default_factory=list)
    skipped: list[dict[str, Any]] = Field(default_factory=list)
    """Standby suppliers passed over (no address / price above the margin)."""
    confirmed_supplier_id: str | None = None
    confirmed_price: float | None = None
    confirmed_at: datetime | None = None
    po_ack: str | None = None
    """None | awaiting | acknowledged"""
    po_ack_at: datetime | None = None
    po_ack_by: str | None = None
    qc_ready_status: str | None = None
    """None | awaiting (asked for the goods-ready date) | received"""
    qc_ready_date: str | None = None
    """ISO date the supplier said the lot is produced and packed for inspection."""
    qc_ready_by: str | None = None
    qc_ready_at: datetime | None = None
    qc_ready_asked_at: datetime | None = None
    qc_ready_produced_pct: float | None = None
    qc_ready_packed_pct: float | None = None
    facility_address_status: str | None = None
    """None | awaiting (the inspection waits for the facility address) | received"""
    facility_address_asked_at: datetime | None = None
    rework_status: str | None = None
    """None | awaiting | booked | decide | passed: the goods failed the inspection during production (rework.py)"""
    rework_tpo: str | None = None
    """The inspection they failed last."""
    rework_date: str | None = None
    """The day the supplier said the corrected goods can be checked."""
    rework_at: datetime | None = None

    round: int = 0
    """How often another supplier took over after failed inspections (escrow_guard/failed_goods.py)."""
    replaced_for: str | None = None

    @property
    def current(self) -> Attempt | None:
        return self.attempts[-1] if self.attempts else None


_memory: dict[str, Commitment] = {}


def reset_for_tests() -> None:
    _memory.clear()


def _mongo():
    try:
        from shared.config import settings
        if not settings.mongo_uri:
            return None
        from shared.mongo import get_client
        return get_client(settings.mongo_uri)[settings.mongo_db_name][_COLLECTION]
    except Exception as exc:  # noqa: BLE001
        logger.warning("SupplierCommitment: Mongo unavailable (%s) — in memory only", exc)
        return None


async def must_get(deal_id: str) -> Commitment:
    """The commitment of a deal known to have one."""
    rec = await get(deal_id)
    if rec is None:
        raise LookupError(f"deal {deal_id} has no supplier commitment")
    return rec


async def get(deal_id: str) -> Commitment | None:
    col = _mongo()
    if col is not None:
        try:
            doc = await col.find_one({"deal_id": deal_id})
            if doc:
                return load(Commitment, doc)
            return None
        except Exception as exc:  # noqa: BLE001
            logger.warning("SupplierCommitment: read failed for %s: %s", deal_id, exc)
    return _memory.get(deal_id)


async def round_key(deal_id: str) -> str:
    """Part of every key that belongs to one supplier's order: a new supplier starts afresh."""
    rec = await get(deal_id)
    return f"-r{rec.round}" if rec is not None and rec.round else ""


async def _save(c: Commitment) -> None:
    """Store the commitment, then recompute the deal's QC status line (the PO
    acknowledgement and the goods-ready date are two of its sources)."""
    await _store(c)
    from shared.orchestration import qc_status
    await qc_status.sync(c.deal_id)


async def _store(c: Commitment) -> None:
    col = _mongo()
    if col is not None:
        try:
            await save_document(col, "deal_id", c, mode="python")
            return
        except Exception as exc:  # noqa: BLE001
            logger.warning("SupplierCommitment: write failed for %s: %s", c.deal_id, exc)
    _memory[c.deal_id] = remember(merged(c, _memory.get(c.deal_id)))
    remember(c)


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _aware(dt: datetime | None) -> datetime | None:
    if dt is not None and dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt


# ---------------------------------------------------------------------------
# Who the supplier is, and who stands by
# ---------------------------------------------------------------------------

async def _session(deal_id: str):
    from agents.negotiation_agent.repository import get_repository  # type: ignore[import]
    return await get_repository().get_session_by_deal(deal_id)


def _supplier_party(deal: Any):
    return next((p for p in (getattr(deal, "parties", None) or [])
                 if (getattr(getattr(p, "role", ""), "value", getattr(p, "role", "")) or "").lower() == "supplier"), None)


def _net_margin_pct(session: Any, buyer_price: float, supplier_price: float) -> float:
    if getattr(session, "cost_sheet", None):
        from shared.orchestration import trade_costs
        return trade_costs.net_margin_pct(session.cost_sheet, buyer_price, supplier_price)
    env = session.cost_envelope.total() if getattr(session, "cost_envelope", None) else 0.0
    costs = float(getattr(session, "logistics_cost_usd", None) or 0.0) + float(env)
    return (buyer_price - supplier_price - costs) / buyer_price * 100.0 if buyer_price else -100.0


async def _manual_standbys(deal: Any, known: set[str]) -> list[dict[str, Any]]:
    """Suppliers staff added to the directory by hand for this product, with a usual price,
    an e-mail and no failed check — standby candidates too (after the deal's own)."""
    try:
        from services.trade_min import directory  # type: ignore[import]
        store = await directory.get_directory()
        rows = await store.list("supplier", limit=100_000)
    except Exception as exc:  # noqa: BLE001
        logger.debug("SupplierCommitment: directory unavailable: %s", exc)
        return []
    hs = str(getattr(deal, "hs_code", "") or "")
    out = []
    for r in rows:
        if r.source != "manual" or r.id in known or not r.email or r.do_not_contact:
            continue
        if r.validation is not None and r.validation.status == "failed":
            continue
        if not r.estimated_fob_price_usd or not any(hs.startswith(c[:6]) or c.startswith(hs[:6]) for c in r.hs_codes):
            continue
        # estimated_fob_price_usd of a hand-added supplier is already FOB-equivalent (manual_suppliers).
        out.append({"supplier_id": r.id, "company_name": r.name, "email": r.email, "score": 0.0,
                    "price": float(r.estimated_fob_price_usd), "source": "directory_manual"})
    return sorted(out, key=lambda r: r["price"])


async def standby_suppliers(deal: Any) -> list[dict[str, Any]]:
    """Every other supplier with a price on this deal, best first: Match Engine
    SOURCE results by score, then received quotes. One row per supplier."""
    rows: dict[str, dict[str, Any]] = {}
    for m in sorted(getattr(deal, "match_results", None) or [], key=lambda m: -(m.composite_score or 0)):
        if getattr(m, "decision", "") != "SOURCE" or not m.fob_price_usd:
            continue
        rows.setdefault(m.supplier_id, {"supplier_id": m.supplier_id, "company_name": m.company_name,
                                        "price": float(m.fob_price_usd), "email": None,
                                        "score": float(m.composite_score or 0)})
    for o in getattr(deal, "supplier_offers", None) or []:
        if getattr(o, "verification_failed", False) or not o.fob_price_usd_per_mt:
            continue
        row = rows.setdefault(o.supplier_id, {"supplier_id": o.supplier_id, "company_name": o.company_name,
                                              "price": float(o.fob_price_usd_per_mt), "email": None, "score": 0.0})
        row["email"] = row["email"] or o.email
        row["company_name"] = row["company_name"] or o.company_name
    from shared.orchestration import order_lines
    if order_lines.lines_of(deal):  # a price for one product says nothing about the whole list
        rows = {k: v for k, v in rows.items() if k == getattr(deal, "winning_supplier_id", None)}
    else:
        for row in await _manual_standbys(deal, set(rows)):
            rows.setdefault(row["supplier_id"], row)
    out = list(rows.values())
    for row in out:
        if not row["email"]:
            try:
                from services.deals.service import _supplier_contact  # type: ignore[import]
                info = await _supplier_contact(deal, row["supplier_id"])
                row["email"] = info.get("email")
                row["company_name"] = row["company_name"] or info.get("legal_name", "")
            except Exception as exc:  # noqa: BLE001
                logger.debug("SupplierCommitment: contact lookup for %s failed: %s", row["supplier_id"], exc)
    return out


# ---------------------------------------------------------------------------
# (a) Before the PI
# ---------------------------------------------------------------------------

async def ready_for_pi(deal_id: str, *, agreed_price: float, quantity_mt: float | None,
                       market: str | None) -> bool:
    """True when the PI may go out. Otherwise makes sure the supplier has a firm
    order request in front of it and returns False (the PI follows its confirmation)."""
    try:  # a composed deal (composition.py): its legs' own firm order requests replace this one
        from services.deals.service import get_deal as _get  # type: ignore[import]
        _deal = await _get(deal_id)
        if (getattr(_deal, "composition", None) or {}).get("approved") and getattr(_deal, "supplier_legs", None):
            from shared.orchestration import supplier_legs
            live = supplier_legs.active_legs(_deal)
            return bool(live) and all(x.status == "confirmed" for x in live)
    except Exception as exc:  # noqa: BLE001
        logger.debug("SupplierCommitment: composition check for %s failed: %s", deal_id, exc)
    if not enabled():
        return True
    rec = await get(deal_id)
    if rec is not None and rec.status == "confirmed":
        return True
    if rec is not None and rec.status == "requested" and rec.current and rec.current.outcome == "requested":
        logger.info("SupplierCommitment: deal %s still waits for %s to confirm", deal_id, rec.current.supplier_id)
        return False
    if rec is not None and rec.status == "exhausted":
        return False

    from services.deals.service import get_deal  # type: ignore[import]
    deal = await get_deal(deal_id)
    session = await _session(deal_id)
    if session is None:
        logger.warning("SupplierCommitment: deal %s has no negotiation session — PI not held", deal_id)
        return True
    party = _supplier_party(deal)
    price = float(session.supplier_last_quote or session.supplier_quote_price or 0)
    if not price:
        logger.warning("SupplierCommitment: deal %s has no supplier price — PI not held", deal_id)
        return True
    rec = Commitment(deal_id=deal_id, agreed_price=float(agreed_price),
                     quantity_mt=float(quantity_mt or session.quantity_mt or 0), market=market)
    await _request(rec, deal, supplier_id=session.seller_id,
                   company=getattr(party, "legal_name", "") or "", email=session.seller_email,
                   price=price, introduced=True)
    return False


async def _request(rec: Commitment, deal: Any, *, supplier_id: str, company: str, email: str | None,
                   price: float, introduced: bool) -> None:
    from shared.orchestration import notifications, order_lines, packing
    products = order_lines.lines_of(deal)
    rec.status = "requested"
    rec.attempts.append(Attempt(supplier_id=supplier_id, company_name=company, email=email,
                                price_usd_per_mt=price, requested_at=_now()))
    await _save(rec)
    session = await _session(deal.deal_id)
    buyer_packing = getattr(session, "packing", None) if session is not None else None
    await notifications.notify_party(
        deal.deal_id, "supplier", "supplier_order_request",
        {"supplier_name": company, "price": price, "quantity_mt": rec.quantity_mt,
         "hs_code": getattr(deal, "hs_code", ""), "hours": confirm_hours(), "introduced": introduced,
         "lines": order_lines.priced(products, "supplier", price) if products else None,
         "packing": packing.describe(buyer_packing), "packing_special": packing.special(buyer_packing)},
        suffix=f"{supplier_id}-{len(rec.attempts)}", deal=deal,
    )
    logger.info("SupplierCommitment: firm order request to %s (%s) at %.2f for deal %s",
                company or supplier_id, email, price, deal.deal_id)


# ---------------------------------------------------------------------------
# Reading the supplier's reply
# ---------------------------------------------------------------------------

_DECLINE = re.compile(
    r"\b(?:cannot|can't|can not|unable|not able|regret|decline|no longer|not possible|sold out|"
    r"not available|unavailable|withdraw)\b", re.IGNORECASE)
_CONFIRM = re.compile(
    r"\b(?:we\s+(?:hereby\s+)?confirm|i\s+confirm|confirmed|we\s+accept|accepted|agreed|go\s+ahead|"
    r"please\s+(?:proceed|issue)|happy\s+to\s+proceed|we\s+can\s+proceed)\b", re.IGNORECASE)
_REFUSES = re.compile(r"\b(?:not|never|don't|won't|if|unless|subject to|provided)\b", re.IGNORECASE)
"""In one sentence with a "confirm": a refusal or a condition, never the confirmation itself."""
_PO_ACK = re.compile(
    r"\b(?:acknowledg\w*|confirm\w*|received\s+(?:the|your)\s+(?:purchase\s+order|po)|we\s+accept|"
    r"(?:start|begin|commence)\w*\s+production|production\s+(?:will|has|is)\b)", re.IGNORECASE)


def _new_text(body: str) -> str:
    try:
        from agents.negotiation_agent.guards import _new_reply_text  # type: ignore[import]
        return _new_reply_text(body) or body
    except Exception:  # noqa: BLE001
        return body


async def read_order_reply(body: str, requested_price: float) -> tuple[str, float | None]:
    """→ ("confirmed" | "declined" | "unclear", other price named or None)."""
    text = _new_text(body)
    from services.email_processor.service import _extract_price  # type: ignore[import]
    named = await _extract_price(text, ignore_price=requested_price)
    other = named if named is not None and abs(named - requested_price) > 0.01 else None
    said = [s for s in re.split(r"[.;!?\n]+", text.replace("’", "'")) if s.strip()]
    yes = any(_CONFIRM.search(s) and not _DECLINE.search(s) and not _REFUSES.search(s) for s in said)
    if _DECLINE.search(text) and not yes:
        return "declined", other
    if yes and other is None:
        return "confirmed", None
    return "unclear", other


def _from_current(rec: Commitment, from_address: str | None) -> bool:
    """True when the e-mail comes from the supplier that holds the order request.

    After a switch to a standby supplier the first supplier's address is still a
    known supplier address of the negotiation thread, so the sender check alone
    would let its late "we confirm" stand for the standby's confirmation. No
    address to compare (an operator relay, an older caller) → True."""
    cur = rec.current
    if not from_address or cur is None or not cur.email:
        return True
    from agents.negotiation_agent.email_safety import same_owner  # type: ignore[import]
    return same_owner(from_address, cur.email)


async def sent_by_replaced_supplier(deal_id: str, from_address: str | None) -> bool:
    """The sender is a supplier this deal asked earlier and has since moved on from."""
    rec = await get(deal_id)
    if rec is None or not from_address or _from_current(rec, from_address):
        return False
    from agents.negotiation_agent.email_safety import same_owner  # type: ignore[import]
    return any(a.email and same_owner(from_address, a.email) for a in rec.attempts[:-1])


async def handle_supplier_reply(deal_id: str, deal_status: str, body: str, inbound_id: str,
                                from_address: str | None = None) -> str | None:
    """The supplier wrote after the agreement. Returns a short outcome for the
    caller, or None when this module has nothing to say (the caller then routes
    the e-mail to an operator)."""
    rec = await get(deal_id)
    if rec is None:
        return None
    if not _from_current(rec, from_address):
        logger.warning("SupplierCommitment: deal %s — reply from %s, but %s holds the order request; "
                       "left for an operator", deal_id, from_address, rec.current.supplier_id if rec.current else None)
        return None
    if deal_status == ("DISPUTE" if rec.round else "NEGOTIATION_AGREED") and rec.status == "requested" and rec.current:
        cur = rec.current
        verdict, other = await read_order_reply(body, cur.price_usd_per_mt)
        if verdict == "confirmed":
            await _gate_confirmation(rec, inbound_id, body)
            return f"Supplier confirmed the order at USD {cur.price_usd_per_mt:,.2f}/MT; approval requested."
        if verdict == "declined":
            await mark_and_advance(deal_id, "declined", note=body[:300])
            return "Supplier declined the order; the next supplier is asked."
        return None  # a new price or a question — a person reads it
    if deal_status == "PO_ISSUED":
        from shared.orchestration import qc_schedule
        text = _new_text(body)
        ready = qc_schedule.parse_ready_date(text)
        if rec.po_ack == "awaiting":
            if _PO_ACK.search(text) and not _DECLINE.search(text):
                tpo = await acknowledge_po(deal_id, by=f"supplier e-mail {inbound_id}", ready_date=ready)
                if tpo is not None:
                    when = getattr(tpo, "inspection_date", None)
                    return "Supplier acknowledged the purchase order; inspection booked" + (f" for {when}." if when else ".")
                after = await get(deal_id)
                if after is not None and after.facility_address_status == "awaiting":
                    return "Supplier acknowledged the purchase order; asked for the address of its facility for the inspection."
                return "Supplier acknowledged the purchase order; asked for the date the goods are ready for inspection."
            return None
        if rec.qc_ready_status == "awaiting" and ready is not None and not _DECLINE.search(text):
            result = await record_qc_readiness(deal_id, ready, by=f"supplier e-mail {inbound_id}")
            if result.get("status") == "booked":
                return f"Supplier named {ready.isoformat()} as the goods-ready date; inspection booked for {result.get('inspection_date')}."
            return f"Supplier named {ready.isoformat()} as the goods-ready date; the inspection waits for its facility address."
        if rec.facility_address_status == "awaiting" and (await _address_now_known(deal_id)):
            tpo = await address_known(deal_id)
            if tpo is not None:
                return f"Supplier gave its facility address; inspection booked for {getattr(tpo, 'inspection_date', None)}."
        return None
    if deal_status == "SUPPLIER_DISPATCH_READY" and "awaiting" in (rec.qc_ready_status, rec.rework_status):
        from shared.orchestration import qc_schedule
        text = _new_text(body)
        ready = qc_schedule.parse_ready_date(text)
        if ready is not None and not _DECLINE.search(text):
            result = await record_qc_readiness(deal_id, ready, by=f"supplier e-mail {inbound_id}")
            if result.get("status") == "booked":
                what = "day to check the corrected goods" if result.get("inspection_type") == "DUPRO" else "goods-ready date"
                return f"Supplier named {ready.isoformat()} as the {what}; inspection booked for {result.get('inspection_date')}."
    return None


async def _address_now_known(deal_id: str) -> bool:
    from shared.orchestration import supplier_address
    return (await supplier_address.current(deal_id))[1]


async def _gate_confirmation(rec: Commitment, inbound_id: str, body: str, *, level: str | None = None,
                             again: str = "") -> Any:
    from shared.orchestration.continuations import _create_gate
    cur = rec.current
    assert cur is not None
    return await _create_gate(
        rec.deal_id, ACTION,
        summary=(f"{cur.company_name or cur.supplier_id} confirms {rec.quantity_mt:g} MT at "
                 f"USD {cur.price_usd_per_mt:,.2f}/MT FOB — approve to "
                 + ("let them take over the order whose goods failed the inspection" if rec.round else "send the buyer the Proforma Invoice")
                 + f" at USD {rec.agreed_price:,.2f}/MT. Reply: {_new_text(body)[:160]}"),
        financial_impact_usd=round(cur.price_usd_per_mt * rec.quantity_mt, 2),
        callback_payload={"deal_id": rec.deal_id, "supplier_id": cur.supplier_id,
                          "price": cur.price_usd_per_mt, "attempt": len(rec.attempts), "inbound_id": inbound_id},
        idempotency_key=f"supplier-confirm-{rec.deal_id}-{len(rec.attempts)}{again}",
        risk_flags=["supplier_confirmation"], autonomy_level=level,
    )


async def record_confirmed(deal_id: str, *, supplier_id: str, price: float) -> Any:
    """APPROVE of CONFIRM_SUPPLIER_ORDER: the price becomes the supplier's
    committed price (the PO is written at it) and the PI goes out."""
    rec = await get(deal_id)
    if rec is None:
        raise RuntimeError(f"no supplier order request on deal {deal_id}")
    cur = rec.current
    if cur is None or cur.supplier_id != supplier_id:
        raise RuntimeError(f"deal {deal_id}: {supplier_id} does not hold the open order request")
    cur.outcome, cur.outcome_at = "confirmed", _now()
    rec.status, rec.confirmed_supplier_id, rec.confirmed_price, rec.confirmed_at = (
        "confirmed", supplier_id, float(price), _now())
    await _save(rec)
    session = await _session(deal_id)
    if session is not None:
        from agents.negotiation_agent.repository import get_repository  # type: ignore[import]
        # Its confirmation answered an order request that stated the buyer's
        # packing, so its price includes that packing (it leaves our costs).
        session = session.model_copy(update={"supplier_last_quote": float(price), "current_ask": float(price),
                                             "packing_in_supplier_price": bool(getattr(session, "packing", None))})
        from agents.negotiation_agent.service import refresh_cost_sheet  # type: ignore[import]
        session = await refresh_cost_sheet(session)
        await get_repository().save_session(session)
    if rec.round:  # the buyer has long paid: no new invoice
        from services.escrow_guard import failed_goods  # type: ignore[import]
        return await failed_goods.supplier_found(deal_id)
    from shared.orchestration.continuations import pi_after_compliance
    return await pi_after_compliance(deal_id, agreed_price=rec.agreed_price, quantity_mt=rec.quantity_mt,
                                     market=rec.market)


# ---------------------------------------------------------------------------
# (c) Standby supplier
# ---------------------------------------------------------------------------

async def reopen(deal_id: str) -> str:
    """Every supplier had declined; staff have added another (or raised a price). Look at the standby
    list again, the ones passed over included. No effect while a supplier still has the request."""
    rec = await get(deal_id)
    if rec is None or rec.status != "exhausted" or rec.current is None:
        return rec.status if rec else "none"
    rec.status, rec.skipped = "requested", []
    await _save(rec)
    return await mark_and_advance(deal_id, rec.current.outcome, rec.current.note)


def _unfit(row: dict[str, Any], session: Any, buyer_price: float) -> str | None:
    if not row["email"]:
        return "no e-mail address"
    margin = _net_margin_pct(session, buyer_price, row["price"]) if session is not None else 0.0
    floor = float(session.policy.margin_floor_pct) if session is not None else 8.0
    return f"margin {margin:.1f}% below the {floor:g}% floor" if margin < floor else None


async def next_supplier(deal: Any) -> dict[str, Any] | None:
    """Who would take this order over now, without asking anybody yet."""
    from services.dealmaker.repository import get_repository as orders  # type: ignore[import]
    session, pi, party = await _session(deal.deal_id), await orders().get_pi_by_deal(deal.deal_id), _supplier_party(deal)
    if session is None or pi is None or getattr(party, "contact_source", None) == "operator":
        return None
    rec = await get(deal.deal_id)
    tried = {session.seller_id, getattr(party, "party_id", None), *(a.supplier_id for a in (rec.attempts if rec else []))}
    return next((r for r in await standby_suppliers(deal)
                 if r["supplier_id"] not in tried and _unfit(r, session, pi.agreed_price) is None), None)


async def restart(deal: Any, ref: str, *, agreed_price: float, quantity_mt: float, note: str) -> str:
    """The goods of the present supplier failed for good: ask the next one for the same order. Safe to repeat."""
    rec = await get(deal.deal_id)
    if rec is None or rec.replaced_for != ref:
        session = await _session(deal.deal_id)
        old = rec or Commitment(deal_id=deal.deal_id, agreed_price=agreed_price, quantity_mt=quantity_mt)
        rec = old.model_copy(update={
            **{k: f.default for k, f in Commitment.model_fields.items() if k.startswith(("po_ack", "qc_ready", "facility", "rework", "confirmed_"))},
            "agreed_price": agreed_price, "quantity_mt": quantity_mt, "status": "requested", "skipped": [],
            "round": old.round + 1, "replaced_for": ref,
            "attempts": old.attempts or [Attempt(supplier_id=session.seller_id, email=session.seller_email, requested_at=_now(),
                                                 price_usd_per_mt=float(session.supplier_last_quote or 0), outcome="confirmed")]})
        await _save(rec)
    if rec.status == "requested" and getattr(rec.current, "outcome", None) != "requested":
        return await mark_and_advance(deal.deal_id, "failed_inspection", note[:300])
    return rec.status


async def mark_and_advance(deal_id: str, outcome: str, note: str | None = None) -> str:
    """The current supplier declined / stayed silent → ask the next one.
    Returns "requested" (a standby was asked) or "exhausted"."""
    rec = await get(deal_id)
    if rec is None or rec.status != "requested" or rec.current is None:
        return rec.status if rec else "none"
    rec.current.outcome, rec.current.outcome_at, rec.current.note = outcome, _now(), note
    await _save(rec)

    from services.deals.service import get_deal, set_supplier_party  # type: ignore[import]
    deal = await get_deal(deal_id)
    session = await _session(deal_id)
    tried = {a.supplier_id for a in rec.attempts}
    for row in await standby_suppliers(deal):
        if row["supplier_id"] in tried or any(s.get("supplier_id") == row["supplier_id"] for s in rec.skipped):
            continue
        reason = _unfit(row, session, rec.agreed_price)
        if reason:
            rec.skipped.append({**row, "reason": reason})
            continue
        updated = await set_supplier_party(deal_id, row["supplier_id"], company_name=row["company_name"],
                                           email=row["email"])
        party = _supplier_party(updated)
        if party is None or party.party_id != row["supplier_id"]:
            rec.skipped.append({**row, "reason": "supplier party is operator-set — not replaced automatically"})
            break
        # Only reached with a session: without one the margin counts as 0 % and every standby is skipped.
        from agents.negotiation_agent.repository import get_repository  # type: ignore[import]
        session = session.model_copy(update={
            "seller_id": row["supplier_id"], "seller_email": row["email"],
            "supplier_quote_price": row["price"], "supplier_last_quote": row["price"],
            "current_ask": row["price"], "last_offer_to_supplier": None,
        })
        await get_repository().save_session(session)
        await _request(rec, updated, supplier_id=row["supplier_id"], company=row["company_name"],
                       email=row["email"], price=row["price"], introduced=False)
        logger.info("SupplierCommitment: deal %s moved to standby supplier %s", deal_id, row["supplier_id"])
        return "requested"

    rec.status = "exhausted"
    await _save(rec)
    if rec.round:
        from services.escrow_guard import failed_goods  # type: ignore[import]
        await failed_goods.nobody_found(deal_id)
        return "exhausted"
    from shared.orchestration.continuations import _publish_exception
    await _publish_exception(
        deal_id, "SUPPLIER:no_confirmation",
        "no supplier confirmed the order — Proforma Invoice withheld",
        {"category": "NEGOTIATION_FAILED", "action_required": "find_supplier_or_cancel",
         "attempts": [a.model_dump(mode="json") for a in rec.attempts], "skipped": rec.skipped},
    )
    return "exhausted"


async def sweep(now: datetime | None = None) -> int:
    """Deal watcher: an order request unanswered past the deadline → next supplier."""
    if not enabled():
        return 0
    now = now or _now()
    limit = timedelta(hours=confirm_hours())
    moved = 0
    rows: list[Commitment] = []
    col = _mongo()
    if col is not None:
        try:
            async for doc in col.find({"status": "requested"}):
                rows.append(load(Commitment, doc))
        except Exception as exc:  # noqa: BLE001
            logger.warning("SupplierCommitment: sweep read failed: %s", exc)
    rows += [c for c in _memory.values() if c.status == "requested" and c.deal_id not in {r.deal_id for r in rows}]
    for rec in rows:
        cur = rec.current
        if cur and cur.outcome == "requested" and now - (_aware(cur.requested_at) or now) >= limit:
            await mark_and_advance(rec.deal_id, "no_reply", note=f"no reply within {confirm_hours():g} h")
            moved += 1
    return moved


# ---------------------------------------------------------------------------
# (b) PO acknowledgement before the inspection
# ---------------------------------------------------------------------------

async def await_po_ack(deal_id: str, quantity_mt: float) -> None:
    rec = await get(deal_id) or Commitment(deal_id=deal_id, agreed_price=0.0, quantity_mt=quantity_mt,
                                           status="confirmed")
    if rec.po_ack != "acknowledged":
        rec.po_ack = "awaiting"
        await _save(rec)


async def acknowledge_po(deal_id: str, *, by: str, ready_date: Any = None) -> Any:
    """The supplier accepted the PO → book the inspection for its goods-ready
    date (asked for when the acknowledgement does not name one)."""
    rec = await get(deal_id)
    if rec is not None and rec.po_ack == "acknowledged":
        return None
    if rec is None:
        rec = Commitment(deal_id=deal_id, agreed_price=0.0, quantity_mt=0.0, status="confirmed")
    rec.po_ack, rec.po_ack_at, rec.po_ack_by = "acknowledged", _now(), by
    if ready_date is not None:
        _set_ready(rec, ready_date, by)
    await _save(rec)
    return await book_qc_when_ready(deal_id)


# ---------------------------------------------------------------------------
# (c) Goods-ready date for the inspection
# ---------------------------------------------------------------------------

def _set_ready(rec: Commitment, ready_date: Any, by: str, produced_pct: float | None = None,
               packed_pct: float | None = None) -> None:
    from shared.orchestration import qc_schedule
    d = qc_schedule.to_date(ready_date)
    rec.qc_ready_date = d.isoformat() if d else None
    rec.qc_ready_status = "received"
    rec.qc_ready_by, rec.qc_ready_at = by, _now()
    rec.qc_ready_produced_pct, rec.qc_ready_packed_pct = produced_pct, packed_pct


async def request_qc_readiness(deal_id: str, quantity_mt: float = 0.0) -> bool:
    """Ask the supplier when the lot will be ready for inspection (once)."""
    rec = await get(deal_id) or Commitment(deal_id=deal_id, agreed_price=0.0, quantity_mt=quantity_mt, status="confirmed")
    if rec.qc_ready_status in ("awaiting", "received"):
        return False
    rec.qc_ready_status, rec.qc_ready_asked_at = "awaiting", _now()
    await _save(rec)
    try:
        from services.deals.service import get_deal  # type: ignore[import]
        from shared.orchestration import notifications, qc_schedule
        deal = await get_deal(deal_id)
        await notifications.notify_party(deal_id, "supplier", "qc_readiness_request", {
            "supplier_name": notifications._party_name(deal, "supplier"),
            "lead_days": qc_schedule.lead_business_days(),
            "packed_pct": qc_schedule.min_packed_pct(),
            "earliest": qc_schedule.earliest_inspection_date().isoformat(),
        }, deal=deal)
    except Exception as exc:  # noqa: BLE001 — the watcher's PO reminder asks again
        logger.error("SupplierCommitment: readiness request for %s not sent: %s", deal_id, exc)
    return True


async def goods_were_not_ready(deal_id: str, tpo_id: str, ready_date: Any = None) -> Any:
    """The inspector came for nothing. With a new date the next visit is booked now (its order is
    returned); without one the supplier is asked, and its answer books it."""
    from services.deals.service import get_deal  # type: ignore[import]
    rec = await get(deal_id) or Commitment(deal_id=deal_id, agreed_price=0.0, quantity_mt=0.0, status="confirmed")
    if ready_date is not None:
        _set_ready(rec, ready_date, "operator (goods were not ready)")
        await _save(rec)
    return await next_final_inspection(await get_deal(deal_id), rec, ref=tpo_id, known=ready_date is not None, why="not_ready")


async def next_final_inspection(deal: Any, rec: Commitment, *, ref: str, known: bool, why: str) -> Any:
    """Book the final inspection again, or ask the supplier for the day when none is ``known``.
    ``why``: not_ready (the inspector came for nothing) | corrected (faults found during production)."""
    from shared.orchestration import notifications, qc_schedule
    if known:
        return await _book_again(deal.deal_id, rec)
    rec.qc_ready_status, rec.qc_ready_date, rec.qc_ready_asked_at = "awaiting", None, _now()
    await _save(rec)
    await notifications.notify_party(deal.deal_id, "supplier", "qc_readiness_request", {
        "supplier_name": notifications._party_name(deal, "supplier"), "why": why,
        "lead_days": qc_schedule.lead_business_days(), "packed_pct": qc_schedule.min_packed_pct(),
        "earliest": qc_schedule.earliest_inspection_date().isoformat(),
    }, suffix=ref, deal=deal)
    return None


async def _book_again(deal_id: str, rec: Commitment) -> Any:
    """The next visit after one that found no goods or was held for a correction; None while one is still booked."""
    from services.shield_link.repository import get_repository  # type: ignore[import]
    from services.shield_link.schemas import QcBookingRequest  # type: ignore[import]
    from services.shield_link.service import book_qc  # type: ignore[import]
    orders = [o for o in await get_repository().list_by_deal(deal_id)
              if o.order_type == "QC" and not o.superseded and (o.inspection_type or "PSI") == "PSI"]
    wasted = [o for o in orders if {"wasted_visit", "held_for_rework"} & set(o.provider_payload or {})]
    if not wasted or any(o.status not in ("CANCELLED", "FAILED") for o in orders):
        return None
    last = max(wasted, key=lambda o: o.created_at)
    return await book_qc(QcBookingRequest(
        deal_id=deal_id, provider=last.provider, goods_ready_date=rec.qc_ready_date,
        idempotency_key=f"qc-after-{last.tpo_id}"), reinspection=True, previous=last)


async def book_qc_when_ready(deal_id: str) -> Any:
    """Book the inspection now if the goods-ready date is known (or not
    required); otherwise ask the supplier for it. Returns the QC order or None."""
    from shared.orchestration import qc_schedule, rework, supplier_address
    rec = await get(deal_id)
    if rework.is_open(rec):
        return None  # the goods are being corrected: rework.passed books it
    if qc_schedule.readiness_required() and not (rec and rec.qc_ready_date):
        await request_qc_readiness(deal_id, rec.quantity_mt if rec else 0.0)
        logger.info("SupplierCommitment: deal %s — inspection waits for the supplier's goods-ready date", deal_id)
        return None
    if supplier_address.required() and not (await supplier_address.current(deal_id))[1]:
        await request_facility_address(deal_id, rec.quantity_mt if rec else 0.0)
        logger.info("SupplierCommitment: deal %s — inspection waits for the supplier's facility address", deal_id)
        return None
    if rec is not None and rec.facility_address_status == "awaiting":
        rec.facility_address_status = "received"
        await _save(rec)
    from shared.orchestration.continuations import book_qc_for_deal
    return await book_qc_for_deal(deal_id)


async def request_facility_address(deal_id: str, quantity_mt: float = 0.0) -> bool:
    """Ask the supplier for the address the inspector goes to (once)."""
    rec = await get(deal_id) or Commitment(deal_id=deal_id, agreed_price=0.0, quantity_mt=quantity_mt, status="confirmed")
    if rec.facility_address_status in ("awaiting", "received"):
        return False
    rec.facility_address_status, rec.facility_address_asked_at = "awaiting", _now()
    await _save(rec)
    try:
        from services.deals.service import get_deal  # type: ignore[import]
        from shared.orchestration import notifications, supplier_address
        deal = await get_deal(deal_id)
        known, _ = await supplier_address.current(deal_id)
        await notifications.notify_party(deal_id, "supplier", "facility_address_request", {
            "supplier_name": notifications._party_name(deal, "supplier"), "known": known,
        }, deal=deal)
    except Exception as exc:  # noqa: BLE001 — the stall watcher raises it if nothing comes
        logger.error("SupplierCommitment: facility address request for %s not sent: %s", deal_id, exc)
    return True


async def address_known(deal_id: str) -> Any:
    """The facility address arrived (supplier e-mail or staff): book the
    inspection that was waiting for it. Returns the QC order or None."""
    rec = await get(deal_id)
    if rec is None or rec.facility_address_status != "awaiting":
        return None
    try:
        from services.deals.service import get_deal  # type: ignore[import]
        deal = await get_deal(deal_id)
        if str(getattr(deal.status, "value", deal.status)) != "PO_ISSUED" or rec.po_ack == "awaiting":
            return None
    except Exception:  # noqa: BLE001
        return None
    return await book_qc_when_ready(deal_id)


async def record_qc_readiness(deal_id: str, ready_date: Any, *, by: str, produced_pct: float | None = None,
                              packed_pct: float | None = None, note: str | None = None) -> dict[str, Any]:
    """The supplier's goods-ready date: stored, and the inspection booked for it
    while the deal is at PO_ISSUED (a date given before the PO acknowledgement
    counts as the acknowledgement — a supplier naming a ready date has accepted
    the order)."""
    from services.deals.service import get_deal  # type: ignore[import]
    from shared.orchestration import qc_schedule, rework
    try:
        deal = await get_deal(deal_id)
    except Exception as exc:
        from services.shield_link.service import DealNotFoundError  # type: ignore[import]
        raise DealNotFoundError(deal_id) from exc
    rec = await get(deal_id) or Commitment(deal_id=deal_id, agreed_price=0.0, quantity_mt=0.0, status="confirmed")
    if rec.rework_status in ("awaiting", "decide"):  # the day the corrected goods can be checked, not the whole lot
        day = qc_schedule.to_date(ready_date)
        return await rework.ready(deal_id, day.isoformat() if day else "", by=by)
    _set_ready(rec, ready_date, by, produced_pct, packed_pct)
    status = str(getattr(deal.status, "value", deal.status))
    if status == "PO_ISSUED" and rec.po_ack != "acknowledged":
        rec.po_ack, rec.po_ack_at, rec.po_ack_by = "acknowledged", _now(), f"{by} (goods-ready date given)"
    await _save(rec)
    out: dict[str, Any] = {"deal_id": deal_id, "ready_date": rec.qc_ready_date, "status": "recorded",
                           "inspection_date": qc_schedule.inspection_date_for(rec.qc_ready_date).isoformat(), "note": note}
    if status == "PO_ISSUED":
        tpo = await book_qc_when_ready(deal_id)
        if tpo is not None:
            out.update(status="booked", tpo_id=tpo.tpo_id, provider=tpo.provider, inspection_date=tpo.inspection_date)
    elif status == "SUPPLIER_DISPATCH_READY" and (tpo := await _book_again(deal_id, rec)) is not None:
        out.update(status="booked", tpo_id=tpo.tpo_id, provider=tpo.provider, inspection_date=tpo.inspection_date)
    return out
