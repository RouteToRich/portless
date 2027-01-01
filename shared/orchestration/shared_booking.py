"""Orders that go the same way in the same week, booked together (C31).

A forwarder gives a better price for six containers than for two, and one booking is one piece of work.
Every order keeps its **own full containers, bill of lading, papers and costs**: nothing of two buyers
ever shares a container (that needs legal advice first and is not built).

1. **Find** (``together``): orders with the same port of loading, destination port and kind of container
   whose ship is wanted within ``SHARED_BOOKING_DAYS`` (7; 0 switches it off). An order counts from the day
   its final inspection is booked until its freight is booked. Left out: an order with a forwarder or ship
   space already, one from several suppliers, and one where the buyer books the ship (FOB and the like).
2. **Ask** (``sweep``, deal watcher): each forwarder of the lane gets one e-mail, subject
   ``[FRTS:SHIP-…]``, for the boxes of all these orders. Nobody has to press anything; it costs nothing.
3. **Compare** (``view``): the joint price per order next to the best price that order has alone. A saving
   is shown only when every order has a price of its own to compare with.
4. **Take it** (``choose``, staff): every order is given to that forwarder at its own share, with one e-mail
   and the page of each order, where the booking is entered as usual. Nothing is taken when one of the
   orders cannot go: the joint price holds only for all of them.

When an order leaves the group before anything was chosen the request ends and the rest is asked again;
when it falls out afterwards (failed inspection, cancelled) the daily list says so, because the price of
the others may change. Stored in Mongo ``shared_bookings``.
"""
from __future__ import annotations

import logging
import os
import re
import uuid
from datetime import date, datetime, timedelta, timezone
from typing import Any

from shared.orchestration import freight_procurement as fp

logger = logging.getLogger(__name__)

TOKEN = re.compile(r"\[FRTS:(SHIP-[A-F0-9]{8})\]", re.IGNORECASE)
_BUYER_BOOKS = frozenset({"EXW", "FCA", "FAS", "FOB"})
_OUT = frozenset({"QC_FAILED", "DISPUTE", "CANCELLED", "REFUNDED"})
_GONE = frozenset({"IN_TRANSIT", "CLEARED", "PAID"})
_memory: dict[str, dict[str, Any]] = {}


def window_days() -> int:
    try:
        return max(0, int(os.getenv("SHARED_BOOKING_DAYS", "7") or 0))
    except ValueError:
        return 7


def parse_token(subject: str | None) -> str | None:
    m = TOKEN.search(subject or "")
    return m.group(1).upper() if m else None


# -- store ------------------------------------------------------------------------

def _collection() -> Any:
    from shared.mongo import collection
    return collection("shared_bookings")


async def _save(row: dict[str, Any]) -> None:
    col = _collection()
    if col is None:
        _memory[row["group_id"]] = row
    else:
        await col.replace_one({"group_id": row["group_id"]}, dict(row), upsert=True)


async def _all(*states: str) -> list[dict[str, Any]]:
    col = _collection()
    if col is None:
        rows = [dict(r) for r in _memory.values() if r["status"] in states]
    else:
        rows = [d async for d in col.find({"status": {"$in": list(states)}}, {"_id": 0})]
    return sorted(rows, key=lambda r: r["asked_at"])


async def _get(group_id: str) -> dict[str, Any]:
    col = _collection()
    row = dict(_memory.get(group_id) or {}) if col is None else await col.find_one({"group_id": group_id}, {"_id": 0})
    if not row:
        raise LookupError(f"{group_id} is not a shared booking")
    return row


# -- find ---------------------------------------------------------------------------

def _status(deal: Any) -> str:
    return str(getattr(deal.status, "value", deal.status))


async def candidate(deal: Any, today: date) -> dict[str, Any] | None:
    """What this order needs of a ship, or None when it cannot share a booking (yet)."""
    from services.shield_link import space  # type: ignore[import]
    from services.shield_link.repository import get_repository as orders  # type: ignore[import]
    from shared import catalogue
    from shared.orchestration import landed_cost, supplier_legs, trade_brief
    if _status(deal) not in ("SUPPLIER_DISPATCH_READY", "QC_PASSED") or supplier_legs.is_multi(deal):
        return None
    if (getattr(deal, "freight_rfq", None) or {}).get("chosen"):
        return None
    wanted = today if _status(deal) == "QC_PASSED" else await space.expected(deal)
    if wanted is None:
        return None
    if any(o.order_type in ("FREIGHT", "SPACE") and o.status not in ("FAILED", "CANCELLED") for o in await orders().list_by_deal(deal.deal_id)):
        return None
    b = await trade_brief.brief(deal.deal_id)
    if not b.get("port_of_loading") or not b.get("port_of_destination") or landed_cost.term(b.get("incoterm") or "CIF") in _BUYER_BOOKS:
        return None
    kind = (catalogue.container_for(deal.hs_code)[1] or "dry").lower()
    return {"deal_id": deal.deal_id, "market": str(deal.market or "").upper(), "from": wanted.isoformat(), "kind": kind,
            "boxes": fp._plan(deal), "product": b.get("product") or f"HS {deal.hs_code}", "quantity_mt": deal.quantity_mt,
            "pol": b["port_of_loading"], "pod": b["port_of_destination"]}


def _port(name: str) -> str:
    from shared.orchestration.trade_brief import unlocode
    return unlocode(name) or " ".join(name.split(",")[0].lower().split())


def together(rows: list[dict[str, Any]], days: int) -> list[list[dict[str, Any]]]:
    """Pure: groups of two or more with one route, one kind of container and ships wanted within ``days``."""
    lanes: dict[tuple[str, str, str], list[dict[str, Any]]] = {}
    for r in sorted(rows, key=lambda r: (r["from"], r["deal_id"])):
        lanes.setdefault((_port(r["pol"]), _port(r["pod"]), r["kind"]), []).append(r)
    out = []
    for lane in lanes.values():
        group: list[dict[str, Any]] = []
        for r in lane:
            if group and date.fromisoformat(r["from"]) - date.fromisoformat(group[0]["from"]) > timedelta(days=days):
                out.append(group)
                group = []
            group.append(r)
        out.append(group)
    return [g for g in out if len(g) > 1]


async def _deals() -> dict[str, Any]:
    from services.deals.repository import get_repository  # type: ignore[import]
    return {d.deal_id: d for d in await get_repository().list_active(limit=5000)}


async def _candidates(deals: dict[str, Any], today: date) -> list[dict[str, Any]]:
    from shared.reading import side_by_side
    return [c for c in await side_by_side(lambda d: candidate(d, today), list(deals.values())) if c]


# -- ask ------------------------------------------------------------------------------

_BOXES = {"20GP": "20'", "40GP": "40'", "40HC": "40' high cube", "20RF": "20' refrigerated", "40RF": "40' refrigerated"}


def _say(boxes: dict[str, int]) -> str:
    return ", ".join(f"{n} x {_BOXES.get(c, c)}" for c, n in boxes.items())


def _sum(orders: list[dict[str, Any]]) -> dict[str, int]:
    out: dict[str, int] = {}
    for o in orders:
        for code, n in o["boxes"].items():
            out[code] = out.get(code, 0) + n
    return out


async def _mail(to: str, subject: str, body: str, email_id: str) -> bool:
    from services.email_gateway.schemas import SendEmailRequest  # type: ignore[import]
    from services.email_gateway.sender import send_email  # type: ignore[import]
    res = await send_email(SendEmailRequest(to_address=to, subject=subject, body=body, email_id=email_id))
    return str(getattr(res.outcome, "value", res.outcome)) == "sent"


async def _ask(orders: list[dict[str, Any]], now: datetime) -> dict[str, Any] | None:
    from shared import company_profile
    fwd = (await fp.forwarders(orders[0]["market"]))[: int(os.getenv("FREIGHT_RFQ_MAX_FORWARDERS", "5") or 5)]
    if not fwd:
        return None
    gid = f"SHIP-{uuid.uuid4().hex[:8].upper()}"
    last = max(o["from"] for o in orders)
    cold = " refrigerated" if orders[0]["kind"] == "reefer" else ""
    lines = [f"Please quote ocean freight for {len(orders)} orders that we would like to ship in one booking, {orders[0]['pol']} to {orders[0]['pod']}:", ""]
    lines += [f"- {_say(o['boxes'])} with {o['product']} ({o['quantity_mt']:g} MT), ready to load from {o['from']}" for o in orders]
    lines += ["", f"In total {_say(_sum(orders))}{cold} containers on one ship that leaves on or after {last}. Every order travels in its "
              "own full containers and needs its own bill of lading.",
              "Please state: rate per container (all-in, USD) for this total, free days at destination, transit time, the next "
              "sailings, and how long the rate is valid.", "", company_profile.signature()]
    row: dict[str, Any] = {"group_id": gid, "status": "asked", "asked_at": now.isoformat(), "orders": orders, "requests": [], "quotes": [],
                           "pol": orders[0]["pol"], "pod": orders[0]["pod"], "market": orders[0]["market"], "leaves_from": last}
    await _save(row)   # written first: a crash while sending never asks twice
    for f in fwd:
        try:
            sent = await _mail(f["email"], f"Freight quote request: {len(orders)} orders in one booking [FRTS:{gid}]", "\n".join(lines),
                               f"FRTS{gid[-8:]}{f['forwarder_id'][-6:]}")
        except Exception as exc:  # noqa: BLE001 - the other forwarders are still asked
            logger.warning("SharedBooking: request to %s not sent: %s", f["forwarder_id"], exc)
            sent = False
        row["requests"].append({"forwarder_id": f["forwarder_id"], "name": f["name"], "email": f["email"], "delivered": sent})
    async with _locked():
        row["quotes"] = (await _get(gid))["quotes"]
        await _save(row)
    return row


def _locked() -> Any:
    from shared import leader_lock
    return leader_lock.one_at_a_time("shared-booking")


async def sweep(now: datetime | None = None) -> dict[str, Any] | None:
    """Deal watcher: end requests whose orders changed, then ask for every new group."""
    if not fp.enabled() or not window_days():
        return None
    now = now or datetime.now(timezone.utc)
    groups = together(await _candidates(await _deals(), now.date()), window_days())
    want = {tuple(sorted(o["deal_id"] for o in g)): g for g in groups}
    out: dict[str, Any] = {"asked": [], "ended": []}
    async with _locked():
        for row in await _all("asked"):
            key = tuple(sorted(o["deal_id"] for o in row["orders"]))
            if key in want:
                del want[key]      # asked already
            else:
                await _save({**row, "status": "ended", "why": "the orders that can ship together changed"})
                out["ended"].append(row["group_id"])
    for g in want.values():
        row = await _ask(g, now)
        if row:
            out["asked"].append(row["group_id"])
    return out if out["asked"] or out["ended"] else None


# -- read the answers -------------------------------------------------------------------

def shares(quote: dict[str, Any], orders: list[dict[str, Any]]) -> dict[str, float] | None:
    """Pure: what each order pays. A total for everything is split by container size (a 40' counts as two 20')."""
    if quote.get("lump_sum_usd"):
        size = {o["deal_id"]: sum(n * (1 if c.startswith("20") else 2) for c, n in o["boxes"].items()) for o in orders}
        whole, out = sum(size.values()), {}
        for o in orders[:-1]:
            out[o["deal_id"]] = round(quote["lump_sum_usd"] * size[o["deal_id"]] / whole, 2)
        out[orders[-1]["deal_id"]] = round(quote["lump_sum_usd"] - sum(out.values()), 2)
        return out
    out = {o["deal_id"]: fp.total_usd(quote, o["boxes"]) for o in orders}
    return None if any(v is None for v in out.values()) else out  # type: ignore[return-value]


async def handle_reply(group_id: str, from_address: str, body: str | None) -> dict[str, Any]:
    async with _locked():
        row = await _get(group_id)
        domain = (from_address or "").strip().lower().split("@")[-1]
        asked = next((r for r in row["requests"] if r["email"] == (from_address or "").strip().lower()), None) \
            or next((r for r in row["requests"] if r["email"].split("@")[-1] == domain), None)
        if asked is None:
            return {"handled": False, "reason": "sender was not asked for this shared booking"}
        if row["status"] != "asked":
            return {"handled": False, "reason": f"this shared booking is {row['status']}"}
        quote = fp.parse_quote(body)
        per_order = shares(quote, row["orders"]) if quote else None
        if quote is None or per_order is None:
            return {"handled": False, "reason": "no rate for all the containers in the reply"}
        quote.update(forwarder_id=asked["forwarder_id"], forwarder=asked["name"], email=asked["email"], per_order=per_order,
                     total_usd=round(sum(per_order.values()), 2), received_at=datetime.now(timezone.utc).isoformat())
        row["quotes"] = [q for q in row["quotes"] if q["forwarder_id"] != asked["forwarder_id"]] + [quote]
        await _save(row)
    return {"handled": True, "quote": quote}


# -- compare -----------------------------------------------------------------------------

def _valid(quote: dict[str, Any], today: date) -> bool:
    return not quote.get("valid_until") or date.fromisoformat(quote["valid_until"]) >= today


def compare(row: dict[str, Any], deals: dict[str, Any], today: date) -> dict[str, Any]:
    """Pure: the joint offers, cheapest first, next to what the same orders cost alone."""
    alone: dict[str, float | None] = {}
    for o in row["orders"]:
        rfq = getattr(deals.get(o["deal_id"]), "freight_rfq", None) or {}
        top = fp.best(rfq, ready=today)
        alone[o["deal_id"]] = top["total_usd"] if top else None
    apart = None if any(v is None for v in alone.values()) else round(sum(v for v in alone.values() if v), 2)
    offers = sorted(({"forwarder_id": q["forwarder_id"], "forwarder": q["forwarder"], "total_usd": q["total_usd"], "per_order": q["per_order"],
                      "valid_until": q.get("valid_until"), "transit_days": q.get("transit_days"), "free_days": q.get("free_days"),
                      "sailing": q.get("sailing"), "valid": _valid(q, today),
                      "saving_usd": round(apart - q["total_usd"], 2) if apart is not None else None} for q in row["quotes"]),
                    key=lambda q: (not q["valid"], q["total_usd"]))
    return {"group_id": row["group_id"], "status": row["status"], "pol": row["pol"], "pod": row["pod"], "leaves_from": row["leaves_from"],
            "orders": [{**o, "alone_usd": alone[o["deal_id"]]} for o in row["orders"]], "asked": [r["name"] for r in row["requests"]],
            "delivered": sum(1 for r in row["requests"] if r["delivered"]), "alone_usd": apart, "offers": offers,
            "chosen": row.get("chosen"), "fell_out": _fell_out(row, deals)}


def _fell_out(row: dict[str, Any], deals: dict[str, Any]) -> list[str]:
    """Orders of a taken offer that do not travel now, while another one is still to be booked."""
    if row["status"] != "chosen":
        return []
    state = {o["deal_id"]: _status(deals[o["deal_id"]]) if o["deal_id"] in deals else "CANCELLED" for o in row["orders"]}
    gone = [d for d, s in state.items() if s in _OUT]
    return gone if any(s not in _OUT | _GONE for s in state.values()) else []


async def view(now: datetime | None = None) -> list[dict[str, Any]]:
    """Requests that wait for an answer or a decision, newest first, then taken ones that are not at sea yet."""
    now = now or datetime.now(timezone.utc)
    rows = await _all("asked", "chosen")
    if not rows:
        return []
    deals = await _deals()
    rows = sorted(sorted(rows, key=lambda r: r["asked_at"], reverse=True), key=lambda r: r["status"] != "asked")
    return [compare(r, deals, now.date()) for r in rows
            if r["status"] == "asked" or any(_status(deals[o["deal_id"]]) not in _GONE for o in r["orders"] if o["deal_id"] in deals)]


# -- take it --------------------------------------------------------------------------------

async def choose(group_id: str, forwarder_id: str, *, by: str) -> dict[str, Any]:
    """Give all orders of the group to one forwarder at its joint price, or none of them."""
    from services.portal import links  # type: ignore[import]
    from shared import company_profile
    from shared.orchestration import compliance, kill_switch
    await kill_switch.assert_running("Choosing a forwarder")
    today = datetime.now(timezone.utc).date()
    async with _locked():
        row = await _get(group_id)
        if row["status"] == "chosen" and row["chosen"]["forwarder_id"] == forwarder_id:
            return row["chosen"]
        if row["status"] == "chosen":
            raise ValueError(f"these orders were given to {row['chosen']['forwarder']} already")
        if row["status"] != "asked":
            raise ValueError(f"this shared booking is {row['status']}: its orders changed")
        quote = next((q for q in row["quotes"] if q["forwarder_id"] == forwarder_id), None)
        if quote is None:
            raise LookupError("this forwarder has given no price for these orders together")
        if not _valid(quote, today):
            raise ValueError(f"the price was valid until {quote['valid_until']}; ask for a new one")
        deals, ready = await _deals(), []
        for o in row["orders"]:
            now_is = await candidate(deals[o["deal_id"]], today) if o["deal_id"] in deals else None
            if now_is is None or (now_is["boxes"], _port(now_is["pol"]), _port(now_is["pod"])) != (o["boxes"], _port(o["pol"]), _port(o["pod"])):
                raise ValueError(f"order {o['deal_id']} changed since the price was asked: the orders are compared again within the hour")
            blocks = await compliance.open_blocks(o["deal_id"])
            if blocks == ["loading_not_verified"]:
                raise ValueError(f"order {o['deal_id']} passed its inspection but is not loaded yet: take the price once its container and "
                                 "seal numbers are recorded")
            if blocks:
                raise ValueError(f"compliance holds order {o['deal_id']}: {', '.join(blocks)}")
            ready.append(now_is)
        leaves = max(o["from"] for o in ready)
        chosen = {"forwarder_id": forwarder_id, "forwarder": quote["forwarder"], "email": quote["email"], "total_usd": quote["total_usd"],
                  "by": by, "at": datetime.now(timezone.utc).isoformat()}
        lines = [f"Thank you for your quote of USD {quote['total_usd']:,.0f} for {len(ready)} orders together. We take it: please put them in one "
                 f"booking on a ship that leaves on or after {leaves}.",
                 "Every order keeps its own full containers and its own bill of lading. Goods are loaded only after their inspection passes, so "
                 "please tell us until when containers can be cancelled and what that costs.",
                 "Please enter the same booking number on the page of each order:", ""]
        for o in ready:
            lines.append(f"- {o['deal_id']}: {_say(o['boxes'])}, {o['product']}, USD {quote['per_order'][o['deal_id']]:,.0f}")
            page = await links.url(o["deal_id"], f"{links.FREIGHT}-{forwarder_id}", quote["email"])
            if page:
                lines.append(f"  {page}")
        for o in ready:   # the order's own page and its booking read these
            rfq = dict(deals[o["deal_id"]].freight_rfq or {})
            mine = {**{k: quote.get(k) for k in ("rates", "free_days", "transit_days", "valid_until", "sailing")}, "lump_sum_usd": None,
                    "forwarder_id": forwarder_id, "forwarder": quote["forwarder"], "email": quote["email"], "shared": group_id,
                    "total_usd": quote["per_order"][o["deal_id"]], "received_at": quote["received_at"]}
            asked = next(r for r in row["requests"] if r["forwarder_id"] == forwarder_id)
            rfq.update(
                boxes=o["boxes"], chosen={**chosen, "total_usd": mine["total_usd"], "shared": group_id},
                requests=rfq.get("requests") if any(r["forwarder_id"] == forwarder_id for r in rfq.get("requests") or [])
                else [*(rfq.get("requests") or []), {**asked, "sent_at": row["asked_at"]}],
                quotes=[q for q in rfq.get("quotes") or [] if q["forwarder_id"] != forwarder_id] + [mine])
            await fp._save(o["deal_id"], rfq)
        row.update(status="chosen", chosen=chosen)
        await _save(row)
    delivered = await _mail(quote["email"], f"Please book: {len(row['orders'])} orders in one booking [FRTS:{group_id}]",
                            "\n".join([*lines, "", company_profile.signature()]), f"FRTSB{group_id[-8:]}")
    return {**chosen, "delivered": delivered}


def reset_for_tests() -> None:
    _memory.clear()
