"""Inspection, freight and customs orders: what is kept when a provider, a file store or the deal service fails."""
from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from services.email_gateway import sender
from services.hitl_approval import repository as hitl_repo
from services.hitl_approval.schemas import ApprovalRecord
from services.shield_link import freight, qc
from services.shield_link import repository as repo_mod
from services.shield_link import service as sl
from services.shield_link.repository import InMemoryShieldLinkRepository, get_repository
from services.shield_link.schemas import (
    ChaFilingRequest,
    FreightQuoteRequest,
    LoadingRecordRequest,
    QcBookingRequest,
    QcQuoteRequest,
    ThirdPartyOrderRecord,
)
from shared import catalogue
from shared.connectors import google_drive, shields
from shared.connectors.payments import ConnectorError
from shared.documents import store
from shared.domain.events import EventTopic
from shared.orchestration import compliance, qc_schedule, supplier_legs
from tests.factories import make

NOW = datetime.now(UTC)
DOWN = ConnectorError("provider down")


@pytest.fixture(autouse=True)
def _fresh(monkeypatch):
    monkeypatch.setattr(repo_mod, "_repository", InMemoryShieldLinkRepository())
    monkeypatch.setattr(hitl_repo, "_repository", hitl_repo.InMemoryHitlApprovalRepository())


@pytest.fixture
def world(monkeypatch):
    """The deal as Shield-Link sees it; events and status changes are collected."""
    w = SimpleNamespace(status="PO_ISSUED", events=[], moves=[], stuck=False)

    async def fetch(deal_id):
        return SimpleNamespace(deal_id=deal_id, status=w.status, hs_code="100630", market="AE", quantity_mt=50.0,
                               parties=[SimpleNamespace(role="supplier", legal_name="Main Mill", address="Plot 4, Kakinada, 533003",
                                                        email=None, phone=None, country="IN")])

    async def move(_deal_id, target, _reason):
        if w.stuck:
            raise RuntimeError("deal service down")
        w.moves.append(target)
        w.status = target

    async def emit(topic, _deal_id, payload):
        w.events.append((topic, payload))

    monkeypatch.setattr(sl, "_fetch_deal", fetch)
    monkeypatch.setattr(sl, "_transition_deal", move)
    monkeypatch.setattr(sl, "_emit", emit)
    w.topics = lambda: [t for t, _ in w.events]
    return w


async def _order(**kw):
    rec = make(ThirdPartyOrderRecord, **{**dict(tpo_id="TPO-1", deal_id="D1", order_type="QC", provider="qima", status="BOOKED",
                                                ext_ref="REF-1", created_at=NOW, updated_at=NOW), **kw})
    await get_repository().save(rec)
    return rec


async def _saved(tpo_id="TPO-1"):
    return await get_repository().get(tpo_id)


# -- quotes --------------------------------------------------------------------------------------

async def test_an_inspection_quote_spreads_the_fee_over_the_lot(monkeypatch):
    conn = SimpleNamespace(quote=AsyncMock(return_value={"fee_usd": 300}))
    monkeypatch.setattr(sl, "get_qc_connector", lambda p: conn)
    out = await sl.quote_qc(QcQuoteRequest(provider="qima", quantity_mt=40))
    assert (out.fee_usd, out.qc_cost_per_unit_usd) == (300.0, 7.5)
    conn.quote.side_effect = DOWN
    with pytest.raises(sl.ConnectorCallError, match="qima"):
        await sl.quote_qc(QcQuoteRequest(provider="qima"))


async def test_a_freight_quote_names_the_provider_that_failed(monkeypatch):
    monkeypatch.setattr(sl, "get_freight_connector", lambda p: SimpleNamespace(quote=AsyncMock(side_effect=DOWN)))
    with pytest.raises(sl.ConnectorCallError, match="cogoport"):
        await sl.quote_freight(FreightQuoteRequest(provider="cogoport", quantity_mt=50))


def test_boxes_are_planned_without_a_readable_catalogue(monkeypatch):
    monkeypatch.setattr(catalogue, "container_for", MagicMock(side_effect=RuntimeError("catalogue down")))
    plan = sl._box_plan(SimpleNamespace(container_numbers=[], container_type=None), "100630", 50.0)
    assert plan["containers"] == plan["container_plan"]["containers_20"] + plan["container_plan"]["containers_40"] >= 2
    assert plan["container_type"]


# -- booking an inspection -----------------------------------------------------------------------

@pytest.fixture
def inspector(monkeypatch):
    conn = SimpleNamespace(channel="api", pollable=False, display_name="QIMA", book=AsyncMock(return_value={"ext_ref": "Q-1"}),
                           cancel=AsyncMock(return_value={"cancelled": True}))
    monkeypatch.setattr(sl, "get_qc_connector", lambda p: conn)
    return conn


@pytest.mark.parametrize("status, extra, reinspection", [
    ("PO_ISSUED", {"inspection_type": "LAB"}, False),
    ("QC_PASSED", {"inspection_type": "DUPRO"}, False),
    ("PO_ISSUED", {"inspection_type": "PEO"}, False),
    ("PO_ISSUED", {}, True),
    ("IN_TRANSIT", {"leg_id": "L1"}, False),
])
async def test_an_inspection_at_the_wrong_stage_is_never_booked(world, inspector, status, extra, reinspection):
    world.status = status
    with pytest.raises(sl.InvalidDealState):
        await sl.book_qc(QcBookingRequest(deal_id="D1", **extra), reinspection=reinspection)
    assert inspector.book.await_count == 0 and await get_repository().list_by_deal("D1") == []


async def test_a_second_suppliers_inspection_goes_to_its_own_plant(world, inspector, monkeypatch):
    world.status = "SUPPLIER_DISPATCH_READY"
    linked = AsyncMock()
    monkeypatch.setattr(supplier_legs, "site_facts", lambda deal, leg: {"name": "Second Mill", "country_code": "IN"})
    monkeypatch.setattr(supplier_legs, "add_qc_order", linked)
    out = await sl.book_qc(QcBookingRequest(deal_id="D1", leg_id="L2"))
    assert "Second Mill" in str(inspector.book.await_args.args[0]) and "Main Mill" not in str(inspector.book.await_args.args[0])
    assert linked.await_args.args == ("D1", "L2", out.tpo_id)
    assert world.moves == [], "the first supplier's booking moved the order already"


async def test_the_check_before_customs_is_booked_for_the_first_free_day(world, inspector):
    world.status = "IN_TRANSIT"
    out = await sl.book_qc(QcBookingRequest(deal_id="D1", inspection_type="PEO"))
    saved = await _saved(out.tpo_id)
    assert saved.inspection_date == qc_schedule.earliest_inspection_date().isoformat()
    assert world.moves == [] and world.topics() == [EventTopic.QC_BOOKED]


@pytest.mark.parametrize("required", [True, False])
def test_the_stuffing_is_supervised_only_at_the_final_inspection(monkeypatch, required):
    monkeypatch.setattr(compliance, "loading_check_required", lambda: required)
    assert ("LOADING_SUPERVISION" in sl._qc_services("PSI")) is required
    assert sl._qc_services("DUPRO") == ["DURING_PRODUCTION_INSPECTION"]


async def test_a_booking_request_that_cannot_be_mailed_goes_to_a_person(monkeypatch):
    desk = SimpleNamespace(booking_email="", env_prefix="SGS", portal_name="SGS SMART", display_name="SGS")
    out = await sl._email_booking_desk(desk, "TPO-1", "D1", {})
    assert out["outcome"] == "operator" and "SGS_BOOKING_EMAIL" in out["detail"]
    desk.booking_email = "desk@sgs.invalid"
    monkeypatch.setattr(sender, "send_email", AsyncMock(side_effect=RuntimeError("no connection")))
    out = await sl._email_booking_desk(desk, "TPO-1", "D1", {"portless_ref": "PL-1"})
    assert out == {"outcome": "failed", "to": "desk@sgs.invalid", "detail": "no connection"}


async def test_facts_that_cannot_be_read_are_left_out_of_the_booking(monkeypatch):
    from agents.negotiation_agent import repository as neg
    from services.dealmaker import repository as dm
    monkeypatch.setattr(neg, "get_repository", MagicMock(side_effect=RuntimeError("down")))
    monkeypatch.setattr(dm, "get_repository", MagicMock(side_effect=RuntimeError("down")))
    assert await sl._buyer_packing("D1") is None
    assert await sl._po_number("D1") is None
    assert await sl._cargo_measure("D1", "100630", 50.0) == {}


# -- milestones, tracking, customs ---------------------------------------------------------------

@pytest.mark.parametrize("milestone", ["ARRIVED", "DELIVERED"])
async def test_a_milestone_is_kept_when_the_deal_cannot_be_moved(world, milestone):
    world.status, world.stuck = "IN_TRANSIT", True
    tpo = await _order(order_type="FREIGHT", provider="cogoport")
    await sl._apply_milestone(tpo, milestone)
    assert (await _saved()).last_milestone == milestone
    assert world.topics() == [EventTopic.FREIGHT_MILESTONE], "customs is not announced as cleared while the deal did not move"


async def test_tracking_a_carrier_booking_reads_the_carrier_itself(monkeypatch):
    await _order(order_type="FREIGHT", provider="maersk")
    sync = AsyncMock(return_value={"status": "ok", "milestone": "DEPARTED"})
    monkeypatch.setattr(freight, "sync_shipment", sync)
    assert await sl.poll_tracking("D1") == {"status": "ok", "milestone": "DEPARTED", "tpo_id": "TPO-1"}
    sync.return_value = {"status": "error", "error": "down"}
    assert (await sl.poll_tracking("D1"))["status"] == "error"


async def test_a_refused_customs_filing_is_marked_failed(world, monkeypatch):
    world.status = "QC_PASSED"
    monkeypatch.setattr(shields.IcegateConnector, "book", AsyncMock(side_effect=DOWN))
    with pytest.raises(sl.ConnectorCallError):
        await sl.file_cha(ChaFilingRequest(deal_id="D1"))
    assert [(o.order_type, o.status) for o in await get_repository().list_by_deal("D1")] == [("CHA", "FAILED")]
    assert world.events == []


async def test_a_loading_record_is_stored_and_announced(world):
    compliance.reset_for_tests()
    out = await sl.record_loading("D1", LoadingRecordRequest(container_numbers=["MSKU1111111"], seal_numbers=["S-1"],
                                                             loaded_quantity_mt=24.5))
    assert out["loading"]["loaded_quantity_mt"] == 24.5
    assert world.events[0][1]["seal_numbers"] == ["S-1"]
    assert (await freight._loading("D1")).seal_numbers == ["S-1"]
    compliance.reset_for_tests()


# -- inspection results and reports --------------------------------------------------------------

@pytest.mark.parametrize("result, target, topic", [("PASS", "QC_PASSED", EventTopic.QC_PASSED), ("FAIL", "QC_FAILED", EventTopic.QC_FAILED)])
async def test_a_result_is_kept_and_announced_when_the_deal_cannot_be_moved(world, result, target, topic):
    world.stuck = True
    await qc.apply_update(await _order(), source="staff", result=result, notes="n")
    saved = await _saved()
    assert (saved.qc_result, saved.status) == (result, "COMPLETED" if result == "PASS" else "FAILED")
    assert topic in world.topics() and target not in world.moves


async def test_one_suppliers_pass_waits_for_the_others(world, monkeypatch):
    verdict = AsyncMock(return_value={"proceed": False, "waiting": "other legs"})
    monkeypatch.setattr(supplier_legs, "on_leg_qc_result", verdict)
    out = await qc.apply_update(await _order(leg_id="L1"), source="staff", result="PASS", loading={"seal_numbers": ["S-1"]})
    assert (out["waiting"], out["leg_id"]) == ("other legs", "L1") and world.moves == []
    verdict.return_value = {"proceed": True, "loading": {"seal_numbers": ["S-1", "S-2"]}}
    await qc.apply_update(await _order(tpo_id="TPO-2", leg_id="L2"), source="staff", result="PASS")
    assert world.moves == ["QC_PASSED"]
    assert next(p for t, p in world.events if t == EventTopic.QC_PASSED)["seal_numbers"] == ["S-1", "S-2"]


async def test_an_inspection_the_agency_cancelled_is_closed(world):
    await qc.apply_update(await _order(), source="poll", status="CANCELLED")
    saved = await _saved()
    assert (saved.status, saved.status_history[-1]["status"]) == ("CANCELLED", "CANCELLED") and saved.last_polled_at


async def test_reports_are_fetched_once_and_a_lost_one_never_blocks(monkeypatch, tmp_path):
    monkeypatch.setenv("SHIELD_LINK_STORAGE_DIR", str(tmp_path))
    conn = SimpleNamespace(pollable=True, download=AsyncMock(return_value=(b"%PDF-1", "application/pdf")), documents=AsyncMock())
    monkeypatch.setattr(qc, "get_qc_connector", lambda p: conn)
    tpo = await _order(qc_documents=[{"provider_file_id": "F1"}])
    refs = [{"file_id": "F1"}, {"name": "no address"}, {"file_id": "F2", "name": "photos.pdf"}]
    kept = await qc._fetch_documents(tpo, refs=refs, source="poll")
    assert [(d["name"], d["provider_file_id"]) for d in kept] == [("photos.pdf", "F2")] and conn.download.await_count == 1
    assert (await qc.load_report(kept[0]["storage_uri"]))[0] == b"%PDF-1"
    conn.documents.side_effect = DOWN
    assert await qc._fetch_documents(tpo, refs=[], source="poll") == []


@pytest.mark.parametrize("drive_fails, in_database, where", [
    (False, None, "https://drive.invalid/1"), (True, "mongo://files/1", "mongo://files/1"), (True, None, "file://")])
async def test_a_report_is_kept_in_the_first_store_that_works(monkeypatch, tmp_path, drive_fails, in_database, where):
    monkeypatch.setenv("SHIELD_LINK_STORAGE_DIR", str(tmp_path))
    upload = MagicMock(return_value={"web_view_link": "https://drive.invalid/1", "file_id": "1"},
                       side_effect=google_drive.GoogleDriveError("quota") if drive_fails else None)
    monkeypatch.setattr(google_drive, "get_connector", lambda: SimpleNamespace(is_configured=lambda: True, upload_document=upload))
    keep = AsyncMock(return_value=in_database)
    monkeypatch.setattr(store, "keep", keep)
    assert (await qc.store_report("D1", "r.pdf", b"x", "application/pdf")).startswith(where)
    assert keep.await_count == int(drive_fails)
    assert len(list(tmp_path.rglob("r.pdf"))) == int(where == "file://")


async def test_reading_back_a_report(monkeypatch, tmp_path):
    with pytest.raises(FileNotFoundError):
        await qc.load_report((tmp_path / "gone.pdf").as_uri())
    from services.docugen import service as docs
    monkeypatch.setattr(docs, "load_stored_document", AsyncMock(return_value=(b"y", "application/pdf")))
    assert await qc.load_report("gdrive://1") == (b"y", "application/pdf")


@pytest.mark.parametrize("order, readiness, says", [
    (None, {"status": "awaiting"}, "goods-ready date"), (None, {}, "No inspection booked"),
    ({"status": "CANCELLED"}, {}, "No inspection booked"), ({"qc_result": "FAIL"}, {}, "Report issued: FAIL"),
    ({"qc_result": "PENDING"}, {}, "record PASS or FAIL"), ({"provider": "sgs", "channel": "portal"}, {}, "SGS's portal"),
    ({"channel": "api", "inspection_date": "2030-05-06"}, {}, "REQUESTED for 2030-05-06")])
async def test_staff_are_told_what_comes_next(order, readiness, says):
    orders = [await _order(**order)] if order is not None else []
    assert says in qc._next_step(orders, readiness)


async def test_the_inspection_page_opens_when_other_parts_cannot_be_read(monkeypatch):
    from shared.orchestration import supplier_commitment
    monkeypatch.setattr(supplier_commitment, "get", AsyncMock(side_effect=RuntimeError("down")))
    await _order()
    out = await qc.get_deal_qc("D1")
    assert [o.tpo_id for o in out.orders] == ["TPO-1"] and out.readiness == {} and out.qc_status is None


@pytest.mark.parametrize("ref, fails, calls", [("REF-1", True, 1), (None, False, 0), ("REF-1", False, 1)])
async def test_a_cancelled_booking_is_closed_here_whatever_the_agency_says(monkeypatch, ref, fails, calls):
    cancel = AsyncMock(return_value={"cancelled": True}, side_effect=DOWN if fails else None)
    monkeypatch.setattr(qc, "get_qc_connector", lambda p: SimpleNamespace(cancel=cancel))
    tpo = await _order(ext_ref=ref)
    if fails:
        with pytest.raises(ConnectorError):
            await qc.cancel_booking(tpo, "supplier late", source="staff")
    else:
        assert await qc.cancel_booking(tpo, "supplier late", source="staff", mark={"why": "late"}) is bool(ref)
    saved = await _saved()
    assert saved.status == "CANCELLED" and saved.status_history[-1]["notes"] == "supplier late" and cancel.await_count == calls


# -- carrier bookings ----------------------------------------------------------------------------

def _carrier(monkeypatch, **kw):
    conn = SimpleNamespace(**{**dict(
        status=AsyncMock(return_value={"bookingStatus": "CONFIRMED", "transportDocumentReference": "BL-1"}),
        events=AsyncMock(return_value=[]), transport_document=AsyncMock(side_effect=DOWN)), **kw})
    monkeypatch.setattr(freight, "_connector", lambda tpo: conn)
    return conn


@pytest.mark.parametrize("value, minutes", [("15", 15.0), ("often", 60.0), ("", 60.0)])
def test_how_often_the_carrier_is_read(monkeypatch, value, minutes):
    monkeypatch.setenv("FREIGHT_POLL_MINUTES", value)
    assert freight.poll_minutes() == minutes


def test_a_box_without_a_number_is_not_listed():
    booking = {"confirmedEquipments": [{"ISOEquipmentCode": "22G1"},
                                       {"equipmentReference": "MSKU1", "ISOEquipmentCode": "22G1", "tareWeight": {"value": 2200}}]}
    boxes = freight._containers(booking, [{"code": "LOAD"}], [], {"MSKU1": "S-1", "OTHER": "S-2"})
    assert boxes == [{"equipment_reference": "MSKU1", "iso_code": "22G1", "tare_kg": 2200.0, "seal": "S-1"}]


async def test_a_loading_record_that_cannot_be_read_counts_as_none(monkeypatch):
    monkeypatch.setattr(compliance, "get_record", AsyncMock(side_effect=RuntimeError("down")))
    assert await freight._loading("D1") is None


async def test_only_a_carriers_own_booking_is_read():
    tpo = await _order(order_type="FREIGHT", provider="cogoport")
    assert (await freight.sync_shipment(tpo))["status"] == "not_a_carrier_booking"
    assert (await _saved()).last_polled_at is None


async def test_a_carrier_that_does_not_answer_is_noted_and_changes_nothing(world, monkeypatch):
    _carrier(monkeypatch, status=AsyncMock(side_effect=DOWN))
    tpo = await _order(order_type="FREIGHT", provider="maersk", booking_status="CONFIRMED", vessel="Ship A")
    assert (await freight.sync_shipment(tpo))["status"] == "error"
    saved = await _saved()
    assert saved.last_polled_at and (saved.booking_status, saved.vessel) == ("CONFIRMED", "Ship A") and world.events == []


async def test_a_bill_of_lading_not_drafted_yet_opens_no_approval(world, monkeypatch):
    gate = AsyncMock()
    monkeypatch.setattr("shared.orchestration.continuations._create_gate", gate)
    monkeypatch.setattr(freight, "_loading", AsyncMock(return_value=None))
    _carrier(monkeypatch)
    out = await freight.sync_shipment(await _order(order_type="FREIGHT", provider="maersk"))
    assert (out["ebl_status"], out["gates"]) == (None, []) and gate.await_count == 0
    saved = await _saved()
    assert saved.transport_document_reference == "BL-1" and saved.vgm_status is None


async def test_the_weight_is_declared_only_for_known_boxes_and_a_real_loading():
    loading = SimpleNamespace(loaded_quantity_mt=40.0, container_numbers=["A", "B"])
    boxes = [{"equipment_reference": "A", "tare_kg": 2000}, {"equipment_reference": "C", "tare_kg": 2000}]
    none = await _order(order_type="FREIGHT", provider="maersk")
    some = none.model_copy(update={"containers": boxes})
    assert freight.vgm_lines(none, loading)[0] == []
    assert freight.vgm_lines(some, None)[0] == []
    lines, warnings = freight.vgm_lines(some, loading)
    assert [x["verified_gross_mass_kg"] for x in lines] == [22000.0, 22000.0]
    assert len(warnings) == 1 and "A, B" in warnings[0] and "A, C" in warnings[0]


DRAFT = {"utilizedTransportEquipments": [
    {"equipment": {"equipmentReference": "MSKU9"}, "seals": [{"number": "S-9"}]}, {"equipmentReference": "MSKU1"}, {}]}


async def test_the_draft_is_compared_with_what_the_inspector_loaded(monkeypatch):
    seal, boxes = AsyncMock(), AsyncMock(return_value=["MSKU9"])
    monkeypatch.setattr(compliance, "check_seal", seal)
    monkeypatch.setattr(compliance, "check_containers", boxes)
    assert await freight._check_draft("D1", DRAFT) == ["MSKU9"]
    assert seal.await_args.args == ("D1", ["S-9"]) and boxes.await_args.args == ("D1", ["MSKU9", "MSKU1"])
    assert await freight._check_draft("D1", None) == [] and boxes.await_count == 1
    boxes.side_effect = RuntimeError("down")
    assert await freight._check_draft("D1", DRAFT) == []


async def test_an_approval_already_open_learns_that_the_draft_changed(monkeypatch):
    monkeypatch.setattr("shared.orchestration.continuations._create_gate", AsyncMock())
    approvals = hitl_repo.get_repository()
    for aid, kw in {"bl": {}, "other": {"action": "ISSUE_PO"}, "done": {"status": "APPROVED"}}.items():
        await approvals.save(make(ApprovalRecord, **{**dict(
            approval_id=aid, deal_id="D1", action="APPROVE_TRANSPORT_DOCUMENT", status="PENDING", summary="Draft ready",
            risk_flags=["legal_document"]), **kw}))
    tpo = await _order(order_type="FREIGHT", provider="maersk", transport_document_reference="BL-1")
    for _ in range(2):
        assert await freight._gate_bl(tpo, ["MSKU9"]) == "APPROVE_TRANSPORT_DOCUMENT"
    seen = {a.approval_id: a for a in await approvals.list_by_deal("D1")}
    assert seen["bl"].risk_flags == ["legal_document", "container_mismatch"] and seen["bl"].summary.count("MSKU9") == 1
    assert seen["other"].risk_flags == seen["done"].risk_flags == ["legal_document"]


async def test_papers_are_sent_only_for_a_booking_that_has_them(world, monkeypatch):
    await _order(order_type="FREIGHT", provider="maersk")
    with pytest.raises(sl.TpoNotFoundError):
        await freight.submit_vgm("TPO-1", [])
    with pytest.raises(sl.TpoNotFoundError):
        await freight.approve_transport_document("TPO-1")
    _carrier(monkeypatch, approve_transport_document=AsyncMock(side_effect=DOWN), submit_vgm=AsyncMock(side_effect=DOWN))
    await _order(order_type="FREIGHT", provider="maersk", transport_document_reference="BL-1", ebl_status="DRAFT")
    with pytest.raises(sl.ConnectorCallError):
        await freight.approve_transport_document("TPO-1")
    with pytest.raises(sl.ConnectorCallError):
        await freight.submit_vgm("TPO-1", [])
    saved = await _saved()
    assert (saved.ebl_status, saved.vgm_status) == ("DRAFT", "FAILED")


async def test_the_regular_read_waits_its_turn(monkeypatch):
    sync = AsyncMock(return_value={"status": "ok"})
    monkeypatch.setattr(freight, "sync_shipment", sync)
    monkeypatch.setenv("FREIGHT_POLL_MINUTES", "60")
    assert (await freight.sync_deal("D1"))["status"] == "no_booking"
    await _order(order_type="FREIGHT", provider="maersk", last_polled_at=NOW - timedelta(minutes=5))
    assert (await freight.sync_deal("D1", force=False))["status"] == "not_due" and sync.await_count == 0
    assert (await freight.sync_deal("D1"))["status"] == "ok"
    await _order(order_type="FREIGHT", provider="maersk", last_polled_at=NOW - timedelta(minutes=90))
    assert (await freight.sync_deal("D1", force=False))["status"] == "ok"


async def test_the_shipment_card_without_a_booking_says_so():
    out = await freight.shipment_view("D1")
    assert out["booking"] is None and out["deal_id"] == "D1"


async def test_tracking_follows_the_newest_booking_that_was_not_cancelled(monkeypatch):
    for n, state in ((1, "BOOKED"), (2, "BOOKED"), (3, "CANCELLED")):
        await _order(tpo_id=f"TPO-{n}", ext_ref=f"REF-{n}", order_type="FREIGHT", provider="maersk", status=state)
    monkeypatch.setattr(freight, "sync_shipment", AsyncMock(return_value={"status": "ok"}))
    assert (await sl.poll_tracking("D1"))["tpo_id"] == "TPO-2"
