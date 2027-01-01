"""The goods failed the final inspection twice: the buyer chooses (services/escrow_guard/failed_goods.py).
The deal: 100 MT, sold at 1,000, bought at 777 per MT, the first stage of 30,000 already paid out."""
from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

import pytest

from agents.negotiation_agent import repository as neg_repo
from services.dealmaker.schemas import PoRecord
from services.deals.schemas import SupplierLeg, SupplierOffer
from services.escrow_guard import failed_goods as fg, money_back as mb, service as svc
from services.escrow_guard.schemas import MoneyBack, PayoutRecord, RefundRequest
from services.portal import facts
from services.shield_link.schemas import ThirdPartyOrderRecord
from shared.domain.events import DomainEvent, EventTopic
from shared.orchestration import chargebacks, compliance, continuations as c, escrow_status, evidence, kill_switch, notifications
from shared.orchestration import playbooks, qc_status, supplier_commitment as sc, supplier_legs
from tests.factories import make, run
from tests.test_money_back import _decide, _escrow, _exceptions, _h, _open_gate, _staff, w as money  # noqa: F401
from tests.test_private_pages import SELLER, _deal, _gates, _press, _url, world  # noqa: F401

NEXT = "sales@nextmill.test"
FOUND = "Moisture 16 %, broken grains 9 %"


@pytest.fixture
def w(money, monkeypatch):  # noqa: F811
    """The inspection failed twice. A second supplier has a price of 780 on this deal."""
    monkeypatch.setenv("SUPPLIER_CONFIRMATION_REQUIRED", "true")
    monkeypatch.delenv("FAILED_GOODS_CHOICE_ENABLED", raising=False)
    money.told, money.problems = [], []

    async def notice(deal_id, party, kind, context, *, suffix="", deal=None):
        money.told.append((party, kind, context, suffix))
        return "E1"
    monkeypatch.setattr(notifications, "notify_party", notice)

    async def problem(deal_id, stage, error, extra=None):
        money.problems.append((stage, error, extra))
    monkeypatch.setattr(c, "_publish_exception", problem)
    offers = [make(SupplierOffer, supplier_id="S2", company_name="Next Mill", email=NEXT, fob_price_usd_per_mt=780.0)]
    run(_deal(money, "QC_FAILED", supplier_offers=offers))
    run(sc._store(sc.Commitment(deal_id="D-1", agreed_price=1000.0, quantity_mt=100.0, status="confirmed", po_ack="acknowledged",
                                qc_ready_status="received", attempts=[sc.Attempt(
                                    supplier_id="S1", company_name="Rice Mill Secret", email=SELLER, price_usd_per_mt=777.0,
                                    requested_at=datetime.now(UTC), outcome="confirmed")])))
    for n in (1, 2):
        _inspected(money, f"QC-{n}", n)
    return money


def _inspected(w, tpo_id, n, **kw):
    run(w.orders.save(make(ThirdPartyOrderRecord, **{
        "tpo_id": tpo_id, "deal_id": "D-1", "order_type": "QC", "provider": "qima", "status": "FAILED", "qc_result": "FAIL",
        "inspection_type": "PSI", "created_at": datetime.now(UTC) - timedelta(days=9 - n), **kw})))


def _fail(notes=FOUND, tpo_id="QC-2"):
    run(c.on_qc_failed(DomainEvent(topic=EventTopic.QC_FAILED, deal_id="D-1", payload={
        "tpo_id": tpo_id, "ext_ref": "Q-2", "result": "FAIL", "notes": notes})))


def _status(w):
    return str(getattr(run(w.deals.get("D-1")).status, "value", run(w.deals.get("D-1")).status))


def _item(w):
    return fg.item_of(_h(w))


def _offered(w, **kw):
    _fail()
    _decide(w)
    assert _item(w).status == "OFFERED"
    return _item(w)


def _choose(w, choice, by="Omar <buyer@gulf.test>"):
    run(fg.choose("E-1", _item(w).money_back_id, choice, by))
    return _item(w)


def _kinds(w, party=None):
    return [k for p, k, _c, _s in w.told if party in (None, p)]


def _back(item, **age):
    return item.model_copy(update={k: getattr(item, k) - v for k, v in age.items()})


def _later(w, **age):
    run(mb._put(_h(w), _back(_item(w), **age)))


# -- the question to us -----------------------------------------------------------

def test_we_are_asked_before_the_buyer_hears_of_the_choice(w):
    _fail()
    gate = _open_gate(w)
    assert gate.autonomy_level == "L0" and "failed_goods" in gate.risk_flags
    for part in ("failed the final inspection 2 times", FOUND, "10,000.00 USD less", "Next Mill is next",
                 "70,000.00 USD goes back from the escrow", "30,000.00 that was already paid out is still owed", "7 days"):
        assert part in gate.summary, part
    assert _status(w) == "DISPUTE" and w.problems == [] and _kinds(w) == ["qc_failed"]
    assert w.told[0][2]["final"] is True and w.told[0][2]["notes"] == FOUND
    assert run(facts.buyer(_page(w), {}))["choice"] is None  # nothing on the page yet
    assert run(fg.start(run(w.deals.get("D-1")), "QC-2", FOUND)) is True  # the same news again
    assert len(_gates(w, "REFUND_ESCROW")) == 1 and len(_h(w).money_back) == 1


def _page(w, role="buyer"):
    return NS(deal=run(w.deals.get("D-1")), role=role, side=role, email="buyer@gulf.test", deal_id="D-1", path="/p", leg_id=None,
              leg=None, name="Gulf Foods")


@pytest.mark.parametrize("change", ["off", "first", "unfunded", "no_escrow", "multi", "broken"])
def test_otherwise_a_person_decides_as_before(w, monkeypatch, change):
    if change == "off":
        monkeypatch.setenv("FAILED_GOODS_CHOICE_ENABLED", "false")
    elif change == "first":
        run(w.orders.save(run(w.orders.get("QC-1")).model_copy(update={"superseded": True})))
    elif change == "unfunded":
        _escrow(w, status="REFUNDED")
    elif change == "no_escrow":
        w.money._holds.clear()
    elif change == "multi":
        monkeypatch.setattr(supplier_legs, "is_multi", lambda _d: True)
    else:
        monkeypatch.setattr(fg, "start", AsyncMock(side_effect=RuntimeError("store")))
    _fail()
    assert [p[0] for p in w.problems] == ["QC_FAILED"] and w.told[0][2]["final"] is False


def test_the_discount_setting(monkeypatch):
    monkeypatch.setenv("CLAIM_DISCOUNT_MAX_PCT", "much")
    assert fg._discount_pct() == 10.0


def test_the_amount_can_be_changed_before_we_approve(w):
    _fail()
    old = _open_gate(w).approval_id
    run(mb.change("E-1", _item(w).money_back_id, amount=8000.0, supplier_amount=5000.0))
    gate = _open_gate(w)
    assert gate.approval_id != old and "8,000.00 USD less, of which the supplier pays 5,000.00" in gate.summary
    assert _item(w).version == 2
    run(mb.change("E-1", _item(w).money_back_id, supplier_amount=0.0))
    assert "8,000.00 USD less, which PortLess bears" in _open_gate(w).summary
    with pytest.raises(svc.InvalidDealState):
        run(mb.change("E-1", _item(w).money_back_id, amount=70001.0))
    _decide(w)
    with pytest.raises(svc.InvalidDealState):
        run(mb.change("E-1", _item(w).money_back_id, amount=10.0))


def test_we_offer_no_lower_price(w):
    _fail()
    _decide(w, "REJECT")
    item = _item(w)
    assert item.status == "OFFERED" and item.amount == item.supplier_amount == 0 and fg.open_choices(item) == ["other_supplier", "cancel"]
    run(fg.offer(_h(w), item))  # twice: nothing new
    assert _kinds(w, "buyer") == ["qc_failed", "failed_goods_choice"]
    with pytest.raises(svc.InvalidDealState):
        _choose(w, "lower_price")


# -- the page ----------------------------------------------------------------------

def test_the_buyer_sees_and_makes_the_choice_on_its_page(w):
    item = _offered(w)
    party, kind, ctx, _s = w.told[-1]
    assert (party, kind, ctx["still"], ctx["released"]) == ("buyer", "failed_goods_choice", 70000.0, 30000.0)
    page = w.client.get(_url(w)).text
    for part in (FOUND, "USD 10,000.00", "USD 70,000.00", "USD 30,000.00", "Take the goods for less", "Get goods from another supplier"):
        assert part in page, part
    assert "Rice Mill" not in page and "Next Mill" not in page
    form = {"name": "Omar", "agree": "yes", "offer": item.money_back_id, "amount": "USD 10,000.00"}
    for wrong in ({"amount": "USD 1.00"}, {"offer": "MB-X"}, {"choice": "gift"}):
        _press(w, "choose", **{**form, "choice": "lower_price", **wrong})
        assert _item(w).status == "OFFERED"
    r = _press(w, "choose", **form, choice="lower_price")
    assert r.status_code == 303 and "choice_saved" in r.headers["location"]
    assert "choice_saved" in _press(w, "choose", **form, choice="lower_price").headers["location"] and w.returned == [10000.0]
    assert _item(w).status == "PAID" and _item(w).answered_by.startswith("Omar <")


@pytest.mark.parametrize("choice, words", [("other_supplier", "You chose goods from another supplier"), ("cancel", "The order is cancelled")])
def test_the_page_after_the_choice(w, choice, words):
    _offered(w)
    _choose(w, choice)
    assert words in w.client.get(_url(w)).text


# -- a lower price -------------------------------------------------------------------

def test_the_goods_travel_as_inspected_for_less(w):
    _offered(w)
    item = _choose(w, "lower_price")
    assert item.status == "PAID" and w.returned == [10000.0] and _status(w) == "QC_PASSED"
    assert run(chargebacks.total("D-1")) == 10000.0
    assert {"money_back", "supplier_deduction"} <= set(_kinds(w))
    assert run(fg.taken_as_inspected("D-1")).startswith("buyer took the goods as inspected")
    assert run(c._qc_proof("D-1"))["ext_ref"].startswith("buyer took")
    orders = run(w.orders.list_by_deal("D-1"))
    assert "for a lower price" in str(qc_status.compute("QC_PASSED", run(sc.get("D-1")), orders))
    assert "did not pass the inspection" in w.client.get(_url(w)).text
    assert run(fg.choose("E-1", item.money_back_id, "lower_price", "again")).money_back[-1].status == "PAID"
    assert w.returned == [10000.0]
    with pytest.raises(svc.InvalidDealState):
        run(mb.answer("E-1", item.money_back_id, agrees=True, by="x"))


def test_nobody_congratulates_the_buyer_and_the_loading_is_watched(w, monkeypatch):
    monkeypatch.setattr(compliance, "loading_check_required", lambda: True)
    _offered(w)
    _choose(w, "lower_price")
    w.told.clear()
    run(c.on_qc_passed(DomainEvent(topic=EventTopic.QC_PASSED, deal_id="D-1", payload={})))
    assert "qc_passed" not in _kinds(w)
    assert "FAILED_GOODS:loading" in [p[0] for p in w.problems]


def test_a_lower_price_that_portless_bears(w):
    _fail()
    run(mb.change("E-1", _item(w).money_back_id, supplier_amount=0.0))
    _decide(w)
    _choose(w, "lower_price")
    assert run(chargebacks.total("D-1")) == 0 and _status(w) == "QC_PASSED"


def test_a_payment_that_fails_goes_to_a_person_and_the_choice_counts(w, monkeypatch):
    _offered(w)
    monkeypatch.setattr(fg.mb, "pay", AsyncMock(side_effect=RuntimeError("provider down")))
    assert _choose(w, "lower_price").choice == "lower_price"
    assert any("provider down" in str(p) for p in _exceptions(w))


# -- another supplier -------------------------------------------------------------------

def test_another_supplier_takes_the_order_over(w):
    run(chargebacks.record("D-1", "reinspection", 300.0, ref="QC-2", reason="again"))
    _offered(w)
    item = _choose(w, "other_supplier")
    assert item.done_at is not None and _status(w) == "DISPUTE"
    assert ("supplier", "order_ended") in [(p, k) for p, k, *_ in w.told]
    rec = run(sc.get("D-1"))
    assert rec.round == 1 and rec.status == "requested" and rec.current.email == NEXT and rec.attempts[0].outcome == "failed_inspection"
    assert rec.po_ack is None and rec.qc_ready_status is None and rec.replaced_for == item.money_back_id
    assert run(w.docs.list_pos_by_deal("D-1")) == [] and run(chargebacks.total("D-1")) == 0
    assert run(playbooks.failed_inspections("D-1")) == 0 and _h(w).status == "FUNDED"
    assert run(sc.round_key("D-1")) == "-r1"
    page = w.client.get(_url(w, "supplier"))
    assert page.status_code == 200 and "780" in page.text and "Gulf" not in page.text
    run(sc.handle_supplier_reply("D-1", "DISPUTE", "We confirm the order at USD 780 per MT FOB.", "IN-1", NEXT))
    [gate] = _gates(w, "CONFIRM_SUPPLIER_ORDER")
    assert "take over the order whose goods failed" in gate.summary
    run(sc.record_confirmed("D-1", supplier_id="S2", price=780.0))
    assert _status(w) == "ESCROW_FUNDED" and "replacement_found" in _kinds(w, "buyer")
    run(fg.supplier_found("D-1"))  # the news twice
    assert _kinds(w, "buyer").count("replacement_found") == 1
    assert run(facts.buyer(_page(w), {}))["choice"] is None
    assert run(w.docs.get_pi_by_deal("D-1")).pi_id == "PI-1"


def test_the_new_goods_can_fail_too(w):
    _offered(w)
    first = _choose(w, "other_supplier")
    run(sc.record_confirmed("D-1", supplier_id="S2", price=780.0))
    run(w.docs.save_po(make(PoRecord, po_id="PO-2", deal_id="D-1", total_value=78000.0, agreed_price=780.0, currency="USD", quantity_mt=100.0)))
    for n in (3, 4):
        _inspected(w, f"QC-{n}", n)
    run(w.deals.save(run(w.deals.get("D-1")).model_copy(update={"status": "QC_FAILED"})))
    _fail("Live insects", "QC-4")
    item = _item(w)
    assert item.money_back_id != first.money_back_id and "no other supplier can take over" in _open_gate(w).summary
    _decide(w)
    assert fg.open_choices(_item(w)) == ["lower_price", "cancel"]


def test_nobody_else_confirms(w):
    _offered(w)
    _choose(w, "other_supplier")
    run(sc.mark_and_advance("D-1", "declined", "no stock"))
    gate = _open_gate(w)
    assert "no other supplier could take the order over" in gate.summary and "PortLess still owes this to the buyer" in gate.summary
    assert _item(w).note == "no other supplier could take the order over" and w.problems == []


def test_the_other_supplier_is_gone_when_the_buyer_chooses_it(w):
    _offered(w)
    run(w.deals.save(run(w.deals.get("D-1")).model_copy(update={"supplier_offers": []})))
    _choose(w, "other_supplier")
    assert "no other supplier" in _open_gate(w).summary and len(run(w.docs.list_pos_by_deal("D-1"))) == 1


def test_no_other_supplier_when_the_first_was_paid_something(w):
    deal = run(w.deals.get("D-1"))
    assert run(fg.replacement(deal))["supplier_id"] == "S2"
    run(w.money.save_payout(make(PayoutRecord, payout_id="P1", deal_id="D-1", status="COMPLETED", amount=100.0)))
    assert run(fg.replacement(deal)) is None


def test_who_cannot_take_over(w, monkeypatch):
    deal = run(w.deals.get("D-1"))
    dear = deal.model_copy(update={"supplier_offers": [make(SupplierOffer, supplier_id="S3", company_name="Dear", email="a@dear.test",
                                                            fob_price_usd_per_mt=990.0)]})
    assert run(sc.next_supplier(dear)) is None
    mute = deal.model_copy(update={"supplier_offers": [make(SupplierOffer, supplier_id="S3", company_name="Mute", email=None,
                                                            fob_price_usd_per_mt=700.0)]})
    assert run(sc.next_supplier(mute)) is None
    for p in deal.parties:
        p.contact_source = "operator"
    assert run(sc.next_supplier(deal)) is None
    monkeypatch.setenv("SUPPLIER_CONFIRMATION_REQUIRED", "false")
    assert run(fg.replacement(deal)) is None


def test_an_order_from_before_the_confirmation_step(w):
    sc.reset_for_tests()
    _offered(w)
    _choose(w, "other_supplier")
    rec = run(sc.get("D-1"))
    assert rec.round == 1 and rec.current.supplier_id == "S2" and len(rec.attempts) == 2


def test_nobody_found_without_such_a_choice_does_nothing(w):
    run(fg.nobody_found("D-1"))
    run(fg.nobody_found("D-404"))
    assert _gates(w, "REFUND_ESCROW") == []


# -- cancel ------------------------------------------------------------------------------

def test_cancelled_and_the_paid_out_part_is_not_forgotten(w):
    _offered(w)
    _choose(w, "cancel")
    gate = _decide(w)
    assert "The buyer asks to refund 70,000.00 USD" in gate.summary and "30,000.00 USD. PortLess still owes this" in gate.summary
    hold = _h(w)
    assert hold.status == "REFUNDED" and _status(w) == "REFUNDED"
    owed = hold.money_back[-1]
    assert owed.status == "AGREED" and owed.amount == 30000.0 and not owed.inspection and owed.why
    assert any("still owed to the buyer" in str(p) for p in _exceptions(w))
    run(fg.refunded(hold))
    assert len(_h(w).money_back) == 2
    w.told.clear()
    run(mb.record("E-1", owed.money_back_id, outcome="bank", reference="NEFT-1"))
    assert _h(w).money_back[-1].status == "PAID" and _kinds(w) == ["money_back"]
    assert run(chargebacks.total("D-1")) == 0


def test_nothing_paid_out_leaves_nothing_owed(w):
    _escrow(w, paid=0)
    _fail()
    assert "still owed" not in _open_gate(w).summary
    _decide(w)
    _choose(w, "cancel")
    assert "PortLess still owes" not in _decide(w).summary
    assert len(_h(w).money_back) == 1


def test_a_refund_without_failed_goods_adds_nothing(w):
    hold = _h(w)
    assert run(fg.refunded(hold)) is hold


# -- silence -------------------------------------------------------------------------------

def test_a_reminder_then_silence_cancels(w, monkeypatch):
    _offered(w)
    assert run(fg.sweep()) == 0
    _later(w, offered_at=timedelta(days=4, hours=1))
    assert run(fg.sweep()) == 1 and run(fg.sweep()) == 0
    assert w.told[-1][1] == "failed_goods_choice" and w.told[-1][2]["reminder"] is True
    _later(w, offered_at=timedelta(days=3))
    monkeypatch.setattr(kill_switch, "is_paused", AsyncMock(return_value=True))
    assert run(fg.sweep()) == 0
    monkeypatch.setattr(kill_switch, "is_paused", AsyncMock(return_value=False))
    assert run(fg.sweep()) == 1
    assert _item(w).choice == "cancel" and "no answer in time" in _open_gate(w).summary


def test_a_step_that_was_cut_off_is_finished(w, monkeypatch):
    _offered(w)
    real = fg._carry_out
    monkeypatch.setattr(fg, "_carry_out", AsyncMock(side_effect=RuntimeError("stopped")))
    _choose(w, "cancel")
    monkeypatch.setattr(fg, "_carry_out", real)
    assert run(fg.sweep()) == 0  # it may still be running
    _later(w, answered_at=timedelta(minutes=16))
    assert run(fg.sweep()) == 1 and _open_gate(w) and run(fg.sweep()) == 0


def test_the_money_went_back_but_the_order_stood_still(w, monkeypatch):
    _offered(w)
    real = fg.go_on
    monkeypatch.setattr(fg, "go_on", AsyncMock(side_effect=RuntimeError("stopped")))
    _choose(w, "lower_price")
    assert _status(w) == "DISPUTE" and _item(w).status == "PAID"
    monkeypatch.setattr(fg, "go_on", real)
    _later(w, answered_at=timedelta(minutes=16))
    assert run(fg.sweep()) == 1 and _status(w) == "QC_PASSED" and run(fg.sweep()) == 0


def test_one_bad_order_does_not_stop_the_others(w, monkeypatch):
    _offered(w)
    monkeypatch.setattr(fg, "_look_after", AsyncMock(side_effect=RuntimeError("x")))
    assert run(fg.sweep()) == 0


def test_a_disputed_escrow_is_opened_again(w):
    _offered(w)
    run(w.money.save_hold(_h(w).model_copy(update={"disputed": True})))
    _choose(w, "lower_price")
    assert _h(w).disputed is False and _status(w) == "QC_PASSED"


def test_a_disputed_escrow_is_opened_again_for_the_next_supplier(w):
    _offered(w)
    run(w.money.save_hold(_h(w).model_copy(update={"disputed": True})))
    _choose(w, "other_supplier")
    run(sc.record_confirmed("D-1", supplier_id="S2", price=780.0))
    assert _h(w).disputed is False


def test_cancel_after_the_order_ended_another_way(w):
    _offered(w)
    run(w.deals.save(run(w.deals.get("D-1")).model_copy(update={"status": "REFUNDED"})))
    _choose(w, "cancel")
    assert [g for g in _gates(w, "REFUND_ESCROW") if g.status == "PENDING"] == []


def test_going_on_twice_or_after_the_deal_moved(w):
    _offered(w)
    item = _choose(w, "lower_price")
    run(fg.go_on(_h(w), item))
    assert _status(w) == "QC_PASSED" and run(fg.taken_as_inspected("D-404")) is None


def test_an_escrow_without_failed_goods_is_left_alone(w):
    assert run(fg.sweep()) == 0


def test_the_same_news_after_the_offer_and_a_repeated_step_change_nothing(w):
    run(w.orders.save(make(ThirdPartyOrderRecord, tpo_id="SP-1", deal_id="D-1", order_type="SPACE", provider="maersk", status="CANCELLED")))
    _offered(w)
    assert run(fg.start(run(w.deals.get("D-1")), "QC-2", FOUND)) is True and _item(w).status == "OFFERED"
    item = _choose(w, "other_supplier")
    assert run(fg._replace(_h(w), item)) is True and run(sc.get("D-1")).round == 1
    assert run(w.orders.get("SP-1")).superseded is False


# -- words ----------------------------------------------------------------------------------

def test_findings_that_name_the_supplier_stay_with_us(w):
    deal = run(w.deals.get("D-1"))
    assert notifications.for_buyer(deal, FOUND) == FOUND and notifications.for_buyer(deal, None) == ""
    assert notifications.for_buyer(deal, "Lot of Rice Mill Secret is wet") == ""
    assert notifications.for_buyer(deal, "Checked in Karnal, wet") == ""


def test_the_escrow_line_and_the_evidence(w):
    _fail()
    assert "your approval" in escrow_status.compute(_h(w))[1]
    _decide(w)
    assert "waiting for the buyer" in escrow_status.compute(_h(w))[1]
    _choose(w, "lower_price")
    assert "did not pass the inspection" in str(run(evidence.build_timeline("D-1")))


def test_staff_relay_the_choice(w):
    _offered(w)
    client, url = _staff(w), f"/escrow-guard/escrows/E-1/money-back/{_item(w).money_back_id}/answer"
    assert client.post(url, json={"reason": "by phone"}).status_code == 422
    assert client.post(url, json={"choice": "lower_price", "reason": "by phone"}).status_code == 200
    assert _item(w).choice == "lower_price" and _item(w).answered_by.startswith("relayed by")


def test_the_loading_record_of_the_old_goods_is_forgotten(w):
    rec = run(compliance.get_record("D-1"))
    rec.loading = make(compliance.LoadingRecord)
    run(compliance.save_record(rec))
    run(compliance.forget_loading("D-1"))
    run(compliance.forget_loading("D-1"))
    assert run(compliance.get_record("D-1")).loading is None


@pytest.mark.parametrize("database", [False, True])
def test_charges_of_an_ended_order_no_longer_count(database):
    from mongomock_motor import AsyncMongoMockClient
    chargebacks.set_collection_for_tests(AsyncMongoMockClient()["t"]["chargebacks"] if database else None)
    try:
        async def go():
            await chargebacks.record("END-1", "reinspection", 300.0, ref="QC-1", reason="again")
            await chargebacks.record("END-2", "reinspection", 200.0, ref="QC-2", reason="again")
            await chargebacks.close("END-1", "the order ended")
            await chargebacks.close("END-1", "a second time")
            first = await chargebacks.total("END-1")
            await chargebacks.record("END-1", "reinspection", 50.0, ref="QC-3", reason="the next supplier")
            return first, await chargebacks.total("END-1"), await chargebacks.total("END-2")
        assert run(go()) == (0, 50.0, 200.0)
    finally:
        chargebacks._memory[:] = [r for r in chargebacks._memory if not r["deal_id"].startswith("END-")]
        chargebacks.set_collection_for_tests(None)
