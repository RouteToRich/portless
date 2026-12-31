"""What a buyer or supplier can do on its private page. Each action checks the state of the deal
again at the moment of the press, so an old tab, a second press or a guessed address does nothing.

A press is an exact answer (this price, this quantity, this document), so no program has to
interpret it. It still goes through the normal approval record: with a compliance question, deal
limits exceeded, a pause, or a level set by staff, a person decides. Money never moves from here:
accepting delivered goods opens the payment approval a person gives.
"""
from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable
from datetime import timedelta
from typing import Any

from . import facts, links
from .links import Page

logger = logging.getLogger(__name__)

Form = dict[str, str]
QUESTIONS_PER_DAY = 10


class Refused(Exception):
    """Not possible now; the text is shown to the person on the page, in its language."""

    def __init__(self, text: str, **values: Any) -> None:
        super().__init__(text.format(**values) if values else text)
        self.text, self.values = text, values


_CHANGED = "Something changed since you opened this page. Please read it again and answer once more."


def _name(form: Form) -> str:
    name = " ".join(form.get("name", "").split())[:80]
    if len(name) < 2:
        raise Refused("Please write your name.")
    return name


def _need(ok: Any, why: str = _CHANGED) -> None:
    if not ok:
        raise Refused(why)


async def _running() -> None:
    from shared.orchestration import kill_switch
    if await kill_switch.is_paused():
        raise Refused("We have paused our system for a moment. Nothing was recorded; please try again later "
                      "or answer our e-mail.")


async def _audit(page: Page, action: str, **detail: Any) -> None:
    from shared import audit_log
    await audit_log.record(f"private_page.{action}", page.email, page.deal_id, {"role": page.role, **detail})


async def _to_a_person(page: Page, summary: str, text: str, *, key: str) -> None:
    """A message a person has to read: in the correspondence, and as an approval on the desk."""
    from agents.negotiation_agent.email_history import record_deal_email  # type: ignore[import]
    from services.hitl_approval.schemas import CreateApprovalRequest  # type: ignore[import]
    from services.hitl_approval.service import create_approval  # type: ignore[import]
    await record_deal_email(deal_id=page.deal_id, direction="inbound", party=page.side, to_address="PortLess",
                            from_address=page.email, subject="Message on the private page", body=text, kind="private_page")
    await create_approval(CreateApprovalRequest(
        deal_id=page.deal_id, action="PARSE_INBOUND_EMAIL", summary=f"{summary}: {text[:400]}",
        risk_flags=["private_page_message"], autonomy_level="L0",
        callback_payload={"deal_id": page.deal_id, "party": page.side, "from_address": page.email,
                          "body_preview": text[:500]},
        idempotency_key=f"page-{page.deal_id}-{page.role}-{key}"))


async def _refused_before(page: Page, action: str) -> str:
    """After a rejected answer the party can answer again: a new key per rejection."""
    n = sum(1 for a in await facts._approvals(page.deal_id) if a.action == action and a.status in ("REJECTED", "TIMED_OUT"))
    return f"-again{n}" if n else ""


# -- buyer --------------------------------------------------------------------

async def accept_invoice(page: Page, form: Form) -> str:
    from services.dealmaker.repository import get_repository  # type: ignore[import]
    from shared.orchestration.autonomy_policy import level_for_exact_answer
    from shared.orchestration.continuations import _create_gate
    name = _name(form)
    _need(form.get("agree") == "yes", "Please tick the box to accept the invoice.")
    v = await facts.buyer(page, {})
    inv = v["invoice"]
    if inv and (inv["accepted"] or inv["waiting"]):
        return "invoice_accepted"  # a second press
    _need(not (inv and inv["expired"]), "This invoice is no longer valid. Ask us below and we will renew it.")
    _need(inv and inv["can_accept"] and form.get("document") == inv["hash"])
    pi = await get_repository().get_pi(inv["id"])
    assert pi is not None
    await _create_gate(
        page.deal_id, "CONFIRM_PI_ACCEPTANCE",
        summary=f"{name} accepted Proforma Invoice {pi.pi_id} on the buyer's private page: {inv['total']}, {inv['terms']}.",
        financial_impact_usd=float(pi.total_value),
        callback_payload={"pi_id": pi.pi_id, "deal_id": page.deal_id, "accepted_by": f"{name} <{page.email}>",
                          "buyer_email": page.email, "notes": f"Accepted on the private page, document {pi.content_hash}"},
        idempotency_key=f"pi-accept-{pi.pi_id}{await _refused_before(page, 'CONFIRM_PI_ACCEPTANCE')}",
        risk_flags=["buyer_acceptance_detected"], deal=page.deal,
        autonomy_level=level_for_exact_answer("CONFIRM_PI_ACCEPTANCE", page.deal))
    await _audit(page, "invoice_accepted", name=name, pi_id=pi.pi_id, document=pi.content_hash)
    return "invoice_accepted"


async def choose_escrow(page: Page, form: Form) -> str:
    from services.dealmaker.service import set_pi_escrow_provider  # type: ignore[import]
    from shared.orchestration import escrow_status
    v = await facts.buyer(page, {})
    key = form.get("provider", "")
    _need(v["escrow"]["can_choose"] and key in [o["key"] for o in v["escrow"]["options"]])
    if key != v["escrow"]["chosen"]:
        _need(await escrow_status.set_choice(page.deal_id, key, "buyer"))
        await set_pi_escrow_provider(v["invoice"]["id"], key)
        await _audit(page, "escrow_chosen", provider=key)
    return "escrow_chosen"


async def choose_inspection(page: Page, form: Form) -> str:
    """Before there is a price the choice is taken over (it is priced in); after that a person answers."""
    from shared.orchestration import inspection_plan, qc_status
    v = await facts.buyer(page, {})
    types = inspection_plan.normalise([t for t in inspection_plan.ORDER if form.get(t) == "yes"])
    if types == v["inspection"]["types"]:
        return "inspection_same"
    if v["inspection"]["can_change"]:
        await inspection_plan.set_plan(page.deal_id, types, "buyer")
        await qc_status.sync(page.deal_id)
        await _audit(page, "inspection_chosen", types=types)
        return "inspection_chosen"
    _need(v["inspection"]["can_ask"])
    await _to_a_person(page, "The buyer asks for another inspection before accepting the invoice (it changes our cost)",
                       "Requested: " + inspection_plan.summary(types), key="inspection-" + "-".join(types))
    return "asked"


async def accept_goods(page: Page, form: Form) -> str:
    from services.escrow_guard.repository import get_repository  # type: ignore[import]
    from services.escrow_guard.schemas import AcceptEscrowRequest  # type: ignore[import]
    from services.escrow_guard.service import request_buyer_acceptance  # type: ignore[import]
    name = _name(form)
    _need(form.get("agree") == "yes", "Please tick the box to accept the goods.")
    goods = (await facts.buyer(page, {}))["goods"]
    if goods and (goods["accepted"] or goods["waiting"]):
        return "goods_accepted"
    _need(goods and goods["open"])
    hold = await get_repository().get_hold_by_deal(page.deal_id)
    assert hold is not None
    await request_buyer_acceptance(hold.escrow_id, AcceptEscrowRequest(accepted_by=f"{name} <{page.email}>"), by_buyer=True)
    await _audit(page, "goods_accepted", name=name)
    return "goods_accepted"


async def report_problem(page: Page, form: Form) -> str:
    from services.escrow_guard import money_back  # type: ignore[import]
    from services.escrow_guard.repository import get_repository  # type: ignore[import]
    name, what = _name(form), form.get("text", "").strip()[:2000]
    goods = (await facts.buyer(page, {}))["goods"]
    if goods and goods["disputed"]:
        return "problem_reported"
    _need(goods and (goods["open"] or goods["waiting"]) and not goods["accepted"])
    _need(len(what) >= 10, "Please describe the problem in a sentence or two.")
    hold = await get_repository().get_hold_by_deal(page.deal_id)
    assert hold is not None
    n = len(facts.files_of(await links.state(page.deal_id, page.role), page.email))
    handled = await money_back.complain(
        hold, f"{name} on the private page: {what}" + (f" ({n} file(s) sent)" if n else ""), page.email, _tonnes(form))
    await _audit(page, "problem_reported", name=name)
    return "problem_reported" if handled == "dispute" else "claim_reported"


def _tonnes(form: Form) -> float | None:
    """The bad quantity as typed ("1.5" or "1,5"); empty is allowed on the first report."""
    typed = form.get("quantity", "").strip().replace(",", ".")
    if not typed:
        return None
    try:
        value = float(typed)
    except ValueError:
        value = 0.0
    _need(0 < value < 1_000_000, "Please write the quantity in tonnes as a number, for example 1.5.")
    return value


async def bad_quantity(page: Page, form: Form) -> str:
    from services.escrow_guard import money_back  # type: ignore[import]
    from services.escrow_guard.repository import get_repository  # type: ignore[import]
    hold = await get_repository().get_hold_by_deal(page.deal_id)
    claim, tonnes = money_back.claim_of(hold), _tonnes(form)
    _need(claim)
    _need(tonnes, "Please write the quantity in tonnes as a number, for example 1.5.")
    if claim.quantity_mt:
        return "quantity_saved"  # a second press
    _need(await money_back.set_quantity(hold, tonnes))
    await _audit(page, "bad_quantity", quantity_mt=tonnes)
    return "quantity_saved"


async def answer_offer(page: Page, form: Form) -> str:
    """Exactly the offer on the page (its amount), accepted or refused."""
    from services.escrow_guard import money_back  # type: ignore[import]
    from services.escrow_guard.repository import get_repository  # type: ignore[import]
    name, agrees = _name(form), form.get("answer") == "yes"
    _need(agrees or form.get("answer") == "no")
    hold = await get_repository().get_hold_by_deal(page.deal_id)
    item = next((m for m in (hold.money_back if hold else []) if m.money_back_id == form.get("offer")), None)
    _need(item)
    done = "offer_accepted" if agrees else "offer_refused"
    if item.status in (("AGREED", "PAYING", "PAID") if agrees else ("REFUSED",)):
        return done  # a second press
    _need(item.status == "OFFERED" and form.get("amount") == facts.money(item.amount, hold.currency))
    await money_back.answer(hold.escrow_id, item.money_back_id, agrees=agrees, by=f"{name} <{page.email}>")
    await _audit(page, done, name=name, amount=item.amount)
    return done


async def choose(page: Page, form: Form) -> str:
    """The goods failed the final inspection again: one of the choices on the page, with the amount it showed."""
    from services.escrow_guard import failed_goods  # type: ignore[import]
    name, choice = _name(form), form.get("choice", "")
    from services.escrow_guard.repository import get_repository  # type: ignore[import]
    hold = await get_repository().get_hold_by_deal(page.deal_id)
    item = failed_goods.item_of(hold)
    _need(item and form.get("offer") == item.money_back_id)
    if choice and item.choice == choice:
        return "choice_saved"  # a second press
    v = (await facts.buyer(page, {}))["choice"]
    _need(v and choice in v["open"] and form.get("amount") == v["amount"])
    await failed_goods.choose(hold.escrow_id, v["id"], choice, f"{name} <{page.email}>")
    await _audit(page, "choice_saved", name=name, choice=choice, amount=v["amount"])
    return "choice_saved"


async def accept_contract(page: Page, form: Form) -> str:
    """Exactly the agreement staff sent; every delivery still needs its own accepted invoice."""
    from shared.orchestration import contracts
    name = _name(form)
    _need(form.get("agree") == "yes", "Please tick the box to accept the agreement.")
    c = await contracts.for_page(page.deal_id)
    if c is not None and c.status == "accepted":
        return "contract_accepted"  # a second press
    _need(c is not None and contracts.can_accept(c) and c.buyer_email == page.email and form.get("document") == c.document_hash)
    assert c is not None
    try:
        await contracts.accept(c.contract_id, by=f"{name} <{page.email}>")
    except contracts.ContractError as exc:
        raise Refused(_CHANGED) from exc
    await _audit(page, "contract_accepted", name=name, contract=c.contract_id, document=c.document_hash)
    return "contract_accepted"


# -- supplier -----------------------------------------------------------------

async def confirm_order(page: Page, form: Form) -> str:
    from shared.orchestration import composition, supplier_commitment, supplier_legs
    from shared.orchestration.autonomy_policy import level_for_exact_answer
    name = _name(form)
    _need(form.get("agree") == "yes", "Please tick the box to confirm the order.")
    order = (await facts.supplier(page, {}))["order"]
    if order and (order["answer"] == "confirmed" or order["waiting"]):
        return "order_confirmed"
    _need(order and order["open"] and form.get("order") == order["ref"])
    level = level_for_exact_answer("CONFIRM_SUPPLIER_ORDER", page.deal)
    said = f"{name} confirmed this exact order on its private page"
    again = await _refused_before(page, "CONFIRM_SUPPLIER_ORDER")
    if page.leg_id:
        await composition._gate_leg_confirmation(page.deal, supplier_legs.leg(page.deal, page.leg_id),
                                                 f"page{again}", said, level=level)
    else:
        rec = await supplier_commitment.get(page.deal_id)
        assert rec is not None
        await supplier_commitment._gate_confirmation(rec, "private page", said, level=level, again=again)
    await _audit(page, "order_confirmed", name=name, order=order["ref"])
    return "order_confirmed"


async def decline_order(page: Page, form: Form) -> str:
    from shared.orchestration import composition, supplier_commitment
    order = (await facts.supplier(page, {}))["order"]
    if order and order["answer"] == "declined":
        return "order_declined"
    _need(order and order["open"] and form.get("order") == order["ref"])
    why = form.get("text", "").strip()[:300]
    _need(len(why) >= 3, "Please tell us why, for example another price or date you could accept.")
    await _audit(page, "order_declined", reason=why)
    if page.leg_id:
        await composition.replace_leg(page.deal_id, page.leg_id, "declined")
    else:
        await supplier_commitment.mark_and_advance(page.deal_id, "declined", note=f"private page: {why}")
    return "order_declined"


def _ready_date(form: Form) -> str | None:
    from shared.orchestration import qc_schedule
    raw = form.get("ready_date", "").strip()
    if not raw:
        return None
    try:
        d = qc_schedule.to_date(raw)
    except ValueError:
        d = None
    _need(d, "Please give the date as day, month and year.")
    today = qc_schedule.today()
    _need(today - timedelta(days=60) <= d <= today + timedelta(days=365), "Please check the date: it is too far away.")
    return d.isoformat()


async def acknowledge_order(page: Page, form: Form) -> str:
    """The purchase order is accepted; date and address may come with it or later."""
    from shared.orchestration import supplier_commitment, supplier_legs
    name = _name(form)
    v = await facts.supplier(page, {})
    if v["po"] and v["po"]["acknowledged"]:
        return "po_acknowledged"
    _need(v["po"] and v["po"]["open"] and form.get("po") == v["po"]["id"])
    await _save_address(page, v, form)
    ready, by = _ready_date(form), f"{name} on the supplier's private page"
    if page.leg_id:
        await supplier_legs.acknowledge_po(page.deal_id, page.leg_id, by=by, ready_date=ready)
    else:
        await supplier_commitment.acknowledge_po(page.deal_id, by=by, ready_date=ready)
    await _audit(page, "po_acknowledged", name=name, po=v["po"]["id"], ready_date=ready)
    return "po_acknowledged"


async def _save_address(page: Page, v: dict[str, Any], form: Form) -> bool:
    from services.deals.service import update_party  # type: ignore[import]
    from shared.orchestration import supplier_address, supplier_legs
    address = " ".join(form.get("address", "").split())[:300]
    if not address or address == " ".join(v["site"]["address"].split()):
        return False
    _need(not v["site"]["address_fixed"], "The address was entered by our team. Ask us below to change it.")
    me = links.party(page.deal, links.SUPPLIER)
    _need(supplier_address.is_complete(address, getattr(me, "country", None) or "IN"),
          "Please give the full address with street, town and PIN code: the inspector drives there.")
    if page.leg_id:
        await supplier_legs.set_leg(page.deal_id, page.leg_id, {"facility_address": address})
    else:
        await update_party(page.deal_id, "supplier", {"address": address, "address_source": "private page"}, source=None)
    return True


async def save_site(page: Page, form: Form) -> str:
    """Ready date and address, before an inspection is booked."""
    from shared.orchestration import supplier_commitment, supplier_legs
    v = await facts.supplier(page, {})
    _need(v["site"]["open"], "The inspection is already booked. Ask us below to change the date or the address.")
    ready = _ready_date(form)
    saved = await _save_address(page, v, form)
    new_date = ready if ready and ready != v["site"]["ready_date"] else None
    _need(saved or new_date, "Please give the ready date or the address.")
    by, acknowledged = "supplier's private page", bool(v["po"] and v["po"]["acknowledged"])
    if page.leg_id:
        if new_date:
            await supplier_legs.set_leg(page.deal_id, page.leg_id, {"ready_date": new_date})
        if acknowledged:
            await supplier_legs.book_qc_when_ready(page.deal_id)
    elif new_date and not (v["po"] and v["po"]["open"]):
        await supplier_commitment.record_qc_readiness(page.deal_id, new_date, by=by)
    elif new_date:  # the date alone must not stand for accepting an order nobody pressed "accept" on
        raise Refused("Please accept the purchase order first; the date goes with it.")
    elif acknowledged:
        await supplier_commitment.address_known(page.deal_id)
    await _audit(page, "site_saved", ready_date=new_date, address=saved)
    return "site_saved"


# -- both ----------------------------------------------------------------------

async def ask(page: Page, form: Form) -> str:
    text = form.get("text", "").strip()[:2000]
    _need(len(text) >= 3, "Please write your question.")
    mine = f"asked_{links.now():%Y%m%d}"
    _need((await links.state(page.deal_id, page.role)).get(mine, 0) < QUESTIONS_PER_DAY, "You have sent many messages today. Please answer our e-mail instead.")
    await links.change(page.deal_id, page.role, inc={mine: 1})
    from .files import WHO
    who = WHO[page.side]
    await _to_a_person(page, f"The {who} writes on its private page", text, key=f"{links.now():%Y%m%d%H%M%S%f}")
    return "asked"


async def whatsapp_on(page: Page, form: Form) -> str:
    from . import whatsapp
    _need(whatsapp.enabled())
    _need(form.get("agree") == "yes", "Please tick the box to agree to WhatsApp messages.")
    me = links.party(page.deal, page.side)
    try:
        await whatsapp.agree(page, form.get("number", ""), getattr(me, "country", None))
    except ValueError as exc:
        raise Refused(str(exc)) from exc
    return "whatsapp_on"


async def whatsapp_off(page: Page, form: Form) -> str:
    from . import whatsapp
    await whatsapp.withdraw(page.deal_id, page.role)
    return "whatsapp_off"


def _of(side: str) -> dict[str, Callable[[Page, Form], Awaitable[str]]]:
    from . import outside
    return outside.ACTIONS.get(side) or _ACTIONS[side]


_ACTIONS: dict[str, dict[str, Callable[[Page, Form], Awaitable[str]]]] = {
    "buyer": {"accept-invoice": accept_invoice, "escrow": choose_escrow, "inspection": choose_inspection,
              "accept-goods": accept_goods, "problem": report_problem, "bad-quantity": bad_quantity,
              "answer-offer": answer_offer, "choose": choose, "accept-contract": accept_contract},
    "supplier": {"confirm": confirm_order, "decline": decline_order, "acknowledge": acknowledge_order, "site": save_site},
}
_BOTH = {"ask": ask, "whatsapp-on": whatsapp_on, "whatsapp-off": whatsapp_off}
_WHILE_PAUSED = ("ask", "whatsapp-off")

DONE = {
    "invoice_accepted": "Thank you. Your acceptance is recorded, and the payment details follow here and by e-mail.",
    "escrow_chosen": "Your payment partner is set and printed on the invoice. Please read the invoice again before you accept.",
    "inspection_chosen": "Your inspection choice is recorded.",
    "inspection_same": "This is the inspection already planned, so nothing changed.",
    "goods_accepted": "Thank you. Your acceptance of the goods is recorded.",
    "problem_reported": "We have your report. The remaining payment is on hold and a person will contact you.",
    "claim_reported": "We have your report. The remaining payment is on hold while we work out an offer for you.",
    "quantity_saved": "Thank you. The quantity is recorded.",
    "offer_accepted": "Thank you. Your answer is recorded and the money goes back to you.",
    "choice_saved": "Thank you. Your choice is recorded.",
    "offer_refused": "Your answer is recorded. A person will contact you.",
    "order_confirmed": "Thank you. Your confirmation is recorded, and the purchase order follows once the payment is secured.",
    "order_declined": "Thank you for telling us. The order is withdrawn.",
    "po_acknowledged": "Thank you. The purchase order is accepted.",
    "site_saved": "Saved.", "asked": "Your message has reached us. A person will answer by e-mail.",
    "whatsapp_on": "You will get a WhatsApp message when there is news on this order.",
    "whatsapp_off": "No more WhatsApp messages.", "file_saved": "Your files have arrived.",
    "file_differs": "Your files have arrived. One of them does not match the order: please see the note next to it.",
    "checklist_sent": "Thank you. We check it and tell you here and by e-mail when you may file.",
    "bill_saved": "Thank you. The Shipping Bill is recorded.", "charges_saved": "Thank you. Your invoice amount is recorded.",
    "quote_saved": "Thank you. Your rates are recorded.", "booking_saved": "Thank you. The booking is recorded.",
    "news_saved": "Thank you. It is recorded.",
    "contract_accepted": "Thank you. The yearly agreement is accepted. We send you each order before its month.",
}


async def run(page: Page, action: str, form: Form) -> str:
    """Do it and return the key of the message to show; ``Refused`` says why not."""
    act = _BOTH.get(action) or _of(page.side).get(action)
    if act is None:
        raise LookupError(action)
    if action not in _WHILE_PAUSED:
        await _running()
    return await act(page, form)
