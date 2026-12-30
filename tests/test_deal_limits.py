"""Limits per deal: a step inside them goes ahead, anything outside or unclear asks a person."""
from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from agents.negotiation_agent.schemas import NegotiationSession
from services.deals.repository import InMemoryFallbackRepository
from services.deals.schemas import DealRecord
from services.hitl_approval import service
from services.hitl_approval.repository import InMemoryHitlApprovalRepository
from services.hitl_approval.schemas import CreateApprovalRequest
from shared.auth.dependencies import get_current_user, require_portless
from shared.domain.models import Party
from shared.orchestration import deal_limits as dl
from tests.factories import make

BY = "ops@portless.test"
# 100 MT sold at 1,000 and bought at 800, with 50/MT fixed and 2 % of the price:
# cost 87,000 of 100,000, so a margin of 13 %.
SHEET = {"fixed_usd_per_mt": 50.0, "pct_of_price": 2.0, "quantity_mt": 100.0,
         "lines": [{"key": "ocean_freight", "usd_per_mt": 40.0, "paid_by": "PortLess"}]}


def _party(role, name, **kw):
    return make(Party, role=role, legal_name=name, email=f"a@{name.lower()}.test", **kw)


@pytest.fixture
def deals(monkeypatch):
    repo = InMemoryFallbackRepository()
    monkeypatch.setattr("services.deals.repository._repository", repo)
    return repo


@pytest.fixture
def world(deals, monkeypatch):
    """One deal in negotiation with its cost sheet; documents and ledger empty unless a test sets them."""
    for v in ("AUTH_MONEY_APPROVER_EMAILS", "AUTH_MONEY_APPROVER_NETWORKS", "AUTH_MONEY_APPROVER_DEVICE_KEYS",
              "FOUR_EYES_THRESHOLD_USD"):
        monkeypatch.delenv(v, raising=False)
    w = SimpleNamespace(
        deals=deals, pi=None, po=None,
        session=make(NegotiationSession, deal_id="D-1", quantity_mt=100.0, cost_sheet=SHEET, supplier_quote_price=800.0,
                     buyer_target_price=990.0, last_offer_to_buyer=1000.0, agreed_price=None),
        ledger=SimpleNamespace(portless_costs={}, portless_costs_basis={}, fx_gain_loss_usd=0.0))
    monkeypatch.setattr("agents.negotiation_agent.repository.get_repository", lambda: SimpleNamespace(
        get_session_by_deal=AsyncMock(side_effect=lambda _d: w.session)))
    monkeypatch.setattr("services.dealmaker.repository.get_repository", lambda: SimpleNamespace(
        get_pi_by_deal=AsyncMock(side_effect=lambda _d: w.pi), get_po_by_deal=AsyncMock(side_effect=lambda _d: w.po)))
    monkeypatch.setattr("services.escrow_guard.service.get_deal_ledger", AsyncMock(side_effect=lambda _d: w.ledger))
    repo = InMemoryHitlApprovalRepository()
    monkeypatch.setattr(service, "get_repository", lambda: repo)
    for name in ("notify", "_emit", "execute_callback"):
        monkeypatch.setattr(service, name, AsyncMock())
    return w


async def _deal(world, limits=None, **kw):
    body = dl.LimitsInput(**{"min_margin_pct": 10, "max_cost_usd": 90000, "reason": "good deal", **(limits or {})})
    deal = make(DealRecord, deal_id="D-1", market="AE", margin_floor_pct=8.0, hs_code="100630",
                parties=[_party("buyer", "Gulf"), _party("supplier", "Rice")],
                limits=dl.build(body, by=BY, floor=8).model_dump(mode="json"), **kw)
    await world.deals.save(deal)
    return deal


async def _open(action="CONFIRM_SUPPLIER_ORDER", payload=None, amount=80000.0, **kw):
    return await service.create_approval(CreateApprovalRequest(
        deal_id="D-1", action=action, financial_impact_usd=amount,
        callback_payload={"price": 800.0} if payload is None else payload, **kw))


async def test_inside_goes_ahead_and_says_why(world):
    await _deal(world)
    a = await _open(risk_flags=["supplier_confirmation"])
    assert (a.status, a.resolved_by) == ("AUTO_APPROVED", "system:deal_limits")
    assert a.limits_note == f"Within the limits set by {BY}: margin 13 %, total cost USD 87,000."
    assert dl.INSIDE in a.risk_flags and service.execute_callback.call_count == 1


async def test_without_limits_nothing_changes(world):
    await world.deals.save(make(DealRecord, deal_id="D-1"))
    a = await _open()
    assert a.status == "PENDING" and a.limits_note is None and dl.OUTSIDE not in a.risk_flags


@pytest.mark.parametrize("kw, words", [
    ({"payload": {"price": 840.0}}, "margin is 9 %, under the limit of 10 %"),
    ({"payload": {}}, "are not known"),
    ({"risk_flags": ["supplier_confirmation", "bank_not_verified"]}, "bank not verified"),
    ({"risk_flags": ["compliance:hs_unknown"]}, "compliance:hs unknown"),
    ({"person_required": "the proof is missing"}, "the proof is missing"),
])
async def test_outside_asks_and_says_why(world, kw, words):
    await _deal(world)
    a = await _open(**kw)
    assert a.status == "PENDING" and a.autonomy_level == "L0" and dl.OUTSIDE in a.risk_flags
    assert words in a.limits_note


async def test_total_cost(world):
    await _deal(world, {"max_cost_usd": 86000})
    assert "total cost is USD 87,000, over the limit of 86,000" in (await _open()).limits_note


async def test_a_sanctions_review_asks(world):
    deal = await _deal(world)
    deal.parties[1].sanctions_status = "review"
    await world.deals.save(deal)
    assert "open sanctions check" in (await _open()).limits_note


async def test_outside_overrides_a_looser_general_level(world):
    """Limits on a deal are the tighter word: an L2 policy does not send what they refuse."""
    await _deal(world, {"min_margin_pct": 20})
    assert (await _open(autonomy_level="L2")).status == "PENDING"


async def test_ended_or_expired_limits_do_nothing(world):
    deal = await _deal(world)
    await world.deals.set_fields("D-1", {"limits": {**deal.limits, "expires_at":
                                                    (datetime.now(UTC) - timedelta(days=1)).isoformat()}})
    assert (await _open()).limits_note is None
    await _deal(world)
    await dl.end("D-1")
    assert (await _open()).limits_note is None


@pytest.mark.parametrize("action", ["REFUND_ESCROW", "CONFIRM_BUYER_ACCEPTANCE", "CONFIRM_TRADE_COMPLIANCE",
                                    "CONFIRM_COUNTERPARTY_RISK", "RESOLVE_EXCEPTION", "APPROVE_TRANSPORT_DOCUMENT",
                                    "CONFIRM_DEAL_COMPOSITION"])
async def test_never_covered(world, action):
    await _deal(world, {"max_payment_usd": 90000, "pay_new_suppliers": True})
    assert (await _open(action, payload={}, amount=10.0)).status == "PENDING"


# -- payments -----------------------------------------------------------------

async def test_payments_ask_unless_covered(world):
    await _deal(world)
    world.session.agreed_price = 1000.0
    assert "do not cover payments" in (await _open("RELEASE_ESCROW_TRANCHE", {}, 100.0)).limits_note
    await _deal(world, {"max_payment_usd": 30000})
    assert "over the limit of USD 30,000" in (await _open("RELEASE_ESCROW_TRANCHE", {}, 30001.0)).limits_note
    assert "over the limit" in (await _open("RELEASE_ESCROW_TRANCHE", {}, None)).limits_note
    assert (await _open("RELEASE_ESCROW_TRANCHE", {}, 30000.0, risk_flags=["money_movement"])).status == "AUTO_APPROVED"


async def test_the_first_payment_to_a_new_supplier_asks(world):
    await _deal(world, {"max_payment_usd": 90000})
    world.session.agreed_price = 1000.0
    assert "never completed a deal" in (await _open("RELEASE_SUPPLIER_PAYOUT", {}, 5000.0)).limits_note
    await world.deals.save(make(DealRecord, deal_id="D-0", status="PAID", parties=[_party("supplier", "Rice")]))
    assert (await _open("RELEASE_SUPPLIER_PAYOUT", {}, 5000.0)).status == "AUTO_APPROVED"


async def test_unless_the_person_said_so(world):
    await _deal(world, {"max_payment_usd": 90000, "pay_new_suppliers": True})
    world.session.agreed_price = 1000.0
    assert (await _open("RELEASE_SUPPLIER_PAYOUT", {}, 5000.0)).status == "AUTO_APPROVED"


async def test_two_people_and_the_kill_switch_stand(world, monkeypatch):
    await _deal(world, {"max_payment_usd": 90000})
    world.session.agreed_price = 1000.0
    monkeypatch.setenv("FOUR_EYES_THRESHOLD_USD", "10000")
    a = await _open("RELEASE_ESCROW_TRANCHE", {}, 20000.0)
    assert a.status == "PENDING" and a.required_approvals == 2 and dl.INSIDE not in a.risk_flags
    monkeypatch.setattr("shared.orchestration.kill_switch.is_paused", AsyncMock(return_value=True))
    b = await _open()
    assert b.status == "PENDING" and "platform_paused" in b.risk_flags


# -- the figures --------------------------------------------------------------

async def test_a_freight_price_counts_before_it_is_booked(world):
    await _deal(world)
    world.session.agreed_price = 1000.0
    assert "no freight price" in (await _open("BOOK_FREIGHT", {}, None)).limits_note
    # 4,000 was in the sheet; 5,000 makes the cost 88,000
    ok = await _open("BOOK_FREIGHT", {"freight_cost_usd": 5000.0}, None)
    assert "USD 88,000" in ok.limits_note and ok.status == "AUTO_APPROVED"
    assert "margin is 9 %" in (await _open("BOOK_FREIGHT", {"freight_cost_usd": 8000.0}, None)).limits_note


async def test_billed_costs_and_exchange_losses_count(world):
    await _deal(world)
    world.ledger = SimpleNamespace(portless_costs={"ocean_freight": 6000.0, "inspection": 900.0},
                                   portless_costs_basis={"ocean_freight": "actual", "inspection": "estimate"},
                                   fx_gain_loss_usd=-500.0)
    fig = await dl.figures(await world.deals.get("D-1"))
    assert fig.cost_usd == 87000 + 2000 + 500


async def test_documents_win_over_the_talk(world):
    await _deal(world)
    world.pi = SimpleNamespace(agreed_price=1100.0, quantity_mt=50.0)
    world.po = SimpleNamespace(agreed_price=900.0)
    fig = await dl.figures(await world.deals.get("D-1"), "FILE_CUSTOMS", {})
    assert (fig.sell, fig.buy, fig.quantity_mt) == (1100.0, 900.0, 50.0)


async def test_an_email_to_the_supplier_commits_us_to_its_price(world):
    await _deal(world)
    world.session.last_offer_to_supplier, world.session.last_offer_to_buyer = 780.0, None
    fig = await dl.figures(await world.deals.get("D-1"), "SEND_NEGOTIATION_EMAIL", {"party": "supplier"})
    assert (fig.sell, fig.buy) == (990.0, 780.0)


async def test_several_suppliers_use_their_average(world):
    from services.deals.schemas import SupplierLeg
    await _deal(world, supplier_legs=[
        make(SupplierLeg, leg_id="A", quantity_mt=60, price_usd_per_mt=780, status="confirmed"),
        make(SupplierLeg, leg_id="B", quantity_mt=40, price_usd_per_mt=830, status="confirmed")])
    assert (await dl.figures(await world.deals.get("D-1"))).buy == 800.0


async def test_offers_before_a_negotiation(world):
    await _deal(world, {"max_cost_usd": 50000})
    offer = {"price_low_usd_per_mt": 700.0, "supplier_price_usd_per_mt": 500.0, "quantity_mt": 50, "incoterm": "CIF"}
    assert (await _open("SEND_INDICATIVE_OFFER", offer)).status == "AUTO_APPROVED"
    assert "less than 10 % margin" in (await _open("SEND_INDICATIVE_OFFER", {**offer, "price_low_usd_per_mt": 560.0})).limits_note
    assert "would cost about" in (await _open("SEND_INDICATIVE_OFFER", {**offer, "quantity_mt": 100})).limits_note
    assert "not known" in (await _open("SEND_INDICATIVE_OFFER", {**offer, "supplier_price_usd_per_mt": None})).limits_note
    pair = {"buyer_price": {"value": 700.0, "incoterm": "CIF"}, "supplier_price": {"value": 500.0}, "quantity_mt": 50,
            "landed": {"freight_usd_per_mt": 45.0}}
    assert (await _open("CONFIRM_MATCH", {"pair": pair}, risk_flags=["probability_60pct"])).status == "AUTO_APPROVED"
    pair["landed"]["freight_usd_per_mt"] = 200.0  # the lane costs more than the regional estimate
    assert "margin" in (await _open("CONFIRM_MATCH", {"pair": pair})).limits_note


async def test_unreadable_figures_ask(world, monkeypatch):
    await _deal(world)
    monkeypatch.setattr("services.escrow_guard.service.get_deal_ledger", AsyncMock(side_effect=RuntimeError("down")))
    assert "could not be read" in (await _open()).limits_note


async def test_missing_proof_reaches_the_limits(world):
    """A gate whose proof is incomplete asks, though its flags are harmless."""
    from shared.orchestration.continuations import _create_gate
    await _deal(world, {"max_payment_usd": 90000})
    world.session.agreed_price = 1000.0
    gate = dict(summary="s", financial_impact_usd=100.0, callback_payload={}, risk_flags=["money_movement"])
    a = await _create_gate("D-1", "RELEASE_ESCROW_TRANCHE", idempotency_key="k1", conditions_ok=False, **gate)
    assert "not complete" in a.limits_note and a.status == "PENDING"
    b = await _create_gate("D-1", "RELEASE_ESCROW_TRANCHE", idempotency_key="k2", autonomy_level="L0", **gate)
    assert "always needs a person" in b.limits_note
    assert (await _create_gate("D-1", "RELEASE_ESCROW_TRANCHE", idempotency_key="k3", **gate)).status == "AUTO_APPROVED"


# -- setting them -------------------------------------------------------------

@pytest.fixture
def api(world, monkeypatch):
    from services.deals.router import router
    monkeypatch.setattr("shared.audit_log.staff_relay", AsyncMock())
    app = FastAPI()
    app.include_router(router)
    user = SimpleNamespace(user_id="u", email=BY, name="Ops", org_id=None, is_portless=True)
    app.dependency_overrides[require_portless] = app.dependency_overrides[get_current_user] = lambda: user
    return TestClient(app)


BODY = {"min_margin_pct": 10, "max_cost_usd": 90000, "reason": "good deal"}


async def test_set_see_and_end(world, api):
    await _deal(world)
    await dl.end("D-1")
    assert api.get("/deals/D-1/limits").json()["active"] is False
    out = api.put("/deals/D-1/limits", json=BODY).json()
    assert out["active"] and out["limits"]["set_by"] == BY and out["now"]["margin_pct"] == 13.0
    assert api.post("/deals/D-1/limits/end", json={"reason": "changed"}).json()["active"] is False


async def test_what_cannot_be_set(world, api, monkeypatch):
    await _deal(world)
    assert "floor of 8" in api.put("/deals/D-1/limits", json={**BODY, "min_margin_pct": 5}).json()["detail"]
    assert api.put("/deals/D-1/limits", json={**BODY, "max_payment_usd": 95000}).status_code == 422
    monkeypatch.setenv("AUTH_MONEY_APPROVER_EMAILS", "cfo@portless.test")
    assert api.put("/deals/D-1/limits", json={**BODY, "max_payment_usd": 9000}).status_code == 403
    assert api.put("/deals/D-1/limits", json=BODY).status_code == 200
    monkeypatch.setenv("AUTH_MONEY_APPROVER_EMAILS", BY)
    monkeypatch.setenv("AUTH_MONEY_APPROVER_NETWORKS", "10.0.0.0/8")
    assert api.put("/deals/D-1/limits", json={**BODY, "max_payment_usd": 9000}).status_code == 403
    await world.deals.set_fields("D-1", {"status": "PAID"})
    assert api.put("/deals/D-1/limits", json=BODY).status_code == 409


@pytest.mark.parametrize("action, payload, status", [
    ("CONFIRM_NEGOTIATION_AGREEMENT", {"agreed_price": 1000.0}, "AUTO_APPROVED"),
    ("CONFIRM_NEGOTIATION_AGREEMENT", {"agreed_price": 950.0}, "PENDING"),  # the price being agreed counts, not our last offer
    ("ISSUE_PO", {"agreed_price": 800.0}, "AUTO_APPROVED"),
    ("ISSUE_PO", {"agreed_price": 850.0}, "PENDING"),
])
async def test_the_price_on_the_approval_itself_decides(world, action, payload, status):
    await _deal(world)
    assert (await _open(action, payload)).status == status


async def test_no_cost_sheet_asks(world):
    world.session = None
    await _deal(world)
    assert "are not known" in (await _open()).limits_note


async def test_one_of_several_suppliers_is_known_by_its_own_id(world):
    from shared.domain.enums import DealStatus
    deal = await _deal(world)
    paid = SimpleNamespace(deal_id="D-0", status=DealStatus.PAID, supplier_legs=[SimpleNamespace(supplier_id="S1")], parties=[])
    world.deals.list_active = AsyncMock(return_value=[paid, deal])
    assert await dl._paid_before(deal, {"leg_id": "L1", "payee_id": "SUPPLIER-S1"})
    assert not await dl._paid_before(deal, {"leg_id": "L2", "payee_id": "SUPPLIER-S2"})


async def test_the_card_survives_unreadable_figures(world, monkeypatch):
    deal = await _deal(world)
    monkeypatch.setattr(dl, "figures", AsyncMock(side_effect=RuntimeError("down")))
    assert (await dl.view(deal))["now"] is None
