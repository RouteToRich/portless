"""Yearly agreements: one text the buyer accepts once, deliveries every few weeks or months, and a
rule for the price of each delivery.

Made by staff from a completed deal, read by them, sent to the buyer, accepted by the buyer on its
private page (exactly that document, by its hash). Acceptance starts a standing order that asks this
module for the price of each delivery.

It is a frame, and the text says so: a delivery binds both sides only when its own invoice is
accepted. So a price rule that no longer covers our costs stops the next order (the operator is told)
instead of forcing a loss, and every usual check runs on every delivery.

Price rule: fixed, or the base price moved by a share of the change in a public index since the
agreement was made, inside a lowest and a highest price. The index is either the Indian wholesale
price PortLess already records every day (Agmarknet, average of 30 days) or a named one whose values
staff enter. Without a fresh index value no price is worked out and no order goes out.
"""
from __future__ import annotations

import hashlib
import logging
import statistics
from datetime import date, datetime, timedelta, timezone
from typing import Any, Literal
from uuid import uuid4

from pydantic import BaseModel, Field, model_validator

logger = logging.getLogger(__name__)

_COLLECTION = "yearly_contracts"
INDEX_DAYS, MANUAL_MAX_AGE_DAYS, MIN_POINTS, ANSWER_DAYS = 30, 45, 5, 21
_memory: dict[str, dict[str, Any]] = {}


class ContractIn(BaseModel):
    quantity_mt: float = Field(gt=0)
    every: Literal["week", "month"] = "month"
    interval: int = Field(default=1, ge=1, le=12)
    start: date
    """The day PortLess opens the first order."""
    end: date
    rule: Literal["fixed", "indexed"] = "fixed"
    base_price_usd: float = Field(gt=0)
    index: Literal["mandi", "named"] | None = None
    index_name: str | None = Field(default=None, max_length=120)
    index_value: float | None = Field(default=None, gt=0)
    """Today's value of a named index."""
    share_pct: float = Field(default=100, gt=0, le=100)
    floor_usd: float | None = Field(default=None, gt=0)
    ceiling_usd: float | None = Field(default=None, gt=0)

    @model_validator(mode="after")
    def _fits(self) -> "ContractIn":
        if self.end <= self.start:
            raise ValueError("the end must be after the first order")
        if (self.end - self.start).days > 731:
            raise ValueError("an agreement runs for two years at most")
        if self.rule == "indexed":
            if self.index is None or self.floor_usd is None or self.ceiling_usd is None:
                raise ValueError("a price that follows an index needs the index, a lowest and a highest price")
            if not self.floor_usd <= self.base_price_usd <= self.ceiling_usd:
                raise ValueError("today's price must lie between the lowest and the highest price")
            if self.index == "named" and not (self.index_name and self.index_value):
                raise ValueError("give the name of the index and its value today")
        return self


class IndexValue(BaseModel):
    value: float
    on: date
    by: str


class Contract(ContractIn):
    contract_id: str
    deal_id: str
    buyer: str
    buyer_email: str
    hs_code: str
    market: str
    incoterm: str
    currency: str = "USD"
    index_base: float | None = None
    index_values: list[IndexValue] = Field(default_factory=list)
    status: Literal["draft", "sent", "accepted", "ended", "withdrawn"] = "draft"
    document_hash: str = ""
    created_by: str
    created_at: datetime
    sent_at: datetime | None = None
    accepted_at: datetime | None = None
    accepted_by: str | None = None
    order_id: str | None = None
    """The standing order that opens the deliveries."""
    problem: str | None = None


class ContractError(ValueError):
    """The request does not fit; the text says why."""


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _aware(dt: datetime) -> datetime:
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


# -- store -------------------------------------------------------------------

def _collection() -> Any | None:
    from shared.mongo import collection
    return collection(_COLLECTION)


async def _docs(query: dict[str, Any]) -> list[dict[str, Any]]:
    col = _collection()
    if col is None:
        return [dict(d) for d in _memory.values() if all(d.get(k) == v for k, v in query.items())]
    return [d async for d in col.find(query)]


async def _insert(c: Contract, html: str) -> None:
    doc = {**c.model_dump(mode="json"), "html": html}
    col = _collection()
    if col is None:
        _memory[c.contract_id] = doc
    else:
        await col.insert_one({"_id": c.contract_id, **doc})


async def _change(contract_id: str, fields: dict[str, Any], *, only_status: str | None = None,
                  push: IndexValue | None = None) -> bool:
    col = _collection()
    if col is None:
        doc = _memory.get(contract_id)
        if doc is None or (only_status and doc["status"] != only_status):
            return False
        doc.update(fields)
        if push:
            doc["index_values"] = [*doc["index_values"], push.model_dump(mode="json")]
        return True
    change: dict[str, Any] = {"$set": fields} if fields else {}
    if push:
        change["$push"] = {"index_values": push.model_dump(mode="json")}
    query = {"_id": contract_id, **({"status": only_status} if only_status else {})}
    return (await col.update_one(query, change)).matched_count > 0


async def list_all(deal_id: str | None = None) -> list[Contract]:
    rows = [Contract.model_validate(d) for d in await _docs({"deal_id": deal_id} if deal_id else {})]
    return sorted(rows, key=lambda c: c.created_at, reverse=True)


async def get(contract_id: str) -> Contract:
    docs = await _docs({"contract_id": contract_id})
    if not docs:
        raise KeyError(contract_id)
    return Contract.model_validate(docs[0])


async def document(contract_id: str) -> str:
    docs = await _docs({"contract_id": contract_id})
    if not docs:
        raise KeyError(contract_id)
    return str(docs[0]["html"])


async def for_page(deal_id: str) -> Contract | None:
    """The agreement the buyer of this deal sees: the newest one that was sent."""
    return next((c for c in await list_all(deal_id) if c.status in ("sent", "accepted", "ended")), None)


# -- price rule --------------------------------------------------------------

def price_at(c: ContractIn, base: float | None, now_value: float | None) -> float | None:
    """Pure: the price of a delivery. None when the rule needs an index value there is none of."""
    if c.rule == "fixed":
        return round(c.base_price_usd, 2)
    if not base or not now_value or c.floor_usd is None or c.ceiling_usd is None:
        return None
    moved = c.base_price_usd * (1 + c.share_pct / 100 * (now_value / base - 1))
    return round(min(max(moved, c.floor_usd), c.ceiling_usd), 2)


def index_label(c: ContractIn, hs_code: str) -> str:
    if c.index == "named":
        return str(c.index_name)
    return f"the Indian wholesale price of {_commodity(hs_code)} (Agmarknet, average of {INDEX_DAYS} days, in rupees)"


def _commodity(hs_code: str) -> str | None:
    from shared.connectors.mandi import commodity_for
    return commodity_for(hs_code)


async def _mandi_now(hs_code: str, today: date) -> float | None:
    from services.trade_min import mandi_history  # type: ignore[import]
    commodity = _commodity(hs_code)
    if not commodity:
        return None
    since = (today - timedelta(days=INDEX_DAYS)).isoformat()
    recent = [p["modal_inr_per_quintal"] for p in await mandi_history.points(commodity) if since <= p["day"] <= today.isoformat()]
    return round(statistics.mean(recent), 2) if len(recent) >= MIN_POINTS else None


def _latest(c: Contract) -> IndexValue | None:
    """The newest value; of two for one day the one entered last, so a correction counts."""
    return max(reversed(c.index_values), key=lambda v: v.on, default=None)


async def _index_now(c: Contract, today: date) -> float | None:
    if c.index == "mandi":
        return await _mandi_now(c.hs_code, today)
    last = _latest(c)
    return last.value if last and (today - last.on).days <= MANUAL_MAX_AGE_DAYS else None


async def price_now(c: Contract, today: date | None = None) -> tuple[float | None, str]:
    """The price of a delivery ordered today, and in words what it rests on (or what is missing)."""
    if c.rule == "fixed":
        return price_at(c, None, None), f"the fixed price of our agreement {c.contract_id}"
    value = await _index_now(c, today or _now().date())
    price = price_at(c, c.index_base, value)
    name = index_label(c, c.hs_code)
    if price is None or value is None:
        return None, (f"there is no fresh value of {name}" + ("; enter it on the agreement" if c.index == "named" else ""))
    change = (value / float(c.index_base or value) - 1) * 100
    return price, f"our agreement {c.contract_id}: {name} moved by {change:+.1f}% since it was made"


# -- make, send, accept ------------------------------------------------------

async def _lowest(deal: Any, quantity_mt: float) -> float | None:
    """The lowest price per MT that still leaves our lowest margin, on what we know today."""
    from shared.orchestration import landed_cost, reorder_agent
    supplier = (await reorder_agent._prices(deal))["supplier_now"]
    if not supplier:
        return None
    return landed_cost.landed(float(supplier), deal.market, quantity_mt, margin_floor_pct=deal.margin_floor_pct,
                              hs_code=getattr(deal, "hs_code", None)).min_offer_usd_per_mt


async def _free(buyer_email: str, hs_code: str, but: str | None = None) -> None:
    from shared.orchestration import standing_orders
    if any(o.status != "ended" and (o.buyer_email, o.hs_code) == (buyer_email, hs_code) for o in await standing_orders.list_all()):
        raise ContractError("this buyer already has a standing order for this product; end it first")
    if any(c.status in ("draft", "sent") and c.contract_id != but and (c.buyer_email, c.hs_code) == (buyer_email, hs_code)
           for c in await list_all()):
        raise ContractError("an agreement for this buyer and product is already being prepared; withdraw it first")


async def _render(c: Contract, deal: Any) -> str:
    import os

    from shared.documents.facts import deal_facts
    from shared.documents.render import environment, render_document
    f = await deal_facts(deal.deal_id, deal)
    law = (os.getenv("PORTLESS_CONTRACT_LAW") or "").strip()
    return render_document(environment(), "yearly_agreement.html.j2", {
        "c": c, "deal_id": deal.deal_id, "buyer": f["buyer"], "product": f["product"], "quality_spec": getattr(f["po"], "quality_spec", None) or "",
        "port_of_destination": f["port_of_destination"], "index_label": index_label(c, c.hs_code) if c.rule == "indexed" else None,
        "governing_law": law, "answer_days": ANSWER_DAYS,
    }, exporter_fields=("name", "address"), required={
        "governing law and dispute forum (PORTLESS_CONTRACT_LAW)": law, "port of destination": f["port_of_destination"]})


async def create(deal_id: str, body: ContractIn, *, by: str) -> Contract:
    from services.deals.service import get_deal  # type: ignore[import]
    from shared.documents.facts import deal_facts
    from shared.orchestration.reorders import _party, _status
    deal = await get_deal(deal_id)
    if _status(deal) != "PAID":
        raise ContractError("an agreement starts from a completed (PAID) deal")
    from shared.orchestration import order_lines
    if order_lines.lines_of(deal):
        raise ContractError("a yearly agreement covers one product: use Reorder for an order of several products")
    buyer = _party(deal, "buyer")
    if buyer is None or not buyer.email:
        raise ContractError("the buyer of this deal has no e-mail address")
    today = _now().date()
    if body.start < today:
        raise ContractError("the first order date is in the past")
    email = buyer.email.lower()
    await _free(email, deal.hs_code)
    lowest = await _lowest(deal, body.quantity_mt)
    if lowest and body.base_price_usd < lowest:
        raise ContractError(f"USD {body.base_price_usd:,.0f} per MT does not cover the costs and the lowest margin (needs {lowest:,.0f})")
    base: float | None = None
    values: list[IndexValue] = []
    if body.rule == "indexed":
        base = await _mandi_now(deal.hs_code, today) if body.index == "mandi" else body.index_value
        if base is None:
            raise ContractError(f"we have fewer than {MIN_POINTS} wholesale prices of the last {INDEX_DAYS} days for this product; "
                                "use a fixed price or a named index")
        if body.index == "named":
            values = [IndexValue(value=base, on=today, by=by)]
    facts = await deal_facts(deal_id, deal)
    c = Contract(**body.model_dump(), contract_id=f"YA-{uuid4().hex[:8].upper()}", deal_id=deal_id, buyer=buyer.legal_name,
                 buyer_email=email, hs_code=deal.hs_code, market=deal.market, incoterm=facts["incoterm"], index_base=base,
                 index_values=values, created_by=by, created_at=_now())
    html = await _render(c, deal)
    c.document_hash = hashlib.sha256(html.encode()).hexdigest()
    await _insert(c, html)
    return c


async def send(contract_id: str) -> dict[str, Any]:
    """Staff have read it: the buyer gets it by e-mail and on its private page."""
    from services.deals.service import get_deal  # type: ignore[import]
    from services.portal import links, post, whatsapp  # type: ignore[import]
    from services.trade_min.relationships import blocked_contacts  # type: ignore[import]
    from shared import company_profile
    from shared.orchestration import kill_switch
    from shared.product_label import product_title
    await kill_switch.assert_running("Sending a yearly agreement")
    c = await get(contract_id)
    if c.status not in ("draft", "sent"):
        raise ContractError(f"this agreement is {c.status}")
    if await _missing(contract_id):
        raise ContractError("the agreement still misses facts; see the notes at its top, set them and make a new one")
    if {c.buyer_email, c.buyer_email.rpartition("@")[2]} & await blocked_contacts():
        raise ContractError("the buyer asked not to be contacted")
    deal = await get_deal(c.deal_id)
    if await links.recipient(deal, links.BUYER) != c.buyer_email:
        raise ContractError("the buyer's address changed since the agreement was made; make a new one")
    if await links.link(deal, links.BUYER) is None:
        raise ContractError("the buyer accepts it on its private page, which needs PORTLESS_PUBLIC_BASE_URL")
    product = product_title(c.hs_code)
    body = (f"Hello,\n\nthank you for your order of {product}. As agreed, here is our proposal for regular deliveries: "
            f"{c.quantity_mt:g} MT each, from {c.start:%d %b %Y} to {c.end:%d %b %Y}, at USD {c.base_price_usd:,.2f} per MT {c.incoterm}"
            + (" to start with; the agreement says how the price follows the market." if c.rule == "indexed" else ", a fixed price.")
            + f"\n\nPlease read the agreement on your page below and accept it there within {ANSWER_DAYS} days. Before each delivery "
              "you still get an invoice to accept, so nothing ships without your yes." + company_profile.signature())
    sent = await post.send(c.deal_id, links.BUYER, c.buyer_email, f"Yearly agreement {c.contract_id}: {product}", body,
                           kind="yearly_agreement", email_id=c.contract_id.replace("-", ""), news=whatsapp.NEWS["yearly_agreement"])
    await whatsapp.tell(c.deal_id, links.BUYER, "yearly_agreement", c.buyer_email)
    await _change(contract_id, {"status": "sent", "sent_at": _now().isoformat()})
    return {"sent": sent, "to": c.buyer_email}


async def _missing(contract_id: str) -> bool:
    """The document says at its top which facts are missing."""
    return '<div class="draft">' in await document(contract_id)


def can_accept(c: Contract, now: datetime | None = None) -> bool:
    now = now or _now()
    return (c.status == "sent" and c.sent_at is not None and now - _aware(c.sent_at) <= timedelta(days=ANSWER_DAYS)
            and c.end > now.date())


async def accept(contract_id: str, *, by: str) -> Contract:
    """The buyer accepted exactly this document. One acceptance, one standing order."""
    from shared import telegram
    from shared.orchestration import standing_orders
    c = await get(contract_id)
    if not can_accept(c) or not await _change(
            contract_id, {"status": "accepted", "accepted_at": _now().isoformat(), "accepted_by": by}, only_status="sent"):
        raise ContractError("this agreement is no longer open")
    problem, order_id = None, None
    try:
        first = c.start
        while first < _now().date():
            first = standing_orders.step(first, c.every, c.interval, c.start.day)
        order = await standing_orders.create(c.deal_id, standing_orders.StandingOrderIn(
            quantity_mt=c.quantity_mt, every=c.every, interval=c.interval, next_date=first, end_date=c.end),
            by=c.created_by, contract_id=contract_id, day=c.start.day)
        order_id = order.order_id
    except Exception as exc:  # noqa: BLE001 - the acceptance stands; a person starts the deliveries
        logger.error("Contracts: %s accepted, no standing order: %s", contract_id, exc)
        problem = f"Accepted, but the deliveries were not started: {exc}"[:300]
    await _change(contract_id, {"order_id": order_id, "problem": problem})
    await telegram.send_message(f"PortLess · {c.buyer} accepted the yearly agreement {contract_id}: {c.quantity_mt:g} MT each, "
                                f"until {c.end:%d %b %Y}." + (f"\n{problem}" if problem else ""))
    return await get(contract_id)


async def end(contract_id: str) -> Contract:
    """Withdraw it before it is accepted, or end it: deliveries already ordered go on."""
    from shared.orchestration import standing_orders
    c = await get(contract_id)
    if c.status in ("ended", "withdrawn"):
        raise ContractError(f"this agreement is {c.status}")
    if c.order_id:
        order = await standing_orders.get(c.order_id)
        if order.status != "ended":
            await standing_orders.set_status(c.order_id, "ended")
    if not await _change(contract_id, {"status": "ended" if c.status == "accepted" else "withdrawn"}, only_status=c.status):
        raise ContractError("the agreement changed just now; please look again")
    return await get(contract_id)


async def add_index_value(contract_id: str, value: float, on: date, *, by: str) -> Contract:
    c = await get(contract_id)
    if c.index != "named" or c.status in ("ended", "withdrawn"):
        raise ContractError("this agreement takes no index values")
    if value <= 0 or on > _now().date():
        raise ContractError("the value must be above zero and not from the future")
    last = _latest(c)
    if last and not 0.5 <= value / last.value <= 2:
        raise ContractError(f"{value:g} is far from the last value ({last.value:g}); please check it")
    await _change(contract_id, {}, push=IndexValue(value=value, on=on, by=by))
    return await get(contract_id)


async def describe(c: Contract) -> dict[str, Any]:
    """For the console: the agreement and the price of a delivery ordered today."""
    price, basis = await price_now(c)
    return {**c.model_dump(mode="json"), "price_now_usd": price, "price_basis": basis,
            "index_label": index_label(c, c.hs_code) if c.rule == "indexed" else None,
            "misses_facts": await _missing(c.contract_id)}


async def problems(today: date | None = None) -> list[dict[str, Any]]:
    """Accepted agreements a person has to look after (daily list)."""
    today, out = today or _now().date(), []
    for c in await list_all():
        if c.status != "accepted":
            continue
        price, basis = await price_now(c, today)
        why = c.problem or (basis if price is None else None)
        if why:
            out.append({"contract_id": c.contract_id, "deal_id": c.deal_id, "buyer": c.buyer, "why": why,
                        "money_usd": round(c.quantity_mt * c.base_price_usd, 2)})
    return out


def reset_for_tests() -> None:
    _memory.clear()
