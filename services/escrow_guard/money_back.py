"""Part of the buyer's money goes back while the order goes on.

Two reasons (tracker Y15, decided by the owner):

* **short_loaded**: the inspector recorded less than the buyer ordered. PortLess works out the
  difference (invoice price × missing tonnes), a person approves it, the escrow returns it. The
  supplier is owed only for what was loaded, from the moment the weight is recorded.
* **partly_bad**: the goods arrived and part of them is bad. The remaining money is held, the buyer is
  asked for the quantity and photos, PortLess proposes an amount, a person approves the *offer*. Only
  when the buyer agrees does the money go back; then the buyer's acceptance releases the rest. A
  refused or unanswered offer is a full dispute.

Every item lives on the escrow record (``EscrowHoldRecord.money_back``) and every change of one runs
under the escrow's money claim, so two people or two copies of the app never pay the same item twice.
The approval is always a person's (``REFUND_ESCROW`` at L0 with ``money_back_id`` in its payload).

The money comes from the stages not yet paid out: from the later ones first in line for it (customs and
acceptance), so a stage somebody is approving right now keeps its amount.
"""
from __future__ import annotations

import logging
import re
from datetime import datetime, timedelta, timezone
from typing import Any
from uuid import uuid4

from shared.connectors.payments import ConnectorError

from . import service as svc
from .repository import CLAIM_LIFE, get_repository
from .schemas import AcceptEscrowRequest, DisputeEscrowRequest, EscrowHoldRecord, MoneyBack

logger = logging.getLogger(__name__)

OPEN = ("NEEDS_FACTS", "ASKED", "OFFERED", "AGREED", "PAYING")
SMALLEST_USD = 1.0
"""Less than this is a rounding of the scale, not a difference to send back."""
FACTS_DAYS, ANSWER_DAYS = 3, 7
_TOL = 0.01


def _now() -> datetime:
    return datetime.now(timezone.utc)


def open_items(hold: EscrowHoldRecord, kind: str | None = None) -> list[MoneyBack]:
    return [m for m in hold.money_back if m.status in OPEN and kind in (None, m.kind)]


def claim_of(hold: EscrowHoldRecord | None) -> MoneyBack | None:
    """The open complaint about a part of the goods."""
    return next(iter(open_items(hold, "partly_bad")), None) if hold is not None else None


def find(hold: EscrowHoldRecord, money_back_id: str) -> MoneyBack:
    item = next((m for m in hold.money_back if m.money_back_id == money_back_id), None)
    if item is None:
        raise svc.HoldNotFoundError(f"{hold.escrow_id}:money-back:{money_back_id}")
    return item


async def _hold(escrow_id: str) -> EscrowHoldRecord:
    hold = await get_repository().get_hold(escrow_id)
    if hold is None:
        raise svc.HoldNotFoundError(escrow_id)
    return hold


async def _put(hold: EscrowHoldRecord, item: MoneyBack, **more: Any) -> EscrowHoldRecord:
    """Save one item (new or changed) and return the escrow as stored."""
    rows = [item if m.money_back_id == item.money_back_id else m for m in hold.money_back]
    if item not in rows:
        rows.append(item)
    await get_repository().save_hold(hold.model_copy(update={"money_back": rows, "updated_at": _now(), **more}))
    return await _hold(hold.escrow_id)


# ---------------------------------------------------------------------------
# Where the money comes from
# ---------------------------------------------------------------------------

def _amount(hold: EscrowHoldRecord, t: Any) -> float:
    return t.amount if t.amount is not None else round(hold.amount * t.pct, 2)


def _free(hold: EscrowHoldRecord) -> list[Any]:
    return [t for t in hold.tranches if t.status == "PENDING"]


def room(hold: EscrowHoldRecord, besides: str | None = None) -> float:
    """What can still go back: the stages not paid out, less what other open items need."""
    taken = sum(m.amount for m in open_items(hold) if m.money_back_id != besides)
    return round(max(0.0, sum(_amount(hold, t) for t in _free(hold)) - taken), 2)


def cut(hold: EscrowHoldRecord, amount: float) -> dict[str, float]:
    """Stage id → its amount after ``amount`` went back, shared out by size."""
    free = _free(hold)
    late = [t for t in free if t.trigger in ("CLEARED", "ACCEPTED")]
    use = late if sum(_amount(hold, t) for t in late) + _TOL >= amount else free
    total = round(sum(_amount(hold, t) for t in use), 2)
    if total + _TOL < amount:
        raise svc.InvalidDealState(hold.deal_id, f"only {total:.2f} is left in the escrow, {amount:.2f} should go back",
                                   "amount <= what is still in the escrow")
    out, left = {}, round(amount, 2)
    for i, t in enumerate(use):
        mine = _amount(hold, t)
        part = left if i == len(use) - 1 else round(amount * mine / total, 2)
        part = min(part, mine, left)
        out[t.tranche_id] = round(mine - part, 2)
        left = round(left - part, 2)
    return out


# ---------------------------------------------------------------------------
# The approval
# ---------------------------------------------------------------------------

async def _ask(hold: EscrowHoldRecord, item: MoneyBack, summary: str, flags: list[str]) -> str:
    """The approval for this item and exactly this amount. Asked once per amount, always by a person."""
    from services.hitl_approval.schemas import CreateApprovalRequest  # type: ignore[import]
    from services.hitl_approval.service import create_approval  # type: ignore[import]
    gate = await create_approval(CreateApprovalRequest(
        deal_id=hold.deal_id, action="REFUND_ESCROW", summary=summary, financial_impact_usd=item.amount,
        risk_flags=["money_movement", item.kind, *flags], autonomy_level="L0", person_required="money goes back to the buyer",
        callback_payload={"deal_id": hold.deal_id, "escrow_id": hold.escrow_id, "money_back_id": item.money_back_id,
                          "amount": item.amount, "reason": item.reason},
        idempotency_key=f"money-back-{item.money_back_id}-{item.version}"))
    if item.approval_id != gate.approval_id:
        fresh = await _hold(hold.escrow_id)
        await _put(fresh, find(fresh, item.money_back_id).model_copy(update={"approval_id": gate.approval_id}))
    return gate.approval_id


async def _withdraw_gate(hold: EscrowHoldRecord, item: MoneyBack, why: str) -> None:
    if item.approval_id:
        from services.hitl_approval.service import withdraw_pending  # type: ignore[import]
        await withdraw_pending(hold.deal_id, {"REFUND_ESCROW"}, why, only={item.approval_id})


async def approved(escrow_id: str, money_back_id: str, amount: float) -> EscrowHoldRecord:
    """The approval was given: a difference in weight is paid back, a claim is offered to the buyer."""
    hold = await _hold(escrow_id)
    item = find(hold, money_back_id)
    if abs(item.amount - amount) > _TOL:
        raise svc.InvalidDealState(hold.deal_id, f"{item.amount:.2f} is due now", f"the approved {amount:.2f}")
    if item.kind == "failed_goods" and item.status in ("ASKED", "OFFERED"):
        from . import failed_goods
        return await failed_goods.offer(hold, item)
    if item.kind == "partly_bad" and item.status == "ASKED":
        return await _offer(hold, item)
    if item.kind == "partly_bad" and item.status == "OFFERED":
        return hold  # the same approval run again
    return await pay(escrow_id, money_back_id)


async def rejected(escrow_id: str, money_back_id: str) -> None:
    """A person said no. Weight: the record is not accepted, nobody's money changes. Claim: a dispute."""
    hold = await _hold(escrow_id)
    if find(hold, money_back_id).kind == "failed_goods":  # no lower price; the buyer still has to choose
        from . import failed_goods
        await failed_goods.offer(hold, find(hold, money_back_id), lower_price=False)
        return
    async with svc._money_claim(hold):
        hold = await _hold(escrow_id)
        item = find(hold, money_back_id)
        if item.status != "ASKED":
            return
        hold = await _put(hold, item.model_copy(update={"status": "REFUSED", "note": "not approved by staff"}))
    if item.kind == "short_loaded":
        from shared.orchestration import chargebacks
        await chargebacks.withdraw(hold.deal_id, item.money_back_id)
    else:
        await _full_dispute(hold, item, "PortLess staff did not approve the offer")


# ---------------------------------------------------------------------------
# Paying
# ---------------------------------------------------------------------------

async def pay(escrow_id: str, money_back_id: str) -> EscrowHoldRecord:
    """Return the approved amount through the escrow provider. Paid once, whoever asks and how often."""
    await svc._assert_platform_running(f"Money back from escrow {escrow_id}")
    hold = await _hold(escrow_id)
    async with svc._money_claim(hold):
        hold = await _hold(escrow_id)
        item = find(hold, money_back_id)
        if item.status == "PAID":
            return hold
        if item.status == "PAYING":
            raise svc.ConnectorCallError(
                f"The refund {money_back_id} was started but the provider's answer was lost. Look it up at the "
                "provider, then record it as paid or as not paid")
        ready = ("ASKED", "AGREED") if item.kind == "short_loaded" else ("AGREED",)
        if item.status not in ready or hold.status not in ("FUNDED", "RELEASED"):
            raise svc.InvalidDealState(hold.deal_id, f"{item.kind} {item.status}, escrow={hold.status}", "an approved amount")
        running = [t.tranche_id for t in _free(hold) if t.claim and t.claim_at and _now() - t.claim_at < CLAIM_LIFE]
        if running:
            raise svc.TrancheReleaseInProgress(hold.deal_id, ", ".join(running))
        cut(hold, item.amount)  # refuses before the provider is asked
        hold = await _put(hold, item.model_copy(update={"status": "PAYING"}))
        item = find(hold, money_back_id)
        try:
            result = await svc._payment_connector(hold.provider).refund_part({  # type: ignore[union-attr]
                "ext_ref": hold.ext_ref, "amount": item.amount, "currency": hold.currency, "reason": item.reason[:200]})
        except ConnectorError as exc:
            await _put(hold, item.model_copy(update={"status": "AGREED", "note": str(exc)[:300]}))
            raise svc.ConnectorCallError(f"Part of the money was not returned for {escrow_id}: {exc}") from exc
        hold = await _book(hold, item, "escrow", str(result.get("refund_id") or result.get("ext_ref") or ""))
    return await _after(hold, find(hold, money_back_id))


async def _book(hold: EscrowHoldRecord, item: MoneyBack, paid_by: str, ref: str) -> EscrowHoldRecord:
    done = item.model_copy(update={"status": "PAID", "paid_by": paid_by, "paid_at": _now(), "ref": ref or None})
    if paid_by != "escrow":  # from PortLess's own account: the stages keep their amounts
        return await _put(hold, done)
    new = cut(hold, item.amount)
    stages = [t.model_copy(update={"amount": new[t.tranche_id]}) if t.tranche_id in new else t for t in hold.tranches]
    return await _put(hold, done, tranches=stages, refunded_total=round(hold.refunded_total + item.amount, 2))


async def record(escrow_id: str, money_back_id: str, *, outcome: str, reference: str) -> EscrowHoldRecord:
    """A money approver says how it really ended: returned at the provider, by bank transfer, or not at all."""
    hold = await _hold(escrow_id)
    async with svc._money_claim(hold):
        hold = await _hold(escrow_id)
        item = find(hold, money_back_id)
        if item.status == "PAID" and outcome != "not_paid":
            return hold
        if item.status not in ("AGREED", "PAYING"):
            raise svc.InvalidDealState(hold.deal_id, f"{item.kind} {item.status}", "approved and not paid")
        if outcome == "not_paid":
            return await _put(hold, item.model_copy(update={"status": "AGREED", "note": reference}))
        hold = await _book(hold, item, outcome, reference)
    return await _after(hold, find(hold, money_back_id))


async def _after(hold: EscrowHoldRecord, item: MoneyBack) -> EscrowHoldRecord:
    """The money is on its way: tell the parties, issue the credit note, let the order go on."""
    from shared.orchestration import chargebacks
    from shared.orchestration.continuations import _issue_document
    if item.kind == "partly_bad" and item.supplier_amount:
        for leg, usd in (item.supplier_shares or {"": item.supplier_amount}).items():
            await chargebacks.record(hold.deal_id, "partly_bad", usd, ref=item.money_back_id, leg_id=leg or None,
                                     reason=f"{item.quantity_mt:g} MT arrived in bad condition")
    if item.kind == "failed_goods" and item.supplier_amount:
        await chargebacks.record(hold.deal_id, "failed_goods", item.supplier_amount, ref=item.money_back_id,
                                 reason="the goods did not pass the inspection and were sold for less")
    try:
        from shared.orchestration import notifications
        deal = await svc._fetch_deal(hold.deal_id)
        await notifications.notify_money_back(deal, item, hold.currency)
        if item.supplier_amount:
            await notifications.notify_supplier_deduction(deal, item, hold.currency)
        if item.kind != "short_loaded":  # a short load needs none: its invoice already states the loaded weight
            await _issue_document(hold.deal_id, "CREDIT_NOTE", suffix=item.money_back_id, refund_amount=item.amount,
                                  refund_reason=item.reason)
    except Exception as exc:  # noqa: BLE001 - the money has gone back; the papers can follow
        logger.error("MoneyBack: notices for %s failed: %s", hold.deal_id, exc)
    logger.info("MoneyBack: %.2f %s returned to the buyer of %s (%s, %s)", item.amount, hold.currency, hold.deal_id,
                item.kind, item.paid_by)
    if item.kind == "partly_bad":
        await svc.clear_dispute(hold.escrow_id, reason=f"the buyer agreed to {item.amount:.2f} back")
        hold = await _accepted(await _hold(hold.escrow_id), item)
    if item.kind == "failed_goods" and item.choice == "lower_price":
        from . import failed_goods
        await failed_goods.go_on(hold, item)
    await svc._patch_deal_realized_margin(hold.deal_id)
    return hold


async def _accepted(hold: EscrowHoldRecord, item: MoneyBack) -> EscrowHoldRecord:
    """Agreeing to the offer accepts the rest of the goods: ask for the release of what is left."""
    final = [t for t in _free(hold) if t.trigger == "ACCEPTED"]
    if not final:
        return hold
    if sum(_amount(hold, t) for t in final) <= _TOL:  # the whole last stage went back
        return await svc._apply_final_release(hold, [t.tranche_id for t in final], event="money_back", source="money_back")
    try:
        await svc.request_buyer_acceptance(hold.escrow_id, AcceptEscrowRequest(
            accepted_by=item.answered_by, notes=f"agreed to {item.amount:,.2f} {hold.currency} back and accepts the goods"),
            by_buyer=True)
    except svc.InvalidDealState as exc:
        logger.info("MoneyBack: acceptance of %s not asked: %s", hold.deal_id, exc)
    return await _hold(hold.escrow_id)


# ---------------------------------------------------------------------------
# Less loaded than ordered
# ---------------------------------------------------------------------------

async def _loading(deal_id: str) -> Any:
    from shared.orchestration import compliance
    return (await compliance.get_record(deal_id)).loading


def _loaded_value(paper: Any, loading: Any) -> float:
    """What was loaded costs, each product at its own price on the invoice / purchase order."""
    from shared.orchestration import order_lines
    return order_lines.amount(order_lines.at_loading(paper.order_lines, loading))


async def _short_of_supplier(deal: Any, loaded: float) -> list[tuple[str | None, float]]:
    """(leg id, USD) the supplier is not owed because it loaded less than its order says."""
    from services.dealmaker.repository import get_repository as orders  # type: ignore[import]
    from shared.orchestration import supplier_legs
    if supplier_legs.is_multi(deal):
        by_leg = {p.leg_id: p for p in await orders().list_pos_by_deal(deal.deal_id) if p.leg_id}
        out = []
        for leg in supplier_legs.active_legs(deal):
            po = by_leg.get(leg.leg_id)
            if po is not None and leg.loaded_mt is not None and leg.loaded_mt < po.quantity_mt:
                out.append((leg.leg_id, round(po.total_value - po.agreed_price * leg.loaded_mt, 2)))
        return out
    po = await orders().get_po_by_deal(deal.deal_id)
    if po is not None and po.order_lines:
        less = round(po.total_value - _loaded_value(po, await _loading(deal.deal_id)), 2)
        return [(None, less)] if less > 0 else []
    if po is None or loaded >= po.quantity_mt:
        return []
    return [(None, round(po.total_value - po.agreed_price * loaded, 2))]


async def check_loading(deal: Any, loaded_mt: float | None) -> str | None:
    """Called with the inspector's weight. Returns the approval id when money should go back.

    Safe to repeat. A corrected weight replaces a question nobody answered yet; after a payment only
    what is still missing is asked for."""
    if not loaded_mt or loaded_mt <= 0:
        return None
    from services.dealmaker.repository import get_repository as orders  # type: ignore[import]
    from shared.orchestration import chargebacks
    hold = await get_repository().get_hold_by_deal(deal.deal_id)
    pi = await orders().get_pi_by_deal(deal.deal_id)
    if hold is None or pi is None or not hold.tranches or hold.status not in ("FUNDED", "RELEASED"):
        return None
    missing = round(pi.quantity_mt - loaded_mt, 3)
    total = round(max(0.0, pi.total_value - round(pi.agreed_price * loaded_mt, 2)), 2) if missing > 0 else 0.0
    reason = f"{loaded_mt:g} of {pi.quantity_mt:g} MT were loaded"
    if pi.order_lines:
        from shared.orchestration import order_lines
        loading = await _loading(deal.deal_id)
        seen = order_lines.loaded_by_line(loading)
        if not seen:
            if missing > 0:
                await _tell_person(hold, "MONEY_BACK:which_product_is_short",
                                   f"{reason}, but not of which product. The buyer's money back depends on it.",
                                   "record_the_loaded_tonnes_of_each_product")
            return None
        short = {r["product"]: round(r["quantity_mt"] - seen.get(r["line_no"], 0.0), 3) for r in pi.order_lines}
        short = {k: v for k, v in short.items() if v > 0}
        missing = round(sum(short.values()), 3)
        total = max(0.0, round(pi.total_value - _loaded_value(pi, loading), 2))
        reason += " (less " + ", ".join(f"{v:g} MT {k}" for k, v in short.items()) + ")" if short else ""
    old = None
    async with svc._money_claim(hold):
        hold = await _hold(hold.escrow_id)
        paid = [m for m in hold.money_back if m.kind == "short_loaded" and m.status == "PAID"]
        due = round(total - sum(m.amount for m in paid), 2)
        item = next(iter(open_items(hold, "short_loaded")), None)
        if item is not None and (item.status != "ASKED" or abs(item.amount - due) <= _TOL):
            pass  # being paid, or already asked for exactly this
        else:
            if item is not None:
                old = item.model_copy(update={"status": "WITHDRAWN", "note": f"weight corrected to {loaded_mt:g} MT"})
                hold = await _put(hold, old)
            item = None
            refused = any(m.kind == "short_loaded" and m.status == "REFUSED" and m.loaded_mt == loaded_mt
                          and m.reason == reason for m in hold.money_back)
            if due >= SMALLEST_USD and not refused:
                shares = await _short_of_supplier(deal, loaded_mt)
                charged = round(sum(m.supplier_amount for m in paid), 2)
                item = MoneyBack(
                    money_back_id=f"MB-{uuid4().hex[:10].upper()}", kind="short_loaded", status="ASKED", amount=due,
                    supplier_amount=round(max(0.0, sum(s for _, s in shares) - charged), 2),
                    quantity_mt=missing, ordered_mt=pi.quantity_mt, loaded_mt=loaded_mt, created_at=_now(),
                    supplier_shares={leg or "": usd for leg, usd in shares} if not paid else {},
                    reason=reason)
                hold = await _put(hold, item)
    if old is not None:
        await chargebacks.withdraw(hold.deal_id, old.money_back_id)
        await _withdraw_gate(hold, old, f"the loaded weight was corrected to {loaded_mt:g} MT")
    if due <= -SMALLEST_USD:
        await _tell_person(hold, "MONEY_BACK:weight_corrected",
                           f"The loaded weight was corrected to {loaded_mt:g} MT after the buyer got money back for less: "
                           f"{-due:,.2f} {hold.currency} too much went back", "ask_the_buyer_for_the_difference")
    if item is None or item.status != "ASKED":
        return None
    for leg, usd in (item.supplier_shares or {"": item.supplier_amount}).items():
        await chargebacks.record(hold.deal_id, "short_loaded", usd, ref=item.money_back_id, leg_id=leg or None,
                                 reason=item.reason)
    flags = ["large_shortage"] if missing > pi.quantity_mt * 0.1 else []
    return await _ask(hold, item, (
        f"{item.reason}. Give the buyer {item.amount:,.2f} {hold.currency} back from escrow {hold.escrow_id}. "
        + (f"The supplier is owed {item.supplier_amount:,.2f} less. " if item.supplier_amount else "")
        + "Reject if the weight is wrong."), flags)


# ---------------------------------------------------------------------------
# Part of the goods is bad
# ---------------------------------------------------------------------------

_NUMBER = r"(\d+(?:[.,]\d+)?)"
_PERCENT = re.compile(_NUMBER + r"\s*(?:%|per\s?cent\b)", re.IGNORECASE)
_TONNES = re.compile(_NUMBER + r"\s*(?:mts?|tons?|tonnes?)\b", re.IGNORECASE)
_KILOS = re.compile(r"(\d[\d,]*(?:\.\d+)?)\s*(?:kgs?|kilos?|kilograms?)\b", re.IGNORECASE)


_A_TEST_RESULT = re.compile(r"\b(?:moisture|humidity|admixture|purity|protein|curcumin|impurit(?:y|ies))\b", re.IGNORECASE)


def bad_quantity(text: str, total_mt: float) -> float | None:
    """The one quantity a complaint names, in tonnes; None when it names none or several different ones.
    A figure equal to the whole order ("of the 20 tonnes") is not a bad part, and "15 % moisture" is a
    test result."""
    shares = [] if _A_TEST_RESULT.search(text or "") else _PERCENT.findall(text or "")
    found = {round(total_mt * float(x.replace(",", ".")) / 100, 3) for x in shares}
    found |= {round(float(x.replace(",", ".")), 3) for x in _TONNES.findall(text or "")}
    found |= {round(float(x.replace(",", "")) / 1000, 3) for x in _KILOS.findall(text or "")}
    part = {q for q in found if 0 < q < total_mt - 0.0005}
    return part.pop() if len(part) == 1 else None


async def _photos(deal_id: str, since: datetime | None) -> int:
    """Files the buyer sent since the goods arrived."""
    from services.portal import links  # type: ignore[import]
    rows = (await links.state(deal_id, links.BUYER)).get("files", [])
    return sum(1 for f in rows if since is None or str(f.get("at") or "") >= since.isoformat())


async def _delivered_quantity(deal_id: str) -> tuple[Any, float]:
    from services.dealmaker.repository import get_repository as orders  # type: ignore[import]
    from shared.orchestration import compliance
    pi = await orders().get_pi_by_deal(deal_id)
    loading = (await compliance.get_record(deal_id)).loading
    loaded = getattr(loading, "loaded_quantity_mt", None)
    ordered = float(getattr(pi, "quantity_mt", 0.0) or 0.0)
    return pi, min(float(loaded), ordered) if loaded else ordered


async def complain(hold: EscrowHoldRecord, text: str, by: str, quantity_mt: float | None = None) -> str:
    """The buyer reports a problem with delivered goods. The rest of the money is held at once.

    → ``claim`` (a part, quantity known: PortLess goes on by itself), ``facts`` (a part or all? the buyer
    is asked and a person knows) or ``dispute`` (the whole lot)."""
    try:
        pi, total = await _delivered_quantity(hold.deal_id)
    except Exception as exc:  # noqa: BLE001 - the money is held whatever cannot be read
        logger.error("MoneyBack: the order of %s could not be read: %s", hold.deal_id, exc)
        pi, total = None, 0.0
    if pi is None or not total:
        await svc.dispute_escrow(hold.escrow_id, DisputeEscrowRequest(reason=text, raised_by=by))
        return "dispute"
    qty = quantity_mt if quantity_mt else bad_quantity(text, total)
    whole = qty is not None and qty >= total - 0.0005
    await svc.dispute_escrow(hold.escrow_id, DisputeEscrowRequest(reason=text, raised_by=by),
                             announce=qty is None or whole)
    if whole:
        return "dispute"
    async with svc._money_claim(hold):
        hold = await _hold(hold.escrow_id)
        if claim_of(hold) is None:
            hold = await _put(hold, MoneyBack(
                money_back_id=f"MB-{uuid4().hex[:10].upper()}", kind="partly_bad", status="NEEDS_FACTS", quantity_mt=qty,
                ordered_mt=pi.quantity_mt, loaded_mt=total, reason=text[:500], created_at=_now(), answered_by=by))
    if not await advance(hold.deal_id):
        from shared.orchestration import notifications
        await notifications.notify_claim_facts(await svc._fetch_deal(hold.deal_id), claim_of(hold), hold.currency)
    return "claim" if qty is not None else "facts"


async def relay(escrow_id: str, text: str, by: str, quantity_mt: float | None) -> EscrowHoldRecord:
    """Staff write down what the buyer said on the phone."""
    hold = await _hold(escrow_id)
    claim = claim_of(hold)
    if claim is not None:
        if quantity_mt is None or not await set_quantity(hold, quantity_mt):
            raise svc.InvalidDealState(hold.deal_id, f"a claim is already {claim.status}", "no open claim")
        return await _hold(escrow_id)
    if hold.disputed or hold.inspection_opened_at is None or hold.buyer_accepted_at or not _free(hold):
        raise svc.InvalidDealState(hold.deal_id, "goods not delivered, already accepted or in dispute", "delivered goods")
    await complain(hold, text, by, quantity_mt)
    return await _hold(escrow_id)


async def set_quantity(hold: EscrowHoldRecord, quantity_mt: float) -> bool:
    """The buyer says how much is bad. All of it: a full dispute."""
    async with svc._money_claim(hold):
        hold = await _hold(hold.escrow_id)
        item = claim_of(hold)
        if item is None or item.status != "NEEDS_FACTS" or quantity_mt <= 0:
            return False
        whole = quantity_mt >= (item.loaded_mt or 0) - 0.0005
        item = item.model_copy(update={"quantity_mt": min(quantity_mt, item.loaded_mt or quantity_mt),
                                       **({"status": "REFUSED", "note": "the whole lot"} if whole else {})})
        hold = await _put(hold, item)
    if whole:
        await _full_dispute(hold, item, "the buyer reports the whole lot as bad")
    else:
        await advance(hold.deal_id)
    return True


async def _price(hold: EscrowHoldRecord, item: MoneyBack) -> tuple[float, float]:
    """(what the bad part cost the buyer, what PortLess pays the supplier for it)."""
    from services.dealmaker.repository import get_repository as orders  # type: ignore[import]
    pi = await orders().get_pi_by_deal(hold.deal_id)
    po = await orders().get_po_by_deal(hold.deal_id)
    assert pi is not None, "an escrow is only opened for an invoice"
    qty = item.quantity_mt or 0.0
    return round(pi.agreed_price * qty, 2), round(getattr(po, "agreed_price", 0.0) * qty, 2)


async def _several_products(deal_id: str) -> str:
    """Said on the approval: the offer above is an average and the bad product may cost more or less."""
    from services.dealmaker.repository import get_repository as orders  # type: ignore[import]
    pi = await orders().get_pi_by_deal(deal_id)
    rows = getattr(pi, "order_lines", None) or []
    if not rows:
        return ""
    return ("The amount is the order's average price: change it if the bad product is worth more or less ("
            + ", ".join(f"{r['product']} {r['unit_price']:,.2f}/MT" for r in rows) + "). ")


async def advance(deal_id: str, *, without_photos: bool = False) -> bool:
    """Quantity and photos are there: work out the offer and ask for approval. True when asked."""
    hold = await get_repository().get_hold_by_deal(deal_id)
    item = claim_of(hold)
    if hold is None or item is None or item.status not in ("NEEDS_FACTS", "ASKED") or not item.quantity_mt:
        return False
    photos = await _photos(deal_id, hold.inspection_opened_at or hold.delivery_confirmed_at)
    if not photos and not without_photos and item.status == "NEEDS_FACTS":
        return False
    worth, bought = await _price(hold, item)
    async with svc._money_claim(hold):
        hold = await _hold(hold.escrow_id)
        item = find(hold, item.money_back_id)
        if item.status == "NEEDS_FACTS":
            amount = min(item.amount or worth, room(hold, item.money_back_id))
            left = amount >= SMALLEST_USD
            hold = await _put(hold, item.model_copy(update={"status": "ASKED", "amount": round(amount, 2)} if left else {
                "status": "REFUSED", "note": "nothing is left in the escrow to give back"}))
            item = find(hold, item.money_back_id)
        elif item.status != "ASKED":
            return False
    if item.status == "REFUSED":
        await _full_dispute(hold, item, "nothing is left in the escrow for a partial refund")
        return True
    rest = round(sum(_amount(hold, t) for t in _free(hold)) - item.amount, 2)
    who = (f"The supplier pays {item.supplier_amount:,.2f} of it." if item.supplier_amount else
           f"PortLess bears it: the goods passed the inspection. If the supplier or the insurer has to pay, set that on "
           f"the deal page first (the supplier's price for this part is {bought:,.2f}).")
    several = await _several_products(deal_id)
    await _ask(hold, item, (
        f"The buyer reports {item.quantity_mt:g} of {item.loaded_mt:g} MT as bad ({photos} file(s) sent). Offer a partial "
        f"refund of {item.amount:,.2f} {hold.currency}"
        + (f" (the bad part cost {worth:,.2f}; more is not left in the escrow)" if item.amount < worth - _TOL else "")
        + f". If the buyer agrees it goes back and {rest:,.2f} stays for us; if not, it becomes a full dispute. {who} {several}"
        f"The buyer wrote: {item.reason[:200]}"), ([] if photos else ["no_photos"]) + (["which_product_is_bad"] if several else []))
    return True


async def change(escrow_id: str, money_back_id: str, *, quantity_mt: float | None = None, amount: float | None = None,
                 supplier_amount: float | None = None, leg_id: str | None = None) -> EscrowHoldRecord:
    """Staff correct a claim before it is offered: the quantity, the amount, what the supplier pays."""
    from shared.orchestration import supplier_legs
    hold = await _hold(escrow_id)
    if (item := find(hold, money_back_id)).kind == "failed_goods":
        from . import failed_goods
        return await failed_goods.change(hold, item, amount, supplier_amount)
    if supplier_amount:
        deal = await svc._fetch_deal(hold.deal_id)
        legs = [x.leg_id for x in supplier_legs.active_legs(deal)] if supplier_legs.is_multi(deal) else [None]
        if leg_id not in legs:
            raise svc.InvalidDealState(hold.deal_id, "supplier not named", "which supplier pays: " + ", ".join(map(str, legs)))
    async with svc._money_claim(hold):
        hold = await _hold(escrow_id)
        item = find(hold, money_back_id)
        if item.kind != "partly_bad" or item.status not in ("NEEDS_FACTS", "ASKED"):
            raise svc.InvalidDealState(hold.deal_id, f"{item.kind} {item.status}", "a claim that is not offered yet")
        qty = quantity_mt or item.quantity_mt
        if not qty or qty >= (item.loaded_mt or 0):
            raise svc.InvalidDealState(hold.deal_id, f"bad quantity {qty or 'unknown'}", f"0 < quantity < {item.loaded_mt:g} MT")
        if amount is not None and amount > room(hold, money_back_id) + _TOL:
            raise svc.InvalidDealState(hold.deal_id, f"amount {amount:.2f}",
                                       f"at most {room(hold, money_back_id):.2f}, what is left in the escrow")
        old = item
        hold = await _put(hold, item.model_copy(update={
            "status": "NEEDS_FACTS", "quantity_mt": qty, "version": item.version + 1, "approval_id": None,
            "amount": amount or (item.amount if quantity_mt is None else 0.0),
            **({} if supplier_amount is None else {"supplier_amount": supplier_amount,
                                                   "supplier_shares": {leg_id or "": supplier_amount}})}))
    await _withdraw_gate(hold, old, "the claim was changed by staff")
    await advance(hold.deal_id, without_photos=True)
    return await _hold(escrow_id)


async def _offer(hold: EscrowHoldRecord, item: MoneyBack) -> EscrowHoldRecord:
    await svc._assert_platform_running(f"Offer to the buyer of {hold.deal_id}")
    async with svc._money_claim(hold):
        hold = await _hold(hold.escrow_id)
        item = find(hold, item.money_back_id)
        if item.status != "ASKED":
            return hold
        hold = await _put(hold, item.model_copy(update={"status": "OFFERED", "offered_at": _now()}))
    from shared.orchestration import notifications
    await notifications.notify_claim_offer(await svc._fetch_deal(hold.deal_id), find(hold, item.money_back_id), hold.currency)
    return hold


async def answer(escrow_id: str, money_back_id: str, *, agrees: bool, by: str) -> EscrowHoldRecord:
    """The buyer's answer to the offer, on its page or relayed by staff."""
    hold = await _hold(escrow_id)
    async with svc._money_claim(hold):
        hold = await _hold(escrow_id)
        item = find(hold, money_back_id)
        if item.status != "OFFERED" or item.kind != "partly_bad":
            raise svc.InvalidDealState(hold.deal_id, f"{item.kind} {item.status}", "an open offer for a bad part")
        item = item.model_copy(update={"status": "AGREED" if agrees else "REFUSED", "answered_at": _now(), "answered_by": by})
        hold = await _put(hold, item)
    if not agrees:
        await _full_dispute(hold, item, f"the buyer refused {item.amount:,.2f} {hold.currency}")
        return hold
    try:
        return await pay(escrow_id, money_back_id)
    except Exception as exc:  # noqa: BLE001 - the buyer's yes counts; a person sends the money
        logger.error("MoneyBack: %s agreed but not paid: %s", hold.deal_id, exc)
        await _tell_person(hold, "MONEY_BACK:not_paid", f"The buyer agreed to {item.amount:,.2f} {hold.currency} back, "
                           f"but it was not sent: {exc}", "send_it_again_or_record_the_payment")
        return await _hold(escrow_id)


# ---------------------------------------------------------------------------
# A person takes over
# ---------------------------------------------------------------------------

async def _tell_person(hold: EscrowHoldRecord, stage: str, why: str, action: str) -> None:
    from shared.domain.events import EventTopic
    await svc._emit(EventTopic.DEAL_EXCEPTION, hold.deal_id, {
        "source": "escrow_guard", "escrow_id": hold.escrow_id, "stage": stage, "category": "PAYMENT_FAILED",
        "reason": why, "error": why, "action_required": action})


async def _full_dispute(hold: EscrowHoldRecord, item: MoneyBack, why: str) -> None:
    await _tell_person(hold, "MONEY_BACK:dispute", f"Full dispute: {why}. The buyer wrote: {item.reason[:200]}",
                       "resolve_dispute_then_refund_or_release")


async def close_open(hold: EscrowHoldRecord, why: str) -> EscrowHoldRecord:
    """The dispute was lifted or the whole escrow went back: open claims have no purpose any more."""
    for item in open_items(hold):
        if item.status == "PAYING" or (hold.status != "REFUNDED" and (item.kind == "short_loaded" or item.status == "AGREED")):
            continue
        hold = await _put(hold, item.model_copy(update={"status": "WITHDRAWN", "note": why}))
        await _withdraw_gate(hold, item, why)
    if hold.status == "REFUNDED":
        from . import failed_goods
        hold = await failed_goods.refunded(hold)
    return hold


async def sweep(now: datetime | None = None) -> int:
    """Claims the buyer left unanswered go to a person, once each."""
    now, n = now or _now(), 0
    for hold in await get_repository().list_holds():
        item = claim_of(hold)
        if item is None or not hold.disputed:
            continue
        since, days, what = ((item.offered_at, ANSWER_DAYS, "did not answer the offer") if item.status == "OFFERED" else
                             (item.created_at, FACTS_DAYS, "did not send the quantity or photos"))
        if item.status not in ("OFFERED", "NEEDS_FACTS") or since is None or now - since < timedelta(days=days):
            continue
        if item.told == item.status:
            continue
        await _put(hold, item.model_copy(update={"told": item.status}))
        await _full_dispute(hold, item, f"the buyer {what} within {days} days")
        n += 1
    return n
