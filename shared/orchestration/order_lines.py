"""Several products in one order (C23).

A buyer often orders a list: two rice grades, three pack sizes. The money side of the app keeps
working on one total quantity and one average price per tonne (escrow, payouts, books, margin
guard). This module holds the list behind that average and is the only place that turns the
average back into a price per product:

  price of a line = its list price × (agreed average ÷ average of the list), rounded to cents
  total           = the sum of the line amounts (so the invoice adds up to the cent)

Negotiation moves the average; every product moves by the same share. Everything that depends on
the product (export policy, certificates, market price, duty, containers, papers, inspection) is
looked up for each line. Scope: one supplier delivers the whole list, both companies are known.
"""
from __future__ import annotations

import logging
import re
from datetime import datetime, timezone
from typing import Any

from pydantic import BaseModel, Field, field_validator

logger = logging.getLogger(__name__)

MAX_LINES = 12
_EDITABLE = ("DRAFT", "MATCHING", "NEGOTIATING")


class OrderLine(BaseModel):
    line_no: int = 0
    product: str = Field(min_length=2, max_length=120)
    """The product in the buyer's words ("1121 basmati rice, 5 kg bags")."""
    hs_code: str = Field(min_length=4, max_length=12)
    quantity_mt: float = Field(gt=0, le=100_000)
    buyer_price: float = Field(gt=0, le=1_000_000)
    """USD/MT the buyer pays, as listed."""
    supplier_price: float = Field(gt=0, le=1_000_000)
    """USD/MT the supplier asks, as listed."""
    quality: str | None = Field(default=None, max_length=200)
    packing: str | None = Field(default=None, max_length=200)

    @field_validator("hs_code")
    @classmethod
    def _digits(cls, v: str) -> str:
        digits = re.sub(r"[\s.]", "", v)
        if not digits.isdigit() or not 4 <= len(digits) <= 10:
            raise ValueError("an HS code has 4 to 10 digits")
        return digits

    @field_validator("product", "quality", "packing")
    @classmethod
    def _one_line(cls, v: str | None) -> str | None:
        return " ".join(v.split()) if v else v


class OrderLinesError(ValueError):
    """The list cannot be used like this; the message is for the person who entered it."""


class _ForLine:
    """The deal as the checks of one product see it: everything the same, but this HS code."""

    def __init__(self, deal: Any, hs_code: str) -> None:
        self._deal, self.hs_code = deal, hs_code

    def __getattr__(self, name: str) -> Any:
        return getattr(self._deal, name)


# -- reading the list ---------------------------------------------------------

def lines_of(deal: Any) -> list[OrderLine]:
    """The products of the order; empty for an order of one product."""
    raw = getattr(deal, "order_lines", None)
    if not isinstance(raw, (list, tuple)) or len(raw) < 2:
        return []
    return [x if isinstance(x, OrderLine) else OrderLine.model_validate(x) for x in raw]


def codes(deal: Any) -> list[str]:
    """Every HS code of the order, each once."""
    found = [x.hs_code for x in lines_of(deal)] or [str(getattr(deal, "hs_code", "") or "")]
    return list(dict.fromkeys(found))


def views(deal: Any) -> list[Any]:
    """The deal once per HS code, for checks that look at one product."""
    many = codes(deal)
    return [deal] if len(many) < 2 else [_ForLine(deal, c) for c in many]


def average(lines: list[OrderLine], side: str) -> float:
    return sum(x.quantity_mt * getattr(x, f"{side}_price") for x in lines) / total_mt(lines)


def total_mt(lines: list[OrderLine]) -> float:
    return round(sum(x.quantity_mt for x in lines), 3)


def main_code(lines: list[OrderLine]) -> str:
    """The product with the most money in it stands for the order where only one code fits."""
    return max(lines, key=lambda x: x.quantity_mt * x.buyer_price).hs_code


def priced(lines: list[OrderLine], side: str, agreed: float | None = None) -> list[dict[str, Any]]:
    """The list at the agreed average price (None: as listed)."""
    share = float(agreed) / average(lines, side) if agreed and lines else 1.0
    out = []
    for x in lines:
        unit = round(getattr(x, f"{side}_price") * share, 2)
        out.append({"line_no": x.line_no, "product": x.product, "hs_code": x.hs_code, "quantity_mt": x.quantity_mt,
                    "unit_price": unit, "amount": round(unit * x.quantity_mt, 2), "quality": x.quality, "packing": x.packing})
    return out


def amount(rows: list[dict[str, Any]]) -> float:
    return round(sum(r["amount"] for r in rows), 2)


def at_loading(rows: list[dict[str, Any]], loading: Any) -> list[dict[str, Any]]:
    """The priced rows with the tonnes the inspector saw per product; without a record per product the
    loaded total is shared by the ordered quantities (the shipment check asks for the real ones)."""
    seen = loaded_by_line(loading)
    total, ordered = getattr(loading, "loaded_quantity_mt", None), sum(r["quantity_mt"] for r in rows)
    out = []
    for r in rows:
        qty = seen.get(r["line_no"], 0.0) if seen else r["quantity_mt"] * (float(total) / ordered if total else 1.0)
        qty = round(qty, 3)
        out.append({**r, "quantity_mt": qty, "amount": round(r["unit_price"] * qty, 2)})
    return [r for r in out if r["quantity_mt"] > 0]


def loaded_by_line(loading: Any) -> dict[int, float]:
    return {int(x["line_no"]): float(x["loaded_mt"]) for x in getattr(loading, "lines", None) or []}


def loaded_lines(deal: Any, given: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Check what staff / the inspector say was loaded per product."""
    known = {x.line_no for x in lines_of(deal)}
    if not known:
        raise OrderLinesError("this order has one product: give the loaded weight only")
    numbers = [int(x["line_no"]) for x in given]
    if set(numbers) != known or len(numbers) != len(known):
        raise OrderLinesError("give the loaded tonnes of every product in the order, 0 for one that was not loaded")
    if not any(float(x["loaded_mt"]) > 0 for x in given):
        raise OrderLinesError("nothing was loaded: then there is no loading to record")
    return [{"line_no": int(x["line_no"]), "loaded_mt": round(float(x["loaded_mt"]), 3)} for x in given]


def names(deal: Any) -> str | None:
    """"1121 basmati rice; broken rice", for texts with room for one line. None for one product."""
    rows = lines_of(deal)
    return "; ".join(dict.fromkeys(x.product for x in rows)) if rows else None


def goods(deal: Any) -> str | None:
    """Quantities, products and codes without any price: for carriers, inspectors and customs."""
    rows = lines_of(deal)
    return "; ".join(f"{x.quantity_mt:g} MT {x.product} (HS {x.hs_code})" for x in rows) if rows else None


def mail_block(rows: list[dict[str, Any]], *, title: str = "Products in this order", money: Any = None,
               per: str = "MT") -> str:
    """The list for a plain-text e-mail."""
    show = money or (lambda usd: f"USD {usd:,.2f}")
    out = [f"{title}:"]
    for i, r in enumerate(rows, 1):
        extra = ", ".join(x for x in (r.get("quality"), r.get("packing")) if x)
        out.append(f"  {i}. {r['product']}{f' ({extra})' if extra else ''} - {r['quantity_mt']:g} MT at {show(r['unit_price'])}/{per}")
    return "\n".join(out)


# -- costs --------------------------------------------------------------------

def mt_per_20(lines: list[OrderLine]) -> float | None:
    """Tonnes of this mix in one 20' box: each product takes its own share of the room."""
    from shared import catalogue
    from shared.orchestration.landed_cost import _f
    heavy = _f("CONTAINER_20_MT", 20.0)
    boxes = sum(x.quantity_mt / (catalogue.container_for(x.hs_code)[0] or heavy) for x in lines)
    return round(total_mt(lines) / boxes, 3) if boxes else None


def volume(lines: list[OrderLine]) -> float | None:
    """Cubic metres of the whole list, when the catalogue knows every product."""
    from shared import catalogue
    parts = [getattr(catalogue.line_for(x.hs_code), "m3_per_mt", None) for x in lines]
    known = [m for m in parts if m]
    return round(sum(x.quantity_mt * m for x, m in zip(lines, known)), 2) if lines and len(known) == len(lines) else None


def freight_per_mt(market: str | None, lines: list[OrderLine]) -> float:
    from shared.orchestration import landed_cost
    return round(sum(landed_cost.freight_per_mt(market, x.hs_code) * x.quantity_mt for x in lines) / total_mt(lines), 2)


async def weighted_pct(lines: list[OrderLine], pct_of: Any) -> float:
    """A percentage of the sale (export incentive) over the whole list, by the money in each line."""
    value = sum(x.quantity_mt * x.buyer_price for x in lines)
    return round(sum([await pct_of(x.hs_code) * x.quantity_mt * x.buyer_price for x in lines]) / value, 4) if value else 0.0


# -- entering the list --------------------------------------------------------

def prepare(lines: list[OrderLine]) -> list[OrderLine]:
    """Numbered and checked. Raises OrderLinesError with what to change."""
    if not lines:
        raise OrderLinesError("enter at least one product")
    if len(lines) > MAX_LINES:
        raise OrderLinesError(f"at most {MAX_LINES} products in one order")
    lines = [x.model_copy(update={"line_no": i, "quantity_mt": round(x.quantity_mt, 3)}) for i, x in enumerate(lines, 1)]
    same = [x.product.lower() + (x.packing or "").lower() for x in lines]
    if len(set(same)) != len(same):
        raise OrderLinesError("two lines name the same product and packing: put them in one line")
    from shared import catalogue
    if len({(catalogue.container_for(x.hs_code)[1] or "dry").lower() for x in lines}) > 1:
        raise OrderLinesError("chilled and dry goods cannot share a container: make two orders")
    if average(lines, "supplier") >= average(lines, "buyer"):
        raise OrderLinesError("the whole list costs as much as it earns: there is no margin")
    return lines


async def _in_the_way(deal: Any) -> str | None:
    """Why the list cannot change now."""
    status = str(getattr(deal.status, "value", deal.status))
    if status not in _EDITABLE:
        return f"the order is {status}: the list is fixed once the price is agreed"
    if getattr(deal, "supplier_legs", None):
        return "several suppliers share this order: a list of products works with one supplier"
    roles = {str(getattr(p.role, "value", p.role)).lower() for p in deal.parties or []}
    if not {"buyer", "supplier"} <= roles:
        return "a list of products needs a known buyer and a known supplier on the order"
    from services.hitl_approval.repository import get_repository as gates  # type: ignore[import]
    waiting = [a for a in await gates().list_by_deal(deal.deal_id) if a.status == "PENDING"]
    if any(a.action in ("SEND_NEGOTIATION_EMAIL", "CONFIRM_NEGOTIATION_AGREEMENT") for a in waiting):
        return "an e-mail or agreement with the old list waits for approval: decide that first"
    return None


async def set_lines(deal_id: str, lines: list[OrderLine]) -> Any:
    """Replace the list of an order whose price is not agreed yet. One line makes it a normal order."""
    from services.deals.repository import get_repository as deals  # type: ignore[import]
    from services.deals.service import get_deal  # type: ignore[import]
    deal = await get_deal(deal_id)
    lines = prepare(lines)
    problem = await _in_the_way(deal)
    if problem:
        raise OrderLinesError(problem)
    await _forget_accepted_checks(deal_id, {x.hs_code for x in lines} - set(codes(deal)))
    sell, buy = round(average(lines, "buyer"), 4), round(average(lines, "supplier"), 4)
    offers = [o.model_copy(update={"fob_price_usd_per_mt": buy}) if o.supplier_id == deal.winning_supplier_id else o
              for o in deal.supplier_offers]
    saved = deal.model_copy(update={
        "order_lines": lines if len(lines) > 1 else [], "hs_code": main_code(lines), "quantity_mt": total_mt(lines),
        "buyer_target_price_usd": sell, "supplier_offers": offers, "updated_at": datetime.now(timezone.utc)})
    await deals().save(saved)
    await _sync_session(saved, sell, buy)
    return await get_deal(deal_id)


async def _forget_accepted_checks(deal_id: str, new_codes: set[str]) -> None:
    """A person accepted the checks of the old products, not those of a new one."""
    if not new_codes:
        return
    from shared.orchestration import compliance
    rec = await compliance.get_record(deal_id)
    product = ("hs_", "registration_", "buyer_import_permit", "buyer_price_", "supplier_price_")
    kept = [c for c in rec.cleared_holds if not c.startswith(product)]
    if kept != rec.cleared_holds:
        rec.cleared_holds = kept
        await compliance.save_record(rec)


async def _sync_session(deal: Any, sell: float, buy: float) -> None:
    from agents.negotiation_agent.repository import get_repository as negotiations  # type: ignore[import]
    from agents.negotiation_agent.service import refresh_cost_sheet  # type: ignore[import]
    session = await negotiations().get_session_by_deal(deal.deal_id)
    if session is None:
        return
    session = session.model_copy(update={
        "product_code": deal.hs_code, "quantity_mt": deal.quantity_mt, "buyer_target_price": sell, "supplier_quote_price": buy,
        "current_bid": sell, "current_ask": buy, "updated_at": datetime.now(timezone.utc),
        # what each side itself named belonged to the old list
        "buyer_last_offer": sell if session.buyer_last_offer else None,
        "supplier_last_quote": buy if session.supplier_last_quote else None})
    await negotiations().save_session(await refresh_cost_sheet(session))


# -- a list written by the buyer or the supplier ------------------------------

_QTY = re.compile(r"(\d[\d,]*(?:\.\d+)?)\s*(?:MTs?|M/T|metric\s+ton(?:ne)?s?|ton(?:ne)?s?)\b(?!\s*of\s+CO2)", re.IGNORECASE)
_PRICE = re.compile(r"(?:(?:USD|US\$|\$)\s*(\d[\d,]*(?:\.\d+)?)|(\d[\d,]*(?:\.\d+)?)\s*(?:USD|US\$|\$))"
                    r"(?:\s*(?:/|per)\s*(?:MTs?|M/T|metric\s+ton(?:ne)?s?|ton(?:ne)?s?)\b)?", re.IGNORECASE)
_HS = re.compile(r"\(?\bHS(?:\s*code)?\s*[:#]?\s*(\d{4}(?:\.\d{2}){1,3}|\d{4,10})\)?", re.IGNORECASE)
_NOISE = re.compile(r"^\s*(?:\d{1,2}[.)]|[-*•])\s+")


def _num(text: str) -> float:
    return float(text.replace(",", ""))


def read_list(text: str) -> list[dict[str, Any]]:
    """Products out of a pasted list: one per text line with a quantity in tonnes. No model and no
    guess: what a line does not say stays empty for the person to fill in."""
    from shared import catalogue, price_reader
    out: list[dict[str, Any]] = []
    for raw in re.split(r"[\n;]+", text or "")[:200]:
        row = _NOISE.sub("", raw).strip()
        foreign = price_reader.names_foreign_currency(row)
        row = price_reader.per_mt(row, keep_unknown=True)
        price = None if foreign else _PRICE.search(row)
        rest = row.replace(price.group(0), " ") if price else row
        qty, hs = _QTY.search(rest), _HS.search(rest)
        if qty is None or re.match(r"\s*(?:grand\s+)?total\b", row, re.IGNORECASE):
            continue
        for found in (qty, hs):
            rest = rest.replace(found.group(0), " ") if found else rest
        name = re.sub(r"\b(?:at|of|for|each|price|qty|quantity|per)\b(?=[\s,:;.|@/-]*$)|[|@]", " ", rest, flags=re.IGNORECASE)
        name = re.sub(r"^(?:\s*(?:of|qty|quantity)\b)?[\s,:;.\-|]+|[\s,:;.\-|/]+$", "", re.sub(r"\s+", " ", f" {name} "))
        name = re.sub(r"\s+(?:at|for|price)$", "", name, flags=re.IGNORECASE).strip(" ,:;-")
        if len(name) < 2:
            continue
        line = None if hs else catalogue.line_for_name(name)
        out.append({"product": name[:120], "quantity_mt": _num(qty.group(1)),
                    "hs_code": hs.group(1).replace(".", "") if hs else line.hs_code if line else "",
                    "price": _num(price.group(1) or price.group(2)) if price else None})
    return out[:MAX_LINES]


def own_lines(body: str) -> str:
    """The reply without the quoted mail below it, line breaks kept (a price list needs them)."""
    from agents.negotiation_agent.guards import _new_reply_text  # type: ignore[import]
    room = len(_new_reply_text(body))
    kept: list[str] = []
    for line in body.splitlines():
        if len(" ".join(" ".join([*kept, line]).split())) > room:
            break
        kept.append(line)
    return "\n".join(kept)


def _words(text: str) -> set[str]:
    return {w for w in re.findall(r"[a-z0-9]+", text.lower()) if len(w) > 2 or w.isdigit()}


def match_reply(lines: list[OrderLine], text: str) -> dict[int, float] | None:
    """A price for every product of the list, named in a reply ("1121 basmati: USD 1,010"). None unless
    each product is found once, clearly, with one price."""
    from shared import price_reader
    if price_reader.names_foreign_currency(text):
        return None
    all_words = [_words(f"{x.product} {x.packing or ''}") for x in lines]
    common = set.intersection(*all_words)
    own = [w - common for w in all_words]
    found: dict[int, float] = {}
    for raw in re.split(r"[\n;]+", price_reader.per_mt(text, keep_unknown=True)):
        prices = list(_PRICE.finditer(raw))
        if not prices:
            continue
        said = _words(raw)
        scores = [len(w & said) for w in own]
        best = max(scores)
        if len(prices) != 1 or not best or scores.count(best) != 1:
            return None
        line = lines[scores.index(best)]
        if line.line_no in found:
            return None
        found[line.line_no] = _num(prices[0].group(1) or prices[0].group(2))
    return found if len(found) == len(lines) else None


async def take_reply(deal_id: str, side: str, text: str) -> float | None:
    """Every product priced in a buyer's / supplier's reply: the list takes the new prices and the
    negotiation goes on with their average. None: a person reads it."""
    from services.deals.repository import get_repository as deals  # type: ignore[import]
    deal = await deals().get(deal_id)
    lines = lines_of(deal) if deal is not None else []
    prices = match_reply(lines, text) if lines else None
    if deal is None or not prices:
        return None
    if any(not 0.5 <= prices[x.line_no] / getattr(x, f"{side}_price") <= 2 for x in lines):
        return None  # a figure this far off is a misreading
    new = [x.model_copy(update={f"{side}_price": prices[x.line_no]}) for x in lines]
    await deals().save(deal.model_copy(update={"order_lines": new, "updated_at": datetime.now(timezone.utc)}))
    return round(average(new, side), 4)


# -- what the order page shows ------------------------------------------------

async def view(deal: Any) -> dict[str, Any]:
    """The list with margin per product at today's prices (agreed ones once there is a PI / PO)."""
    lines = lines_of(deal)
    problem = await _in_the_way(deal)
    out: dict[str, Any] = {"deal_id": deal.deal_id, "lines": [], "can_edit": problem is None, "why_not": problem}
    if not lines:
        return out
    from services.dealmaker.repository import get_repository as papers  # type: ignore[import]
    from shared.orchestration import compliance
    pi, po = await papers().get_pi_by_deal(deal.deal_id), await papers().get_po_by_deal(deal.deal_id)
    sell = (pi.order_lines if pi is not None else None) or priced(lines, "buyer")
    buy = (po.order_lines if po is not None else None) or priced(lines, "supplier")
    loaded = loaded_by_line((await compliance.get_record(deal.deal_id)).loading)
    fixed, pct = await _costs(deal.deal_id)
    rows = []
    for x, s, b in zip(lines, sell, buy):
        margin = s["unit_price"] * (1 - pct / 100.0) - b["unit_price"] - fixed
        rows.append({**x.model_dump(), "sell": s["unit_price"], "buy": b["unit_price"], "amount": s["amount"],
                     "cost": b["amount"], "margin_usd": round(margin * x.quantity_mt, 2),
                     "margin_pct": round(margin / s["unit_price"] * 100, 1), "loses_money": margin < 0,
                     "loaded_mt": loaded.get(x.line_no)})
    out.update(lines=rows, quantity_mt=total_mt(lines), total_sell=amount(sell), total_buy=amount(buy),
               average_sell=round(amount(sell) / total_mt(lines), 2), average_buy=round(amount(buy) / total_mt(lines), 2),
               costs_known=bool(fixed), invoiced=pi is not None)
    return out


async def _costs(deal_id: str) -> tuple[float, float]:
    """PortLess's own costs: (USD per MT, % of the price)."""
    from agents.negotiation_agent.repository import get_repository as negotiations  # type: ignore[import]
    session = await negotiations().get_session_by_deal(deal_id)
    sheet = (session.cost_sheet if session else None) or {}
    return float(sheet.get("fixed_usd_per_mt") or 0.0), float(sheet.get("pct_of_price") or 0.0)
