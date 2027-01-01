"""Shield-Link routes: every refusal in its own status code, staff work in the audit log, the right data handed on."""
from __future__ import annotations

from datetime import UTC, date, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from services.shield_link import freight, freight_compare
from services.shield_link import qc as qc_lifecycle
from services.shield_link import repository as repo_mod
from services.shield_link import router as routes
from services.shield_link import service as sl
from services.shield_link.repository import InMemoryShieldLinkRepository, get_repository
from services.shield_link.schemas import ThirdPartyOrderRecord, ThirdPartyOrderResponse
from services.shield_link.service import (
    ConnectorCallError,
    DealNotFoundError,
    InvalidDealState,
    SharedBookingError,
    TpoNotFoundError,
    WebhookVerifyError,
)
from shared import audit_log
from shared.auth.dependencies import require_portless
from shared.orchestration import continuations, supplier_commitment
from tests.factories import make

STAFF = SimpleNamespace(user_id="u-ops", email="ops@portless.test", org_id=None, is_portless=True)
MISSING, WRONG_STATE, PROVIDER = (
    TpoNotFoundError("TPO-1"), InvalidDealState("D1", "DRAFT", "PO_ISSUED"), ConnectorCallError("provider down"))
NO_DEAL = DealNotFoundError("D1")


@pytest.fixture(autouse=True)
def _fresh(monkeypatch):
    monkeypatch.setattr(repo_mod, "_repository", InMemoryShieldLinkRepository())
    audit_log.set_collection_for_tests(None)
    yield
    audit_log.set_collection_for_tests(None)


@pytest.fixture
def api():
    app = FastAPI()
    app.include_router(routes.router)
    app.dependency_overrides[require_portless] = lambda: STAFF
    return TestClient(app, raise_server_exceptions=False)


def _order(**kw):
    return make(ThirdPartyOrderRecord, **{**dict(tpo_id="TPO-1", deal_id="D1", order_type="QC", provider="qima", status="BOOKED"), **kw})


async def _audited(action):
    return [r for r in await audit_log.entries(subject="D1") if r["action"] == action]


RESCHEDULE = {"inspection_date": "2030-05-06", "reason": "supplier is late"}
READY = {"ready_date": "2030-05-06"}
BILL = {"shipping_bill_number": "SB-100", "shipping_bill_date": "2030-05-06"}
CHA = {"deal_id": "D1", "documents": []}


@pytest.mark.parametrize("owner, name, path, body, error, code", [
    (routes, "reschedule_qc", "qc/TPO-1/reschedule", RESCHEDULE, MISSING, 404),
    (routes, "reschedule_qc", "qc/TPO-1/reschedule", RESCHEDULE, WRONG_STATE, 422),
    (routes, "reschedule_qc", "qc/TPO-1/reschedule", RESCHEDULE, PROVIDER, 502),
    (qc_lifecycle, "goods_not_ready", "qc/TPO-1/not-ready", {"notes": "half packed"}, MISSING, 404),
    (qc_lifecycle, "goods_not_ready", "qc/TPO-1/not-ready", {"notes": "half packed"}, WRONG_STATE, 422),
    (qc_lifecycle, "goods_not_ready", "qc/TPO-1/not-ready", {"notes": "half packed"}, PROVIDER, 502),
    (supplier_commitment, "record_qc_readiness", "deals/D1/qc-readiness", READY, NO_DEAL, 404),
    (supplier_commitment, "record_qc_readiness", "deals/D1/qc-readiness", READY, WRONG_STATE, 422),
    (supplier_commitment, "record_qc_readiness", "deals/D1/qc-readiness", READY, PROVIDER, 502),
    (sl, "record_manual_customs", "deals/D1/customs/manual", BILL, NO_DEAL, 404),
    (sl, "record_manual_customs", "deals/D1/customs/manual", BILL, WRONG_STATE, 422),
    (routes, "quote_freight", "freight/quote", {}, PROVIDER, 502),
    (routes, "book_freight", "freight", {"deal_id": "D1"}, NO_DEAL, 404),
    (routes, "book_freight", "freight", {"deal_id": "D1"}, WRONG_STATE, 422),
    (routes, "book_freight", "freight", {"deal_id": "D1"}, PROVIDER, 502),
    (routes, "file_cha", "cha", CHA, NO_DEAL, 404),
    (routes, "file_cha", "cha", CHA, WRONG_STATE, 422),
    (routes, "file_cha", "cha", CHA, PROVIDER, 502),
])
async def test_a_refused_step_says_why_and_leaves_no_staff_entry(api, monkeypatch, owner, name, path, body, error, code):
    monkeypatch.setattr(owner, name, AsyncMock(side_effect=error))
    out = api.post(f"/shield-link/{path}", json=body)
    assert out.status_code == code, out.text
    assert out.json()["detail"] == str(error)
    assert await audit_log.entries(subject="D1") == []


@pytest.mark.parametrize("owner, name, path, body, action", [
    (routes, "reschedule_qc", "qc/TPO-1/reschedule", RESCHEDULE, "qc.rescheduled"),
    (qc_lifecycle, "goods_not_ready", "qc/TPO-1/not-ready", {"notes": "half packed"}, "qc.goods_not_ready"),
    (supplier_commitment, "record_qc_readiness", "deals/D1/qc-readiness", READY, "supplier.ready_date_relayed"),
    (sl, "record_manual_customs", "deals/D1/customs/manual", BILL, "customs.manual_filing_recorded"),
])
async def test_what_staff_relay_is_written_to_the_audit_log(api, monkeypatch, owner, name, path, body, action):
    done = ThirdPartyOrderResponse.from_record(_order())
    step = AsyncMock(return_value=done if name in ("reschedule_qc", "record_manual_customs") else {"deal_id": "D1", "ok": True})
    monkeypatch.setattr(owner, name, step)
    out = api.post(f"/shield-link/{path}", json=body)
    assert out.status_code in (200, 201), out.text
    assert step.await_count == 1 and len(await _audited(action)) == 1


async def test_a_goods_ready_date_is_passed_on_as_a_date_in_the_name_of_staff(api, monkeypatch):
    step = AsyncMock(return_value={"ok": True})
    monkeypatch.setattr(supplier_commitment, "record_qc_readiness", step)
    assert api.post("/shield-link/deals/D1/qc-readiness", json={"ready_date": "soon"}).status_code == 422
    assert step.await_count == 0
    api.post("/shield-link/deals/D1/qc-readiness", json={**READY, "packed_pct": 90})
    assert step.await_args.args == ("D1", date(2030, 5, 6))
    assert step.await_args.kwargs["by"] == f"operator:{STAFF.email}" and step.await_args.kwargs["packed_pct"] == 90


async def test_a_hand_filed_shipping_bill_needs_a_real_date_and_the_right_stage(api, monkeypatch):
    emitted = AsyncMock()
    monkeypatch.setattr(sl, "_emit", emitted)
    monkeypatch.setattr(sl, "_fetch_deal", AsyncMock(return_value=SimpleNamespace(deal_id="D1", status="PO_ISSUED")))
    url = "/shield-link/deals/D1/customs/manual"
    assert api.post(url, json={**BILL, "shipping_bill_date": "6 May"}).status_code == 422
    assert api.post(url, json=BILL).status_code == 422, "goods that have not passed the inspection cannot be at customs"
    assert await get_repository().list_by_deal("D1") == []
    sl._fetch_deal.return_value = SimpleNamespace(deal_id="D1", status="IN_TRANSIT")
    assert api.post(url, json=BILL).status_code == 201
    saved = (await get_repository().list_by_deal("D1"))[0]
    assert (saved.order_type, saved.ext_ref, saved.provider_payload["recorded_by"]) == ("CHA", "SB-100", STAFF.email)
    assert emitted.await_args.args[2]["manual"] is True


async def test_an_inspection_report_is_served_or_reported_missing(api, tmp_path):
    report = tmp_path / "report.pdf"
    report.write_bytes(b"%PDF-1.4 report")
    await get_repository().save(_order(qc_documents=[
        {"name": "report.pdf", "mime": "application/pdf", "storage_uri": report.as_uri()},
        {"name": "lost.pdf", "storage_uri": (tmp_path / "lost.pdf").as_uri()}]))
    out = api.get("/shield-link/qc/TPO-1/documents/0")
    assert out.content == b"%PDF-1.4 report" and out.headers["content-type"] == "application/pdf"
    assert 'filename="report.pdf"' in out.headers["content-disposition"]
    for path in ("TPO-1/documents/1", "TPO-1/documents/7", "TPO-9/documents/0"):
        assert api.get(f"/shield-link/qc/{path}").status_code == 404


async def test_freight_is_compared_for_the_deals_own_lane(api, monkeypatch):
    compare = AsyncMock(return_value={"quotes": []})
    monkeypatch.setattr(freight_compare, "compare", compare)
    monkeypatch.setattr(continuations, "_supplier_port", AsyncMock(return_value="Kakinada, IN"))
    monkeypatch.setattr(continuations, "_pi_destination_port", AsyncMock(return_value="Jebel Ali, AE"))
    monkeypatch.setattr(sl, "_fetch_deal", AsyncMock(side_effect=NO_DEAL))
    assert api.get("/shield-link/deals/D1/freight-quotes").status_code == 404
    assert compare.await_count == 0
    monkeypatch.setattr(sl, "_fetch_deal", AsyncMock(return_value=SimpleNamespace(market="AE", hs_code="100630", quantity_mt=50.0)))
    assert api.get("/shield-link/deals/D1/freight-quotes").json() == {"quotes": []}
    assert compare.await_args.kwargs == {"origin": "Kakinada, IN", "destination": "Jebel Ali, AE", "market": "AE",
                                         "hs_code": "100630", "quantity_mt": 50.0}


def test_a_deal_without_a_container_has_no_clock_running(api):
    assert api.get("/shield-link/deals/D1/demurrage").json() == {"deal_id": "D1", "clocks": [], "attention": []}


async def test_an_empty_container_comes_back_once_there_was_one(api):
    url = "/shield-link/deals/D1/empty-returned"
    assert api.post(url, json={}).status_code == 404
    await get_repository().save(_order(order_type="FREIGHT", provider="maersk"))
    assert api.post(url, json={"returned_at": "yesterday"}).status_code == 422
    assert api.post(url, json={"returned_at": "2030-05-06T10:00:00", "evidence": "depot slip"}).status_code == 200
    saved = await get_repository().get("TPO-1")
    assert saved.empty_returned_at == datetime(2030, 5, 6, 10, tzinfo=UTC)
    assert len(await _audited("shipment.empty_returned")) == 1


async def test_a_carrier_call_finds_its_booking_or_is_refused(api, monkeypatch):
    sync = AsyncMock(return_value={"status": "ok"})
    monkeypatch.setattr(freight, "sync_shipment", sync)
    monkeypatch.setenv("MAERSK_WEBHOOK_SECRET", "hook-1")
    await get_repository().save(_order(order_type="FREIGHT", provider="maersk", ext_ref="BKG-1"))
    url = "/shield-link/carrier/maersk/webhook"
    booking = {"data": {"booking": {"carrierBookingReference": "BKG-1"}}}
    assert api.post(f"{url}?token=wrong", json=booking).status_code == 401
    assert api.post(f"{url}?token=hook-1", content=b"not json").status_code == 400
    assert api.post(f"{url}?token=hook-1", json={"carrierBookingReference": "BKG-9"}).status_code == 404
    assert sync.await_count == 0
    assert api.post(f"{url}?token=hook-1", json=booking).json() == {"status": "ok"}
    assert sync.await_args.args[0].tpo_id == "TPO-1" and sync.await_args.kwargs == {"source": "webhook"}


@pytest.mark.parametrize("error, code", [
    (WebhookVerifyError("bad signature"), 401), (TpoNotFoundError("BKG-1"), 404),
    (SharedBookingError([_order(), _order(tpo_id="TPO-2", deal_id="D2")], "DELIVERED"), 409), (RuntimeError("boom"), 500),
])
def test_a_forwarders_call_gets_an_answer_it_can_act_on(api, monkeypatch, error, code):
    monkeypatch.setattr(routes, "handle_freight_milestone", AsyncMock(side_effect=error))
    out = api.post("/shield-link/freight/webhook", json={"ext_ref": "BKG-1", "milestone": "ARRIVED"})
    assert out.status_code == code
    assert "boom" not in out.text, "an inner error is not shown to outsiders"


def test_the_clock_on_the_screen_uses_the_free_days_of_the_buyers_country(api, monkeypatch):
    from types import SimpleNamespace
    status = AsyncMock(return_value={})
    monkeypatch.setattr("services.shield_link.service._fetch_deal", AsyncMock(return_value=SimpleNamespace(destination_country=None, market="AE")))
    monkeypatch.setattr("shared.orchestration.demurrage.status", status)
    assert api.get("/shield-link/deals/D1/demurrage").status_code == 200
    status.assert_awaited_once_with("D1", "AE")
