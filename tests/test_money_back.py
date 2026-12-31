"""Part of the buyer's money goes back while the order goes on: less loaded than ordered, and part of the
goods bad (services/escrow_guard/money_back.py). The deal: 100 MT, sold at 1,000, bought at 777 per MT."""
from __future__ import annotations

from datetime import timedelta
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from services.deals.schemas import SupplierLeg
from services.dealmaker.schemas import PoRecord
from services.escrow_guard import money_back as mb, service as svc
from services.escrow_guard.journal import build_journal
from services.escrow_guard.router import router as escrow_routes
from services.escrow_guard.schemas import (
    AcceptEscrowRequest, EscrowHoldRecord, MoneyBack, RefundRequest, ReleaseTrancheRequest, TrancheSpec,
)
from services.hitl_approval import callbacks, service as hitl
from services.hitl_approval.schemas import ResolveApprovalRequest
from services.portal import files
from shared.auth.dependencies import require_portless
from shared.connectors.escrow import EscrowComConnector, TazapayEscrowConnector
from shared.connectors.payments import ConnectorError
from shared.domain.events import EventTopic
from shared.orchestration import chargebacks, compliance, continuations, escrow_status, evidence, supplier_legs
from tests.factories import make, run
from tests.test_private_pages import BUYER, JPG, NOW, _deal, _gates, _press, _set, _url, world  # noqa: F401

STAGES = (("T1", "PO_ISSUED", 30000.0), ("T2", "QC_PASSED", 40000.0), ("T3", "CLEARED", 20000.0), ("T4", "ACCEPTED", 10000.0))


@pytest.fixture
def w(world, monkeypatch):  # noqa: F811
    """The deal with its escrow funded and the first stage paid out; approvals are carried out for real."""
    monkeypatch.setattr(hitl, "execute_callback", callbacks.execute_callback)
    chargebacks.set_collection_for_tests(None)
    compliance.reset_for_tests()
    world.events, world.returned, world.notices = [], [], []

    async def emit(topic, deal_id, payload):
        world.events.append((topic, payload))
    monkeypatch.setattr(svc, "_emit", emit)

    async def refund_part(body):
        world.returned.append(body["amount"])
        return {"refund_id": f"RF-{len(world.returned)}"}
    world.provider = NS(refund_part=refund_part, refund=refund_part, release=AsyncMock(return_value={"status": "RELEASED"}))
    monkeypatch.setattr(svc, "_payment_connector", lambda _p: world.provider)

    async def notice(deal_id, party, kind, context, **_kw):
        world.notices.append(kind)
    monkeypatch.setattr("shared.orchestration.notifications.notify_party", notice)
    monkeypatch.setattr("shared.orchestration.continuations._issue_document", AsyncMock())
    monkeypatch.setattr("services.shield_link.qc.store_report", AsyncMock(return_value="file:///p.jpg"))
    run(world.docs.save_po(make(PoRecord, po_id="PO-1", deal_id="D-1", total_value=77700.0, agreed_price=777.0, currency="USD",
                                quantity_mt=100.0, port_of_loading="Mundra")))
    _set(world, "QC_PASSED")
    _escrow(world, paid=1)
    yield world
    chargebacks.set_collection_for_tests(None)
    compliance.reset_for_tests()


def _escrow(w, paid=1, **kw):
    stages = [TrancheSpec(tranche_id=i, trigger=t, pct=a / 100000, amount=a, status="RELEASED" if n < paid else "PENDING")
              for n, (i, t, a) in enumerate(STAGES)]
    fields = {"status": "FUNDED", "funded_amount": 100000.0, "released_total": sum(a for _i, _t, a in STAGES[:paid]), **kw}
    run(w.money.save_hold(make(EscrowHoldRecord, escrow_id="E-1", deal_id="D-1", provider="tazapay", ext_ref="X", amount=100000.0,
                               currency="USD", tranches=stages, **fields)))


def _delivered(w, **kw):
    _set(w, "CLEARED")
    _escrow(w, paid=3, delivery_confirmed_at=NOW - timedelta(hours=2), inspection_opened_at=NOW - timedelta(hours=1),
            inspection_deadline=NOW + timedelta(days=2), **kw)


def _loaded(w, mt):
    return run(mb.check_loading(run(w.deals.get("D-1")), mt))


def _h(w):
    return run(w.money.get_hold("E-1"))


def _stages(w):
    return [t.amount for t in _h(w).tranches]


def _open_gate(w, action="REFUND_ESCROW"):
    rows = [g for g in _gates(w, action) if g.status == "PENDING"]
    assert len(rows) == 1, [(g.summary, g.status) for g in _gates(w, action)]
    return rows[0]


def _decide(w, decision="APPROVE", action="REFUND_ESCROW"):
    gate = _open_gate(w, action)
    run(hitl.resolve_approval(gate.approval_id, ResolveApprovalRequest(decision=decision, resolved_by="owner@portless.test")))
    return gate


def _exceptions(w):
    return [p for t, p in w.events if t == EventTopic.DEAL_EXCEPTION]


def _photo(w, data=JPG):
    page = NS(deal=run(w.deals.get("D-1")), role="buyer", side="buyer", email=BUYER, deal_id="D-1", path="")
    return run(files.save(page, "bags.jpg", data))


# -- less loaded than ordered ----------------------------------------------------------

def test_the_difference_goes_back_after_one_approval_and_the_supplier_is_paid_for_the_loaded_goods(w):
    assert _loaded(w, 99.0)
    gate = _open_gate(w)
    assert gate.autonomy_level == "L0" and gate.financial_impact_usd == 1000.0 and "777.00 less" in gate.summary
    assert w.returned == [] and run(supplier_net(w)) == 76923.0
    with pytest.raises(svc.InvalidDealState, match="is due now"):  # never another amount than the approved one
        run(mb.approved("E-1", gate.callback_payload["money_back_id"], 900.0))
    assert _loaded(w, 99.0) == gate.approval_id  # the same record read again asks nothing new
    _decide(w)
    hold = _h(w)
    assert w.returned == [1000.0] and hold.refunded_total == 1000.0 and hold.status == "FUNDED"
    assert _stages(w) == [30000.0, 40000.0, 19333.33, 9666.67]  # taken from the last two stages
    assert hold.money_back[0].status == "PAID" and hold.money_back[0].ref == "RF-1" and w.notices == ["money_back", "supplier_deduction"]
    assert _loaded(w, 99.0) is None and len(_gates(w, "REFUND_ESCROW")) == 1
    run(mb.approved("E-1", hold.money_back[0].money_back_id, 1000.0))  # the approval carried out twice
    assert w.returned == [1000.0]


async def supplier_net(w):
    return await chargebacks.net_owed("D-1", 77700.0)


def test_nothing_is_asked_when_the_order_is_complete(w):
    assert _loaded(w, 100.0) is None and _loaded(w, 101.0) is None and _loaded(w, None) is None
    assert _loaded(w, 99.9995) is None  # 50 cents
    _escrow(w, status="PENDING")
    assert _loaded(w, 90.0) is None
    assert _gates(w, "REFUND_ESCROW") == []


def test_a_corrected_weight_replaces_the_question(w):
    _loaded(w, 90.0)
    first = _open_gate(w)
    assert "large_shortage" not in first.risk_flags
    _loaded(w, 80.0)
    second = _open_gate(w)
    assert second.financial_impact_usd == 20000.0 and "large_shortage" in second.risk_flags
    assert run(w.gates.get(first.approval_id)).status != "PENDING"
    assert run(chargebacks.total("D-1")) == 15540.0
    with pytest.raises(svc.InvalidDealState):  # the old approval no longer covers anything
        run(mb.approved("E-1", first.callback_payload["money_back_id"], 10000.0))
    _loaded(w, 100.0)
    assert not [g for g in _gates(w, "REFUND_ESCROW") if g.status == "PENDING"] and run(chargebacks.total("D-1")) == 0.0


def test_a_weight_corrected_after_the_payment_asks_only_for_the_rest_or_tells_a_person(w):
    _loaded(w, 99.0)
    _decide(w)
    _loaded(w, 98.0)
    gate = _open_gate(w)
    assert gate.financial_impact_usd == 1000.0 and run(chargebacks.total("D-1")) == 1554.0
    _decide(w)
    assert w.returned == [1000.0, 1000.0] and _h(w).refunded_total == 2000.0
    assert _loaded(w, 99.5) is None
    assert _exceptions(w)[-1]["stage"] == "MONEY_BACK:weight_corrected" and "1,500.00" in _exceptions(w)[-1]["reason"]


def test_a_refused_approval_changes_nobodys_money(w):
    _loaded(w, 99.0)
    _decide(w, "REJECT")
    assert w.returned == [] and _stages(w) == [30000.0, 40000.0, 20000.0, 10000.0]
    assert run(chargebacks.total("D-1")) == 0.0 and _h(w).money_back[0].status == "REFUSED"
    assert _loaded(w, 99.0) is None  # the same record is not asked again
    run(mb.rejected("E-1", _h(w).money_back[0].money_back_id))  # twice is once
    assert _loaded(w, 98.0)  # another weight is


def test_the_last_stages_wait_until_the_difference_is_decided(w):
    _escrow(w, paid=2)
    _loaded(w, 80.0)  # 20,000 of the 30,000 still there
    with pytest.raises(svc.MoneyBackWaits):
        run(svc.release_tranche("E-1", ReleaseTrancheRequest(tranche_id="T3")))
    _decide(w)
    assert _stages(w)[2:] == [6666.67, 3333.33]


def test_more_than_the_escrow_still_has_is_refused(w):
    _escrow(w, paid=3)
    _loaded(w, 80.0)
    _decide(w)
    item = _h(w).money_back[0]
    assert item.status == "ASKED" and w.returned == [] and _h(w).refunded_total == 0


def test_a_large_shortage_also_takes_from_the_earlier_stage(w):
    _loaded(w, 60.0)
    _decide(w)
    assert _stages(w) == [30000.0, 17142.86, 8571.43, 4285.71] and _h(w).refunded_total == 40000.0


def test_a_provider_that_refuses_can_be_asked_again_and_the_payment_recorded_by_hand(w):
    works = w.provider.refund_part
    w.provider.refund_part = AsyncMock(side_effect=ConnectorError("down"))
    _loaded(w, 99.0)
    gate = _decide(w)
    item = _h(w).money_back[0]
    assert item.status == "AGREED" and "down" in item.note and _h(w).refunded_total == 0
    w.provider.refund_part = works
    run(hitl.retry_callback(gate.approval_id, by="owner@portless.test"))
    assert _h(w).money_back[0].status == "PAID" and w.returned == [1000.0]


def test_a_lost_answer_is_looked_up_by_a_person(w):
    _loaded(w, 99.0)
    hold = _h(w)
    item = hold.money_back[0]
    run(w.money.save_hold(hold.model_copy(update={"money_back": [item.model_copy(update={"status": "PAYING"})]})))
    with pytest.raises(svc.ConnectorCallError, match="Look it up"):
        run(mb.pay("E-1", item.money_back_id))
    with pytest.raises(svc.InvalidDealState, match="not confirmed"):  # nor may everything go back meanwhile
        run(svc.refund("E-1", RefundRequest(reason="x")))
    run(mb.record("E-1", item.money_back_id, outcome="not_paid", reference="not at the provider"))
    assert _h(w).money_back[0].status == "AGREED"
    run(mb.record("E-1", item.money_back_id, outcome="escrow", reference="RF-77"))
    assert _h(w).money_back[0].ref == "RF-77" and _h(w).refunded_total == 1000.0 and w.returned == []
    run(mb.record("E-1", item.money_back_id, outcome="escrow", reference="RF-77"))
    assert _h(w).refunded_total == 1000.0
    with pytest.raises(svc.InvalidDealState):
        run(mb.record("E-1", item.money_back_id, outcome="not_paid", reference="changed my mind"))


def test_a_bank_transfer_leaves_the_escrow_and_costs_our_own_money(w):
    _escrow(w, paid=2)
    _loaded(w, 99.0)
    item = _h(w).money_back[0]
    with pytest.raises(svc.InvalidDealState):  # nobody approved it yet
        run(mb.record("E-1", item.money_back_id, outcome="bank", reference="UTR-1"))
    before = svc._net_received(_h(w))
    w.provider.refund_part = AsyncMock(side_effect=ConnectorError("cannot"))
    _decide(w)
    run(mb.record("E-1", item.money_back_id, outcome="bank", reference="UTR-1"))
    assert _h(w).refunded_total == 0 and _stages(w) == [a for _i, _t, a in STAGES]
    assert svc._net_received(_h(w)) == before - 1000.0
    lines = [(e.debit, e.credit, e.amount) for e in _money_lines("bank")]
    assert lines == [("sales_revenue", "portless_cash", 1000.0)]


def _money_lines(_how):
    journal = run(build_journal("D-1"))
    assert journal.balanced
    return [e for e in journal.entries if str(e.event).startswith("money_back:")]


def test_the_books_show_the_money_back_and_the_lower_purchase(w):
    _loaded(w, 99.0)
    _decide(w)
    assert [(e.debit, e.credit) for e in _money_lines("escrow")] == [("buyer_deposits", "escrow_trust")]
    charge = next(e for e in run(build_journal("D-1")).entries if "chargeback" in e.event)
    assert (charge.debit, charge.credit, charge.amount) == ("supplier_payable", "cogs", 777.0)
    # the rest refunded later is booked apart from the part
    run(svc.refund("E-1", RefundRequest(reason="order ended")))
    hold = _h(w)
    assert hold.refunded_total == 70000.0 and w.returned == [1000.0, 69000.0]
    assert run(build_journal("D-1")).balanced


def test_a_running_release_or_a_pause_waits(w, monkeypatch):
    _loaded(w, 99.0)
    hold = _h(w)
    claimed = [t.model_copy(update={"claim": "x", "claim_at": svc.datetime.now(svc.timezone.utc)}) if t.tranche_id == "T2" else t
               for t in hold.tranches]
    run(w.money.save_hold(hold.model_copy(update={"tranches": claimed})))
    with pytest.raises(svc.TrancheReleaseInProgress):
        run(mb.pay("E-1", hold.money_back[0].money_back_id))
    monkeypatch.setattr("shared.orchestration.kill_switch.is_paused", AsyncMock(return_value=True))
    with pytest.raises(Exception, match="(?i)pause"):
        run(mb.pay("E-1", hold.money_back[0].money_back_id))
    assert w.returned == []


def test_a_failed_notice_does_not_undo_the_payment(w, monkeypatch):
    monkeypatch.setattr("shared.orchestration.notifications.notify_money_back", AsyncMock(side_effect=RuntimeError("smtp")))
    _loaded(w, 99.0)
    _decide(w)
    assert _h(w).money_back[0].status == "PAID"


def test_unknown_escrow_or_item(w):
    for call in (mb.pay("E-9", "x"), mb.pay("E-1", "MB-0")):
        with pytest.raises(svc.HoldNotFoundError):
            run(call)
    run(w.docs.save_pi(w.pi.model_copy(update={"deal_id": "D-2"})))
    assert run(mb.check_loading(NS(deal_id="D-2"), 90.0)) is None  # no escrow


def test_the_inspectors_record_starts_it(w, monkeypatch):
    monkeypatch.setattr(continuations, "_qc_tranche_and_freight", AsyncMock())
    monkeypatch.setattr(continuations, "_qc_proof", AsyncMock(return_value={}))
    monkeypatch.setattr(compliance, "check_shipment", AsyncMock(return_value=NS(status="ok", blocks=[], findings=[])))
    run(compliance.save_record(compliance.ComplianceRecord(
        deal_id="D-1", loading=compliance.LoadingRecord(loaded_quantity_mt=99.0))))
    run(continuations._after_loading_check(run(w.deals.get("D-1")), stage="LOADING"))
    assert _open_gate(w).financial_impact_usd == 1000.0


# -- several suppliers -----------------------------------------------------------------

def _legs(w):
    legs = [make(SupplierLeg, leg_id=f"LEG-{n}", supplier_id=f"S{n}", company_name=("Cauvery", "Godavari")[n - 1] + " Mills", email=f"sales@mill{n}.test",
                 quantity_mt=50.0, price_usd_per_mt=700.0 + n, loaded_mt=mt) for n, mt in ((1, 50.0), (2, 48.0))]
    run(_deal(w, "QC_PASSED", supplier_legs=legs))
    for x in legs:
        run(w.docs.save_po(make(PoRecord, po_id=f"PO-{x.leg_id}", deal_id="D-1", leg_id=x.leg_id, quantity_mt=50.0,
                                agreed_price=x.price_usd_per_mt, total_value=50.0 * x.price_usd_per_mt, currency="USD")))


def test_only_the_supplier_that_loaded_less_is_owed_less(w, monkeypatch):
    _legs(w)
    told = []

    async def tell(_deal, x, _subject, body, **_kw):
        told.append((x.leg_id, body))
    monkeypatch.setattr(supplier_legs, "tell", tell)
    _loaded(w, 98.0)
    assert run(supplier_legs.owed_by_leg("D-1")) == {"LEG-1": 35050.0, "LEG-2": 33696.0}
    _decide(w)
    assert [t[0] for t in told] == ["LEG-2"] and "1,404.00" in told[0][1] and w.returned == [2000.0]


def test_a_message_to_one_supplier_never_names_another(w, monkeypatch):
    _legs(w)
    deal = run(w.deals.get("D-1"))
    sent = AsyncMock(return_value=NS(outcome="logged"))
    monkeypatch.setattr("services.email_gateway.sender.send_email", sent)
    assert run(supplier_legs.tell(deal, deal.supplier_legs[0], "Payment", "Your payment is lower.", kind="leg_deduction", ref="1"))
    assert sent.await_args.args[0].to_address == "sales@mill1.test" and "LEG-1" in sent.await_args.args[0].subject
    assert not run(supplier_legs.tell(deal, deal.supplier_legs[0], "Payment", "Unlike Godavari Mills, you …", kind="x", ref="2"))
    assert sent.await_count == 1


# -- part of the goods is bad ------------------------------------------------------------

@pytest.mark.parametrize("text, tonnes", [
    ("5% of the bags are torn", 5.0), ("about 2.5 MT is wet", 2.5), ("1,5 tonnes spoiled", 1.5), ("1,200 kg wet", 1.2),
    ("20 per cent is broken", 20.0), ("5% of the 100 MT is wet", 5.0), ("5% wet and 3 MT mouldy", None), ("some bags are torn", None),
    ("all 100 MT are bad", None), ("moisture is 15% instead of 14%", None), ("moisture is 15 %", None), ("", None)])
def test_reading_the_bad_quantity(text, tonnes):
    assert mb.bad_quantity(text, 100.0) == tonnes


def _report(w, quantity="", text="Some bags are wet inside"):
    return _press(w, "problem", name="Aisha", text=text, quantity=quantity)


def test_from_the_report_to_the_money_on_the_page(w):
    _delivered(w)
    assert _report(w, "2").headers["location"].endswith("claim_reported")
    hold = _h(w)
    assert hold.disputed and hold.money_back[0].status == "NEEDS_FACTS" and w.notices == ["claim_facts"]
    assert _exceptions(w) == []  # nobody has to do anything yet
    assert "photos of the bad goods below" in w.client.get(_url(w)).text
    _photo(w)  # the photo is what was missing
    gate = _open_gate(w)
    assert gate.autonomy_level == "L0" and gate.financial_impact_usd == 2000.0
    assert "2 of 100 MT" in gate.summary and "1,554.00" in gate.summary and "8,000.00 stays" in gate.summary
    _photo(w, JPG + b"2")
    assert _open_gate(w).approval_id == gate.approval_id
    assert "Our offer follows" in w.client.get(_url(w)).text
    _decide(w)
    assert w.returned == [] and _h(w).money_back[0].status == "OFFERED" and "claim_offer" in w.notices
    run(mb.approved("E-1", hold.money_back[0].money_back_id, 2000.0))  # carried out twice: one offer
    assert w.notices.count("claim_offer") == 1
    text = w.client.get(_url(w)).text
    assert "USD 2,000.00" in text and "I accept the offer" in text
    form = {"name": "Aisha", "answer": "yes", "offer": hold.money_back[0].money_back_id, "amount": "USD 2,000.00"}
    assert _press(w, "answer-offer", **{**form, "amount": "USD 9,000.00"}).status_code == 409
    assert _press(w, "answer-offer", **{**form, "answer": ""}).status_code == 409
    assert _press(w, "answer-offer", **form).status_code == 303
    hold = _h(w)
    assert w.returned == [2000.0] and not hold.disputed and _stages(w)[3] == 8000.0 and hold.money_back[0].status == "PAID"
    assert "Aisha" in hold.money_back[0].answered_by and run(chargebacks.total("D-1")) == 0.0
    assert _open_gate(w, "CONFIRM_BUYER_ACCEPTANCE").financial_impact_usd == 8000.0  # the rest counts as accepted
    assert _press(w, "answer-offer", **form).status_code == 303 and w.returned == [2000.0]
    assert "went back to you on" in w.client.get(_url(w)).text


def test_a_refused_offer_is_a_full_dispute(w):
    _delivered(w)
    _photo(w)
    _report(w, "2")
    _decide(w)
    form = {"name": "Aisha", "answer": "no", "offer": _h(w).money_back[0].money_back_id, "amount": "USD 2,000.00"}
    assert _press(w, "answer-offer", **form).headers["location"].endswith("offer_refused")
    hold = _h(w)
    assert hold.disputed and hold.money_back[0].status == "REFUSED" and w.returned == []
    assert _exceptions(w)[-1]["stage"] == "MONEY_BACK:dispute"
    assert _press(w, "answer-offer", **form).status_code == 303 and len(_exceptions(w)) == 1
    assert "You reported a problem" in w.client.get(_url(w)).text


def test_an_offer_we_do_not_approve_is_a_dispute_too(w):
    _delivered(w)
    _photo(w)
    _report(w, "2")
    _decide(w, "REJECT")
    assert _h(w).disputed and _exceptions(w)[-1]["stage"] == "MONEY_BACK:dispute"


def test_the_quantity_is_asked_when_the_report_names_none(w):
    _delivered(w)
    _photo(w)
    _report(w)
    assert len(_exceptions(w)) == 1  # a part or everything? a person knows about it
    assert "How many tonnes are bad?" in w.client.get(_url(w)).text
    assert _press(w, "bad-quantity", quantity="many").status_code == 409
    assert _press(w, "bad-quantity", quantity="").status_code == 409
    assert _press(w, "bad-quantity", quantity="1,5").status_code == 303
    assert _open_gate(w).financial_impact_usd == 1500.0
    assert _press(w, "bad-quantity", quantity="9").status_code == 303 and _h(w).money_back[0].quantity_mt == 1.5


def test_the_whole_lot_bad_is_a_dispute(w):
    _delivered(w)
    assert _report(w, "100").headers["location"].endswith("problem_reported")
    assert _h(w).money_back == [] and len(_exceptions(w)) == 1
    _delivered(w)
    _report(w)
    _press(w, "bad-quantity", quantity="100")
    assert _h(w).money_back[0].status == "REFUSED" and _gates(w, "REFUND_ESCROW") == []
    assert not run(mb.set_quantity(_h(w), 1.0))


def test_the_offer_never_exceeds_what_is_left(w):
    _delivered(w)
    _photo(w)
    _report(w, "30")
    gate = _decide(w)
    assert gate.financial_impact_usd == 10000.0 and "more is not left in the escrow" in gate.summary
    run(mb.answer("E-1", _h(w).money_back[0].money_back_id, agrees=True, by="buyer"))
    hold = _h(w)
    assert w.returned == [10000.0] and hold.tranches[3].status == "RELEASED" and hold.tranches[3].amount == 0.0
    assert hold.released_total == 90000.0 and hold.buyer_accepted_at


def test_nothing_left_in_the_escrow_goes_to_a_person(w):
    _delivered(w)
    hold = _h(w)
    run(w.money.save_hold(hold.model_copy(update={"tranches": [
        t.model_copy(update={"status": "SUBMITTED"}) if t.tranche_id == "T4" else t for t in hold.tranches]})))
    _photo(w)
    run(mb.complain(_h(w), "2 MT wet", BUYER))
    assert _h(w).money_back[0].status == "REFUSED" and _exceptions(w)[-1]["stage"] == "MONEY_BACK:dispute"


def test_a_complaint_without_an_invoice_is_a_plain_dispute(w):
    _delivered(w)
    w.docs._pis.clear()
    assert run(mb.complain(_h(w), "2 MT wet", BUYER)) == "dispute" and _h(w).disputed


def test_staff_correct_the_claim_and_the_supplier_pays(w):
    _delivered(w)
    _report(w, "2")
    item = _h(w).money_back[0]
    run(mb.change("E-1", item.money_back_id, supplier_amount=500.0))  # goes on without photos
    first = _open_gate(w)
    assert "no_photos" in first.risk_flags and "supplier pays 500.00" in first.summary
    run(mb.change("E-1", item.money_back_id, amount=1500.0))
    assert _open_gate(w).financial_impact_usd == 1500.0 and run(w.gates.get(first.approval_id)).status != "PENDING"
    run(mb.change("E-1", item.money_back_id, quantity_mt=3.0))
    assert _open_gate(w).financial_impact_usd == 3000.0
    for wrong in ({"quantity_mt": 100.0}, {"amount": 10001.0}, {"supplier_amount": 5.0, "leg_id": "LEG-7"}):
        with pytest.raises(svc.InvalidDealState):
            run(mb.change("E-1", item.money_back_id, **wrong))
    _decide(w)
    with pytest.raises(svc.InvalidDealState):
        run(mb.change("E-1", item.money_back_id, amount=1.0))
    run(mb.answer("E-1", item.money_back_id, agrees=True, by="buyer"))
    assert run(chargebacks.total("D-1")) == 500.0 and "supplier_deduction" in w.notices
    with pytest.raises(svc.InvalidDealState):
        run(mb.answer("E-1", item.money_back_id, agrees=False, by="buyer"))


def test_the_buyer_agreed_but_the_money_did_not_go(w):
    works = w.provider.refund_part
    _delivered(w)
    _photo(w)
    _report(w, "2")
    gate = _decide(w)
    w.provider.refund_part = AsyncMock(side_effect=ConnectorError("down"))
    run(mb.answer("E-1", _h(w).money_back[0].money_back_id, agrees=True, by="buyer"))
    assert _h(w).money_back[0].status == "AGREED" and _exceptions(w)[-1]["stage"] == "MONEY_BACK:not_paid"
    assert "on its way back" in w.client.get(_url(w)).text
    run(svc.clear_dispute("E-1", reason="agreed"))  # the promise stays, and so does its money
    assert _h(w).money_back[0].status == "AGREED"
    with pytest.raises(svc.MoneyBackWaits):
        run(svc.accept_escrow("E-1", AcceptEscrowRequest(accepted_by="buyer")))
    w.provider.refund_part = works
    client = _staff(w)
    body = {"reason": "again", "approval_id": gate.approval_id}
    assert client.post("/escrow-guard/escrows/E-1/refund", json=body).status_code == 403  # not a refund of everything
    r = client.post("/escrow-guard/escrows/E-1/refund", json={**body, "money_back_id": _h(w).money_back[0].money_back_id})
    assert r.status_code == 200 and r.json()["money_back"][0]["status"] == "PAID" and w.returned == [2000.0]


def test_no_final_stage_left_to_accept(w, monkeypatch):
    _delivered(w)
    hold = _h(w)
    item = make(MoneyBack, money_back_id="MB-1", kind="partly_bad", status="PAID", amount=5.0, created_at=NOW)
    none_left = hold.model_copy(update={"tranches": hold.tranches[:3]})
    assert run(mb._accepted(none_left, item)) is none_left
    monkeypatch.setattr(svc, "request_buyer_acceptance", AsyncMock(side_effect=svc.InvalidDealState("D-1", "a", "b")))
    assert run(mb._accepted(hold, item)).escrow_id == "E-1"


def test_closing_the_dispute_or_refunding_all_ends_the_open_claim(w):
    _delivered(w)
    _photo(w)
    _report(w, "2")
    run(svc.clear_dispute("E-1", reason="the buyer keeps the goods"))
    assert _h(w).money_back[0].status == "WITHDRAWN" and not [g for g in _gates(w, "REFUND_ESCROW") if g.status == "PENDING"]
    _escrow(w, paid=1)
    _set(w, "QC_PASSED")
    _loaded(w, 99.0)
    run(svc.clear_dispute("E-1", reason="nothing to do with the weight"))
    assert _h(w).money_back[0].status == "ASKED"
    asked = run(svc.request_refund("E-1", RefundRequest(reason="stop")))  # not the waiting question about the weight
    assert asked["approval_id"] != _h(w).money_back[0].approval_id
    run(svc.refund("E-1", RefundRequest(reason="stop")))
    assert _h(w).status == "REFUNDED" and _h(w).money_back[0].status == "WITHDRAWN"


def test_an_unanswered_claim_reaches_a_person_once(w):
    _delivered(w)
    _report(w, "2")
    assert run(mb.sweep(NOW + timedelta(days=2))) == 0
    assert run(mb.sweep(NOW + timedelta(days=4))) == 1 and run(mb.sweep(NOW + timedelta(days=5))) == 0
    _photo(w)
    assert run(mb.sweep(NOW + timedelta(days=30))) == 0  # waits for us, not for the buyer
    _decide(w)
    assert run(mb.sweep(NOW + timedelta(days=6))) == 0 and run(mb.sweep(NOW + timedelta(days=8))) == 1
    assert "did not answer" in _exceptions(w)[-1]["reason"]


def test_a_photo_is_kept_when_the_claim_cannot_move(w, monkeypatch):
    monkeypatch.setattr(mb, "advance", AsyncMock(side_effect=RuntimeError("database")))
    assert _photo(w)["saved"] is True


# -- staff routes ---------------------------------------------------------------------------

def _staff(w):
    app = FastAPI()
    app.include_router(escrow_routes)
    app.dependency_overrides[require_portless] = lambda: NS(email="ops@portless.test", user_id="u")
    return TestClient(app)


def test_staff_relay_claim_change_answer_and_payment(w, monkeypatch):
    client, base = _staff(w), "/escrow-guard/escrows/E-1/money-back"
    phone = {"reason": "The buyer called: some bags are wet"}
    assert client.post(base, json=phone).status_code == 409  # not delivered
    assert client.post("/escrow-guard/escrows/E-9/money-back", json=phone).status_code == 404
    _delivered(w)
    item = client.post(base, json=phone).json()["money_back"][0]
    assert client.post(base, json=phone).status_code == 409  # already open
    assert client.post(base, json={**phone, "quantity_mt": 2}).json()["money_back"][0]["quantity_mt"] == 2
    url = f"{base}/{item['money_back_id']}"
    assert client.post(f"{url}/change", json={"amount": 1200, "reason": "agreed"}).json()["money_back"][0]["amount"] == 1200
    _decide(w)
    w.provider.refund_part = AsyncMock(side_effect=ConnectorError("down"))
    out = client.post(f"{url}/answer", json={"agrees": True, "reason": "by phone"}).json()["money_back"][0]
    assert out["status"] == "AGREED" and "ops@portless.test" in out["answered_by"]
    paid = {"outcome": "bank", "reference": "UTR-9", "reason": "paid from our account"}
    monkeypatch.setenv("AUTH_MONEY_APPROVER_EMAILS", "owner@portless.test")
    assert client.post(f"{url}/record", json=paid).status_code == 403
    monkeypatch.setenv("AUTH_MONEY_APPROVER_EMAILS", "ops@portless.test")
    monkeypatch.setattr("shared.auth.money_network.check", lambda _r: "not from here")
    assert client.post(f"{url}/record", json=paid).status_code == 403
    monkeypatch.setattr("shared.auth.money_network.check", lambda _r: None)
    assert client.post(f"{url}/record", json=paid).json()["money_back"][0]["paid_by"] == "bank"
    monkeypatch.setattr(mb, "record", AsyncMock(side_effect=svc.ConnectorCallError("down")))
    assert client.post(f"{url}/record", json=paid).status_code == 502
    assert {"escrow.money_back_claim", "escrow.money_back_change", "escrow.money_back_answer", "escrow.money_back_recorded"} <= set(w.audit)


# -- what the rest of the app shows -------------------------------------------------------------

def test_a_change_between_reading_and_deciding_is_seen(w, monkeypatch):
    """Another person or copy of the app moved the claim on while this one waited for its turn."""
    _delivered(w)
    _report(w, "2")
    item = _h(w).money_back[0]
    old = _h(w).model_copy(update={"money_back": [item.model_copy(update={"status": "ASKED", "amount": 2000.0})]})
    moved = item.model_copy(update={"status": "WITHDRAWN"})
    run(w.money.save_hold(_h(w).model_copy(update={"money_back": [moved]})))
    assert run(mb._offer(old, old.money_back[0])).money_back[0].status == "WITHDRAWN"
    monkeypatch.setattr(w.money, "get_hold_by_deal", AsyncMock(return_value=old))
    assert run(mb.advance("D-1")) is False and "claim_offer" not in w.notices
    assert run(mb.sweep(NOW + timedelta(days=30))) == 0  # nothing open any more
    run(mb.complain(_h(w), "3 MT wet", BUYER))
    first = mb.claim_of(_h(w)).money_back_id
    run(mb.complain(_h(w), "3 MT wet", BUYER))  # the same report twice is one claim
    assert mb.claim_of(_h(w)).money_back_id == first


def test_no_order_to_the_supplier_yet_means_no_charge(w):
    w.docs._pos.clear()
    _loaded(w, 99.0)
    assert _open_gate(w).financial_impact_usd == 1000.0 and run(chargebacks.total("D-1")) == 0.0


def test_status_and_timeline(w):
    _delivered(w)
    _report(w, "2")
    assert "photos" in escrow_status.compute(_h(w))[1]
    _photo(w)
    assert "your approval" in escrow_status.compute(_h(w))[1]
    _decide(w)
    assert "2,000.00 USD back" in escrow_status.compute(_h(w))[1]
    item = _h(w).money_back[0].model_copy(update={"status": "PAYING"})
    assert "going back" in escrow_status.compute(_h(w).model_copy(update={"money_back": [item]}))[1]
    run(mb.answer("E-1", item.money_back_id, agrees=True, by="buyer"))
    said = str(run(evidence.build_timeline("D-1")))
    assert "Offered the buyer 2,000.00" in said and "returned to the buyer (part of the goods bad)" in said


# -- faults found on the way ----------------------------------------------------------------------

def test_a_supplier_charge_is_taken_off_once(w):
    """The approval already carried the reduced figure; it was reduced a second time when paid."""
    run(chargebacks.record("D-1", "reinspection", 700.0, ref="R1", reason="x"))
    assert run(svc._owed_now("D-1", 77000.0)) == 77000.0 and run(svc._owed_now("D-1", None)) == 77000.0
    w.docs._pos.clear()
    assert run(svc._owed_now("D-1", 77000.0)) == 77000.0


def test_an_order_closes_when_a_charge_leaves_nothing_to_pay(w, monkeypatch):
    moved = AsyncMock()
    monkeypatch.setattr(svc, "_transition_deal", moved)
    monkeypatch.setattr(svc, "_deal_status", AsyncMock(return_value="CLEARED"))
    _delivered(w)
    _photo(w)
    _report(w, "30")
    run(mb.change("E-1", _h(w).money_back[0].money_back_id, supplier_amount=77700.0))
    _decide(w)
    run(mb.answer("E-1", _h(w).money_back[0].money_back_id, agrees=True, by="buyer"))
    assert any(c.args[1] == "PAID" for c in moved.await_args_list)


def test_escrow_com_never_cancels_an_order_to_return_a_part(monkeypatch):
    monkeypatch.setenv("INTEGRATION_MODE", "live")
    with pytest.raises(ConnectorError, match="cannot return part"):
        run(EscrowComConnector().refund_part({"ext_ref": "1", "amount": 5.0}))
    monkeypatch.setenv("INTEGRATION_MODE", "sandbox")
    assert run(EscrowComConnector().refund_part({"ext_ref": "1", "amount": 5.0}))["amount"] == 5.0
    assert run(TazapayEscrowConnector().refund_part({"ext_ref": "1", "amount": 5.0, "currency": "USD"}))


def test_the_payout_limit_uses_the_reduced_order(w):
    _set(w, "CLEARED")
    _escrow(w, paid=4, status="RELEASED")
    run(chargebacks.record("D-1", "short_loaded", 777.0, ref="MB-1", reason="x"))
    with pytest.raises(svc.InvalidDealState):
        run(svc._assert_payout_room(_h(w), 77000.0, 76923.0))
    assert run(svc._assert_payout_room(_h(w), 76923.0, 76923.0)) >= 76923.0


# -- the same by e-mail -----------------------------------------------------------------------------

def _mail(w, text, photo=False):
    from services.email_processor import service as inbox
    from services.email_processor.repository import InMemoryEmailProcessorRepository
    from services.email_processor.schemas import InboundEmailRecord, InboundRawEmail
    if photo:
        _photo(w, JPG + text.encode())
    raw = make(InboundRawEmail, from_address=BUYER, body_text=text, subject="Goods")
    record = make(InboundEmailRecord, inbound_id="I-1", deal_id="D-1", from_address=BUYER, body_text=text)
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(inbox, "get_repository", lambda repo=InMemoryEmailProcessorRepository(): repo)
        return run(inbox._handle_delivery_reply(record, raw, False))


def test_a_complaint_by_e_mail_is_answered_and_followed_without_a_person(w):
    _delivered(w)
    assert _mail(w, "3% of the bags are torn").status.value == "processed"
    assert w.notices == ["claim_facts"] and _gates(w, "PARSE_INBOUND_EMAIL") == []
    assert _mail(w, "What happens next?") is None  # a question goes the normal way, to a person
    assert _mail(w, "Here they are", photo=True) is None  # the photo itself already moved the claim on
    assert _open_gate(w).financial_impact_usd == 3000.0


def test_the_quantity_can_follow_by_e_mail(w):
    _delivered(w)
    assert _mail(w, "Some bags are torn").status.value == "needs_operator"  # a part or everything?
    assert _gates(w, "PARSE_INBOUND_EMAIL")
    assert _mail(w, "It is about 2 tonnes.\n\nOn Mon, PortLess <a@b.c> wrote:\n> your 100 MT and 5 MT").status.value == "processed"
    assert _h(w).money_back[0].quantity_mt == 2.0


def test_the_money_is_held_even_when_the_order_cannot_be_read(w, monkeypatch):
    _delivered(w)
    monkeypatch.setattr(mb, "_delivered_quantity", AsyncMock(side_effect=RuntimeError("database away")))
    assert run(mb.complain(_h(w), "3% of the bags are torn", BUYER)) == "dispute"
    assert _h(w).disputed and _h(w).money_back == []
