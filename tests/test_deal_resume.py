"""A deal carried on from the console: the step taken again, failed orders retried, and what was done
outside the platform (freight, bank payment) recorded with the same checks and effects."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from services.escrow_guard import repository as escrow_repo
from services.escrow_guard import service as escrow
from services.escrow_guard.schemas import CreateEscrowRequest, EscrowHoldRecord, PayoutRecord
from services.hitl_approval import repository as hitl_repo
from services.hitl_approval.schemas import ApprovalRecord
from services.shield_link import repository as shield_repo
from services.shield_link import service as shield
from services.shield_link.schemas import ManualFreightRequest, ThirdPartyOrderRecord
from shared.auth.dependencies import AuthUser, require_portless
from shared.domain.enums import DealStatus
from shared.domain.events import EventTopic
from shared.orchestration import continuations, kill_switch, resume, supplier_commitment
from tests.factories import make

NOW = datetime.now(timezone.utc)
STAFF = AuthUser(user_id="u1", email="ops@portless.in", is_portless=True)


@pytest.fixture(autouse=True)
def repos(monkeypatch):
    hitl_repo._repository = hitl_repo.InMemoryHitlApprovalRepository()
    escrow_repo._repository = escrow_repo.InMemoryEscrowGuardRepository()
    shield_repo._repository = shield_repo.InMemoryShieldLinkRepository()
    monkeypatch.setattr(kill_switch, "assert_running", AsyncMock())
    yield
    hitl_repo._repository = escrow_repo._repository = shield_repo._repository = None


@pytest.fixture
def deal(monkeypatch):
    d = SimpleNamespace(deal_id="D1", status=DealStatus.QC_PASSED, supplier_legs=[], parties=[])
    monkeypatch.setattr("services.deals.service.get_deal", AsyncMock(side_effect=lambda _id: d))
    return d


def _gate(approval_id, action, status, **over):
    base = {"decision": "APPROVE" if "APPROVED" in status else None, "risk_flags": [], "callback_payload": {}, "deal_id": "D1"}
    return make(ApprovalRecord, approval_id=approval_id, action=action, status=status, **{**base, **over})


# ── the step taken again ────────────────────────────────────────────────────

@pytest.mark.parametrize("status,handler", [
    ("NEGOTIATING", "on_negotiation_started"), ("PI_SENT", "on_pi_sent"), ("PI_ACCEPTED", "on_pi_accepted"),
    ("ESCROW_FUNDED", "on_escrow_funded"), ("PO_ISSUED", "on_po_issued"), ("QC_PASSED", "on_qc_passed"),
    ("IN_TRANSIT", "on_freight_booked"), ("CLEARED", "on_customs_cleared"),
])
async def test_the_step_of_the_status_runs_again(deal, monkeypatch, status, handler):
    deal.status = DealStatus(status)
    run = AsyncMock()
    monkeypatch.setattr(continuations, handler, run)
    monkeypatch.setattr(supplier_commitment, "get", AsyncMock(return_value=None))
    out = await resume.resume("D1")
    run.assert_awaited_once()
    assert run.await_args.args[0].payload["resumed"] is True
    assert out["status"] == status and out["detail"]


async def test_a_rejected_gate_is_asked_again_and_a_failed_action_is_named(deal, monkeypatch):
    repo = hitl_repo.get_repository()
    await repo.save(_gate("A1", "BOOK_FREIGHT", "REJECTED", idempotency_key="auto-freight-D1"))
    await repo.save(_gate("A2", "ISSUE_PO", "APPROVED", idempotency_key="auto-po-D1", callback_state="FAILED", callback_error="x"))

    async def asks(event):
        assert await repo.get_by_idempotency_key("auto-freight-D1") is None  # free for a new gate
        await repo.save(_gate("A3", "BOOK_FREIGHT", "PENDING", idempotency_key="auto-freight-D1"))
    monkeypatch.setattr(continuations, "on_qc_passed", asks)
    out = await resume.resume("D1")
    assert out["gates_asked_again"] == 1 and out["waiting_for"] == ["BOOK_FREIGHT"]
    assert out["failed_actions"] == [{"approval_id": "A2", "action": "ISSUE_PO", "error": "x"}]
    assert (await repo.get("A2")).idempotency_key == "auto-po-D1"


async def test_an_agreed_deal_issues_its_invoice_at_the_agreed_price(deal, monkeypatch):
    deal.status = DealStatus.NEGOTIATION_AGREED
    session = SimpleNamespace(agreed_price=1200.0, negotiation_id="N1")
    monkeypatch.setattr("agents.negotiation_agent.repository.get_repository",
                        lambda: SimpleNamespace(get_session_by_deal=AsyncMock(return_value=session)))
    monkeypatch.setattr(supplier_commitment, "reopen", AsyncMock())

    async def issues(event):
        assert event.payload["agreed_price"] == 1200.0 and event.payload["negotiation_id"] == "N1"
        deal.status = DealStatus.PI_SENT
    monkeypatch.setattr(continuations, "on_negotiation_agreed", issues)
    assert (await resume.resume("D1"))["detail"] == "moved from NEGOTIATION_AGREED to PI_SENT"
    session.agreed_price = None
    deal.status = DealStatus.NEGOTIATION_AGREED
    with pytest.raises(ValueError, match="agreed price"):
        await resume.resume("D1")


async def test_a_waiting_escrow_is_read_from_its_provider(deal, monkeypatch):
    deal.status = DealStatus.ESCROW_PENDING
    await escrow_repo.get_repository().save_hold(make(EscrowHoldRecord, escrow_id="E1", deal_id="D1", provider="tazapay", ext_ref="TZ1", status="PENDING"))
    poll = AsyncMock()
    monkeypatch.setattr(escrow, "poll_provider", poll)
    assert "payment" in (await resume.resume("D1"))["detail"]
    poll.assert_awaited_once_with("E1")


async def test_an_acknowledged_order_books_its_inspection(deal, monkeypatch):
    deal.status = DealStatus.PO_ISSUED
    monkeypatch.setattr(continuations, "on_po_issued", AsyncMock())
    monkeypatch.setattr(supplier_commitment, "get", AsyncMock(return_value=SimpleNamespace(po_ack="acknowledged")))
    book = AsyncMock()
    monkeypatch.setattr(supplier_commitment, "book_qc_when_ready", book)
    await resume.resume("D1")
    book.assert_awaited_once_with("D1")


async def test_a_finished_deal_has_no_step(deal):
    deal.status = DealStatus.PAID
    with pytest.raises(ValueError):
        await resume.resume("D1")


async def test_suppliers_are_looked_at_again_only_after_all_declined(monkeypatch):
    rec = supplier_commitment.Commitment(deal_id="D1", agreed_price=1.0, quantity_mt=1.0, status="requested", attempts=[
        make(supplier_commitment.Attempt, supplier_id="S1", outcome="declined")], skipped=[{"supplier_id": "S2"}])
    monkeypatch.setattr(supplier_commitment, "get", AsyncMock(return_value=rec))
    monkeypatch.setattr(supplier_commitment, "_save", AsyncMock())
    advance = AsyncMock(return_value="requested")
    monkeypatch.setattr(supplier_commitment, "mark_and_advance", advance)
    assert await supplier_commitment.reopen("D1") == "requested"
    advance.assert_not_awaited()
    rec.status = "exhausted"
    await supplier_commitment.reopen("D1")
    advance.assert_awaited_once()
    assert rec.skipped == [] and rec.status == "requested"


# ── a provider that failed is asked again ───────────────────────────────────

async def test_a_failed_escrow_is_opened_again(monkeypatch):
    repo = escrow_repo.get_repository()
    await repo.save_hold(make(EscrowHoldRecord, escrow_id="E1", deal_id="D1", status="FAILED", idempotency_key="k"))
    monkeypatch.setattr(escrow, "_fetch_deal", AsyncMock(return_value=SimpleNamespace(deal_id="D1", status=SimpleNamespace(value="PI_ACCEPTED"))))
    monkeypatch.setattr(escrow, "_transition_deal", AsyncMock())
    monkeypatch.setattr(escrow, "_emit", AsyncMock())
    out = await escrow.create_escrow(CreateEscrowRequest(deal_id="D1", provider="tazapay", amount=100.0, idempotency_key="k"))
    assert out.escrow_id != "E1" and out.ext_ref
    again = await escrow.create_escrow(CreateEscrowRequest(deal_id="D1", provider="tazapay", amount=100.0, idempotency_key="k"))
    assert again.escrow_id == out.escrow_id


@pytest.mark.parametrize("status,age,counts", [("FAILED", 0, False), ("PENDING", 60, False), ("PENDING", 1, True), ("BOOKED", 60, True)])
async def test_only_a_live_order_blocks_a_new_one(status, age, counts):
    repo = shield_repo.get_repository()
    await repo.save(make(ThirdPartyOrderRecord, tpo_id="T1", deal_id="D1", status=status, idempotency_key="k", ext_ref=None,
                         created_at=NOW - timedelta(minutes=age)))
    assert (await shield._earlier_order("k") is not None) is counts


# ── freight booked elsewhere ────────────────────────────────────────────────

@pytest.fixture
def freight(deal, monkeypatch):
    state = SimpleNamespace(blocks=[], transitions=AsyncMock(), emit=AsyncMock())
    monkeypatch.setattr(shield, "_fetch_deal", AsyncMock(return_value=deal))
    monkeypatch.setattr(shield, "_transition_deal", state.transitions)
    monkeypatch.setattr(shield, "_emit", state.emit)
    monkeypatch.setattr("shared.orchestration.compliance.open_blocks", AsyncMock(side_effect=lambda _d: state.blocks))
    monkeypatch.setattr("shared.orchestration.compliance.enabled", lambda: True)
    monkeypatch.setattr("shared.orchestration.compliance.get_record", AsyncMock(return_value=SimpleNamespace(
        loading=SimpleNamespace(container_numbers=["MSKU1234565"], seal_numbers=["S1"]))))
    monkeypatch.setattr("shared.orchestration.trade_brief.brief", AsyncMock(return_value={"port_of_destination": "Hamburg"}))
    monkeypatch.setattr("shared.orchestration.freight_status.sync", AsyncMock())
    return state


BOOKING = ManualFreightRequest(carrier="Maersk", booking_reference="BK-7", eta="2027-02-01", cost_usd=1500, evidence="forwarder mail")


async def test_freight_booked_elsewhere_counts_like_a_booking(freight):
    await hitl_repo.get_repository().save(_gate("A1", "BOOK_FREIGHT", "PENDING"))
    out = await shield.book_freight_by_hand("D1", BOOKING, by="ops")
    assert out.status == "BOOKED" and out.container_number == "MSKU1234565" and out.destination_port == "Hamburg"
    assert freight.transitions.await_args.args[1] == "IN_TRANSIT"
    assert freight.emit.await_args.args[0] == EventTopic.FREIGHT_BOOKED and freight.emit.await_args.args[2]["eta"] == "2027-02-01"
    assert (await hitl_repo.get_repository().get("A1")).status == "REJECTED"  # answered by the booking
    assert (await shield.book_freight_by_hand("D1", BOOKING, by="ops")).tpo_id == out.tpo_id
    assert freight.transitions.await_count == 1


@pytest.mark.parametrize("why", ["no gate", "open findings", "block", "status"])
async def test_freight_booked_elsewhere_passes_the_same_checks(freight, deal, why):
    if why != "no gate":
        flags = ["compliance:seal"] if why == "open findings" else []
        await hitl_repo.get_repository().save(_gate("A1", "BOOK_FREIGHT", "PENDING", risk_flags=flags))
    freight.blocks = ["seal_mismatch"] if why == "block" else []
    if why == "status":
        deal.status = DealStatus.PO_ISSUED
    with pytest.raises(shield.InvalidDealState):
        await shield.book_freight_by_hand("D1", BOOKING, by="ops")
    freight.transitions.assert_not_awaited()


# ── a payment made by the bank ──────────────────────────────────────────────

@pytest.fixture
async def payout(monkeypatch):
    repo = escrow_repo.get_repository()
    await repo.save_hold(make(EscrowHoldRecord, escrow_id="E1", deal_id="D1", status="RELEASED", disputed=False))
    await repo.save_payout(make(PayoutRecord, payout_id="P1", deal_id="D1", amount=900.0, currency="USD", status="REQUESTED",
                                idempotency_key="pay-1", total_owed=900.0))
    await hitl_repo.get_repository().save(_gate("A1", "RELEASE_SUPPLIER_PAYOUT", "APPROVED", callback_state="DONE",
                                                callback_payload={"idempotency_key": "pay-1"}))
    await hitl_repo.get_repository().save(_gate("A0", "BOOK_FREIGHT", "APPROVED", callback_state="DONE"))
    monkeypatch.setattr(escrow, "_assert_payout_room", AsyncMock(return_value=900.0))
    monkeypatch.setattr(escrow, "_fetch_deal", AsyncMock(return_value=SimpleNamespace(deal_id="D1", supplier_legs=[], status=DealStatus.CLEARED)))
    monkeypatch.setattr(escrow, "_patch_deal_realized_margin", AsyncMock())
    monkeypatch.setattr(escrow, "_emit", AsyncMock())
    moved = AsyncMock()
    monkeypatch.setattr(escrow, "_transition_deal", moved)
    return moved


async def test_a_bank_payment_closes_the_deal(payout):
    out = await escrow.record_payout_by_hand("P1", outcome="COMPLETED", reference="UTR1", note="bank statement", by="cfo")
    assert out.status == "COMPLETED" and out.ext_ref == "UTR1" and payout.await_args.args[1] == "PAID"
    with pytest.raises(escrow.InvalidDealState):
        await escrow.record_payout_by_hand("P1", outcome="FAILED", reference="UTR1", note="bank statement", by="cfo")
    with pytest.raises(escrow.PayoutNotFoundError):
        await escrow.record_payout_by_hand("P9", outcome="FAILED", reference="UTR1", note="bank statement", by="cfo")


async def test_a_payment_that_did_not_go_through_can_be_sent_again(payout):
    out = await escrow.record_payout_by_hand("P1", outcome="FAILED", reference="REF1", note="returned by the bank", by="cfo")
    assert out.status == "FAILED"
    gate = await hitl_repo.get_repository().get("A1")
    assert gate.callback_state == "FAILED" and "returned by the bank" in gate.callback_error
    assert (await hitl_repo.get_repository().get("A0")).callback_state == "DONE"
    payout.assert_not_awaited()


async def test_a_disputed_escrow_books_no_payment(payout):
    repo = escrow_repo.get_repository()
    await repo.save_hold((await repo.get_hold("E1")).model_copy(update={"disputed": True}))
    with pytest.raises(escrow.InvalidDealState):
        await escrow.record_payout_by_hand("P1", outcome="COMPLETED", reference="UTR1", note="bank statement", by="cfo")


# ── the routes ──────────────────────────────────────────────────────────────

@pytest.fixture
def client(monkeypatch):
    from services.deals import router as deals
    from services.escrow_guard.router import router as escrow_router
    from services.shield_link.router import router as shield_router
    app = FastAPI()
    for r in (deals.router, escrow_router, shield_router):
        app.include_router(r)
    app.dependency_overrides[require_portless] = lambda: STAFF
    monkeypatch.setattr(deals, "_org_deal", AsyncMock())
    relay = AsyncMock()
    monkeypatch.setattr("shared.audit_log.staff_relay", relay)
    client = TestClient(app)
    client.relay = relay
    return client


@pytest.mark.parametrize("error,code", [(None, 200), (ValueError("no step"), 422), (shield.ConnectorCallError("down"), 502)])
def test_resume_route(client, monkeypatch, error, code):
    monkeypatch.setattr(resume, "resume", AsyncMock(return_value={"detail": "ok"}, side_effect=error))
    assert client.post("/deals/D1/resume").status_code == code
    assert client.relay.await_count == (1 if code == 200 else 0)


def test_accepting_the_exposure_sends_the_invoice_it_held_back(client, monkeypatch):
    monkeypatch.setattr("services.deals.repository.get_repository", lambda: SimpleNamespace(set_fields=AsyncMock()))
    monkeypatch.setattr(resume, "resume", AsyncMock(return_value={"detail": "moved"}))
    assert client.post("/deals/D1/exposure/accept", json={"reason": "known buyer, insured"}).json()["resumed"] == {"detail": "moved"}
    monkeypatch.setattr(resume, "resume", AsyncMock(side_effect=ValueError("not agreed yet")))
    out = client.post("/deals/D1/exposure/accept", json={"reason": "known buyer, insured"})
    assert out.status_code == 200 and out.json()["resumed"] == {"detail": "not agreed yet"}


def test_recording_a_payment_needs_a_money_approver_on_an_approved_network(client, monkeypatch):
    body = {"outcome": "COMPLETED", "reference": "UTR1", "reason": "on the bank statement"}
    record = AsyncMock(return_value=make(escrow.PayoutResponse, payout_id="P1", deal_id="D1"))
    monkeypatch.setattr(escrow, "record_payout_by_hand", record)
    monkeypatch.setenv("AUTH_MONEY_APPROVER_EMAILS", "cfo@portless.in")
    assert client.post("/escrow-guard/payouts/P1/record", json=body).status_code == 403
    monkeypatch.setenv("AUTH_MONEY_APPROVER_EMAILS", "ops@portless.in")
    monkeypatch.setattr("shared.auth.money_network.check", lambda _r: "not from here")
    assert client.post("/escrow-guard/payouts/P1/record", json=body).status_code == 403
    monkeypatch.setattr("shared.auth.money_network.check", lambda _r: None)
    record.assert_not_awaited()
    assert client.post("/escrow-guard/payouts/P1/record", json=body).status_code == 200
    record.side_effect = escrow.PayoutNotFoundError("P1")
    assert client.post("/escrow-guard/payouts/P1/record", json=body).status_code == 404
    record.side_effect = escrow.InvalidDealState("D1", "a", "b")
    assert client.post("/escrow-guard/payouts/P1/record", json=body).status_code == 409


def test_manual_freight_route(client, monkeypatch):
    body = {"carrier": "Maersk", "booking_reference": "BK-7", "evidence": "forwarder mail"}
    book = AsyncMock(return_value=make(shield.ThirdPartyOrderResponse, tpo_id="T1", deal_id="D1"))
    monkeypatch.setattr(shield, "book_freight_by_hand", book)
    assert client.post("/shield-link/deals/D1/freight/manual", json=body).status_code == 201
    book.side_effect = shield.InvalidDealState("D1", "a", "b")
    assert client.post("/shield-link/deals/D1/freight/manual", json=body).status_code == 422
    book.side_effect = shield.DealNotFoundError("D1")
    assert client.post("/shield-link/deals/D1/freight/manual", json=body).status_code == 404


# ── the catalogue page ──────────────────────────────────────────────────────

async def test_saving_the_catalogue_keeps_what_the_page_does_not_know(monkeypatch):
    from shared import catalogue
    monkeypatch.setattr(catalogue, "_mongo_collection", lambda: None)
    monkeypatch.setattr(catalogue, "_state", catalogue.Catalogue())
    await catalogue.set_catalogue([{"product_id": "rice", "hs_code": "100630", "name": "Rice", "markets": ["AE"], "container_mt": 26}])
    out = await catalogue.set_catalogue([{"product_id": "rice", "hs_code": "100630", "name": "Basmati rice", "markets": []}])
    assert out.products[0].name == "Basmati rice" and out.products[0].markets == [] and out.products[0].container_mt == 26


async def test_a_payment_the_provider_reports_as_failed_can_be_sent_again(payout, monkeypatch):
    from services.escrow_guard.schemas import PayoutWebhookPayload
    repo = escrow_repo.get_repository()
    await repo.save_payout((await repo.get_payout("P1")).model_copy(update={"ext_ref": "PN1", "status": "PROCESSING"}))
    monkeypatch.setattr("shared.connectors.payments.PayoneerConnector.webhook_verify", AsyncMock(return_value=True))
    await escrow.handle_payout_webhook(PayoutWebhookPayload(ext_ref="PN1", status="FAILED", notes="account closed"), {}, b"{}")
    gate = await hitl_repo.get_repository().get("A1")
    assert gate.callback_state == "FAILED" and "account closed" in gate.callback_error


@pytest.mark.parametrize("error,code", [(None, 200), ("not retryable", 409), ("approver", 403), ("missing", 404), ("block", 409)])
def test_run_again_route(monkeypatch, error, code):
    from services.hitl_approval import router as hitl_router
    from services.hitl_approval import service as hitl
    from services.hitl_approval.schemas import ApprovalResponse
    app = FastAPI()
    app.include_router(hitl_router.router)
    app.dependency_overrides[require_portless] = lambda: STAFF
    raises = {"not retryable": hitl.CallbackNotRetryable("x"), "missing": hitl.ApprovalNotFoundError("A1"),
              "approver": hitl.NotMoneyApprover("A1", "ISSUE_PO", "ops"), "block": hitl.ComplianceBlockedError("A1", ["x"])}.get(error)
    monkeypatch.setattr(hitl, "retry_callback", AsyncMock(return_value=ApprovalResponse.from_record(_gate("A1", "ISSUE_PO", "APPROVED")), side_effect=raises))
    monkeypatch.setattr("shared.audit_log.record", AsyncMock())
    assert TestClient(app).post("/hitl-approval/approvals/A1/retry").status_code == code


# ── an approved payout sent again ───────────────────────────────────────────

class _Rail:
    keys: list[str] = []

    async def book(self, payload):
        self.keys.append(payload["idempotency_key"])
        return {"ext_ref": "PN9", "status": "PROCESSING"}


def _again():
    from services.escrow_guard.schemas import PayoutRequest
    return escrow.request_payout(PayoutRequest(deal_id="D1", payee_id="SUP", amount=900.0, idempotency_key="pay-1", total_owed=900.0))


@pytest.mark.parametrize("answered,key", [(None, "pay-1"), ("PN1", "pay-1-after-P1")])
async def test_a_failed_payout_is_sent_again_and_never_paid_twice(payout, monkeypatch, answered, key):
    """The provider never answered: the same key, so it cannot pay twice. It said failed: a new key."""
    repo = escrow_repo.get_repository()
    await repo.save_payout((await repo.get_payout("P1")).model_copy(update={"status": "FAILED", "ext_ref": answered}))
    _Rail.keys = []
    monkeypatch.setattr(escrow, "PayoneerConnector", _Rail)
    monkeypatch.setattr(escrow, "_leg_check", AsyncMock())
    out = await _again()
    assert out.payout_id != "P1" and _Rail.keys == [key]
    assert (await repo.get_payout("P1")).idempotency_key == "pay-1#failed-P1"
    assert (await _again()).payout_id == out.payout_id and len(_Rail.keys) == 1


async def test_a_payout_without_an_answer_waits_for_a_person(payout):
    repo = escrow_repo.get_repository()
    p = await repo.get_payout("P1")
    await repo.save_payout(p.model_copy(update={"created_at": datetime.now(timezone.utc)}))
    assert (await _again()).payout_id == "P1"  # just started: the same payout
    await repo.save_payout(p.model_copy(update={"created_at": NOW - timedelta(hours=1)}))
    with pytest.raises(escrow.ConnectorCallError, match="Look it up"):
        await _again()


async def test_the_books_do_not_depend_on_the_approval_or_the_legs(payout, monkeypatch):
    monkeypatch.setattr("services.hitl_approval.repository.get_repository", lambda: (_ for _ in ()).throw(RuntimeError("away")))
    monkeypatch.setattr("shared.orchestration.supplier_legs.is_multi", lambda _d: True)
    monkeypatch.setattr("shared.orchestration.supplier_legs.owed_by_leg", AsyncMock(return_value={}))
    monkeypatch.setattr("shared.orchestration.supplier_legs.every_leg_paid", lambda *_a: False)
    out = await escrow.record_payout_by_hand("P1", outcome="COMPLETED", reference="UTR1", note="bank statement", by="cfo")
    assert out.status == "COMPLETED"
    payout.assert_not_awaited()  # one supplier of the deal is still owed


@pytest.mark.parametrize("statuses,ready", [(["confirmed", "confirmed"], True), (["confirmed", "requested"], False), ([], False)])
async def test_a_deal_of_several_suppliers_waits_for_every_one(monkeypatch, statuses, ready):
    legs = [SimpleNamespace(status=s) for s in statuses]
    monkeypatch.setattr("services.deals.service.get_deal", AsyncMock(return_value=SimpleNamespace(
        composition={"approved": True}, supplier_legs=legs or ["x"])))
    monkeypatch.setattr("shared.orchestration.supplier_legs.active_legs", lambda _d: legs)
    assert await supplier_commitment.ready_for_pi("D1", agreed_price=1.0, quantity_mt=1.0, market="AE") is ready


async def test_a_shipment_of_several_suppliers_is_compared_with_each_order(monkeypatch):
    from shared.orchestration import compliance, supplier_legs
    rec = compliance.ComplianceRecord(deal_id="D1", loading=compliance.LoadingRecord(
        container_numbers=["C1"], seal_numbers=["S1"], loaded_quantity_mt=40.0))
    monkeypatch.setattr(compliance, "get_record", AsyncMock(return_value=rec))
    monkeypatch.setattr(compliance, "_pi_po", AsyncMock(return_value=(None, SimpleNamespace(quantity_mt=20.0))))
    monkeypatch.setattr(supplier_legs, "is_multi", lambda _d: True)
    monkeypatch.setattr(supplier_legs, "active_legs", lambda _d: [SimpleNamespace(quantity_mt=20.0), SimpleNamespace(quantity_mt=20.0)])
    short = compliance.Finding(code="leg_short", severity="review", message="leg 2 short")
    monkeypatch.setattr(supplier_legs, "shipment_findings", lambda _d, _t: [short])
    out = await compliance.check_shipment(SimpleNamespace(deal_id="D1", hs_code="100630", quantity_mt=40.0, match_results=[], parties=[]))
    codes = [f.code for f in out.findings]
    assert "leg_short" in codes and "shipment_qty_mismatch" not in codes  # 40 MT against both orders


async def test_a_supplier_paper_is_kept_in_the_database_without_drive(monkeypatch):
    from services.trade_min import supplier_onboarding
    monkeypatch.setattr("shared.documents.store.keep", AsyncMock(return_value="mongo://stored_files/1"))
    monkeypatch.setattr("shared.connectors.google_drive.get_connector", lambda: SimpleNamespace(is_configured=lambda: False))
    assert await supplier_onboarding._store_file("supplier:x", "cheque.pdf", b"x", "application/pdf") == {
        "storage": "database", "uri": "mongo://stored_files/1"}


async def test_a_supplier_papers_name_never_leaves_its_folder(monkeypatch, tmp_path):
    from services.trade_min import supplier_onboarding
    monkeypatch.setattr("shared.documents.store.keep", AsyncMock(return_value=None))
    monkeypatch.setattr("shared.connectors.google_drive.get_connector", lambda: SimpleNamespace(is_configured=lambda: False))
    monkeypatch.setattr("tempfile.gettempdir", lambda: str(tmp_path))
    for name in ("../../../cheque.pdf", "..\\..\\..\\cheque.pdf"):
        kept = await supplier_onboarding._store_file("supplier:x", name, b"x", "application/pdf")
        assert kept["storage"] == "local" and kept["path"] == str(tmp_path / "portless-docs" / "suppliers" / "supplier_x" / "cheque.pdf")
