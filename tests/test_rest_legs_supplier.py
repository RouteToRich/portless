"""Supplier legs: what each supplier of one order is told, reminded of, booked for and owed."""
from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

import services.deals.service  # noqa: F401
from services.dealmaker.repository import InMemoryDealMakerRepository
from services.dealmaker.schemas import PoRecord
from services.deals.repository import InMemoryFallbackRepository
from services.deals.schemas import DealRecord, DealStatus, SupplierLeg
from shared.domain.enums import PartyRole
from shared.domain.models import Party
from shared.orchestration import supplier_legs as sl
from tests.factories import make

NOW = datetime.now(UTC)
ID = "DEAL-L1"


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    for name in ("DEAL_PO_ACK_REMINDER_AFTER_HOURS", "DEAL_REMINDER_MAX"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("PO_ACK_REQUIRED", "true")


@pytest.fixture
def repo(monkeypatch):
    repo = InMemoryFallbackRepository()
    monkeypatch.setattr("services.deals.repository._repository", repo)
    return repo


@pytest.fixture
def orders(monkeypatch):
    repo = InMemoryDealMakerRepository()
    monkeypatch.setattr("services.dealmaker.repository.get_repository", lambda: repo)
    return repo


@pytest.fixture
def mails(monkeypatch):
    """(sent requests, what the e-mail history was told)"""
    box = SimpleNamespace(sent=[], history=AsyncMock(), outcome="sent")

    async def _send(req):
        box.sent.append(req)
        return SimpleNamespace(outcome=box.outcome)

    monkeypatch.setattr("services.email_gateway.sender.send_email", _send)
    monkeypatch.setattr("agents.negotiation_agent.email_history.record_deal_email", box.history)
    return box


@pytest.fixture
def published(monkeypatch):
    events = []

    class _Pub:
        async def publish(self, event):
            events.append(event)

    monkeypatch.setattr("shared.bus.get_publisher", lambda: _Pub())
    return events


def _leg(name, mt, price, **kw):
    base = dict(leg_id=f"LEG-{name}", supplier_id=f"S{name}", company_name=f"Mill{name}ford Foods",
                email=f"desk@mill{name.lower()}.invalid", quantity_mt=mt, price_usd_per_mt=price, status="confirmed")
    return SupplierLeg(**(base | kw))


def _deal(**kw):
    base = dict(deal_id=ID, operator_id="op", org_id="portless", hs_code="100630", market="AE", status=DealStatus.PO_ISSUED,
                created_at=NOW, updated_at=NOW, quantity_mt=1000.0, supplier_legs=[_leg("A", 800, 500), _leg("B", 200, 510)])
    return DealRecord(**(base | kw))


def _po(leg, mt, price):
    return make(PoRecord, po_id=f"PO-{leg}", deal_id=ID, leg_id=f"LEG-{leg}", quantity_mt=mt, agreed_price=price,
                total_value=mt * price, incoterm="FOB", port_of_loading="Mundra", delivery_deadline=date(2027, 3, 1))


# ------------------------------------------------------------------ reading


def test_a_deal_without_a_supplier_has_no_leg():
    assert sl.legs_for(_deal(supplier_legs=[])) == []


def test_stored_legs_are_used_before_the_derived_one():
    deal = _deal(winning_supplier_id="OTHER")
    assert [x.leg_id for x in sl.legs_for(deal)] == ["LEG-A", "LEG-B"]


def test_a_supplier_is_found_only_while_its_share_is_live():
    deal = _deal(supplier_legs=[_leg("A", 800, 500), _leg("B", 200, 510, status="declined")])
    assert sl.leg_of_supplier(deal, "SA").leg_id == "LEG-A"
    assert sl.leg_of_supplier(deal, "SB") is None


def test_the_average_price_is_weighted_by_tonnes():
    assert sl.average_price(_deal().supplier_legs) == 502.0
    assert sl.average_price([]) is None


def test_margin_over_all_legs_and_no_margin_without_a_buyer_price():
    legs = _deal().supplier_legs
    assert sl.total_margin_pct(legs, 1004.0) == 50.0
    assert sl.total_margin_pct(legs, 0.0) == -100.0
    assert sl.total_margin_pct([], 700.0) == -100.0


def test_times_without_a_zone_count_as_utc():
    assert sl._aware(None) is None
    assert sl._aware(datetime(2027, 1, 1)) == datetime(2027, 1, 1, tzinfo=UTC)


def test_the_order_margin_floor_falls_back_to_eight_percent(monkeypatch):
    monkeypatch.setattr("services.dealmaker.config.settings", object())
    assert sl.po_floor_pct() == 8.0


@pytest.mark.parametrize("name,value,call,expected", [
    ("DEAL_PO_ACK_REMINDER_AFTER_HOURS", "soon", sl.reminder_hours, 24.0),
    ("DEAL_PO_ACK_REMINDER_AFTER_HOURS", "6", sl.reminder_hours, 6.0),
    ("DEAL_REMINDER_MAX", "many", sl.reminder_max, 3),
    ("DEAL_REMINDER_MAX", "1", sl.reminder_max, 1),
])
def test_a_reminder_setting_that_is_no_number_uses_the_default(monkeypatch, name, value, call, expected):
    monkeypatch.setenv(name, value)
    assert call() == expected


def test_no_inspection_site_for_an_unknown_leg():
    assert sl.site_facts(_deal(), "LEG-X") is None


# ------------------------------------------------------------------ writing


async def test_a_leg_of_an_unknown_deal_is_refused(repo):
    with pytest.raises(ValueError, match="not found"):
        await sl.set_leg("DEAL-NONE", "LEG-A", {"note": "x"})


async def test_an_inspection_order_is_linked_once_and_only_to_its_leg(repo):
    await repo.save(_deal())
    await sl.add_qc_order(ID, "LEG-A", "QC-1")
    await sl.add_qc_order(ID, "LEG-A", "QC-1")
    a, b = (await repo.get(ID)).supplier_legs
    assert a.qc_order_ids == ["QC-1"] and b.qc_order_ids == []


async def test_a_failed_link_never_breaks_the_booking(repo, caplog):
    await sl.add_qc_order("DEAL-NONE", "LEG-A", "QC-1")
    assert "QC order QC-1 not linked" in caplog.text


async def test_migrating_keeps_stored_legs_and_ignores_a_deal_without_a_supplier(repo):
    stored = _deal()
    assert [x.leg_id for x in await sl.migrate(stored)] == ["LEG-A", "LEG-B"]
    assert await sl.migrate(_deal(supplier_legs=[])) == []
    assert await repo.get(ID) is None  # nothing was written for either


# ------------------------------------------------------------------ purchase orders


async def test_each_supplier_gets_only_its_own_order(repo, orders, mails):
    await repo.save(_deal(supplier_legs=[_leg("A", 800, 500), _leg("B", 200, 510), _leg("C", 50, 520, email=None),
                                         _leg("D", 60, 530)]))
    for args in (("A", 800, 500), ("B", 200, 510), ("C", 50, 520)):
        await orders.save_po(_po(*args))
    assert await sl.notify_pos(ID) == 2  # C has no address, D no order yet
    first, second = mails.sent
    assert first.to_address == "desk@milla.invalid" and first.subject == "[LEG:DEAL-L1:LEG-A] Purchase order PO-A"
    assert "800 MT" in first.body and "USD 500.00 per MT FOB Mundra" in first.body and "USD 400,000.00" in first.body
    assert "510" not in first.body and "MillBford" not in first.body
    assert "MillAford" not in second.body
    assert [c.kwargs["delivered"] for c in mails.history.await_args_list] == [True, True]
    assert {c.kwargs["kind"] for c in mails.history.await_args_list} == {"leg_po"}


async def test_an_order_mail_that_names_another_supplier_is_not_sent(repo, orders, mails):
    # the order number itself carries the other supplier's name
    await repo.save(_deal())
    await orders.save_po(_po("A", 800, 500).model_copy(update={"po_id": "PO MillBford Foods"}))
    assert await sl.notify_pos(ID) == 0
    assert mails.sent == [] and mails.history.await_count == 0


async def test_an_order_mail_only_logged_is_not_called_delivered(repo, orders, mails):
    mails.outcome = "logged"
    await repo.save(_deal())
    await orders.save_po(_po("A", 800, 500))
    await sl.notify_pos(ID)
    assert mails.history.await_args.kwargs["delivered"] is False


async def test_an_acknowledged_order_is_not_asked_again_when_orders_are_issued_again(repo, orders, monkeypatch):
    await repo.save(_deal(buyer_target_price_usd=700.0,
                          supplier_legs=[_leg("A", 800, 500, po_ack="acknowledged"), _leg("B", 200, 510)]))
    issued = []

    async def _issue(req):
        issued.append(req)
        return SimpleNamespace(po_id=f"PO-{req.leg_id}")

    monkeypatch.setattr("services.dealmaker.service.issue_po", _issue)
    out = await sl.issue_pos(ID, {"delivery_deadline": "2027-03-01", "payment_terms": "escrow", "port_of_loading": "Mundra"})
    assert [p["po_id"] for p in out["pos"]] == ["PO-LEG-A", "PO-LEG-B"] and out["total_margin_pct"] == 28.29
    assert [(r.quantity_mt, r.agreed_price) for r in issued] == [(800, 500), (200, 510)]
    assert [x.po_ack for x in (await repo.get(ID)).supplier_legs] == ["acknowledged", "awaiting"]


async def test_a_supplier_is_owed_its_order_less_its_own_charges(repo, orders, monkeypatch):
    await repo.save(_deal())
    await orders.save_po(_po("A", 790, 500))
    monkeypatch.setattr("shared.orchestration.chargebacks.by_leg", AsyncMock(return_value={"LEG-A": 300.0, "LEG-B": 999999.0}))
    # B has no order yet: its agreed price counts, and a charge never makes the debt negative
    assert await sl.owed_by_leg(ID) == {"LEG-A": 394700.0, "LEG-B": 0.0}
    assert await sl.owed_by_leg(ID, _deal()) == {"LEG-A": 394700.0, "LEG-B": 0.0}


# ------------------------------------------------------------------ acknowledgement and inspection


@pytest.fixture
def booked(monkeypatch):
    rows = []

    async def _book(req):
        rows.append(req)
        return SimpleNamespace(tpo_id=f"QC-{len(rows)}")

    monkeypatch.setattr("services.shield_link.service.book_qc", _book)
    return rows


async def test_the_inspection_is_booked_when_the_supplier_acknowledges(repo, booked):
    await repo.save(_deal())
    await sl.acknowledge_po(ID, "LEG-B", by="supplier:email", ready_date="2027-02-10")
    leg = (await repo.get(ID)).supplier_legs[1]
    assert (leg.po_ack, leg.ready_date) == ("acknowledged", "2027-02-10") and leg.po_ack_at is not None
    assert [(r.leg_id, str(r.goods_ready_date)) for r in booked] == [("LEG-B", "2027-02-10")]  # A has not answered


async def test_an_acknowledgement_without_a_date_keeps_the_known_date(repo, booked):
    await repo.save(_deal(supplier_legs=[_leg("A", 800, 500, ready_date="2027-02-01"), _leg("B", 200, 510)]))
    await sl.acknowledge_po(ID, "LEG-A", by="op")
    assert (await repo.get(ID)).supplier_legs[0].ready_date == "2027-02-01"


async def test_a_ready_date_is_kept_and_books_only_what_is_not_booked_yet(repo, booked):
    await repo.save(_deal(supplier_legs=[_leg("A", 800, 500, po_ack="acknowledged"),
                                         _leg("B", 200, 510, po_ack="acknowledged", qc_order_ids=["QC-0"])]))
    await sl.record_ready_date(ID, "LEG-A", "2027-02-12", by="op")
    assert (await repo.get(ID)).supplier_legs[0].ready_date == "2027-02-12"
    assert [r.leg_id for r in booked] == ["LEG-A"]


@pytest.mark.parametrize("change", [{"status": DealStatus.ESCROW_FUNDED}, {"supplier_legs": [_leg("A", 800, 500, po_ack="acknowledged")]}])
async def test_nothing_is_booked_before_the_order_or_for_one_supplier(repo, booked, change):
    await repo.save(_deal(**change))
    assert await sl.book_qc_when_ready(ID) == [] and booked == []


async def test_a_refused_booking_goes_to_a_person(repo, published, monkeypatch):
    await repo.save(_deal(supplier_legs=[_leg("A", 800, 500, po_ack="acknowledged"), _leg("B", 200, 510)]))
    monkeypatch.setattr("services.shield_link.service.book_qc", AsyncMock(side_effect=RuntimeError("inspector refused")))
    assert await sl.book_qc_when_ready(ID) == []
    event, = published
    assert event.topic.value == "deal.exception" and event.payload["error"] == "inspector refused"
    assert event.payload["action_required"] == "manual_retry_or_intervention"


# ------------------------------------------------------------------ reminders


async def test_suppliers_are_reminded_of_exactly_what_is_missing(repo, mails):
    asked = NOW - timedelta(hours=30)
    await repo.save(_deal(supplier_legs=[
        _leg("A", 800, 500, po_id="PO-A", requested_at=asked),
        _leg("B", 200, 510, po_id="PO-B", requested_at=asked, po_ack="acknowledged", ready_date="2027-02-10"),
        _leg("C", 90, 500, po_id="PO-C", requested_at=asked, po_ack="acknowledged", ready_date="2027-02-10",
             facility_address="Plot 4, Mundra 370421"),
        _leg("D", 90, 500, po_id="PO-D", requested_at=asked, email=None),
        _leg("E", 90, 500, requested_at=asked),
        _leg("F", 90, 500, po_id="PO-F", requested_at=asked, reminders=3),
        _leg("G", 90, 500, po_id="PO-G", requested_at=NOW - timedelta(hours=2)),
    ]))
    assert await sl.sweep(NOW) == {"reminded": 2}
    a, b = mails.sent
    assert a.to_address == "desk@milla.invalid" and a.subject.startswith("Re: [LEG:DEAL-L1:LEG-A]")
    assert "acknowledge our purchase order; tell us the date" in a.body and "full address of the facility" in a.body
    assert "acknowledge" not in b.body and "full address of the facility" in b.body
    legs = {x.leg_id: x for x in (await repo.get(ID)).supplier_legs}
    assert legs["LEG-A"].reminders == 1 and legs["LEG-A"].last_reminder_at == NOW and legs["LEG-C"].reminders == 0
    assert mails.history.await_args.kwargs["kind"] == "leg_reminder"
    assert await sl.sweep(NOW + timedelta(hours=1)) == {"reminded": 0}  # not again within the day


async def test_a_reminder_that_names_another_party_is_held(repo, mails):
    asked = NOW - timedelta(hours=30)
    await repo.save(_deal(supplier_legs=[_leg("A", 800, 500, po_id="PO-A", requested_at=asked, company_name="Partner of MillBford Foods"),
                                         _leg("B", 200, 510)]))
    assert await sl.sweep(NOW) == {"reminded": 0}
    assert mails.sent == [] and (await repo.get(ID)).supplier_legs[0].reminders == 0


async def test_one_failed_reminder_does_not_stop_the_next(repo, mails, monkeypatch):
    asked = NOW - timedelta(hours=30)
    await repo.save(_deal(supplier_legs=[_leg("A", 800, 500, po_id="PO-A", requested_at=asked),
                                         _leg("B", 200, 510, po_id="PO-B", requested_at=asked)]))

    async def _send(req):
        if "milla" in req.to_address:
            raise OSError("mail server down")
        return SimpleNamespace(outcome="sent")

    monkeypatch.setattr("services.email_gateway.sender.send_email", _send)
    assert await sl.sweep(NOW) == {"reminded": 1}
    assert [x.reminders for x in (await repo.get(ID)).supplier_legs] == [0, 1]


async def test_only_ordered_deals_with_several_suppliers_are_reminded(repo, mails):
    leg = _leg("A", 800, 500, po_id="PO-A", requested_at=NOW - timedelta(hours=30))
    await repo.save(_deal(supplier_legs=[leg]))
    await repo.save(_deal(deal_id="DEAL-L2", status=DealStatus.NEGOTIATING, supplier_legs=[leg, _leg("B", 1, 1)]))
    assert await sl.sweep(NOW) == {"reminded": 0} and mails.sent == []


async def test_an_unreadable_store_reminds_nobody(monkeypatch, mails):
    monkeypatch.setattr("services.deals.repository.get_repository",
                        lambda: SimpleNamespace(list_active=AsyncMock(side_effect=OSError("down"))))
    assert await sl.sweep() == {"reminded": 0} and mails.sent == []


# ------------------------------------------------------------------ cancel, money, compliance


async def test_cancelling_needs_a_reason_and_survives_a_failing_audit_log(repo, monkeypatch):
    await repo.save(_deal())
    with pytest.raises(ValueError, match="reason"):
        await sl.cancel_leg(ID, "LEG-B", by="op", reason="  ", buyer_consent=True)
    assert (await repo.get(ID)).supplier_legs[1].status == "confirmed"
    monkeypatch.setattr("shared.audit_log.record", AsyncMock(side_effect=OSError("down")))
    out = await sl.cancel_leg(ID, "LEG-B", by="op", reason="bad moisture", buyer_consent=True)
    assert out == {"cancelled": "LEG-B", "remaining": ["LEG-A"]}  # not inspected yet: the deal does not move
    leg = (await repo.get(ID)).supplier_legs[1]
    assert leg.status == "cancelled" and leg.note == "cancelled by op: bad moisture"


@pytest.mark.parametrize("owed,available", [({"LEG-A": 0.0}, 100.0), ({"LEG-A": 50.0}, 0.0)])
def test_nothing_is_paid_when_nothing_is_owed_or_released(owed, available):
    assert sl.payout_plan(owed, {}, available) == {"LEG-A": 0.0}


def test_a_supplier_related_to_the_buyer_goes_to_review():
    buyer = Party(role=PartyRole.BUYER, legal_name="Gulf Pantry", country="AE", email="buy@milla.invalid", party_id="B1")
    finding, = sl.compliance_findings(_deal(parties=[buyer]))
    assert (finding.code, finding.severity) == ("leg_related_parties", "review") and "milla.invalid" in finding.message
    clean = buyer.model_copy(update={"email": "buy@gulf.invalid"})
    assert sl.compliance_findings(_deal(parties=[clean])) == []


def test_a_leg_without_a_loaded_weight_goes_to_review():
    legs = [_leg("A", 800, 500, loaded_mt=800), _leg("B", 200, 510)]
    finding, = sl.shipment_findings(_deal(supplier_legs=legs), 0.05)
    assert finding.code == "shipment_leg_qty_unknown" and "LEG-B" in finding.message
