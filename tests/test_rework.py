"""Faults found during production: the supplier corrects and is inspected again (shared/orchestration/rework.py)."""
from __future__ import annotations

from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock

import pytest

from services.dealmaker.schemas import PoRecord
from services.deals.schemas import SupplierLeg
from services.shield_link import qc, service as sl
from services.shield_link.schemas import QcBookingRequest, QcNotReadyRequest, QcRescheduleRequest, ThirdPartyOrderRecord
from shared.connectors.qc_providers import ConnectorError, QimaConnector
from shared.domain.enums import QcStatus
from shared.domain.events import DomainEvent, EventTopic
from shared.orchestration import chargebacks, continuations as c, deal_watcher, notifications, playbooks, qc_schedule, qc_status, rework
from shared.orchestration import supplier_commitment as sc
from tests.factories import make, run
from tests.test_private_pages import _deal, _press, _url, world  # noqa: F401

NOW = datetime.now(UTC)
SOON, LATER = qc_schedule.earliest_inspection_date() + timedelta(days=4), qc_schedule.earliest_inspection_date() + timedelta(days=30)


@pytest.fixture
def w(world, monkeypatch):  # noqa: F811
    """An order in production: both inspections booked, the first one failed."""
    monkeypatch.setenv("QC_PROVIDERS_ENABLED", "qima")
    sc.reset_for_tests()
    chargebacks.set_collection_for_tests(None)
    deal_watcher._raised.clear()
    world.problems, world.told, world.events = [], [], []

    async def problem(deal_id, stage, error, extra=None):
        world.problems.append((stage, error, extra))
    monkeypatch.setattr(c, "_publish_exception", problem)

    async def emitted(deal_id, kind, detail, extra):
        world.problems.append((kind, detail, extra))
        return True
    monkeypatch.setattr(deal_watcher, "_emit_exception", emitted)

    async def notice(deal_id, party, kind, context, *, suffix="", deal=None):
        world.told.append((party, kind, context, suffix))
        return "E1"
    monkeypatch.setattr(notifications, "notify_party", notice)

    async def emit(topic, deal_id, payload):
        world.events.append((topic, payload))
    monkeypatch.setattr(sl, "_emit", emit)
    run(_deal(world, "SUPPLIER_DISPATCH_READY", inspection_types=["DUPRO", "PSI"]))
    run(sc._save(sc.Commitment(deal_id="D-1", agreed_price=640, quantity_mt=100, status="confirmed", po_ack="acknowledged",
                               qc_ready_status="received", qc_ready_date=LATER.isoformat())))
    _order(world, "QC-D1", "DUPRO", status="FAILED", qc_result="FAIL")
    _order(world, "QC-P1", "PSI", ext_ref="Q-P1", provider_order_number="R-1")
    yield world
    sc.reset_for_tests()
    chargebacks.set_collection_for_tests(None)


def _order(w, tpo_id, phase, **kw):
    order = make(ThirdPartyOrderRecord, **{"tpo_id": tpo_id, "deal_id": "D-1", "order_type": "QC", "provider": "qima", "status": "BOOKED",
                                           "inspection_type": phase, "created_at": NOW, **kw})
    run(w.orders.save(order))
    return order


def _result(result, tpo_id="QC-D1", notes="moisture 15%", phase="DUPRO"):
    run(c.on_qc_phase_result(DomainEvent(topic=EventTopic.QC_PHASE_RESULT, deal_id="D-1", payload={
        "inspection_type": phase, "result": result, "tpo_id": tpo_id, "notes": notes, "provider": "qima"})))


def _rec():
    return run(sc.get("D-1"))


def _orders(w, phase):
    return sorted((o for o in run(w.orders.list_by_deal("D-1")) if o.inspection_type == phase), key=lambda o: o.created_at)


def _failed_and_dated(w):
    _result("FAIL")
    out = run(sc.record_qc_readiness("D-1", SOON, by="supplier e-mail E9"))
    assert out["status"] == "booked"
    return _orders(w, "DUPRO")[-1]


def _sweep(w, days=0):
    counts = {"reminders": 0, "exceptions": 0}
    done = run(rework.sweep(run(w.deals.get("D-1")), NOW + timedelta(days=days), counts))
    return done, counts


def test_the_final_inspection_waits_and_the_supplier_is_asked_for_a_day(w):
    _result("FAIL")
    [final] = _orders(w, "PSI")
    assert final.status == "CANCELLED" and final.provider_payload["held_for_rework"]
    party, kind, ctx, _ = w.told[-1]
    assert (party, kind, ctx["stage"], ctx["notes"]) == ("supplier", "rework", "awaiting", "moisture 15%") and ctx["charge_usd"] > 0
    assert [t[1] for t in w.told if t[0] == "buyer"] == ["inspection_phase"] and not w.problems
    assert run(playbooks.failed_inspections("D-1")) == 0  # the round after a failed final inspection is untouched
    assert run(w.deals.get("D-1")).qc_status == QcStatus.AWAITING_READY_DATE


def test_no_final_inspection_can_be_booked_meanwhile(w):
    _result("FAIL")
    with pytest.raises(sl.InvalidDealState, match="failed the inspection during production"):
        run(sl.book_qc(QcBookingRequest(deal_id="D-1", goods_ready_date=LATER.isoformat()), reinspection=True))
    assert run(sc.book_qc_when_ready("D-1")) is None


def test_the_day_books_one_extra_inspection_at_the_suppliers_cost(w):
    extra = _failed_and_dated(w)
    assert extra.tpo_id != "QC-D1" and extra.status == "BOOKED" and extra.inspection_date == qc_schedule.next_business_day(SOON).isoformat()
    [charge] = run(chargebacks.listed("D-1"))
    assert charge["kind"] == "reinspection" and charge["ref"] == extra.tpo_id
    assert _rec().rework_status == "booked" and _rec().qc_ready_date == LATER.isoformat()  # the ready date of the whole lot is kept
    _result("FAIL")  # the first news once more
    assert _rec().rework_status == "booked" and len(_orders(w, "DUPRO")) == 2
    status, detail = qc_status.compute("SUPPLIER_DISPATCH_READY", _rec(), run(w.orders.list_by_deal("D-1")))
    assert status == QcStatus.REINSPECTION and extra.inspection_date in detail
    assert run(rework.ready("D-1", SOON.isoformat(), by="x"))["status"] == "not_waiting"


def test_no_charge_when_switched_off(w, monkeypatch):
    monkeypatch.setenv("SUPPLIER_REINSPECTION_CHARGE", "false")
    _failed_and_dated(w)
    assert not run(chargebacks.listed("D-1")) and w.told[-1][2].get("charge_usd") is None


def test_the_suppliers_reply_books_it(w):
    _result("FAIL")
    text = f"The goods are corrected and ready for inspection on {SOON.day} {SOON:%B %Y}."
    out = run(sc.handle_supplier_reply("D-1", "SUPPLIER_DISPATCH_READY", text, "E7"))
    assert "day to check the corrected goods" in out and len(_orders(w, "DUPRO")) == 2


def test_the_supplier_gives_the_day_on_its_page(w):
    run(w.docs.save_po(make(PoRecord, po_id="PO-1", deal_id="D-1", total_value=60000.0, currency="USD", quantity_mt=100.0)))
    _result("FAIL")
    html = w.client.get(_url(w, "supplier")).text
    assert "found faults" in html and "Date the corrected goods can be checked" in html
    _press(w, "site", role="supplier", ready_date=SOON.isoformat())
    assert len(_orders(w, "DUPRO")) == 2 and _rec().rework_status == "booked"
    assert "Date the corrected goods can be checked" not in w.client.get(_url(w, "supplier")).text


def test_after_the_pass_the_final_inspection_is_booked_for_the_known_day(w):
    extra = _failed_and_dated(w)
    run(w.orders.save(extra.model_copy(update={"status": "COMPLETED", "qc_result": "PASS"})))
    _result("PASS", extra.tpo_id)
    final = _orders(w, "PSI")[-1]
    assert final.tpo_id != "QC-P1" and final.status == "BOOKED" and final.goods_ready_date == LATER.isoformat()
    assert _rec().rework_status == "passed" and _sweep(w)[0] is False
    assert run(playbooks.failed_inspections("D-1")) == 0


def test_a_day_that_is_gone_is_asked_again(w):
    extra = _failed_and_dated(w)
    rec = _rec()
    rec.qc_ready_date = (NOW.date() - timedelta(days=2)).isoformat()
    run(sc._save(rec))
    _result("PASS", extra.tpo_id)
    assert w.told[-1][1] == "qc_readiness_request" and w.told[-1][2]["why"] == "corrected" and len(_orders(w, "PSI")) == 1
    assert run(sc.record_qc_readiness("D-1", LATER, by="supplier"))["status"] == "booked"
    assert len(_orders(w, "PSI")) == 2


def test_the_first_inspection_passing_changes_nothing(w):
    _result("PASS")
    assert _orders(w, "PSI")[0].status == "BOOKED" and _rec().rework_status is None


def test_a_second_failure_goes_to_a_person_who_can_give_another_day(w):
    extra = _failed_and_dated(w)
    run(w.orders.save(extra.model_copy(update={"status": "FAILED", "qc_result": "FAIL"})))
    _result("FAIL", extra.tpo_id)
    assert _rec().rework_status == "decide" and w.told[-1][2]["stage"] == "decide"
    assert w.problems[-1][0] == "DUPRO_FAILED_AGAIN" and "2 times" in w.problems[-1][1] and _sweep(w)[0] is True
    assert qc_status.compute("SUPPLIER_DISPATCH_READY", _rec(), [])[0] == QcStatus.RESULT_PENDING
    assert run(sc.handle_supplier_reply("D-1", "SUPPLIER_DISPATCH_READY", f"ready for inspection on {SOON.day} {SOON:%B %Y}", "E8")) is None
    assert run(sc.record_qc_readiness("D-1", LATER, by="operator:desk"))["status"] == "booked"
    assert len(_orders(w, "DUPRO")) == 3 and run(chargebacks.total("D-1")) == pytest.approx(2 * run(chargebacks.listed("D-1"))[0]["amount_usd"])


@pytest.mark.parametrize("answer", [ConnectorError("closed"), {"cancelled": False}])
def test_an_agency_that_cannot_cancel_becomes_a_task(w, monkeypatch, answer):
    monkeypatch.setattr(QimaConnector, "cancel", AsyncMock(side_effect=answer) if isinstance(answer, Exception) else AsyncMock(return_value=answer))
    _result("FAIL")
    assert w.problems[0][0] == "QC_CANCEL:QC-P1" and "R-1" in w.problems[0][1] and _orders(w, "PSI")[0].status == "CANCELLED"


def test_an_order_past_that_point_or_with_several_suppliers_goes_to_a_person(w):
    run(_deal(w, "QC_PASSED"))
    _result("FAIL")
    assert w.problems[-1][0] == "DUPRO_FAILED" and _rec().rework_status is None
    legs = [make(SupplierLeg, leg_id=f"LEG-{n}", supplier_id=f"S{n}", company_name="M", quantity_mt=50.0, status="confirmed") for n in (1, 2)]
    run(_deal(w, "SUPPLIER_DISPATCH_READY", supplier_legs=legs))
    _result("FAIL")
    assert _rec().rework_status is None


def test_a_fault_while_handling_it_is_reported(w, monkeypatch):
    monkeypatch.setattr(rework, "failed", AsyncMock(side_effect=RuntimeError("down")))
    out = AsyncMock()
    monkeypatch.setattr(c, "_emit_exception", out)
    _result("FAIL")
    assert out.await_args.args[1] == "DUPRO_FAIL→REWORK"


# -- the watcher -----------------------------------------------------------------------

def test_a_silent_supplier_is_reminded_then_called(w, monkeypatch):
    _result("FAIL")
    assert _sweep(w) == (True, {"reminders": 0, "exceptions": 0})
    assert _sweep(w, 4)[1]["reminders"] == 1 and w.told[-1][2]["reminder"] is True and w.told[-1][3].endswith("r1")
    assert _sweep(w, 40)[1]["exceptions"] == 1 and "has not said" in w.problems[-1][1]
    monkeypatch.setenv("DEAL_QC_READINESS_REMINDER_AFTER_HOURS", "often")
    assert _sweep(w, 4)[1]["reminders"] == 1


def test_steps_that_were_cut_off_are_finished(w, monkeypatch):
    _result("FAIL")
    with monkeypatch.context() as m:
        m.setattr(QimaConnector, "book", AsyncMock(side_effect=ConnectorError("busy")))
        with pytest.raises(sl.ConnectorCallError):
            run(sc.record_qc_readiness("D-1", SOON, by="staff"))
    assert _rec().rework_status == "awaiting"
    assert _sweep(w)[0] is True and _rec().rework_status == "booked"
    with monkeypatch.context() as m:
        m.setattr(rework, "_book_final", AsyncMock(side_effect=RuntimeError("cut off")))
        with pytest.raises(RuntimeError):
            run(rework.passed("D-1"))
    assert _sweep(w)[0] is True and _orders(w, "PSI")[-1].status == "BOOKED"


def test_an_extra_inspection_the_agency_cancelled_goes_to_a_person(w):
    extra = _failed_and_dated(w)
    assert _sweep(w)[0] is False
    run(w.orders.save(extra.model_copy(update={"status": "CANCELLED"})))
    assert _sweep(w)[0] is True and _rec().rework_status == "decide" and "agency cancelled" in w.problems[-1][1]


def test_the_watcher_leaves_a_waiting_order_to_it(w, monkeypatch):
    _result("FAIL")
    remind = AsyncMock()
    monkeypatch.setattr(notifications, "notify_qc_readiness_reminder", remind)
    counts = {"reminders": 0, "exceptions": 0}
    run(deal_watcher._sweep_dispatch_ready(run(w.deals.get("D-1")), NOW + timedelta(days=4), counts))
    run(deal_watcher._sweep_po_issued(run(w.deals.get("D-1")), NOW + timedelta(days=4), counts))
    assert counts["reminders"] == 2 and not remind.await_count


# -- visits that move ---------------------------------------------------------------------

@pytest.mark.parametrize("day", [None, LATER.isoformat()])
def test_a_wasted_visit_to_the_corrected_goods(w, day):
    extra = _failed_and_dated(w)
    out = run(qc.goods_not_ready(extra.tpo_id, QcNotReadyRequest(new_ready_date=day, notes="nothing to see")))
    if day:
        assert out["status"] == "booked" and _orders(w, "DUPRO")[-1].tpo_id == out["new_tpo_id"]
    else:
        assert out["status"] == "waiting_for_the_date" and _rec().rework_status == "awaiting" and "not ready" in w.told[-1][2]["notes"]


def test_a_moved_inspection_during_production_stays_one(w):
    extra = _failed_and_dated(w)
    new = run(qc.reschedule(extra.tpo_id, QcRescheduleRequest(inspection_date=LATER.isoformat(), reason="rain")))
    assert new.inspection_type == "DUPRO" and _orders(w, "DUPRO")[-1].inspection_date == qc_schedule.next_business_day(LATER).isoformat()


def test_a_correction_before_the_final_inspection_was_ever_booked(w, monkeypatch):
    w.orders._store.pop("QC-P1")
    run(_deal(w, "PO_ISSUED"))
    extra = _failed_and_dated(w)
    book = AsyncMock()
    monkeypatch.setattr(sc, "book_qc_when_ready", book)
    _result("PASS", extra.tpo_id)
    book.assert_awaited_once_with("D-1")


# -- the words ------------------------------------------------------------------------------

def test_the_supplier_hears_the_date_of_each_inspection(w):
    for phase, tpo_id in (("DUPRO", "QC-A"), ("PSI", "QC-B")):
        run(notifications.notify_qc_booked(run(w.deals.get("D-1")), {"inspection_type": phase, "tpo_id": tpo_id, "inspection_date": "2027-02-01"}, "PO-1"))
    (_, first, ctx, _), (_, second, _, _) = w.told[-2:]
    assert (first, second) == ("dupro_booked", "qc_booked")
    body = notifications._TEMPLATES["dupro_booked"]({**ctx, "deal_id": "D-1", "provider": "qima"})[1]
    assert "about 30% of the order quantity" in body and "100%" not in body


def test_the_rework_letters():
    t = notifications._TEMPLATES["rework"]
    ctx = {"deal_id": "D-1", "supplier_name": "Mill", "stage": "awaiting", "notes": "moisture 15%", "charge_usd": 300.0}
    subject, body = t(ctx)
    assert "moisture 15%" in body and "USD 300.00" in body and "final inspection is cancelled for now" in body
    assert t({**ctx, "reminder": True})[0].startswith("Reminder") and "your cost" not in t({**ctx, "charge_usd": None})[1]
    assert "again" in t({**ctx, "stage": "decide"})[0]
    ready = notifications._TEMPLATES["qc_readiness_request"]
    assert "corrected goods have passed" in ready({"deal_id": "D-1", "why": "corrected"})[1]
    buyer = notifications._TEMPLATES["inspection_phase"]
    base = {"deal_id": "D-1", "inspection_type": "DUPRO", "provider": "qima", "name": "Buyer"}
    assert "inspected again during production" in buyer({**base, "result": "FAIL"})[1] and "passed" in buyer({**base, "result": "PASS"})[1]
