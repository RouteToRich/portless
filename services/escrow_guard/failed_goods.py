"""The goods failed the final inspection again (owner's rule 2027-01-01): the buyer chooses.

  ``start``    the re-inspections are used up: a proposal for a lower price waits for a person's approval
  ``offer``    approved → the buyer gets the findings and three choices, on its page and by e-mail:
               a lower price for these goods, goods from another supplier (only when one can really take
               over), or cancel. Rejected → the same letter without the lower price
  ``choose``   lower price: the approved amount goes back, the supplier pays it, the goods are shipped as they are.
               Another supplier: the failed order ends, the next supplier gets the firm order request, and its
               confirmation takes the deal back to ``ESCROW_FUNDED`` (new order, new inspection).
               Cancel: a person approves the refund of what is still in escrow
  ``sweep``    a reminder after 4 days, no answer in 7 days = cancel; finishes a step that was cut off

The choice is a ``MoneyBack`` item of kind ``failed_goods`` on the escrow, so amounts, approval, payment and
crash safety are those of ``money_back.py``. Money already paid out of the escrow does not come back by a
refund: after a cancellation it stays as an own item until a money approver records the bank transfer.
"""
from __future__ import annotations

import logging
import os
from datetime import datetime, timedelta
from typing import Any, Literal
from uuid import uuid4

from . import money_back as mb, service as svc
from .repository import get_repository
from .schemas import EscrowHoldRecord, MoneyBack, RefundRequest

logger = logging.getLogger(__name__)

KIND: Literal["failed_goods"] = "failed_goods"
CHOICES = ("lower_price", "other_supplier", "cancel")
REMIND_DAYS, ANSWER_DAYS = 4, 7
_CUT_OFF = timedelta(minutes=15)


def enabled() -> bool:
    return os.getenv("FAILED_GOODS_CHOICE_ENABLED", "true").strip().lower() not in ("0", "false", "no", "off")


def _discount_pct() -> float:
    try:
        return float(os.getenv("CLAIM_DISCOUNT_MAX_PCT", "10"))
    except ValueError:
        return 10.0


def _status(deal: Any) -> str:
    return str(getattr(deal.status, "value", deal.status))


def item_of(hold: EscrowHoldRecord | None) -> MoneyBack | None:
    """The buyer's latest choice about failed goods, open or made."""
    rows = [m for m in (hold.money_back if hold else []) if m.kind == KIND and m.inspection]
    return rows[-1] if rows else None


def still_in_escrow(hold: EscrowHoldRecord) -> float:
    return round(sum(mb._amount(hold, t) for t in hold.tranches if t.status == "PENDING"), 2)


# -- propose ----------------------------------------------------------------------

async def start(deal: Any, tpo_id: str, notes: str) -> bool:
    """True when the buyer will choose; False: the usual exception goes to a person."""
    from services.dealmaker.repository import get_repository as orders  # type: ignore[import]
    from shared.orchestration import playbooks, supplier_legs
    if not enabled() or supplier_legs.is_multi(deal):
        return False
    allowed, times = await playbooks.reinspection_allowed(deal.deal_id)
    hold = await get_repository().get_hold_by_deal(deal.deal_id)
    pi, po = await orders().get_pi_by_deal(deal.deal_id), await orders().get_po_by_deal(deal.deal_id)
    if allowed or hold is None or hold.status != "FUNDED" or not hold.tranches or pi is None or po is None:
        return False
    async with svc._money_claim(hold):
        hold = await mb._hold(hold.escrow_id)
        old = item_of(hold)
        if old is not None and (old.inspection == tpo_id or old.status in mb.OPEN):
            item = old
        else:
            amount = round(min(pi.total_value * _discount_pct() / 100, mb.room(hold)), 2)
            item = MoneyBack(
                money_back_id=f"MB-{uuid4().hex[:10].upper()}", kind=KIND, status="ASKED", amount=amount,
                supplier_amount=min(amount, po.total_value), quantity_mt=pi.quantity_mt, ordered_mt=pi.quantity_mt,
                reason=(notes or "see the inspection report")[:500], inspection=tpo_id, created_at=mb._now())
            hold = await mb._put(hold, item)
    if item.status == "ASKED":
        await _ask(deal, hold, item, times)
    return True


async def _ask(deal: Any, hold: EscrowHoldRecord, item: MoneyBack, times: int) -> None:
    cur, other = hold.currency, await replacement(deal)
    await mb._ask(hold, item, (
        f"The goods failed the final inspection {times} times: {item.reason[:200]}. Approve to let the buyer choose: "
        f"(1) these goods for {item.amount:,.2f} {cur} less"
        + (f", of which the supplier pays {item.supplier_amount:,.2f}" if item.supplier_amount else ", which PortLess bears")
        + (f"; (2) goods from another supplier ({other['company_name']} is next)" if other else "; no other supplier can take over")
        + f"; ({3 if other else 2}) cancel: {still_in_escrow(hold):,.2f} {cur} goes back from the escrow after your approval"
        + (f", and {hold.released_total:,.2f} that was already paid out is still owed to the buyer" if hold.released_total else "")
        + f". No answer within {ANSWER_DAYS} days counts as cancel. Reject = the buyer is not offered a lower price."), [])


async def change(hold: EscrowHoldRecord, item: MoneyBack, amount: float | None, supplier_amount: float | None) -> EscrowHoldRecord:
    """Staff correct the lower price before the buyer hears of it; the approval is asked again."""
    async with svc._money_claim(hold):
        hold = await mb._hold(hold.escrow_id)
        old = item = mb.find(hold, item.money_back_id)
        most = mb.room(hold, item.money_back_id)
        amount = item.amount if amount is None else amount
        if item.status != "ASKED" or amount > most + mb._TOL:
            raise svc.InvalidDealState(hold.deal_id, f"{item.status}, {amount:.2f}", f"not offered yet, at most {most:.2f}")
        paid_by_them = min(item.supplier_amount if supplier_amount is None else supplier_amount, amount)
        item = item.model_copy(update={"amount": round(amount, 2), "supplier_amount": round(paid_by_them, 2),
                                       "version": item.version + 1, "approval_id": None})
        hold = await mb._put(hold, item)
    await mb._withdraw_gate(hold, old, "the amount was changed by staff")
    from shared.orchestration import playbooks
    await _ask(await svc._fetch_deal(hold.deal_id), hold, item, await playbooks.failed_inspections(hold.deal_id))
    return await mb._hold(hold.escrow_id)


# -- offer ------------------------------------------------------------------------

async def offer(hold: EscrowHoldRecord, item: MoneyBack, *, lower_price: bool = True) -> EscrowHoldRecord:
    await svc._assert_platform_running(f"Offer to the buyer of {hold.deal_id}")
    deal = await svc._fetch_deal(hold.deal_id)
    other = await replacement(deal) is not None
    async with svc._money_claim(hold):
        hold = await mb._hold(hold.escrow_id)
        item = mb.find(hold, item.money_back_id)
        if item.status != "ASKED":
            return hold
        cheaper = {} if lower_price and item.amount >= mb.SMALLEST_USD else {
            "amount": 0.0, "supplier_amount": 0.0, "note": "no lower price offered"}
        hold = await mb._put(hold, item.model_copy(update={
            "status": "OFFERED", "offered_at": mb._now(), "can_replace": other, **cheaper}))
    await _tell_buyer(deal, hold, mb.find(hold, item.money_back_id))
    return hold


async def _tell_buyer(deal: Any, hold: EscrowHoldRecord, item: MoneyBack, *, reminder: bool = False) -> None:
    from shared.orchestration import notifications
    await notifications.notify_failed_goods_choice(
        deal, item, hold.currency, still=still_in_escrow(hold), released=hold.released_total,
        until=deadline(item), reminder=reminder)


def deadline(item: MoneyBack) -> datetime | None:
    return item.offered_at + timedelta(days=ANSWER_DAYS) if item.offered_at else None


def open_choices(item: MoneyBack) -> list[str]:
    return [c for c in CHOICES if (c != "lower_price" or item.amount > 0) and (c != "other_supplier" or item.can_replace)]


# -- choose -----------------------------------------------------------------------

async def choose(escrow_id: str, money_back_id: str, choice: str, by: str) -> EscrowHoldRecord:
    """The buyer's choice: on its page, relayed by staff, or silence."""
    hold = await mb._hold(escrow_id)
    async with svc._money_claim(hold):
        hold = await mb._hold(escrow_id)
        item = mb.find(hold, money_back_id)
        if item.kind == KIND and item.choice == choice:
            return hold  # pressed twice
        if item.kind != KIND or item.status != "OFFERED" or choice not in open_choices(item):
            raise svc.InvalidDealState(hold.deal_id, f"{item.kind} {item.status}, {choice}", "an open choice")
        item = item.model_copy(update={"status": "AGREED" if choice == "lower_price" else "REFUSED", "choice": choice,
                                       "answered_at": mb._now(), "answered_by": by})
        hold = await mb._put(hold, item)
    logger.info("FailedGoods: the buyer of %s chose %s (%s)", hold.deal_id, choice, by)
    try:
        await _carry_out(hold, item)
    except Exception as exc:  # noqa: BLE001 - the choice counts; a person helps where the step failed
        logger.error("FailedGoods: %s of %s not carried out: %s", choice, hold.deal_id, exc)
        await mb._tell_person(hold, f"FAILED_GOODS:{choice}", f"The buyer chose '{choice.replace('_', ' ')}', but it could not be "
                              f"carried out: {exc}", "send_it_again_or_record_the_payment" if choice == "lower_price" else "carry_it_out_yourself")
    return await mb._hold(escrow_id)


async def _carry_out(hold: EscrowHoldRecord, item: MoneyBack) -> None:
    """Safe to repeat."""
    if item.choice == "lower_price":
        await mb.pay(hold.escrow_id, item.money_back_id)
        return
    if item.choice == "other_supplier" and not await _replace(hold, item):
        await nobody_found(hold.deal_id)
        return
    if item.choice == "cancel":
        await _cancel(hold, item)
    await _change_item(hold, item, done_at=mb._now())


async def _change_item(hold: EscrowHoldRecord, item: MoneyBack, **fields: Any) -> MoneyBack:
    fresh = await mb._hold(hold.escrow_id)
    fresh = await mb._put(fresh, mb.find(fresh, item.money_back_id).model_copy(update=fields))
    return mb.find(fresh, item.money_back_id)


# -- a lower price ------------------------------------------------------------------

async def go_on(hold: EscrowHoldRecord, item: MoneyBack) -> None:
    """The money went back: the goods are shipped as they were inspected."""
    if hold.disputed:
        await svc.clear_dispute(hold.escrow_id, reason="the buyer takes the goods for a lower price")
    why = f"The buyer takes the goods as inspected, for {item.amount:,.2f} {hold.currency} less"
    status = _status(await svc._fetch_deal(hold.deal_id))
    if status == "DISPUTE":
        await svc._transition_deal(hold.deal_id, "SUPPLIER_DISPATCH_READY", why)
    if status in ("DISPUTE", "SUPPLIER_DISPATCH_READY"):
        await svc._transition_deal(hold.deal_id, "QC_PASSED", why)


async def taken_as_inspected(deal_id: str) -> str | None:
    """What stands in for a passed inspection: the buyer's agreement to the goods as they are."""
    item = item_of(await get_repository().get_hold_by_deal(deal_id))
    if item is None or item.status != "PAID" or item.choice != "lower_price":
        return None
    return f"buyer took the goods as inspected ({item.money_back_id})"


# -- another supplier ----------------------------------------------------------------

async def replacement(deal: Any) -> dict[str, Any] | None:
    """The supplier that could take over. None too when the failed one was already paid something:
    then its order cannot simply end."""
    from shared.orchestration import supplier_commitment as sc
    if not sc.enabled() or any(p.status != "FAILED" for p in await get_repository().list_payouts_by_deal(deal.deal_id)):
        return None
    return await sc.next_supplier(deal)


async def _replace(hold: EscrowHoldRecord, item: MoneyBack) -> bool:
    """End the failed order and ask the next supplier. False: there is none."""
    from services.dealmaker.repository import get_repository as orders  # type: ignore[import]
    from services.shield_link.repository import get_repository as inspections  # type: ignore[import]
    from shared.orchestration import chargebacks, compliance, notifications, supplier_commitment as sc
    deal_id = hold.deal_id
    deal, rec = await svc._fetch_deal(deal_id), await sc.get(deal_id)
    if rec is None or rec.replaced_for != item.money_back_id:
        if await replacement(deal) is None:
            return False
        await notifications.notify_order_ended(deal, item)  # while the thread still belongs to the old supplier
        for po in await orders().list_pos_by_deal(deal_id):
            await orders().save_po(po.model_copy(update={"status": "CANCELLED"}))
        for o in await inspections().list_by_deal(deal_id):
            if o.order_type == "QC":
                await inspections().save(o.model_copy(update={"superseded": True}))
        await chargebacks.close(deal_id, "the order with this supplier ended")
        await compliance.forget_loading(deal_id)
    pi = await orders().get_pi_by_deal(deal_id)
    assert pi is not None, "an escrow is only opened for an invoice"
    return await sc.restart(deal, item.money_back_id, agreed_price=pi.agreed_price, quantity_mt=pi.quantity_mt,
                            note=item.reason) != "exhausted"


async def supplier_found(deal_id: str) -> None:
    """The next supplier confirmed the order: the deal goes on from the paid escrow."""
    deal = await svc._fetch_deal(deal_id)
    if _status(deal) != "DISPUTE":
        return
    from shared.orchestration import notifications
    hold = await get_repository().get_hold_by_deal(deal_id)
    if hold is not None and hold.disputed:
        await svc.clear_dispute(hold.escrow_id, reason="another supplier takes over")
    await svc._transition_deal(deal_id, "ESCROW_FUNDED", "Another supplier confirmed the order after the failed inspections")
    await notifications.notify_replacement_found(deal)


async def nobody_found(deal_id: str) -> None:
    """No other supplier took the order: what is left in the escrow goes back."""
    hold = await get_repository().get_hold_by_deal(deal_id)
    item = item_of(hold)
    if hold is None or item is None or item.choice != "other_supplier":
        return
    await _cancel(hold, item, "no other supplier could take the order over")
    await _change_item(hold, item, done_at=mb._now(), note="no other supplier could take the order over")


# -- cancel --------------------------------------------------------------------------

async def _cancel(hold: EscrowHoldRecord, item: MoneyBack, because: str = "") -> None:
    """Ask a person to approve the refund. Paid-out money is named, because the refund cannot bring it back."""
    if hold.status != "FUNDED" or _status(await svc._fetch_deal(hold.deal_id)) != "DISPUTE":
        return
    silent = item.answered_by == _SILENCE
    await svc.request_refund(hold.escrow_id, RefundRequest(
        reason="the goods did not pass the final inspection" + (f" and {because}" if because else ""),
        requested_by="The buyer (no answer in time)" if silent else "The buyer"), note=(
            f"Already paid out of the escrow: {hold.released_total:,.2f} {hold.currency}. PortLess still owes this to the buyer after "
            "the refund; it is asked for separately" if hold.released_total else ""))


async def refunded(hold: EscrowHoldRecord) -> EscrowHoldRecord:
    """The escrow went back after failed goods: what had been paid out before stays on the list until it is returned."""
    last = item_of(hold)
    if last is None or last.status == "PAID" or hold.released_total < mb.SMALLEST_USD or any(
            m.kind == KIND and not m.inspection for m in hold.money_back):
        return hold
    hold = await mb._put(hold, MoneyBack(
        money_back_id=f"MB-{uuid4().hex[:10].upper()}", kind=KIND, status="AGREED", choice="cancel", amount=hold.released_total,
        reason="this part had been paid out of the escrow before the goods failed the inspection", created_at=mb._now()))
    await mb._tell_person(hold, "FAILED_GOODS:still_owed", f"The order was cancelled after failed inspections. {hold.released_total:,.2f} "
                          f"{hold.currency} had already been paid out of the escrow and is still owed to the buyer",
                          "return_it_by_bank_transfer_and_record_it_on_the_deal_page")
    return hold


# -- watcher -------------------------------------------------------------------------

_SILENCE = f"no answer within {ANSWER_DAYS} days"


async def sweep(now: datetime | None = None) -> int:
    from shared.orchestration import kill_switch
    if await kill_switch.is_paused():
        return 0
    now, n = now or mb._now(), 0
    for hold in await get_repository().list_holds():
        item = item_of(hold)
        if item is None:
            continue
        try:
            n += await _look_after(hold, item, now)
        except Exception as exc:  # noqa: BLE001 - the other orders still count
            logger.error("FailedGoods: %s not looked after: %s", hold.deal_id, exc)
    return n


async def _look_after(hold: EscrowHoldRecord, item: MoneyBack, now: datetime) -> int:
    if item.status == "OFFERED" and item.offered_at is not None:
        waited = now - item.offered_at
        if waited >= timedelta(days=ANSWER_DAYS):
            await choose(hold.escrow_id, item.money_back_id, "cancel", _SILENCE)
            return 1
        if waited >= timedelta(days=REMIND_DAYS) and item.told != "OFFERED":
            item = await _change_item(hold, item, told="OFFERED")
            await _tell_buyer(await svc._fetch_deal(hold.deal_id), hold, item, reminder=True)
            return 1
        return 0
    cut_off = item.answered_at is not None and now - item.answered_at >= _CUT_OFF
    if cut_off and item.status == "REFUSED" and item.choice and item.done_at is None:
        await _carry_out(hold, item)
        return 1
    if cut_off and item.status == "PAID" and _status(await svc._fetch_deal(hold.deal_id)) in ("DISPUTE", "SUPPLIER_DISPATCH_READY"):
        await go_on(hold, item)
        return 1
    return 0
