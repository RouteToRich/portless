"""Space on a ship reserved before the goods are loaded (services/shield_link/space.py)."""
from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from services.carrier_sandbox import main as carrier_sim, maersk as maersk_sim
from services.deals import service as deals
from services.deals.schemas import SupplierLeg, UpdateStatusRequest
from services.escrow_guard import service as escrow
from services.hitl_approval import callbacks, service as hitl
from services.hitl_approval.schemas import ResolveApprovalRequest
from services.shield_link import service as sl, space
from services.shield_link.router import router as shield_routes
from services.shield_link.schemas import ManualFreightRequest, ThirdPartyOrderRecord
from shared.auth.dependencies import require_portless
from shared.connectors import maersk as maersk_mod
from shared.connectors.payments import ConnectorError
from shared.domain.enums import DealStatus
from shared.domain.events import DomainEvent, EventTopic
from shared.orchestration import catch_up, compliance, continuations as c, deal_watcher, freight_status, resume, trade_brief
from tests.factories import make, run
from tests.test_portal_outside import F1, FWD, RFQ, _booking, mail, out  # noqa: F401
from tests.test_private_pages import _deal, _gates, _url, world  # noqa: F401

TODAY = datetime.now(UTC).date()
STAFF = NS(email="desk@portless.test", user_id="U1")


def _day(n):
    return (TODAY + timedelta(days=n)).isoformat()


@pytest.fixture
def w(world, monkeypatch):  # noqa: F811
    """An order whose inspection is booked in four days; Maersk is the simulator, approvals are carried out."""
    monkeypatch.setenv("FREIGHT_RESERVE_BEFORE_LOADING", "true")
    monkeypatch.setenv("CARRIER_SANDBOX_PROVIDERS", "maersk")
    monkeypatch.setenv("MAERSK_CARRIER_SERVICE_CODE", "FL1")
    monkeypatch.setattr(hitl, "execute_callback", callbacks.execute_callback)
    maersk_mod._TOKENS.clear()
    carrier_sim.reset()
    compliance.reset_for_tests()
    world.events, world.told = [], []

    async def emit(topic, deal_id, payload):
        world.events.append((topic, payload))
    monkeypatch.setattr(sl, "_emit", emit)
    monkeypatch.setattr(deals, "_emit_event", AsyncMock())

    async def notice(deal_id, party, kind, context, *, suffix="", deal=None):
        world.told.append((party, kind, context, suffix))
    monkeypatch.setattr("shared.orchestration.notifications.notify_party", notice)
    monkeypatch.setattr(c, "_issue_document", AsyncMock())
    monkeypatch.setattr(c, "_tranche_gate", AsyncMock())
    run(_deal(world, "SUPPLIER_DISPATCH_READY"))
    _inspection(world, 4)
    yield world
    carrier_sim.reset()
    compliance.reset_for_tests()


def _inspection(w, days, tpo_id="QC-1", **kw):
    run(w.orders.save(make(ThirdPartyOrderRecord, tpo_id=tpo_id, deal_id="D-1", order_type="QC", provider="qima", status="BOOKED",
                           inspection_type="PSI", inspection_date=_day(days), **kw)))


def _d(w):
    return run(w.deals.get("D-1"))


def _approve(w, decision="APPROVE"):
    [gate] = [g for g in _gates(w, space.ACTION) if g.status == "PENDING"]
    run(hitl.resolve_approval(gate.approval_id, ResolveApprovalRequest(decision=decision, resolved_by="owner@portless.test")))
    return run(w.gates.get(gate.approval_id))


def _reserve(w):
    run(space.ask("D-1"))
    _approve(w)
    held = run(space.live("D-1"))
    assert held is not None
    return held


def _problems(w):
    return [p for t, p in w.events if t == EventTopic.DEAL_EXCEPTION]


def _passed(w):
    run(_deal(w, "QC_PASSED"))
    loading = NS(container_numbers=["MSKU1111111"], seal_numbers=["S-1"], loaded_quantity_mt=100.0)
    run(c._qc_tranche_and_freight(_d(w), {}, loading=loading))


# -- the question ---------------------------------------------------------------------

def test_a_person_is_asked_once_the_inspection_is_booked(w):
    run(c.on_qc_booked(DomainEvent(topic=EventTopic.QC_BOOKED, deal_id="D-1", payload={"tpo_id": "QC-1"})))
    run(space.ask("D-1"))  # the same news twice
    [gate] = _gates(w, space.ACTION)
    assert gate.status == "PENDING" and gate.autonomy_level == "L0"
    assert _day(4) in gate.summary and _day(11) in gate.summary and "can cost a fee" in gate.summary
    assert gate.callback_payload["expected_departure_date"] == _day(11) and gate.callback_payload["destination_port"] == "Jebel Ali"
    assert run(space.live("D-1")) is None


@pytest.mark.parametrize("status", ["PO_ISSUED", "QC_PASSED", "IN_TRANSIT"])
def test_nothing_is_asked_at_another_moment(w, status):
    run(_deal(w, status))
    assert run(space.ask("D-1")) is None and not _gates(w, space.ACTION)


def test_nothing_is_asked_when_switched_off_or_without_an_inspection(w, monkeypatch):
    monkeypatch.setenv("FREIGHT_RESERVE_BEFORE_LOADING", "false")
    assert run(space.ask("D-1")) is None and run(space.check(_d(w))) is None and run(space.expected(_d(w))) is None
    monkeypatch.setenv("FREIGHT_RESERVE_BEFORE_LOADING", "true")
    w.orders._store.clear()
    assert run(space.ask("D-1")) is None and run(space.expected(_d(w))) is None


def test_several_suppliers_wait_for_the_last_inspection(w):
    legs = [make(SupplierLeg, leg_id=f"LEG-{n}", supplier_id=f"S{n}", company_name=f"Mill {n}", email=f"m{n}@mill.test", quantity_mt=50.0,
                 status="confirmed") for n in (1, 2)]
    run(_deal(w, "SUPPLIER_DISPATCH_READY", supplier_legs=legs))
    w.orders._store.clear()
    _inspection(w, 4, "QC-1", leg_id="LEG-1")
    assert run(space.ask("D-1")) is None
    _inspection(w, 9, "QC-2", leg_id="LEG-2")
    assert _day(16) in run(space.ask("D-1")).summary


def test_every_supplier_of_the_order_gets_the_booking(w, monkeypatch):
    legs = [make(SupplierLeg, leg_id=f"LEG-{n}", supplier_id=f"S{n}", company_name=f"Mill {n}", email=f"m{n}@mill.test", quantity_mt=50.0,
                 status="confirmed") for n in (1, 2)]
    run(_deal(w, "SUPPLIER_DISPATCH_READY", supplier_legs=legs))
    tell = AsyncMock()
    monkeypatch.setattr("shared.orchestration.supplier_legs.tell", tell)
    from shared.orchestration import notifications
    run(notifications.notify_ship_space(_d(w), make(ThirdPartyOrderRecord, tpo_id="FRT-1", ext_ref="BK-1", carrier="MAEU", etd=_day(11))))
    assert [x.args[1].leg_id for x in tell.await_args_list] == ["LEG-1", "LEG-2"] and "BK-1" in tell.await_args.args[3]


def test_a_later_inspection_asks_again_with_the_new_date(w):
    run(space.ask("D-1"))
    _inspection(w, 8)
    run(space.ask("D-1"))
    old, new = sorted(_gates(w, space.ACTION), key=lambda g: g.created_at)
    assert old.status == "REJECTED" and old.resolved_by == "system:superseded" and new.status == "PENDING" and _day(15) in new.summary


def test_a_no_costs_nothing(w):
    run(space.ask("D-1"))
    _approve(w, "REJECT")
    run(space.ask("D-1"))
    assert len(_gates(w, space.ACTION)) == 1 and not _problems(w) and _d(w).status == DealStatus.SUPPLIER_DISPATCH_READY
    _passed(w)
    [gate] = _gates(w, "BOOK_FREIGHT")
    assert gate.status == "PENDING" and "space_tpo_id" not in gate.callback_payload  # booked after the loading, as before


# -- reserving --------------------------------------------------------------------------

def test_approved_space_is_booked_and_nothing_else_moves(w):
    held = _reserve(w)
    assert held.order_type == "SPACE" and held.booking_status == "CONFIRMED" and held.vessel == "MAERSK SANDBOX" and held.etd == _day(11)
    assert maersk_sim.STATE.bookings[held.ext_ref]["expectedDepartureDate"] == _day(11)
    assert _d(w).status == DealStatus.SUPPLIER_DISPATCH_READY
    assert not [t for t, _ in w.events if t in (EventTopic.FREIGHT_BOOKED, EventTopic.FREIGHT_BOOKING_UPDATED)]
    [(party, kind, facts, _s)] = w.told
    assert (party, kind, facts["ext_ref"], facts["cancelled"]) == ("supplier", "ship_space", held.ext_ref, False)
    # nothing that follows a shipment sees it
    assert freight_status.compute("SUPPLIER_DISPATCH_READY", [held]) == (None, None)
    assert "carrier_booking" not in run(trade_brief.brief("D-1"))
    assert run(catch_up.fact_ahead(NS(deal_id="D-1", status="QC_PASSED"))) is None
    with pytest.raises(sl.TpoNotFoundError):
        run(sl.record_milestone(held.ext_ref, NS(milestone="DEPARTED")))
    with pytest.raises(sl.TpoNotFoundError):
        run(sl.handle_freight_milestone(held.ext_ref, NS(milestone="DEPARTED"), {}, b"", require_signature=False))
    assert run(sl.poll_tracking("D-1"))["status"] == "no_booking"


def test_the_approval_carried_out_twice_books_once(w):
    run(space.ask("D-1"))
    payload = _approve(w).callback_payload
    assert run(space.reserve(payload)).tpo_id == run(space.live("D-1")).tpo_id and len(maersk_sim.STATE.bookings) == 1


def test_a_late_approval_books_nothing(w):
    run(space.ask("D-1"))
    [gate] = _gates(w, space.ACTION)
    run(_deal(w, "QC_PASSED"))
    with pytest.raises(sl.InvalidDealState):
        run(space.reserve(gate.callback_payload))
    assert not maersk_sim.STATE.bookings


def test_a_moved_inspection_moves_the_space_and_keeps_the_old_one_until_the_new_is_sure(w, monkeypatch):
    old = _reserve(w)
    assert run(space.ask("D-1")) is None
    _inspection(w, 10)
    assert run(space.check(_d(w))) == "asked"
    [gate] = [g for g in _gates(w, space.ACTION) if g.status == "PENDING"]
    assert "Move the space" in gate.summary and old.ext_ref in gate.summary
    refuse = AsyncMock(side_effect=ConnectorError("no space"))
    with monkeypatch.context() as m:
        m.setattr(maersk_mod.MaerskConnector, "book", refuse)
        with pytest.raises(sl.ConnectorCallError):
            run(space.reserve(gate.callback_payload))
    assert run(space.live("D-1")).ext_ref == old.ext_ref
    _approve(w)
    new = run(space.live("D-1"))
    assert new.ext_ref != old.ext_ref and new.etd == _day(17) and maersk_sim.STATE.bookings[old.ext_ref]["bookingStatus"] == "CANCELLED"


# -- the goods passed ----------------------------------------------------------------------

def test_the_loaded_goods_travel_in_the_reserved_space_without_another_approval(w):
    held = _reserve(w)
    _passed(w)
    [gate] = _gates(w, "BOOK_FREIGHT")
    assert gate.status == "AUTO_APPROVED" and held.ext_ref in gate.summary and len(maersk_sim.STATE.bookings) == 1
    [order] = [o for o in run(w.orders.list_by_deal("D-1")) if o.order_type != "QC"]
    assert order.order_type == "FREIGHT" and order.ext_ref == held.ext_ref and run(space.live("D-1")) is None
    assert {"equipment_reference": "MSKU1111111", "seal": "S-1"}.items() <= order.containers[0].items()
    assert _d(w).status == DealStatus.IN_TRANSIT
    [booked] = [p for t, p in w.events if t == EventTopic.FREIGHT_BOOKED]
    assert booked["ext_ref"] == held.ext_ref and booked["vessel"] == "MAERSK SANDBOX"
    run(c._qc_tranche_and_freight(_d(w), {}))  # the pass announced a second time
    assert len(_gates(w, "BOOK_FREIGHT")) == 1


def test_a_compliance_question_still_needs_a_person(w, monkeypatch):
    _reserve(w)
    monkeypatch.setattr(compliance, "hold_flags", AsyncMock(return_value=["compliance:qty_differs"]))
    _passed(w)
    [gate] = _gates(w, "BOOK_FREIGHT")
    assert gate.status == "PENDING" and gate.autonomy_level == "L0" and _d(w).status == DealStatus.QC_PASSED


def test_a_level_set_by_staff_stands(w, monkeypatch):
    monkeypatch.setenv("AUTONOMY_BOOK_FREIGHT", "L0")
    _reserve(w)
    _passed(w)
    assert _gates(w, "BOOK_FREIGHT")[0].status == "PENDING"


def test_a_ship_that_left_is_not_used_and_the_freight_is_booked_anew(w, monkeypatch):
    held = _reserve(w)
    maersk_sim.STATE.bookings[held.ext_ref]["transportPlan"][0]["plannedDepartureDate"] = f"{_day(-1)}T00:00:00Z"
    _passed(w)
    [gate] = _gates(w, "BOOK_FREIGHT")
    assert gate.status == "PENDING" and "space_tpo_id" not in gate.callback_payload and run(space.live("D-1")) is None


def test_space_lost_before_the_approval_is_booked_again_on_continue(w, monkeypatch):
    monkeypatch.setenv("AUTONOMY_BOOK_FREIGHT", "L0")
    _reserve(w)
    _passed(w)
    [gate] = _gates(w, "BOOK_FREIGHT")
    run(space.cancel_by_hand("D-1", reason="the line cancelled it"))
    with pytest.raises(sl.InvalidDealState, match="space is gone"):
        run(sl.book_freight(sl.FreightBookingRequest(**gate.callback_payload)))
    monkeypatch.setattr("services.escrow_guard.money_back.check_loading", AsyncMock())
    monkeypatch.setattr(c, "_generate_documents", AsyncMock())
    run(resume._step(_d(w), "QC_PASSED"))
    assert any("space_tpo_id" not in g.callback_payload for g in _gates(w, "BOOK_FREIGHT"))


# -- given back ------------------------------------------------------------------------------

@pytest.mark.parametrize("status", [DealStatus.QC_FAILED, DealStatus.DISPUTE])
def test_failed_goods_give_the_space_back_at_the_carrier(w, status):
    held = _reserve(w)
    run(_deal(w, "SUPPLIER_DISPATCH_READY" if status == DealStatus.QC_FAILED else "QC_FAILED"))
    run(deals.update_status("D-1", UpdateStatusRequest(target_status=status, reason="moist")))
    assert maersk_sim.STATE.bookings[held.ext_ref]["bookingStatus"] == "CANCELLED" and run(space.live("D-1")) is None
    assert w.told[-1][2]["cancelled"] is True and not _problems(w)
    assert run(space.release("D-1", "again")) == 0


def test_an_open_question_is_withdrawn_when_the_goods_fail(w):
    run(space.ask("D-1"))
    run(deals.update_status("D-1", UpdateStatusRequest(target_status=DealStatus.QC_FAILED, reason="moist")))
    assert _gates(w, space.ACTION)[0].status == "REJECTED"


def test_a_carrier_that_refuses_the_cancellation_becomes_a_task_for_a_person(w, monkeypatch):
    held = _reserve(w)
    monkeypatch.setattr(maersk_mod.MaerskConnector, "cancel", AsyncMock(side_effect=ConnectorError("too late")))
    run(space.release("D-1", "the goods failed the inspection"))
    [p] = _problems(w)
    assert held.ext_ref in p["error"] and "too late" in p["error"] and run(space.view("D-1"))["space"]["tell_carrier"]


def test_a_failing_release_never_stops_the_deal(w, monkeypatch):
    monkeypatch.setattr(space, "release", AsyncMock(side_effect=RuntimeError("down")))
    run(deals.update_status("D-1", UpdateStatusRequest(target_status=DealStatus.QC_FAILED, reason="moist")))
    assert _d(w).status == DealStatus.QC_FAILED


def test_the_fee_counts_in_the_costs_of_the_deal(w, monkeypatch):
    _reserve(w)
    run(space.cancel_by_hand("D-1", reason="the goods failed", fee_usd=250.0))
    from agents.negotiation_agent.repository import get_repository as neg
    s = run(neg().get_session_by_deal("D-1"))
    run(neg().save_session(s.model_copy(update={"cost_sheet": {"lines": [], "quantity_mt": 100.0}})))
    costs, basis = run(escrow._order_costs("D-1", 100000.0))
    assert costs["ship_space_cancelled"] == 250.0 and basis["ship_space_cancelled"] == "actual"
    run(space.record_fee("D-1", fee_usd=300.0, evidence="invoice 12"))
    assert run(escrow._order_costs("D-1", 100000.0))[0]["ship_space_cancelled"] == 300.0


# -- the watcher -------------------------------------------------------------------------------

def test_the_watcher_asks_when_the_event_was_lost(w):
    counts = {}
    run(deal_watcher._sweep_ship_space(_d(w), datetime.now(UTC), counts))
    assert counts == {"ship_space_asked": 1} and len(_gates(w, space.ACTION)) == 1


def test_another_ship_or_date_is_told_to_the_supplier(w):
    held = _reserve(w)
    maersk_sim.STATE.bookings[held.ext_ref]["transportPlan"][0]["vesselName"] = "MAERSK LATER"
    assert run(space.check(_d(w), force=True)) is None
    assert w.told[-1][2]["vessel"] == "MAERSK LATER" and len(w.told) == 2
    run(space.check(_d(w)))  # read a moment ago
    assert len(w.told) == 2


def test_a_refused_reservation_goes_to_a_person(w):
    held = _reserve(w)
    maersk_sim.STATE.bookings[held.ext_ref]["bookingStatus"] = "REJECTED"
    assert run(space.check(_d(w), force=True)) == "refused"
    assert "rejected the reserved space" in _problems(w)[0]["error"] and run(space.live("D-1")) is None


def test_a_ship_about_to_leave_without_the_goods_is_reported_once_and_then_given_up(w):
    held = _reserve(w)
    run(w.orders.save(held.model_copy(update={"etd": _day(1), "last_polled_at": datetime.now(UTC)})))
    run(_deal(w, "QC_PASSED"))
    assert run(space.check(_d(w))) == "leaves_soon" and run(space.check(_d(w))) is None
    assert "not loaded yet" in _problems(w)[0]["error"] and len(_problems(w)) == 1
    assert run(space.check(_d(w), datetime.now(UTC) + timedelta(days=3))) == "missed" and run(space.live("D-1")) is None


def test_a_carrier_that_does_not_answer_changes_nothing(w, monkeypatch):
    held = _reserve(w)
    monkeypatch.setattr(maersk_mod.MaerskConnector, "status", AsyncMock(side_effect=ConnectorError("timeout")))
    assert run(space.check(_d(w), force=True)) is None and run(space.live("D-1")).ext_ref == held.ext_ref


def test_the_watcher_survives_a_fault(w, monkeypatch):
    monkeypatch.setattr(space, "check", AsyncMock(side_effect=RuntimeError("x")))
    counts = {}
    run(deal_watcher._sweep_ship_space(_d(w), datetime.now(UTC), counts))
    assert counts == {}


def test_a_stub_answer_and_a_wrong_setting_are_harmless(w, monkeypatch):
    held = _reserve(w)
    monkeypatch.delenv("CARRIER_SANDBOX_PROVIDERS")
    assert run(space._read(held)) == held
    monkeypatch.setenv("FREIGHT_SPACE_DAYS_AFTER_INSPECTION", "x")
    assert space.days_after_inspection() == 7 and space._date("soon") is None


# -- by hand, the pages and the addresses ---------------------------------------------------------

HAND = {"carrier": "Hapag-Lloyd", "booking_reference": "HL-9", "vessel": "Berlin", "etd": _day(12), "eta": _day(30), "evidence": "mail of the agent",
        "cost_usd": 4000}


@pytest.fixture
def api(w):
    app = FastAPI()
    app.include_router(shield_routes)
    app.dependency_overrides[require_portless] = lambda: STAFF
    return TestClient(app)


def test_space_from_a_forwarder_is_entered_used_and_never_cancelled_by_us(w, api):
    first = _reserve(w)
    r = api.post("/shield-link/deals/D-1/space", json=HAND)
    assert r.status_code == 201 and r.json()["space"]["booking_reference"] == "HL-9" and r.json()["space"]["held"]
    assert maersk_sim.STATE.bookings[first.ext_ref]["bookingStatus"] == "CANCELLED"
    assert api.post("/shield-link/deals/D-1/space", json=HAND).status_code == 201
    assert len([o for o in run(w.orders.list_by_deal("D-1")) if o.order_type == "SPACE"]) == 2
    _passed(w)
    [booked] = [p for t, p in w.events if t == EventTopic.FREIGHT_BOOKED]
    assert booked["provider"] == "Hapag-Lloyd" and booked["ext_ref"] == "HL-9"
    assert _gates(w, "BOOK_FREIGHT")[0].callback_payload["freight_cost_usd"] == 4000


def test_giving_back_a_forwarders_space_asks_a_person_to_tell_it(w, api):
    api.post("/shield-link/deals/D-1/space", json=HAND)
    r = api.post("/shield-link/deals/D-1/space/cancel", json={"reason": "the goods are late", "fee_usd": 100})
    assert r.json()["space"]["cancel_fee_usd"] == 100 and not r.json()["space"]["held"] and "HL-9" in _problems(w)[0]["error"]
    assert api.post("/shield-link/deals/D-1/space/fee", json={"fee_usd": 120, "evidence": "invoice 4"}).json()["space"]["cancel_fee_usd"] == 120


def test_the_addresses_refuse_what_is_not_there(w, api):
    assert api.get("/shield-link/deals/D-1/space").json()["space"] is None
    assert api.post("/shield-link/deals/D-1/space/cancel", json={"reason": "nothing held"}).status_code == 404
    assert api.post("/shield-link/deals/D-1/space/fee", json={"fee_usd": 1, "evidence": "invoice"}).status_code == 404
    run(_deal(w, "PO_ISSUED"))
    assert api.post("/shield-link/deals/D-1/space", json=HAND).status_code == 422


def test_an_unknown_deal_is_not_found(w, api, monkeypatch):
    monkeypatch.setattr(space, "reserve_by_hand", AsyncMock(side_effect=sl.DealNotFoundError("D-9")))
    assert api.post("/shield-link/deals/D-9/space", json=HAND).status_code == 404


def test_the_carriers_message_reads_the_reservation(w, api):
    held = _reserve(w)
    maersk_sim.STATE.bookings[held.ext_ref]["transportPlan"][0]["vesselName"] = "MAERSK LATER"
    r = api.post("/shield-link/carrier/maersk/webhook", json={"carrierBookingReference": held.ext_ref})
    assert r.status_code == 200 and run(space.live("D-1")).vessel == "MAERSK LATER" and _d(w).status == DealStatus.SUPPLIER_DISPATCH_READY


def test_freight_booked_another_way_gives_the_space_back(w, monkeypatch):
    held = _reserve(w)
    run(_deal(w, "QC_PASSED"))
    monkeypatch.setenv("AUTONOMY_BOOK_FREIGHT", "L0")
    run(c._qc_tranche_and_freight(_d(w), {}))
    run(sl.book_freight_by_hand("D-1", ManualFreightRequest(**HAND), by="desk@portless.test"))
    assert maersk_sim.STATE.bookings[held.ext_ref]["bookingStatus"] == "CANCELLED" and _d(w).status == DealStatus.IN_TRANSIT


def test_a_forwarder_reserves_on_its_page(out, monkeypatch):  # noqa: F811
    monkeypatch.setenv("FREIGHT_RESERVE_BEFORE_LOADING", "true")
    monkeypatch.setattr(sl, "_emit", AsyncMock())
    quote = {"forwarder_id": "F1", "forwarder": "Fast Freight", "email": FWD, "rates": {"20GP": 1000}, "total_usd": 4000.0}
    out.at("SUPPLIER_DISPATCH_READY", freight_rfq={**RFQ, "quotes": [quote]})
    _inspection(out, 4)
    assert out.client.post("/portal/deals/D-1/forwarders/F1/choose").status_code == 200
    assert _day(11) in out.mail[-1].body and "can be cancelled" in out.mail[-1].body
    assert "on or after" in out.client.get(_url(out, F1)).text
    assert _booking(out, etd=_day(12)).status_code == 303
    held = run(space.live("D-1"))
    assert held.ext_ref == "BK-77" and held.provider_payload["total_usd"] == 4000
    text = out.client.get(_url(out, F1)).text
    assert "BK-77" in text and "The ship has left" not in text  # nothing of ours is on that ship yet


def test_the_words_to_the_supplier_name_neither_buyer_nor_port():
    from shared.orchestration.notifications import _TEMPLATES
    ctx = {"deal_id": "D-1", "supplier_name": "Mill", "carrier": "MAEU", "ext_ref": "BK-1", "vessel": "Star", "voyage": "1W", "etd": _day(11)}
    subject, body = _TEMPLATES["ship_space"](ctx)
    assert "BK-1" in body and "only after the inspector has passed" in body and "Jebel" not in body and "buyer" not in body.lower()
    assert "cancelled" in _TEMPLATES["ship_space"]({**ctx, "cancelled": True})[0]
