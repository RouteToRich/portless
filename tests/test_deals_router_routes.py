"""Deals router: the thin routes over the orchestration modules answer and map errors
(coverage of services/deals/router.py — todo: bring product-code coverage back to 95 %)."""
from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from services.deals.repository import InMemoryFallbackRepository
from services.deals.router import router
from services.deals.schemas import DealRecord, DealStatus
from shared.auth.dependencies import get_current_user, require_portless
from tests.factories import make

STAFF = SimpleNamespace(user_id="u-ops", email="ops@portless.test", name="Ops", org_id=None, is_portless=True)


@pytest.fixture
def repo(monkeypatch):
    r = InMemoryFallbackRepository()
    monkeypatch.setattr("services.deals.repository._repository", r)
    return r


@pytest.fixture
def api(repo):
    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[require_portless] = lambda: STAFF
    app.dependency_overrides[get_current_user] = lambda: STAFF
    return TestClient(app, raise_server_exceptions=False)


async def _deal(repo, status=DealStatus.MATCHING, **kw):
    d = make(DealRecord, deal_id=kw.pop("deal_id", "DEAL-R1"), hs_code="10063020", market="AE", status=status,
             org_id="portless", **kw)
    await repo.save(d)
    return d


def test_lists_answer_from_their_modules(api, monkeypatch):
    from shared import deal_costs
    from shared.orchestration import funnel, money_glance, price_alerts, prospect_cleanup, prospect_desk, reorders
    monkeypatch.setattr(money_glance, "rows", AsyncMock(return_value={"rows": []}))
    monkeypatch.setattr(funnel, "build", AsyncMock(return_value={"days": 30}))
    monkeypatch.setattr(prospect_cleanup, "stale", AsyncMock(return_value=[{"deal_id": "D1"}]))
    monkeypatch.setattr(prospect_cleanup, "run", AsyncMock(return_value={"closed": ["D1"], "failed": []}))
    monkeypatch.setattr(deal_costs, "all_summaries", AsyncMock(return_value=[{"deal_id": "D1"}]))
    monkeypatch.setattr(reorders, "due", AsyncMock(return_value=[]))
    monkeypatch.setattr(price_alerts, "alerts", AsyncMock(return_value=[{"hs_code": "1006"}]))
    monkeypatch.setattr(prospect_desk, "backfill_radar_estimates", AsyncMock(return_value={"filled": 0}))
    assert api.get("/deals/board/money").json() == {"rows": []}
    assert api.get("/deals/funnel?days=30").json() == {"days": 30}
    assert api.get("/deals/prospects/cleanup").json() == [{"deal_id": "D1"}]
    assert api.post("/deals/prospects/cleanup").json()["closed"] == ["D1"]
    assert api.get("/deals/run-costs").json() == [{"deal_id": "D1"}]
    assert api.get("/deals/reorders/due").json() == []
    assert api.get("/deals/price-alerts").json() == [{"hs_code": "1006"}]
    assert api.post("/deals/radar-estimate/backfill").json() == {"filled": 0}
    assert prospect_cleanup.run.await_args.kwargs["by"] == "ops@portless.test"


def test_usd_inr_rate(api, monkeypatch):
    import shared.currency as cur
    monkeypatch.setattr(cur, "rate_info", AsyncMock(return_value={"rate": 84.0, "source": "fallback"}))
    assert api.get("/deals/fx/usd-inr").json()["rate"] == 84.0


async def test_reorder_maps_errors(api, monkeypatch):
    from services.deals.service import DealNotFoundError
    from shared.orchestration import reorders
    monkeypatch.setattr(reorders, "reorder", AsyncMock(side_effect=DealNotFoundError("DEAL-X")))
    assert api.post("/deals/DEAL-X/reorder", json={}).status_code == 404
    monkeypatch.setattr(reorders, "reorder", AsyncMock(side_effect=ValueError("only a completed deal")))
    r = api.post("/deals/DEAL-X/reorder", json={"quantity_mt": 20})
    assert r.status_code == 409 and "completed" in r.json()["detail"]


async def test_per_deal_routes(api, repo, monkeypatch):
    await _deal(repo)
    from shared import deal_costs
    from shared.orchestration import send_retry
    monkeypatch.setattr(send_retry, "retry_now", AsyncMock(return_value={"resent": 1}))
    monkeypatch.setattr(deal_costs, "summary", AsyncMock(return_value={"deal_id": "DEAL-R1", "tool_usd": 0.5}))
    assert api.post("/deals/DEAL-R1/retry-sends").json() == {"resent": 1}
    assert api.get("/deals/DEAL-R1/run-costs").json()["tool_usd"] == 0.5
    assert api.post("/deals/DEAL-MISSING/retry-sends").status_code == 404


async def test_concession_ladder_needs_a_negotiation(api, repo, monkeypatch):
    await _deal(repo)
    import agents.negotiation_agent.repository as neg
    monkeypatch.setattr(neg, "get_repository", lambda: SimpleNamespace(get_session_by_deal=AsyncMock(return_value=None)))
    assert api.get("/deals/DEAL-R1/concession-ladder").status_code == 404


async def test_supplier_commitment_relays_need_an_open_request(api, repo, monkeypatch):
    await _deal(repo, status=DealStatus.NEGOTIATION_AGREED)
    from shared.orchestration import supplier_commitment
    monkeypatch.setattr(supplier_commitment, "get", AsyncMock(return_value=None))
    monkeypatch.setattr(supplier_commitment, "mark_and_advance", AsyncMock(return_value="next_supplier_asked"))
    note = {"reason": "called the mill at 10:30, they confirmed"}
    assert api.post("/deals/DEAL-R1/supplier-commitment/confirm", json=note).status_code in (404, 409)
    nxt = api.post("/deals/DEAL-R1/supplier-commitment/next", json=note)
    assert nxt.status_code == 200 and nxt.json()["status"] == "next_supplier_asked"
    assert api.post("/deals/DEAL-R1/supplier-commitment/confirm", json={"reason": "short"}).status_code == 422


async def test_packing_and_market_check(api, repo, monkeypatch):
    await _deal(repo)
    import agents.negotiation_agent.repository as neg
    monkeypatch.setattr(neg, "get_repository", lambda: SimpleNamespace(get_session_by_deal=AsyncMock(return_value=None)))
    body = api.get("/deals/DEAL-R1/packing").json()
    assert body["packing"] is None and body["surcharge_usd_per_mt"] == 0
    from shared.orchestration import market_check
    monkeypatch.setattr(market_check, "for_deal", AsyncMock(return_value=None))
    assert api.get("/deals/DEAL-R1/market-check").status_code == 404


# ── staff routes: the answer, and every refusal in its own status code ──────────

def _refuse(monkeypatch):
    """Compliance officers are named, and the caller is not one of them."""
    monkeypatch.setenv("AUTH_COMPLIANCE_OFFICER_EMAILS", "officer@portless.test")


def test_only_a_compliance_officer_changes_the_rules(api, monkeypatch):
    _refuse(monkeypatch)
    assert api.put("/deals/compliance/dgft-denied", json={"csv": "iec,name\n0400012345,Bad Mills\n"}).status_code == 403
    assert api.put("/deals/compliance/hs-policy/100630", json={"status": "free", "note": "checked"}).status_code == 403


async def test_a_hold_is_cleared_by_an_officer_only_and_only_when_open(api, repo, monkeypatch):
    await _deal(repo)
    body = {"reason": "the bill of lading had a typing error in the seal number"}
    from shared.orchestration import compliance
    compliance.reset_for_tests()
    assert api.post("/deals/DEAL-R1/compliance/holds/embargoed_destination/clear", json=body).status_code == 409
    assert api.post("/deals/DEAL-R1/compliance/holds/seal_mismatch/clear", json=body).status_code == 404
    _refuse(monkeypatch)
    assert api.post("/deals/DEAL-R1/compliance/holds/seal_mismatch/clear", json=body).status_code == 403


def test_denied_list_and_hs_policy_round_trip(api):
    from shared.orchestration import compliance, denied_list
    denied_list.reset_for_tests()
    compliance.reset_for_tests()
    try:
        assert api.put("/deals/compliance/dgft-denied", json={"csv": "foo,bar\n1,2\n"}).status_code == 422
        assert api.put("/deals/compliance/dgft-denied", json={"csv": "iec,name\n0400012345,Bad Mills\n"}).json()["count"] == 1
        assert api.get("/deals/compliance/dgft-denied").json()["count"] == 1
        assert api.put("/deals/compliance/hs-policy/100630", json={"status": "licensed", "note": "x"}).status_code == 422
        saved = api.put("/deals/compliance/hs-policy/100630", json={"status": "free", "note": "checked on dgft.gov.in"})
        assert saved.json()["status"] == "free" and saved.json()["confirmed_by"] == STAFF.email
    finally:
        denied_list.reset_for_tests()
        compliance.reset_for_tests()


@pytest.mark.parametrize("path,target,method", [
    ("/deals/D-NONE/claim-options", "shared.orchestration.claims.claim_options", "get"),
    ("/deals/D-NONE/sourcing/widen", "shared.orchestration.sourcing_agent.widen", "post"),
    ("/deals/D-NONE/inspection-options", "shared.orchestration.inspection_options.options", "get"),
    ("/deals/reorders/D-NONE/offer", "shared.orchestration.reorder_agent.offer_repeat", "post"),
])
def test_an_unknown_deal_is_404_and_a_known_one_answers(api, monkeypatch, path, target, method):
    from services.deals.service import DealNotFoundError
    monkeypatch.setattr(target, AsyncMock(side_effect=DealNotFoundError("D-NONE")))
    assert getattr(api, method)(path).status_code == 404
    monkeypatch.setattr(target, AsyncMock(return_value={"ok": True}))
    assert getattr(api, method)(path).json() == {"ok": True}


def test_a_reorder_that_cannot_be_priced_is_409(api, monkeypatch):
    monkeypatch.setattr("shared.orchestration.reorder_agent.offer_repeat", AsyncMock(side_effect=ValueError("no price")))
    assert api.post("/deals/reorders/D1/offer").status_code == 409


async def test_document_check_answers_or_refuses_the_kind(api, repo, monkeypatch):
    await _deal(repo)
    check = AsyncMock(return_value={"mismatches": []})
    monkeypatch.setattr("shared.orchestration.document_check.check", check)
    body = {"kind": "invoice", "text": "Commercial invoice for 20 MT of rice at USD 900 per MT CIF Jebel Ali"}
    assert api.post("/deals/DEAL-R1/documents/check", json=body).json() == {"mismatches": []}
    check.side_effect = ValueError("unknown kind")
    assert api.post("/deals/DEAL-R1/documents/check", json=body).status_code == 422


async def test_a_status_set_by_hand_follows_the_state_machine(api, repo):
    await _deal(repo, status=DealStatus.DRAFT)
    assert api.patch("/deals/DEAL-R1/status", json={"target_status": "MATCHING"}).json()["status"] == "MATCHING"
    assert api.patch("/deals/DEAL-R1/status", json={"target_status": "DISPUTE"}).status_code == 422
    assert api.patch("/deals/D-NONE/status", json={"target_status": "MATCHING"}).status_code == 404


async def test_a_supplier_address_from_staff_is_saved_and_books_the_waiting_inspection(api, repo, monkeypatch):
    await _deal(repo)
    known = AsyncMock(return_value={"booked": True})
    monkeypatch.setattr("shared.orchestration.supplier_commitment.address_known", known)
    body = {"legal_name": "Shree Mills", "address": "Plot 4, GIDC Estate, Rajkot, Gujarat 360003"}
    saved = api.patch("/deals/DEAL-R1/parties/supplier", json=body)
    assert saved.status_code == 200 and known.await_count == 1
    assert any(p["role"] == "supplier" and p["address"] == body["address"] for p in saved.json()["parties"])
    known.side_effect = RuntimeError("provider down")  # the address is kept all the same
    assert api.patch("/deals/DEAL-R1/parties/supplier", json=body).status_code == 200
    assert api.patch("/deals/DEAL-R1/parties/carrier", json=body).status_code == 422


async def test_inspection_plan_and_escrow_provider_are_recorded_or_refused(api, repo, monkeypatch):
    await _deal(repo)
    from services.escrow_guard import repository as escrow_repository
    monkeypatch.setattr(escrow_repository, "_repository", escrow_repository.InMemoryEscrowGuardRepository())
    plan = {"types": ["DUPRO", "PSI"], "reason": "the buyer asked for it by phone"}
    done = api.put("/deals/DEAL-R1/inspection-plan", json=plan)
    assert done.status_code == 200 and done.json()["inspection_types"] == ["DUPRO", "PSI"]
    assert api.put("/deals/DEAL-R1/inspection-plan", json={**plan, "types": ["MAGIC"]}).status_code == 422
    assert api.put("/deals/D-NONE/inspection-plan", json=plan).status_code == 404
    choice = {"provider": "escrow_com", "reason": "the buyer asked for it by phone"}
    assert api.put("/deals/DEAL-R1/escrow-provider", json=choice).json()["escrow_provider"] == "escrow_com"
    assert api.put("/deals/DEAL-R1/escrow-provider", json={**choice, "provider": "paypal"}).status_code == 409
    assert api.put("/deals/D-NONE/escrow-provider", json=choice).status_code == 404


async def test_export_certificates_realisation_and_containers(api, repo):
    await _deal(repo, quantity_mt=20.0)
    assert api.get("/deals/DEAL-R1/export-certificates").status_code == 200
    cert = {"kind": "phytosanitary", "number": "PSC-2026-11", "issued_on": "2026-12-01", "issuer": "PQ Mundra",
            "evidence": "scan in the deal folder"}
    assert api.post("/deals/DEAL-R1/export-certificates", json=cert).status_code == 200
    assert api.post("/deals/DEAL-R1/export-certificates", json={**cert, "kind": "nothing"}).status_code == 422
    assert api.get("/deals/DEAL-R1/realisation").status_code == 200
    assert api.get("/deals/realisation/open").json() == []
    assert api.get("/deals/DEAL-R1/containers").status_code == 200
    assert "corridors" in api.get("/deals/outreach/variants").json()


async def test_ladder_and_cost_sheet_come_from_the_negotiation(api, repo, monkeypatch):
    await _deal(repo)
    session = SimpleNamespace(negotiation_id="N1", supplier_last_quote=None, supplier_quote_price=None, last_offer_to_buyer=1000.0,
                              buyer_last_offer=900.0, agreed_price=960.0, cost_sheet=None, cost_envelope=None,
                              policy=SimpleNamespace(margin_floor_pct=8.0))
    get = AsyncMock(return_value=None)
    monkeypatch.setattr("agents.negotiation_agent.repository.get_repository", lambda: SimpleNamespace(get_session_by_deal=get))
    ladder, sheet = "/deals/DEAL-R1/concession-ladder", "/deals/DEAL-R1/cost-sheet"
    assert api.get(ladder).status_code == 404 and api.get(sheet).status_code == 404
    get.return_value = session
    assert api.get(ladder).status_code == 409  # no supplier price yet
    session.supplier_last_quote = 700.0
    bare = api.get(ladder).json()
    assert bare["negotiation_id"] == "N1" and bare["margin_floor_pct"] == 8.0
    session.cost_sheet = {"lines": [], "fixed_usd_per_mt": 60.0, "pct_of_price": 2.0}
    assert api.get(ladder).status_code == 200
    out = api.get(sheet).json()
    # 700 + 60 of fixed cost, with 8 % margin and 2 % of the price on top
    assert out["min_buyer_price_usd_per_mt"] == pytest.approx(760 / 0.90, abs=0.01)
    assert out["net_margin_at_agreed_pct"] == pytest.approx((960 - 760 - 19.2) / 960 * 100, abs=0.01)


def test_a_prearranged_trade_starts_or_says_why_not(api, monkeypatch):
    from services.deals.service import InvalidTransitionError
    start = AsyncMock(return_value=make(DealRecord, deal_id="DEAL-P1", hs_code="100630", market="AE"))
    monkeypatch.setattr("shared.orchestration.prearranged.start", start)
    body = {"hs_code": "100630", "market": "ae", "quantity_mt": 20,
            "buyer": {"legal_name": "Gulf Foods", "email": "buy@gulf.test", "country": "AE"},
            "supplier": {"legal_name": "Shree Mills", "email": "sales@shree.test", "country": "IN"},
            "buyer_price_usd": 1000, "supplier_price_usd": 700}
    made = api.post("/deals/prearranged", json=body)
    assert made.status_code == 201 and made.json()["deal_id"] == "DEAL-P1" and start.await_args.kwargs["market"] == "AE"
    start.side_effect = ValueError("margin below the floor")
    assert api.post("/deals/prearranged", json=body).status_code == 422
    start.side_effect = InvalidTransitionError(DealStatus.DRAFT, DealStatus.PAID)
    assert api.post("/deals/prearranged", json=body).status_code == 409
