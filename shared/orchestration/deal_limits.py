"""Limits per deal: approve the deal once, PortLess takes every step inside them.

A staff member sets, on one deal, the lowest margin and the highest total cost, and if they want
the highest single payment. While they run, each approval in ``COVERED`` is worked out against
them when it is opened (``hitl_approval.service.create_approval``): inside → it goes ahead and the
record says why; outside, or when a figure is not known → a person is asked, and the approval says
what was outside. A deal without limits behaves as before.

What limits never decide (always a person): compliance questions and risky counterparties, refunds,
the buyer's acceptance of the goods, exceptions, several-supplier combinations, the bill of lading
and customs checklist, and any approval carrying a warning not in ``_HARMLESS`` (a price outside the
band, a changed bank account, a sanctions review...). Payments are covered only up to
``max_payment_usd``; without it every payment asks. The first payment to a supplier we never paid
asks unless ``pay_new_suppliers`` is set. Two people are still needed at FOUR_EYES_THRESHOLD_USD,
and the Kill Switch still stops everything.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any

from pydantic import BaseModel, Field

logger = logging.getLogger(__name__)

PAYMENTS = frozenset({"RELEASE_ESCROW_TRANCHE", "RELEASE_SUPPLIER_PAYOUT"})
_BEFORE_NEGOTIATION = frozenset({"SEND_INDICATIVE_OFFER", "CONFIRM_MATCH"})
COVERED = _BEFORE_NEGOTIATION | PAYMENTS | {
    "SEND_NEGOTIATION_EMAIL", "CONFIRM_NEGOTIATION_AGREEMENT", "CONFIRM_SUPPLIER_ORDER",
    "CONFIRM_PI_ACCEPTANCE", "ISSUE_PO", "BOOK_FREIGHT", "FILE_CUSTOMS", "SUBMIT_VGM",
}
_HARMLESS = frozenset({
    "email_content_review", "deal_closing_confirmation", "supplier_confirmation", "buyer_acceptance_detected",
    "money_movement", "price_disclosed_to_buyer", "repeat_offer", "standing_order", "calibrated",
    "supplier_retention_held", "partial_payout_capped_by_escrow", "supplier_leg", "composition_leg",
    "solas_declaration", "auto_approved_below_value_threshold",
})
INSIDE, OUTSIDE = "within_deal_limits", "outside_deal_limits"


class LimitsNotAllowed(Exception):
    """This person may not set limits that cover payments."""


class DealLimits(BaseModel):
    min_margin_pct: float = Field(ge=0, lt=100)
    max_cost_usd: float = Field(gt=0)
    """Supplier, freight, inspection, insurance and fees together."""
    max_payment_usd: float | None = Field(default=None, gt=0)
    pay_new_suppliers: bool = False
    expires_at: datetime
    set_by: str
    set_at: datetime
    reason: str


class LimitsInput(BaseModel):
    min_margin_pct: float = Field(ge=0, lt=100)
    max_cost_usd: float = Field(gt=0)
    max_payment_usd: float | None = Field(default=None, gt=0)
    pay_new_suppliers: bool = False
    days: int = Field(default=120, ge=1, le=365)
    reason: str = Field(min_length=3, max_length=500)


@dataclass
class Verdict:
    inside: bool
    note: str


@dataclass
class Figures:
    sell: float
    """USD per MT the buyer pays."""
    buy: float
    """USD per MT the supplier is paid."""
    quantity_mt: float
    cost_usd: float
    margin_pct: float


def _now() -> datetime:
    return datetime.now(timezone.utc)


async def _deal(deal_id: str) -> Any | None:
    from services.deals.repository import get_repository  # type: ignore[import]
    return await get_repository().get(deal_id)


def active(deal: Any, now: datetime | None = None) -> DealLimits | None:
    raw = getattr(deal, "limits", None)
    if not raw:
        return None
    limits = raw if isinstance(raw, DealLimits) else DealLimits.model_validate(raw)
    ends = limits.expires_at if limits.expires_at.tzinfo else limits.expires_at.replace(tzinfo=timezone.utc)
    return limits if ends > (now or _now()) else None


def floor_pct(deal: Any) -> float:
    from shared.orchestration import landed_cost as lc
    return float(getattr(deal, "margin_floor_pct", None) or lc.default_margin_floor_pct())


# -- set / end ---------------------------------------------------------------

def assert_may_set(body: LimitsInput, by: str, request: Any = None) -> None:
    """Limits that cover payments are an approval of payments: same people, same places."""
    if body.max_payment_usd is None:
        return
    from services.hitl_approval.service import may_approve  # type: ignore[import]
    from shared.auth import money_network
    if not may_approve("RELEASE_SUPPLIER_PAYOUT", by):
        raise LimitsNotAllowed("only a money approver can let payments run by themselves (AUTH_MONEY_APPROVER_EMAILS); "
                               "leave the payment limit empty to cover everything else")
    refused = money_network.check(request) if request is not None else None
    if refused:
        raise LimitsNotAllowed(refused)


def build(body: LimitsInput, *, by: str, deal: Any = None, floor: float | None = None) -> DealLimits:
    least = floor if floor is not None else floor_pct(deal)
    if body.min_margin_pct < least:
        raise ValueError(f"the lowest margin cannot be under this deal's floor of {least:g} %")
    if body.max_payment_usd and body.max_payment_usd > body.max_cost_usd:
        raise ValueError("one payment cannot be larger than the total cost")
    return DealLimits(**body.model_dump(exclude={"days"}), set_by=by, set_at=_now(),
                      expires_at=_now() + timedelta(days=body.days))


async def put(deal_id: str, limits: DealLimits) -> None:
    from services.deals.repository import get_repository  # type: ignore[import]
    await get_repository().set_fields(deal_id, {"limits": limits.model_dump(mode="json")})


async def end(deal_id: str) -> None:
    from services.deals.repository import get_repository  # type: ignore[import]
    await get_repository().set_fields(deal_id, {"limits": None})


# -- what the deal earns and costs -------------------------------------------

async def _actual_costs(deal_id: str) -> tuple[dict[str, float], float]:
    """Costs a provider has already billed, per cost-sheet line, and FX / interest so far."""
    from services.escrow_guard.service import get_deal_ledger  # type: ignore[import]
    led = await get_deal_ledger(deal_id)
    return ({k: v for k, v in led.portless_costs.items() if led.portless_costs_basis.get(k) == "actual"},
            float(led.fx_gain_loss_usd or 0.0))


async def figures(deal: Any, action: str = "", payload: dict[str, Any] | None = None) -> Figures | None:
    """Price, cost and margin with everything known now: documents first, then what each side last
    said. The approval's own figure (an agreed price, a freight quote) counts as if approved."""
    from agents.negotiation_agent.repository import get_repository as neg_repo  # type: ignore[import]
    from services.dealmaker.repository import get_repository as dm_repo  # type: ignore[import]
    from shared.orchestration import supplier_legs
    from shared.orchestration import trade_costs as tc
    p = payload or {}
    session = await neg_repo().get_session_by_deal(deal.deal_id)
    if session is None or not session.cost_sheet:
        return None
    pi = await dm_repo().get_pi_by_deal(deal.deal_id)
    po = await dm_repo().get_po_by_deal(deal.deal_id)
    qty = float(getattr(pi, "quantity_mt", None) or session.quantity_mt or getattr(deal, "quantity_mt", None) or 0)
    if action == "CONFIRM_NEGOTIATION_AGREEMENT":
        sell = p.get("agreed_price")
    else:
        sell = getattr(pi, "agreed_price", None) or session.agreed_price or session.last_offer_to_buyer
    quote = session.supplier_last_quote or session.supplier_quote_price
    if supplier_legs.is_multi(deal):
        legs = supplier_legs.active_legs(deal)
        total = sum(x.quantity_mt for x in legs)
        buy = sum(x.quantity_mt * x.price_usd_per_mt for x in legs) / total if total else None
    elif action == "CONFIRM_SUPPLIER_ORDER":
        buy = p.get("price")
    elif action == "ISSUE_PO":
        buy = p.get("agreed_price")
    elif action == "SEND_NEGOTIATION_EMAIL" and p.get("party") == "supplier" and not session.agreed_price:
        buy = session.last_offer_to_supplier or quote  # what this e-mail commits us to
        sell = sell or session.buyer_last_offer or session.buyer_target_price
    else:
        buy = getattr(po, "agreed_price", None) or quote
    if not (qty and sell and buy):
        return None
    sell, buy = float(sell), float(buy)
    fixed, pct = tc._nums(session.cost_sheet)  # noqa: SLF001
    cost = qty * (buy + fixed) + qty * sell * pct / 100.0
    estimated = tc.cost_usd(session.cost_sheet, sell, qty)
    billed, fx = await _actual_costs(deal.deal_id)
    if action == "BOOK_FREIGHT" and p.get("freight_cost_usd") is not None:
        billed = {**billed, "ocean_freight": float(p["freight_cost_usd"])}
    cost += sum(v - estimated.get(k, 0.0) for k, v in billed.items()) - fx
    revenue = qty * sell
    return Figures(sell, buy, qty, round(cost, 2), round((revenue - cost) / revenue * 100.0, 2))


def _early(deal: Any, limits: DealLimits, action: str, p: dict[str, Any]) -> str | None:
    """Before a negotiation there is no cost sheet: the landed-cost estimate the offer was made with."""
    from shared.orchestration import landed_cost as lc
    if action == "CONFIRM_MATCH":
        pair = p.get("pair") or {}
        sell, incoterm = (pair.get("buyer_price") or {}).get("value"), (pair.get("buyer_price") or {}).get("incoterm")
        buy, qty = (pair.get("supplier_price") or {}).get("value"), pair.get("quantity_mt")
        freight = (pair.get("landed") or {}).get("freight_usd_per_mt")
    else:
        sell, incoterm = p.get("price_low_usd_per_mt"), p.get("incoterm")
        buy, qty, freight = p.get("supplier_price_usd_per_mt"), p.get("quantity_mt"), p.get("freight_usd_per_mt")
    if not (sell and buy and qty):
        return "the price or the quantity is not known"
    need = lc.landed(float(buy), deal.market, float(qty), incoterm=incoterm, margin_floor_pct=limits.min_margin_pct,
                     freight_usd_per_mt=freight, hs_code=getattr(deal, "hs_code", None))
    if float(sell) < need.min_offer_usd_per_mt:
        return (f"USD {float(sell):,.0f}/MT leaves less than {limits.min_margin_pct:g} % margin "
                f"(needs {need.min_offer_usd_per_mt:,.0f})")
    # At exactly the required price, everything but the margin is cost.
    cost = need.min_offer_usd_per_mt * (1 - limits.min_margin_pct / 100.0) * float(qty)
    if cost > limits.max_cost_usd:
        return f"the deal would cost about USD {cost:,.0f}, over the limit of {limits.max_cost_usd:,.0f}"
    return None


async def _paid_before(deal: Any, payload: dict[str, Any]) -> bool:
    """A finished deal with this same supplier exists."""
    from services.deals.repository import get_repository  # type: ignore[import]
    from services.trade_min.relationships import keys_for  # type: ignore[import]
    from shared.orchestration.reorders import _party, _status

    def keys(d: Any) -> set[str]:
        s = _party(d, "supplier")
        return keys_for(getattr(s, "email", None), name=getattr(s, "legal_name", None)) if s is not None else set()
    if payload.get("leg_id"):  # one of several suppliers: known by its own id only
        sid = str(payload.get("payee_id") or "").removeprefix("SUPPLIER-")
        return any(_status(d) == "PAID" and any(getattr(x, "supplier_id", None) == sid for x in d.supplier_legs or [])
                   for d in await get_repository().list_active(limit=5000) if d.deal_id != deal.deal_id)
    mine = keys(deal)
    return bool(mine) and any(_status(d) == "PAID" and keys(d) & mine
                              for d in await get_repository().list_active(limit=5000) if d.deal_id != deal.deal_id)


# -- the decision ------------------------------------------------------------

async def check(*, deal_id: str, action: str, amount: float | None, payload: dict[str, Any],
                flags: list[str], person_required: str | None = None) -> Verdict | None:
    """None: the deal has no running limits, or they do not cover this kind of approval."""
    if action not in COVERED:
        return None
    try:
        deal = await _deal(deal_id)
        limits = active(deal) if deal is not None else None
    except Exception as exc:  # noqa: BLE001 - unreadable: the normal level decides, as without limits
        logger.warning("DealLimits: %s not read: %s", deal_id, exc)
        return None
    if limits is None:
        return None
    try:
        why = await _outside(deal, limits, action, amount, payload, flags, person_required)
    except Exception as exc:  # noqa: BLE001
        logger.warning("DealLimits: %s %s could not be worked out: %s", deal_id, action, exc)
        why = "the figures could not be read"
    if why:
        return Verdict(False, f"Asks because {why}.")
    fig = await _figures_or_none(deal, action, payload)
    now = f": margin {fig.margin_pct:g} %, total cost USD {fig.cost_usd:,.0f}" if fig else ""
    return Verdict(True, f"Within the limits set by {limits.set_by}{now}.")


async def _figures_or_none(deal: Any, action: str, payload: dict[str, Any]) -> Figures | None:
    try:
        return await figures(deal, action, payload)
    except Exception:  # noqa: BLE001
        return None


async def _outside(deal: Any, limits: DealLimits, action: str, amount: float | None, payload: dict[str, Any],
                   flags: list[str], person_required: str | None) -> str | None:
    if person_required:
        return person_required
    warnings = [f for f in flags if f not in _HARMLESS and not f.startswith("probability_")]
    if warnings:
        return "it carries a warning: " + ", ".join(w.replace("_", " ") for w in warnings[:3])
    for party in getattr(deal, "parties", None) or []:
        if str(getattr(party, "sanctions_status", "") or "").lower() in ("review", "block"):
            return f"{party.legal_name} has an open sanctions check"
    if action in PAYMENTS:
        if limits.max_payment_usd is None:
            return "the limits do not cover payments"
        if amount is None or amount > limits.max_payment_usd:
            return f"the payment is over the limit of USD {limits.max_payment_usd:,.0f}"
        if action == "RELEASE_SUPPLIER_PAYOUT" and not limits.pay_new_suppliers and not await _paid_before(deal, payload):
            return "we have never completed a deal with this supplier"
    if action in _BEFORE_NEGOTIATION:
        return _early(deal, limits, action, payload)
    if action == "BOOK_FREIGHT" and payload.get("freight_cost_usd") is None:
        return "there is no freight price"
    fig = await figures(deal, action, payload)
    if fig is None:
        return "the price, the quantity or the costs are not known"
    if fig.margin_pct < limits.min_margin_pct:
        return f"the margin is {fig.margin_pct:g} %, under the limit of {limits.min_margin_pct:g} %"
    if fig.cost_usd > limits.max_cost_usd:
        return f"the total cost is USD {fig.cost_usd:,.0f}, over the limit of {limits.max_cost_usd:,.0f}"
    return None


async def view(deal: Any) -> dict[str, Any]:
    raw = getattr(deal, "limits", None)
    fig = await _figures_or_none(deal, "", {})
    from services.hitl_approval.service import four_eyes_threshold_usd  # type: ignore[import]
    return {"limits": raw, "active": active(deal) is not None, "floor_pct": floor_pct(deal),
            "now": fig.__dict__ if fig else None, "two_people_from_usd": four_eyes_threshold_usd()}
