"""Standing orders: a buyer who takes the same goods every month (or every few weeks).

Made from a completed deal. On each due day PortLess opens the next deal by itself with the same
buyer, supplier, product and quantity, asks the supplier for a fresh quote and prepares the price
e-mail to the buyer (``reorder_agent.offer_repeat``). The price is the one agreed for the standing
order, or last time's moved by the supplier's change; never under the margin floor. If the agreed
price no longer covers the costs, no order goes out and the operator is told.

A standing order can carry limits (``deal_limits.py``): each new deal starts with them, so its steps
run without a click while they hold. Every usual check still runs on every order.

One order per due day whatever happens: the date is moved on in one atomic step before anything is
opened. The next one waits while the order before has no answer from the buyer.
"""
from __future__ import annotations

import calendar
import logging
from datetime import date, datetime, timedelta, timezone
from typing import Any, Literal
from uuid import uuid4

from pydantic import BaseModel, Field

from shared.orchestration.deal_limits import LimitsInput

logger = logging.getLogger(__name__)

_COLLECTION = "standing_orders"
_UNANSWERED = ("DRAFT", "MATCHING")
_CUT_OFF = timedelta(hours=1)
_memory: dict[str, dict[str, Any]] = {}


class StandingOrderIn(BaseModel):
    quantity_mt: float = Field(gt=0)
    every: Literal["week", "month"] = "month"
    interval: int = Field(default=1, ge=1, le=12)
    next_date: date
    """The day PortLess opens the next order."""
    end_date: date | None = None
    max_orders: int | None = Field(default=None, ge=1, le=120)
    buyer_price_usd: float | None = Field(default=None, gt=0)
    """Agreed CIF price per MT; empty: last price moved by the supplier's change."""
    limits: LimitsInput | None = None


class StandingRun(BaseModel):
    due: date
    at: datetime
    deal_id: str | None = None
    problem: str | None = None


class StandingOrder(StandingOrderIn):
    order_id: str
    source_deal_id: str
    buyer: str
    buyer_email: str
    supplier: str | None = None
    hs_code: str
    market: str
    day: int
    """Day of the month it was started on, so 31 January is followed by 28 February and 31 March."""
    contract_id: str | None = None
    """The yearly agreement whose price rule sets each price (contracts.py)."""
    status: Literal["active", "paused", "ended"] = "active"
    opened: int = 0
    running_since: datetime | None = None
    runs: list[StandingRun] = Field(default_factory=list)
    created_by: str
    created_at: datetime
    updated_at: datetime


class StandingOrderError(ValueError):
    """The request does not fit; the text says why."""


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _aware(dt: datetime) -> datetime:
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def step(d: date, every: str, interval: int, day: int) -> date:
    if every == "week":
        return d + timedelta(weeks=interval)
    months = d.year * 12 + d.month - 1 + interval
    year, month = divmod(months, 12)
    return date(year, month + 1, min(day, calendar.monthrange(year, month + 1)[1]))


def next_after(order: StandingOrder, today: date) -> date:
    """The first due day after today: days missed while paused are not caught up in one go."""
    d = order.next_date
    while True:
        d = step(d, order.every, order.interval, order.day)
        if d > today:
            return d


# -- store -------------------------------------------------------------------

def _collection() -> Any | None:
    from shared.config import settings
    if not settings.mongo_uri:
        return None
    from shared.mongo import get_client
    client: Any = get_client(settings.mongo_uri)
    return client[settings.mongo_db_name][_COLLECTION]


async def _insert(o: StandingOrder) -> None:
    doc = o.model_dump(mode="json")
    col = _collection()
    if col is None:
        _memory[o.order_id] = doc
    else:
        await col.insert_one({"_id": o.order_id, **doc})


async def _change(order_id: str, fields: dict[str, Any], *, only_if: dict[str, Any] | None = None,
                  push: StandingRun | None = None) -> bool:
    """Set fields in one step, only while ``only_if`` still holds."""
    fields = {**fields, "updated_at": _now().isoformat()}
    col = _collection()
    if col is None:
        doc = _memory.get(order_id)
        if doc is None or any(doc.get(k) != v for k, v in (only_if or {}).items()):
            return False
        doc.update(fields)
        if push:
            doc["runs"] = (doc["runs"] + [push.model_dump(mode="json")])[-24:]
        return True
    change: dict[str, Any] = {"$set": fields}
    if push:
        change["$push"] = {"runs": {"$each": [push.model_dump(mode="json")], "$slice": -24}}
    return (await col.update_one({"_id": order_id, **(only_if or {})}, change)).matched_count > 0


async def list_all(status: str | None = None) -> list[StandingOrder]:
    col = _collection()
    docs = list(_memory.values()) if col is None else [d async for d in col.find({})]
    rows = [StandingOrder.model_validate({k: v for k, v in d.items() if k != "_id"}) for d in docs]
    return sorted((r for r in rows if status is None or r.status == status), key=lambda r: (r.status, r.next_date))


async def get(order_id: str) -> StandingOrder:
    row = next((r for r in await list_all() if r.order_id == order_id), None)
    if row is None:
        raise KeyError(order_id)
    return row


# -- make / change -----------------------------------------------------------

async def create(deal_id: str, body: StandingOrderIn, *, by: str, contract_id: str | None = None,
                 day: int | None = None) -> StandingOrder:
    from services.deals.service import get_deal  # type: ignore[import]
    from shared.orchestration import deal_limits
    from shared.orchestration.reorders import _party, _status
    deal = await get_deal(deal_id)
    if _status(deal) != "PAID":
        raise StandingOrderError("a standing order starts from a completed (PAID) deal")
    from shared.orchestration import order_lines
    if order_lines.lines_of(deal):
        raise StandingOrderError("a standing order repeats one product: use Reorder for an order of several products")
    buyer, supplier = _party(deal, "buyer"), _party(deal, "supplier")
    if buyer is None or not buyer.email:
        raise StandingOrderError("the buyer of this deal has no e-mail address")
    if body.next_date < _now().date():
        raise StandingOrderError("the next order date is in the past")
    if body.end_date and body.end_date < body.next_date:
        raise StandingOrderError("the end date is before the next order")
    if body.limits:
        try:
            deal_limits.build(body.limits, by=by, deal=deal)
        except ValueError as exc:
            raise StandingOrderError(str(exc)) from exc
    for o in await list_all():
        if o.status != "ended" and (o.buyer_email, o.hs_code) == (buyer.email.lower(), deal.hs_code):
            raise StandingOrderError(f"{o.buyer} already has a standing order for this product")
    order = StandingOrder(
        **body.model_dump(), order_id=f"SO-{uuid4().hex[:8].upper()}", source_deal_id=deal_id, buyer=buyer.legal_name,
        buyer_email=buyer.email.lower(), supplier=getattr(supplier, "legal_name", None), hs_code=deal.hs_code,
        market=deal.market, day=day or body.next_date.day, contract_id=contract_id, created_by=by, created_at=_now(), updated_at=_now())
    await _insert(order)
    return order


async def set_status(order_id: str, status: Literal["active", "paused", "ended"]) -> StandingOrder:
    order = await get(order_id)
    if order.status == "ended":
        raise StandingOrderError("this standing order has ended; make a new one")
    fields: dict[str, Any] = {"status": status}
    if status == "active" and order.next_date < _now().date():
        fields["next_date"] = next_after(order, _now().date()).isoformat()
    await _change(order_id, fields)
    return await get(order_id)


# -- run ---------------------------------------------------------------------

async def _last_done(order: StandingOrder) -> tuple[str, str | None]:
    """The newest completed deal of this order (its prices are the freshest), and why the next one
    has to wait, if it does."""
    from services.deals.repository import get_repository  # type: ignore[import]
    from shared.orchestration.reorders import _status
    source = order.source_deal_id
    opened = [r.deal_id for r in order.runs if r.deal_id]
    for i, deal_id in enumerate(opened):
        d = await get_repository().get(deal_id)
        if d is None:
            continue
        if _status(d) == "PAID":
            source = deal_id
        elif i == len(opened) - 1 and _status(d) in _UNANSWERED:
            return source, f"the buyer has not answered the order before ({deal_id})"
    return source, None


async def open_next(order_id: str, *, by: str = "standing_order", now: datetime | None = None) -> StandingRun | None:
    """Open the due order. None when another instance took it, or it is not active."""
    from shared.orchestration import contracts, deal_limits, kill_switch, reorder_agent
    order = await get(order_id)
    now = now or _now()
    if order.status != "active":
        return None
    await kill_switch.assert_running("Opening a standing order")
    after = next_after(order, now.date())
    last = bool((order.max_orders and order.opened + 1 >= order.max_orders)
                or (order.end_date and after > order.end_date))
    if not await _change(order_id, {"next_date": after.isoformat(), "running_since": _stamp(now)},
                         only_if={"next_date": order.next_date.isoformat(), "status": "active"}):
        return None
    run = StandingRun(due=order.next_date, at=now)
    limits = order.limits
    limits_by = order.created_by

    async def prepare(deal_id: str) -> None:
        from services.deals.repository import get_repository  # type: ignore[import]
        run.deal_id = deal_id
        fields: dict[str, Any] = {"standing_order_id": order_id}
        if limits:
            fields["limits"] = deal_limits.build(limits, by=limits_by, floor=0).model_dump(mode="json")
        await get_repository().set_fields(deal_id, fields)

    try:
        source, wait = await _last_done(order)
        price, basis = order.buyer_price_usd, None
        if order.contract_id and not wait:
            price, basis = await contracts.price_now(await contracts.get(order.contract_id), now.date())
        if wait:
            run.problem = f"Not opened: {wait}."
        elif order.contract_id and price is None:
            run.problem = f"No offer sent: {basis}."
        else:
            res = await reorder_agent.offer_repeat(source, by=by, quantity_mt=order.quantity_mt,
                                                   buyer_price_usd=price, on_opened=prepare,
                                                   regular=True, price_basis=basis)
            if not res.get("offered"):
                run.problem = f"No offer sent: {res.get('reason')}."
    except Exception as exc:  # noqa: BLE001
        logger.error("StandingOrders: %s failed: %s", order_id, exc, exc_info=True)
        run.problem = f"Failed: {exc}"[:300]
    fields = {"running_since": None, "opened": order.opened + (1 if run.deal_id else 0)}
    if last and run.deal_id:
        fields["status"] = "ended"
    await _change(order_id, fields, push=run)
    if run.problem:
        await _tell(order, run.problem)
    return run


async def _tell(order: StandingOrder, problem: str) -> None:
    from shared import telegram
    await telegram.send_message(f"PortLess · Standing order {order.order_id} ({order.buyer}, {order.quantity_mt:g} MT)\n"
                                f"{problem}\nSee Prospects, Standing orders.")


def _stamp(at: datetime) -> str:
    """One spelling for a stored time: it is compared as text ("Z" and "+00:00" are not equal)."""
    return _aware(at).astimezone(timezone.utc).isoformat()


async def sweep(now: datetime | None = None) -> dict[str, int]:
    """From the deal watcher: open what is due; report an order cut off half-way."""
    now = now or _now()
    counts = {"opened": 0, "problems": 0}
    for o in await list_all("active"):
        try:
            if o.running_since:
                if now - _aware(o.running_since) > _CUT_OFF and await _change(
                        o.order_id, {"running_since": None},
                        only_if={"running_since": _stamp(o.running_since)},
                        push=StandingRun(due=o.next_date, at=now, problem="The server stopped while opening the order. "
                                         "Look for the deal on Prospects; if it is not there, open one now.")):
                    counts["problems"] += 1
                    await _tell(o, "The server stopped while opening the order.")
                continue
            if o.end_date and o.next_date > o.end_date:
                await _change(o.order_id, {"status": "ended"})
                continue
            if o.next_date > now.date():
                continue
            run = await open_next(o.order_id, now=now)
            if run is not None:
                counts["problems" if run.problem else "opened"] += 1
        except Exception as exc:  # noqa: BLE001
            logger.warning("StandingOrders: %s not opened: %s", o.order_id, exc)
    return counts


async def covers(buyer_email: str | None, hs_code: str) -> bool:
    """This buyer's repeat orders of the product come from a standing order."""
    return any(o.buyer_email == (buyer_email or "").lower() and o.hs_code[:6] == str(hs_code)[:6]
               for o in await list_all("active"))


def reset_for_tests() -> None:
    _memory.clear()
