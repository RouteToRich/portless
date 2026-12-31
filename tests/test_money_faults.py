"""Money faults: two people or two copies of the app at once, the wrong currency, too much money, money for a
closed order, and steps of an order that moved on (each was found by the test catalogue)."""
from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from mongomock_motor import AsyncMongoMockClient

from services.escrow_guard import service as svc
from services.escrow_guard.repository import CLAIM_LIFE, InMemoryEscrowGuardRepository, MongoEscrowGuardRepository, get_repository
from services.escrow_guard.schemas import EscrowHoldRecord, PayoutRequest, RefundRequest
from shared.domain.enums import DealStatus
from shared.domain.events import EventTopic
from tests.factories import make
from tests.test_escrow_money_chain import _deal, _fund, _open, _repo, emitted  # noqa: F401 — fixtures

NOW = datetime(2026, 12, 31, 9, 0, tzinfo=UTC)


@pytest.fixture
def gates():
    asked = []

    async def create(req):
        asked.append(req)
        return SimpleNamespace(approval_id=f"A{len(asked)}", status="PENDING", required_approvals=1)
    with (patch("services.hitl_approval.service.create_approval", new=create),
          patch("services.hitl_approval.service.list_approvals", new=AsyncMock(return_value=[]))):
        yield asked


def _status(value):
    return patch("services.escrow_guard.service._deal_status", new=AsyncMock(return_value=value))


@pytest.mark.parametrize("backend", ["memory", "mongo"])
async def test_one_money_decision_at_a_time(backend):
    db = AsyncMongoMockClient()["t"]
    repo = InMemoryEscrowGuardRepository() if backend == "memory" else MongoEscrowGuardRepository(db["h"], db["p"])
    await repo.save_hold(make(EscrowHoldRecord, escrow_id="E1", deal_id="D1", status="FUNDED", amount=100.0, tranches=[]))
    assert await repo.claim_money("E1", "a") is True and await repo.claim_money("E1", "b") is False
    await repo.release_money_claim("E1", "b")
    assert await repo.claim_money("E1", "b") is False
    await repo.release_money_claim("E1", "a")
    assert await repo.claim_money("E1", "b") is True and await repo.claim_money("nope", "a") is False
    # a copy that died with the claim does not block the money for ever
    old = datetime.now(UTC) - CLAIM_LIFE - timedelta(minutes=1)
    if backend == "memory":
        repo._holds["E1"].money_claim_at = old
    else:
        await db["h"].update_one({"escrow_id": "E1"}, {"$set": {"money_claim_at": old.isoformat()}})
    assert await repo.claim_money("E1", "c") is True


async def test_a_payment_reported_ten_times_at_once_is_booked_once(emitted):  # noqa: F811
    esc = await _open(amount=25000.0)
    await asyncio.gather(*(_fund(esc, event_id=f"ev-{n % 2}") for n in range(10)))
    assert [t for t, _d, _p in emitted].count(EventTopic.ESCROW_FUNDED) == 1
    assert (await get_repository().get_hold(esc.escrow_id)).funded_amount == 25000.0


async def test_two_refunds_at_once_pay_back_once(emitted):  # noqa: F811
    esc = await _open(amount=25000.0)
    await _fund(esc)
    paid = []

    class Provider:
        async def refund(self, body):
            await asyncio.sleep(0.01)
            paid.append(body["amount"])
            return {"id": "R"}
    with (patch.object(svc, "_payment_connector", lambda p: Provider()),
          patch.object(svc, "_transition_deal", new=AsyncMock()),
          patch.object(svc, "_fetch_deal", new=AsyncMock(return_value=_deal(status="DISPUTE")))):
        out = await asyncio.gather(*(svc.refund(esc.escrow_id, RefundRequest(reason="x")) for _ in range(2)), return_exceptions=True)
    assert paid == [25000.0] and all(getattr(o, "status", "REFUNDED") == "REFUNDED" for o in out)
    hold = await get_repository().get_hold(esc.escrow_id)
    assert hold.status == "REFUNDED" and hold.money_claim is None


async def test_different_payouts_at_once_never_exceed_what_is_there(emitted):  # noqa: F811
    esc = await _open(amount=10000.0)
    await _fund(esc)
    repo = get_repository()
    hold = await repo.get_hold(esc.escrow_id)
    done = [t.model_copy(update={"status": "RELEASED"}) if t.tranche_id == "T1" else t for t in hold.tranches]
    await repo.save_hold(hold.model_copy(update={"tranches": done, "released_total": 3000.0}))
    with patch.object(svc, "_fetch_deal", new=AsyncMock(return_value=_deal(status="CLEARED"))):
        out = await asyncio.gather(*(svc.request_payout(PayoutRequest(
            deal_id="DEAL-M1", payee_id="S", amount=2000.0, total_owed=8000.0, idempotency_key=f"k{n}")) for n in range(3)),
            return_exceptions=True)
    asked = [p.amount for p in await repo.list_payouts_by_deal("DEAL-M1")]
    assert asked == [2000.0] and sum(isinstance(o, svc.InvalidDealState) for o in out) == 2


async def test_what_was_paid_too_much_goes_back_and_the_order_goes_on(emitted, gates):  # noqa: F811
    esc = await _open(amount=25000.0)
    with _status("ESCROW_PENDING"):
        await _fund(esc, amount=26000.0)
    (gate,) = [g for g in gates if g.action == "REFUND_ESCROW"]
    assert gate.financial_impact_usd == 1000.0 and "refund_of_overpayment" in gate.risk_flags and gate.callback_payload["excess_only"]
    with patch.object(svc, "_fetch_deal", new=AsyncMock(return_value=_deal(status="ESCROW_FUNDED"))):
        out = await svc.refund(esc.escrow_id, RefundRequest(reason="too much", excess_only=True))
        with pytest.raises(svc.InvalidDealState):  # there is no second overpayment
            await svc.refund(esc.escrow_id, RefundRequest(reason="again", excess_only=True))
    hold = await get_repository().get_hold(esc.escrow_id)
    assert out.status == "FUNDED" and hold.excess_refunded == 1000.0 and hold.overpaid is None
    assert svc._undisbursed_or_refuse(hold) == 25000.0


async def test_money_for_a_closed_order_is_asked_back(emitted, gates):  # noqa: F811
    esc = await _open(amount=25000.0)
    with _status("CANCELLED"):
        out, moved = await _fund(esc)
    assert out["status"] == "deal_closed" and [g.action for g in gates] == ["REFUND_ESCROW"]
    moved.assert_not_awaited()
    assert any(p.get("reason") == "funding_after_deal_closed" for _t, _d, p in emitted)


async def test_the_provider_reports_another_currency(emitted, monkeypatch):  # noqa: F811
    esc = await _open(amount=25000.0)

    class Provider:
        async def status(self, ref):
            return {}

        def interpret_status(self, body, tranches, event):
            return {"funded": True, "funded_amount": 25000.0, "currency": "EUR", "released": []}
    monkeypatch.setattr(svc, "_payment_connector", lambda p: Provider())
    await svc.poll_provider(esc.escrow_id)
    await svc.poll_provider(esc.escrow_id)
    assert (await get_repository().get_hold(esc.escrow_id)).status == "PENDING"
    assert len([p for _t, _d, p in emitted if p.get("reason") == "funding_currency_mismatch"]) == 1


async def test_acceptance_before_delivery_asks_a_person(emitted, gates):  # noqa: F811
    hold = make(EscrowHoldRecord, inspection_deadline=None)
    assert svc.not_delivered_flags(hold) == ["not_delivered"]
    assert svc.not_delivered_flags(hold.model_copy(update={"inspection_deadline": NOW})) == []


# --- approvals of an order that moved on --------------------------------------------------------

@pytest.mark.parametrize("status, action, refused", [
    ("CANCELLED", "ISSUE_PO", True), ("DISPUTE", "RELEASE_SUPPLIER_PAYOUT", True), ("REFUNDED", "BOOK_FREIGHT", True),
    ("CLEARED", "RELEASE_SUPPLIER_PAYOUT", False), ("CANCELLED", "REFUND_ESCROW", False)])
async def test_a_step_of_a_closed_order_cannot_be_approved(status, action, refused):
    from services.hitl_approval import service as hitl
    deals = SimpleNamespace(get=AsyncMock(return_value=SimpleNamespace(status=DealStatus(status))))
    record = SimpleNamespace(approval_id="A", action=action, deal_id="D")
    with patch("services.deals.repository.get_repository", return_value=deals):
        if refused:
            with pytest.raises(hitl.DealMovedOn, match=status):
                await hitl._refuse_if_deal_moved_on(record)
        else:
            await hitl._refuse_if_deal_moved_on(record)


async def test_a_refused_payout_is_asked_again_with_the_right_amount():
    from services.hitl_approval import callbacks
    again = AsyncMock()
    deal = SimpleNamespace(deal_id="D", status=DealStatus.CLEARED)
    body = {"deal_id": "D", "payee_id": "S", "amount": 5.0, "idempotency_key": "k"}
    for error, asked in ((svc.MoneyDecisionInProgress("D"), 0), (svc.InvalidDealState("D", "nothing left", "money"), 1)):
        with (patch("services.escrow_guard.service.request_payout", new=AsyncMock(side_effect=error)),
              patch("services.deals.service.get_deal", new=AsyncMock(return_value=deal)),
              patch("shared.orchestration.continuations._supplier_payout_gate", new=again),
              pytest.raises(svc.InvalidDealState)):
            await callbacks._cb_release_supplier_payout("D", body)
        assert again.await_count == asked


# --- the exception says what is wrong ------------------------------------------------------------

def _exception(**context):
    from services.exception_resolver.schemas import ExceptionRecord
    return make(ExceptionRecord, deal_id="D", context=context)


def test_unmatched_money_goes_to_a_person_with_its_own_words():
    from services.exception_resolver import agent
    record = _exception(category="PAYMENT_FAILED", reason="funding_currency_mismatch", action_required="ask_the_provider")
    assert agent._named_category(record).value == "PAYMENT_FAILED" and agent._said(record) == "funding_currency_mismatch"
    assert agent._named_category(_exception(category="nonsense")).value in ("UNKNOWN", "CONNECTOR_ERROR")


# --- inspections, ships and papers ----------------------------------------------------------------

def test_the_invoice_is_valid_until_the_end_of_the_day_in_india():
    from services.dealmaker.service import valid_until
    late = datetime(2026, 12, 31, 20, 0, tzinfo=UTC)  # already 1 January in India
    assert valid_until(late, 7) == datetime(2027, 1, 8, 18, 29, 59, tzinfo=UTC)


def _order(**kw):
    from services.shield_link.schemas import ThirdPartyOrderRecord
    return make(ThirdPartyOrderRecord, **{"deal_id": "D", **kw})


@pytest.mark.parametrize("vessel, eta, moved", [("A", "2027-01-10", False), ("A", "2027-01-11", False), ("A", "2027-01-12", True),
                                                ("B", "2027-01-10", True), ("A", "soon", False)])
def test_another_ship_or_two_days_is_a_move(vessel, eta, moved):
    from services.shield_link.freight import _moved
    assert _moved(_order(vessel="A", eta="2027-01-10"), _order(vessel=vessel, eta=eta)) is moved


async def test_containers_nobody_loaded_hold_the_deal(monkeypatch):
    from shared.orchestration import compliance
    record = compliance.ComplianceRecord(deal_id="D", loading=compliance.LoadingRecord(container_numbers=["MSKU1"]))
    monkeypatch.setattr(compliance, "get_record", AsyncMock(return_value=record))
    monkeypatch.setattr(compliance, "save_record", AsyncMock())
    assert await compliance.check_containers("D", ["msku1 ", "TGHU9"]) == ["TGHU9"] and record.holds == ["container_mismatch"]
    assert await compliance.check_containers("D", ["TGHU9"]) == ["TGHU9"]  # still wrong: nothing new to save
    compliance.save_record.assert_awaited_once()
    assert await compliance.check_containers("D", ["MSKU1"]) == [] and record.holds == []


async def test_the_status_event_finds_its_inspection():
    from shared.orchestration.continuations import _qc_facts
    order = _order(tpo_id="T", ext_ref="Q-1", order_type="QC", qc_result="PASS", inspection_type="PSI", leg_id=None,
                   provider_payload={"result_loading": {"seal_numbers": ["S1"]}, "result_notes": "good"}, updated_at=NOW)
    repo = SimpleNamespace(list_by_deal=AsyncMock(return_value=[order]))
    with patch("services.shield_link.repository.get_repository", return_value=repo):
        out = await _qc_facts("D", {"status": "QC_PASSED"}, "PASS")
        assert out["ext_ref"] == "Q-1" and out["seal_numbers"] == ["S1"] and out["notes"] == "good"
        assert await _qc_facts("D", {}, "FAIL") == {} and await _qc_facts("D", {"ext_ref": "X"}, "PASS") == {"ext_ref": "X"}


def test_provider_answers_stay_inside():
    from services.shield_link.schemas import ThirdPartyOrderResponse
    out = ThirdPartyOrderResponse.from_record(_order(provider_payload={"fee_usd": 300}))
    assert out.provider_payload == {"fee_usd": 300} and "provider_payload" not in out.model_dump()


@pytest.mark.parametrize("text, problem", [("All bags received, no damage", False), ("Received without any shortage", False),
                                           ("Two bags torn", True), ("Not damaged but 3 bags missing", True)])
def test_no_damage_is_not_a_complaint(text, problem):
    from services.email_processor.service import _reports_a_problem
    assert _reports_a_problem(text) is problem


def test_a_very_long_mail_is_shortened():
    from services.email_processor.schemas import InboundRawEmail
    from services.email_processor.service import MAX_BODY_CHARS, _shortened
    raw = make(InboundRawEmail, body_text="Yes. " + "x" * 200_000, body_html="")
    short = _shortened(raw)
    assert short.body_text.startswith("Yes.") and len(short.body_text) < MAX_BODY_CHARS + 200 and "200,005" in short.body_text
    assert _shortened(short.model_copy(update={"body_text": "hi"})).body_text == "hi"


async def test_overdue_export_money_is_reported_once(monkeypatch):
    from shared import leader_lock
    from shared.orchestration import realisation
    row = {"deal_id": "D", "shipping_bill_number": "SB1", "outstanding": 500.0, "currency": "USD", "deadline": "2026-12-01"}
    monkeypatch.setattr(realisation, "open_items", AsyncMock(return_value=[{**row, "status": "overdue"}, {**row, "status": "due_soon"}]))
    monkeypatch.setattr(leader_lock, "once", AsyncMock(side_effect=[True, False]))
    sent = SimpleNamespace(publish=AsyncMock())
    monkeypatch.setattr("shared.bus.get_publisher", lambda: sent)
    assert [await realisation.raise_overdue(), await realisation.raise_overdue()] == [1, 0]
    event = sent.publish.await_args.args[0]
    assert event.payload["shipping_bill"] == "SB1" and "500.00 USD" in event.payload["error"]


async def _set(esc, **update):
    repo = get_repository()
    await repo.save_hold((await repo.get_hold(esc.escrow_id)).model_copy(update=update))


async def test_what_another_copy_already_booked_is_not_booked_again(emitted):  # noqa: F811
    esc = await _open(amount=25000.0)
    old = await get_repository().get_hold(esc.escrow_id)
    await _fund(esc, amount=10000.0, event_id="ev-1")
    seen = len(emitted)
    args = {"ext_ref": esc.ext_ref}
    assert (await svc._apply_funding(old, funded_amount=10000.0, event_id="ev-1", **args))["replayed"] is True
    assert (await svc._apply_funding(old, funded_amount=10000.0, event_id=None, **args))["status"] == "ok"
    await _set(esc, status="FUNDED", funded_amount=25000.0)
    assert (await svc._apply_funding(old, funded_amount=25000.0, event_id="ev-2", **args))["status"] == "ok"
    assert len(emitted) == seen


async def test_a_part_payment_for_a_closed_order_goes_back_too(emitted, gates):  # noqa: F811
    esc = await _open(amount=25000.0)
    with _status("CANCELLED"):
        out, _ = await _fund(esc, amount=10000.0)
    assert out["status"] == "deal_closed" and gates[0].financial_impact_usd == 10000.0


async def test_escrow_com_cannot_return_a_part(emitted, gates):  # noqa: F811
    esc = await _open(amount=25000.0)
    await _set(esc, provider="escrow_com")
    await svc._apply_funding(await get_repository().get_hold(esc.escrow_id), funded_amount=26000.0, event_id=None, ext_ref=esc.ext_ref)
    assert gates == [] and any(p.get("reason") == "funding_amount_mismatch" for _t, _d, p in emitted)


async def test_money_already_being_decided(emitted, monkeypatch):  # noqa: F811
    esc = await _open(amount=25000.0)
    await _fund(esc)
    repo = get_repository()
    monkeypatch.setattr(svc, "_fetch_deal", AsyncMock(return_value=_deal(status="PO_ISSUED")))
    monkeypatch.setattr(svc.asyncio, "sleep", AsyncMock())
    assert await repo.claim_money(esc.escrow_id, "another copy")
    with pytest.raises(svc.MoneyDecisionInProgress):
        await svc.refund(esc.escrow_id, RefundRequest(reason="x"))
    with pytest.raises(svc.InvalidDealState, match="being decided"):
        await svc.release_tranche(esc.escrow_id, svc.ReleaseTrancheRequest(tranche_id="T1"))
    t1 = next(t for t in (await repo.get_hold(esc.escrow_id)).tranches if t.tranche_id == "T1")
    assert t1.status == "PENDING" and t1.claim is None  # free again
    await repo.release_money_claim(esc.escrow_id, "another copy")
    await repo.claim_tranche(esc.escrow_id, "T1", "another copy")
    with pytest.raises(svc.TrancheReleaseInProgress):
        await svc.refund(esc.escrow_id, RefundRequest(reason="x"))
    last = (await repo.get_hold(esc.escrow_id)).tranches[-1].tranche_id
    await repo.claim_tranche(esc.escrow_id, last, "another copy")
    with pytest.raises(svc.TrancheReleaseInProgress):
        await svc._release_final_tranches(await repo.get_hold(esc.escrow_id), "accepted")


async def test_a_stage_waits_for_the_decision_before_it(emitted, monkeypatch):  # noqa: F811
    """An approved stage met a short check of the same escrow and was refused for good."""
    esc = await _open(amount=25000.0)
    await _fund(esc)
    repo = get_repository()
    monkeypatch.setattr(svc, "_fetch_deal", AsyncMock(return_value=_deal(status="QC_PASSED")))
    assert await repo.claim_money(esc.escrow_id, "a check")
    waited = []

    async def sleep(seconds):
        waited.append(seconds)
        if len(waited) == 2:
            await repo.release_money_claim(esc.escrow_id, "a check")
    monkeypatch.setattr(svc.asyncio, "sleep", sleep)
    out = await svc.release_tranche(esc.escrow_id, svc.ReleaseTrancheRequest(tranche_id="T1"))
    assert out.tranches[0].status == "RELEASED" and len(waited) == 2
    # a claim left behind by a stopped app does not hold the next stage
    await _set(esc, money_claim="stopped", money_claim_at=svc.datetime.now(svc.timezone.utc) - svc.CLAIM_LIFE * 2)
    out = await svc.release_tranche(esc.escrow_id, svc.ReleaseTrancheRequest(tranche_id="T2"))
    assert out.tranches[1].status == "RELEASED" and len(waited) == 2


@pytest.mark.parametrize("change, error", [
    ({"disputed": True}, "disputed=True"), ({"status": "REFUNDED"}, "escrow=REFUNDED"),
    ({"money_back": "all"}, "")])
async def test_what_changed_while_the_stage_was_claimed_counts(emitted, monkeypatch, change, error):  # noqa: F811
    from services.escrow_guard.schemas import MoneyBack
    from tests.factories import make
    esc = await _open(amount=25000.0)
    await _fund(esc)
    repo = get_repository()
    monkeypatch.setattr(svc, "_fetch_deal", AsyncMock(return_value=_deal(status="PO_ISSUED")))
    if "money_back" in change:
        change = {"money_back": [make(MoneyBack, kind="partly_bad", status="AGREED", amount=25000.0)]}
    claim = repo.claim_tranche

    async def late(escrow_id, tranche_id, token):
        done = await claim(escrow_id, tranche_id, token)
        await _set(esc, **change)
        return done
    monkeypatch.setattr(repo, "claim_tranche", late)
    with pytest.raises(svc.InvalidDealState, match=error):
        await svc.release_tranche(esc.escrow_id, svc.ReleaseTrancheRequest(tranche_id="T1"))
    t1 = (await repo.get_hold(esc.escrow_id)).tranches[0]
    assert t1.status == "PENDING" and t1.claim is None


async def test_a_refused_refund_of_the_excess_changes_nothing(emitted, gates, monkeypatch):  # noqa: F811
    esc = await _open(amount=25000.0)
    await _fund(esc, amount=26000.0)
    provider = SimpleNamespace(refund_part=AsyncMock(side_effect=svc.ConnectorError("down")))
    monkeypatch.setattr(svc, "_payment_connector", lambda p: provider)
    monkeypatch.setattr(svc, "_fetch_deal", AsyncMock(return_value=_deal(status="ESCROW_FUNDED")))
    with pytest.raises(svc.ConnectorCallError):
        await svc.refund(esc.escrow_id, RefundRequest(reason="x", excess_only=True))
    assert (await get_repository().get_hold(esc.escrow_id)).overpaid == 1000.0


async def test_the_payout_sees_what_happened_while_it_waited(emitted, monkeypatch):  # noqa: F811
    from contextlib import asynccontextmanager
    esc = await _open(amount=10000.0)
    await _fund(esc)
    await _set(esc, released_total=3000.0)
    monkeypatch.setattr(svc, "_fetch_deal", AsyncMock(return_value=_deal(status="CLEARED")))
    ask = PayoutRequest(deal_id="DEAL-M1", payee_id="S", amount=1000.0, total_owed=8000.0, idempotency_key="k")

    def meanwhile(what):
        @asynccontextmanager
        async def claim(hold):
            await what()
            yield
        monkeypatch.setattr(svc, "_money_claim", claim)

    async def dispute():
        await _set(esc, disputed=True)
    meanwhile(dispute)
    with pytest.raises(svc.InvalidDealState, match="disputed=True"):
        await svc.request_payout(ask)
    await _set(esc, disputed=False)

    async def same_one():
        await svc._save_payout_request(ask, None)
    meanwhile(same_one)
    out = await svc.request_payout(ask)
    assert out.status == "REQUESTED" and len(await get_repository().list_payouts_by_deal("DEAL-M1")) == 1


async def test_a_sanctioned_party_holds_a_running_deal(monkeypatch):
    from shared.orchestration import compliance
    record = compliance.ComplianceRecord(deal_id="D")
    monkeypatch.setattr(compliance, "get_record", AsyncMock(return_value=record))
    monkeypatch.setattr(compliance, "save_record", AsyncMock())
    monkeypatch.setattr(compliance, "enabled", lambda: True)
    block = compliance.Finding(code="buyer_sanctions_block", severity="block", message="listed")
    for found, holds in (([], []), ([block], ["buyer_sanctions_block"])):
        monkeypatch.setattr(compliance, "check_screening", lambda deal, found=found: found)
        assert await compliance.hold_sanctioned(SimpleNamespace(deal_id="D")) == holds and record.holds == holds
    monkeypatch.setattr(compliance, "enabled", lambda: False)
    assert await compliance.hold_sanctioned(SimpleNamespace(deal_id="D")) == []


async def test_an_inspector_who_came_for_nothing(monkeypatch):
    from services.shield_link import repository as shield
    from services.shield_link import service as sl
    from services.shield_link.qc import goods_not_ready
    from services.shield_link.schemas import QcNotReadyRequest
    from shared.orchestration import notifications, qc_status
    from shared.orchestration import supplier_commitment as sc
    repo = shield.InMemoryShieldLinkRepository()
    monkeypatch.setattr(shield, "_repository", repo)
    monkeypatch.setattr(sc, "_mongo", lambda: None)
    sc.reset_for_tests()
    deal = SimpleNamespace(deal_id="D", status="SUPPLIER_DISPATCH_READY", parties=[])
    monkeypatch.setattr("services.deals.service.get_deal", AsyncMock(return_value=deal))
    monkeypatch.setattr(qc_status, "sync", AsyncMock())
    told, booked = AsyncMock(), AsyncMock(return_value=SimpleNamespace(tpo_id="T2", provider="qima", inspection_date="2027-02-04"))
    monkeypatch.setattr(notifications, "notify_party", told)
    monkeypatch.setattr(sl, "book_qc", booked)

    async def visit(tpo_id):
        await repo.save(_order(tpo_id=tpo_id, order_type="QC", inspection_type="PSI", provider="qima", status="BOOKED", qc_result=None,
                               provider_payload={}, status_history=[], ext_ref=tpo_id))
    await visit("T1")
    with pytest.raises(sl.InvalidDealState, match="a date"):
        await goods_not_ready("T1", QcNotReadyRequest(notes="empty hall", new_ready_date="soon"))
    out = await goods_not_ready("T1", QcNotReadyRequest(notes="empty hall", fee_usd=300))
    assert out["status"] == "waiting_for_the_date" and told.await_args.args[2] == "qc_readiness_request"
    wasted = next(o for o in await repo.list_by_deal("D") if o.tpo_id == "T1")
    assert wasted.status == "CANCELLED" and wasted.provider_payload == {"wasted_visit": True, "fee_usd": 300}
    with pytest.raises(sl.InvalidDealState):  # it is closed already
        await goods_not_ready("T1", QcNotReadyRequest(notes="again"))
    booked.assert_not_awaited()
    # the supplier's answer books the next visit
    assert await sc.handle_supplier_reply("D", "SUPPLIER_DISPATCH_READY", "Let us see next week.", "IN-1") is None
    said = await sc.handle_supplier_reply("D", "SUPPLIER_DISPATCH_READY", "The goods will be ready on 2 February 2027.", "IN-2")
    assert "2027-02-02" in said and "2027-02-04" in said
    booked.assert_awaited_once()
    # staff know the new date at once
    booked.reset_mock()
    await visit("T3")
    out = await goods_not_ready("T3", QcNotReadyRequest(notes="half packed", new_ready_date="2027-02-10"))
    assert out["status"] == "booked" and out["new_tpo_id"] == "T2"
    # a date while another visit is booked books nothing more
    booked.reset_mock()
    await visit("T4")
    assert (await sc.record_qc_readiness("D", datetime(2027, 2, 12).date(), by="staff"))["status"] == "recorded"
    rec = await sc.get("D")
    rec.qc_ready_status = "awaiting"
    await sc._save(rec)
    assert await sc.handle_supplier_reply("D", "SUPPLIER_DISPATCH_READY", "Ready on 12 February 2027.", "IN-3") is None
    booked.assert_not_awaited()
    sc.reset_for_tests()
