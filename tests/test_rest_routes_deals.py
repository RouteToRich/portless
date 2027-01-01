"""Deal routes staff use when the supplier or buyer answers by phone, and the refusals around them:
who may do it, in which state, with which evidence, and what stays on the record afterwards."""
from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from agents.negotiation_agent import email_history
from agents.negotiation_agent import repository as neg_mod
from agents.negotiation_agent.schemas import NegotiationSession
from services.dealmaker import repository as dm_mod
from services.dealmaker.schemas import PiRecord
from services.deals import repository as repo_mod
from services.deals.router import router
from services.deals.schemas import DealRecord, DealStatus, SupplierLeg, SupplierOffer
from shared import audit_log, catalogue, pricebook
from shared.auth.dependencies import get_current_user, require_portless
from shared.orchestration import supplier_commitment, supplier_legs
from shared.orchestration.supplier_commitment import Attempt, Commitment
from tests.factories import make

NOW = datetime.now(UTC)
STAFF = SimpleNamespace(user_id="u-ops", email="ops@portless.test", name="Ops", org_id=None, is_portless=True)
NOTE = {"reason": "called the mill at 10:30, they confirmed"}


@pytest.fixture(autouse=True)
def _clean():
    saved = catalogue._state.model_copy(deep=True)
    for mod in (supplier_commitment, pricebook):
        mod.reset_for_tests()
    audit_log.set_collection_for_tests(None)
    yield
    catalogue._state = saved
    for mod in (supplier_commitment, pricebook):
        mod.reset_for_tests()
    audit_log.set_collection_for_tests(None)


@pytest.fixture
def repo(monkeypatch):
    r = repo_mod.InMemoryFallbackRepository()
    monkeypatch.setattr(repo_mod, "_repository", r)
    return r


@pytest.fixture
def api(repo):
    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[require_portless] = lambda: STAFF
    app.dependency_overrides[get_current_user] = lambda: STAFF
    return TestClient(app, raise_server_exceptions=False)


@pytest.fixture
def gates(monkeypatch):
    """Approvals asked for: (deal, action, fields)."""
    asked = []

    async def create(deal_id, action, **kw):
        asked.append((deal_id, action, kw))
        return SimpleNamespace(approval_id=f"APR-{len(asked)}")
    monkeypatch.setattr("shared.orchestration.continuations._create_gate", create)
    return asked


async def _deal(repo, status=DealStatus.PO_ISSUED, **kw):
    d = make(DealRecord, **{**dict(deal_id="DEAL-P1", hs_code="10063020", market="AE", status=status, org_id="portless"), **kw})
    await repo.save(d)
    return d


def _session(monkeypatch, session):
    store = SimpleNamespace(get_session_by_deal=AsyncMock(return_value=session), save_session=AsyncMock())
    monkeypatch.setattr(neg_mod, "get_repository", lambda: store)
    return store


async def _audited(action):
    return [e for e in await audit_log.entries(subject="DEAL-P1") if e["action"] == action]


# ── the supplier's confirmation by phone ────────────────────────────────────

async def _requested():
    await supplier_commitment._save(Commitment(
        deal_id="DEAL-P1", agreed_price=900.0, quantity_mt=50.0,
        attempts=[Attempt(supplier_id="S1", company_name="Mill One", price_usd_per_mt=700.0, requested_at=NOW)]))


async def test_a_phone_confirmation_opens_the_approval_and_decides_nothing(api, repo, gates):
    await _deal(repo, DealStatus.NEGOTIATION_AGREED)
    url = "/deals/DEAL-P1/supplier-commitment"
    assert api.get(url).json() == {"deal_id": "DEAL-P1", "status": "none"}
    await _requested()
    assert api.get(url).json()["attempts"][0]["supplier_id"] == "S1"

    out = api.post(f"{url}/confirm", json={**NOTE, "evidence": {"kind": "whatsapp", "ref": "msg-7"}})
    assert out.json() == {"deal_id": "DEAL-P1", "status": "approval_requested", "supplier_id": "S1"}
    [(deal_id, action, kw)] = gates
    assert (deal_id, action, kw["financial_impact_usd"]) == ("DEAL-P1", "CONFIRM_SUPPLIER_ORDER", 35000.0)
    assert (await supplier_commitment.get("DEAL-P1")).status == "requested"
    [entry] = await _audited("supplier.order_confirmation_relayed")
    assert entry["detail"]["evidence"]["ref"] == "msg-7" and entry["actor"] == "ops@portless.test"


async def test_a_relay_without_evidence_is_refused_when_evidence_is_required(api, repo, gates, monkeypatch):
    monkeypatch.setenv("RELAY_EVIDENCE_REQUIRED", "true")
    await _deal(repo, DealStatus.NEGOTIATION_AGREED)
    await _requested()
    r = api.post("/deals/DEAL-P1/supplier-commitment/confirm", json=NOTE)
    assert r.status_code == 422 and "attach the evidence" in r.json()["detail"] and gates == []


async def test_a_phone_acknowledgement_of_the_order_books_the_inspection(api, repo, monkeypatch):
    monkeypatch.setattr(supplier_commitment, "book_qc_when_ready", AsyncMock(return_value=SimpleNamespace(tpo_id="QC-1")))
    url = "/deals/DEAL-P1/supplier-commitment/po-ack"
    await _deal(repo, DealStatus.ESCROW_FUNDED)
    assert api.post(url, json=NOTE).status_code == 409
    assert await supplier_commitment.get("DEAL-P1") is None
    await _deal(repo)
    assert api.post(url, json=NOTE).json() == {"deal_id": "DEAL-P1", "status": "acknowledged", "qc_order": "QC-1"}
    assert (await supplier_commitment.get("DEAL-P1")).po_ack == "acknowledged"

    steps = {s["step"]: s for s in api.get("/deals/DEAL-P1/supplier-steps").json()["steps"]}
    assert steps["po_acknowledgement"]["how"] == "staff relay" and steps["po_acknowledgement"]["evidence_missing"]
    assert steps["quote"]["done"] is False


# ── several suppliers ───────────────────────────────────────────────────────

def _leg(leg_id="L1", **kw):
    return SupplierLeg(**{**dict(leg_id=leg_id, supplier_id=f"S-{leg_id}", company_name=f"Mill {leg_id}", quantity_mt=25,
                                 price_usd_per_mt=700, status="confirmed"), **kw})


async def test_one_suppliers_acknowledgement_moves_only_its_share(api, repo, monkeypatch):
    booked = AsyncMock()
    monkeypatch.setattr(supplier_legs, "book_qc_when_ready", booked)
    await _deal(repo, supplier_legs=[_leg("L1", po_id="PO-1"), _leg("L2")])
    url = "/deals/DEAL-P1/legs/{}/po-ack"
    assert api.post(url.format("L9"), json={}).status_code == 404
    assert api.post(url.format("L2"), json={}).status_code == 409  # no purchase order yet
    assert api.post(url.format("L1"), json={"ready_date": "2030-05-02"}).status_code == 200
    one, two = (await repo.get("DEAL-P1")).supplier_legs
    assert (one.po_ack, one.ready_date) == ("acknowledged", "2030-05-02") and two.po_ack is None
    booked.assert_awaited_once_with("DEAL-P1")
    assert (await _audited("supplier_leg.po_ack"))[0]["detail"]["leg_id"] == "L1"


async def test_a_share_is_cancelled_only_with_the_buyers_consent(api, repo):
    await _deal(repo, supplier_legs=[_leg("L1"), _leg("L2")])
    url = "/deals/DEAL-P1/legs/L1/cancel"
    assert api.post(url, json={"reason": "failed inspection"}).status_code == 422
    assert (await repo.get("DEAL-P1")).supplier_legs[0].status == "confirmed"
    out = api.post(url, json={"reason": "failed inspection", "buyer_consent": True}).json()
    assert out == {"cancelled": "L1", "remaining": ["L2"]}
    assert api.post(url, json={"reason": "again", "buyer_consent": True}).status_code == 409


async def test_old_deals_get_their_one_supplier_as_a_share_once(api, repo):
    from shared.domain.models import Party
    await _deal(repo, parties=[Party(role="supplier", party_id="S1", legal_name="Mill One", country="IN")], quantity_mt=20)
    first = api.post("/deals/supplier-legs/migrate").json()
    assert first["migrated"] + first["skipped"] == 1
    again = api.post("/deals/supplier-legs/migrate").json()
    assert again == {"migrated": 0, "skipped": 1}


async def test_the_composition_runs_only_while_it_is_switched_on(api, repo, monkeypatch):
    from shared.orchestration import composition
    await _deal(repo, DealStatus.MATCHING)
    run = AsyncMock(return_value={"decision": "wait"})
    monkeypatch.setattr(composition, "run", run)
    monkeypatch.setattr(composition, "enabled", lambda: False)
    assert api.post("/deals/DEAL-P1/composition/run").status_code == 409
    run.assert_not_awaited()
    monkeypatch.setattr(composition, "enabled", lambda: True)
    assert api.post("/deals/DEAL-P1/composition/run").json() == {"decision": "wait"}
    run.assert_awaited_once_with("DEAL-P1", reason="run by ops@portless.test")
    bad = {"side": "broker", "counterparty_id": "B1", "price_usd_per_mt": 900}
    assert api.post("/deals/DEAL-P1/firm-offers", json=bad).status_code == 422
    assert (await repo.get("DEAL-P1")).firm_offers == []


# ── packing, offers, best and final ─────────────────────────────────────────

async def test_packing_in_words_nobody_can_read_is_kept_as_a_note(api, repo, monkeypatch):
    await _deal(repo)
    _session(monkeypatch, None)
    assert api.put("/deals/DEAL-P1/packing", json={"text": "as usual"}).status_code == 409
    session = make(NegotiationSession, deal_id="DEAL-P1", packing_in_supplier_price=True)
    store = _session(monkeypatch, session)
    monkeypatch.setattr("agents.negotiation_agent.service.refresh_cost_sheet", AsyncMock(side_effect=lambda s: s))
    assert api.put("/deals/DEAL-P1/packing", json={}).status_code == 422
    store.save_session.assert_not_awaited()
    out = api.put("/deals/DEAL-P1/packing", json={"text": "same way the last vessel came"})
    assert out.status_code == 200 and out.json()["packing"]["notes"] == "same way the last vessel came"
    saved = store.save_session.await_args.args[0]
    assert saved.packing["source"] == "operator:ops@portless.test" and saved.packing_in_supplier_price is False


async def test_a_phone_offer_is_kept_when_the_board_cannot_be_scored(api, repo, monkeypatch):
    from shared.orchestration import matchmaking, offer_checks
    await _deal(repo, DealStatus.MATCHING)
    monkeypatch.setattr(offer_checks, "check_offer", AsyncMock(side_effect=lambda o: o))
    monkeypatch.setattr(matchmaking, "evaluate", AsyncMock(side_effect=RuntimeError("board down")))
    offer = make(SupplierOffer, supplier_id="S1", fob_price_usd_per_mt=640.0, source="operator").model_dump(mode="json")
    r = api.post("/deals/DEAL-P1/supplier-offers", json=offer)
    assert r.status_code == 201 and r.json()["supplier_offers"][0]["fob_price_usd_per_mt"] == 640.0
    assert [o.price_usd_per_mt for o in pricebook._memory] == [640.0]
    assert await _audited("supplier.quote_relayed")


async def test_best_and_final_needs_two_valid_quotes(api, repo, gates, monkeypatch):
    from shared.orchestration import best_and_final as bf

    def offer(sid, price):
        return make(SupplierOffer, supplier_id=sid, company_name=sid, email=f"{sid}@mill.invalid",
                    fob_price_usd_per_mt=price, received_at=NOW)
    await _deal(repo, DealStatus.MATCHING, supplier_offers=[offer("s1", 640.0)])
    url = "/deals/DEAL-P1/match/best-and-final"
    r = api.post(url)
    assert r.status_code == 409 and "two valid supplier quotes" in r.json()["detail"] and gates == []
    await _deal(repo, DealStatus.MATCHING, supplier_offers=[offer("s1", 640.0), offer("s2", 690.0)])
    monkeypatch.setattr(bf, "_rfq_id", AsyncMock(return_value="RFQ-1"))
    assert api.post(url).json() == {"approval_id": "APR-1"}
    _deal_id, action, kw = gates[0]
    assert action == "SEND_BEST_AND_FINAL"
    assert [s["supplier_id"] for s in kw["callback_payload"]["suppliers"]] == ["s2"]  # the best one is not asked


async def test_a_freight_counter_that_makes_no_sense_is_refused(api, repo, monkeypatch):
    from shared.orchestration import freight_procurement
    await _deal(repo)
    monkeypatch.setattr(freight_procurement, "counter", AsyncMock(side_effect=ValueError("no price to counter")))
    r = api.post("/deals/DEAL-P1/freight/counter")
    assert r.status_code == 409 and r.json()["detail"] == "no price to counter"


# ── roles ───────────────────────────────────────────────────────────────────

async def test_only_a_money_approver_accepts_exposure_above_a_limit(api, repo, monkeypatch):
    await _deal(repo)
    monkeypatch.setenv("AUTH_MONEY_APPROVER_EMAILS", "cfo@portless.test")
    r = api.post("/deals/DEAL-P1/exposure/accept", json={"reason": "a buyer we know for years"})
    assert r.status_code == 403
    assert (await repo.get("DEAL-P1")).exposure_accepted_by is None


async def test_only_a_compliance_officer_puts_a_shipping_paper_aside(api, repo, monkeypatch):
    from shared.orchestration import export_certs
    await _deal(repo)
    record = AsyncMock()
    monkeypatch.setattr(export_certs, "record", record)
    monkeypatch.setenv("AUTH_COMPLIANCE_OFFICER_EMAILS", "officer@portless.test")
    r = api.post("/deals/DEAL-P1/export-certificates", json={"kind": "fumigation", "not_needed": "steel, no wood packing"})
    assert r.status_code == 403
    record.assert_not_awaited()


# ── small refusals ──────────────────────────────────────────────────────────

async def test_parking_into_the_past_is_refused(api, repo):
    await _deal(repo, DealStatus.MATCHING)
    r = api.post("/deals/DEAL-P1/prospect/park", json={"reason": "buyer travels", "until": "2020-01-01T00:00:00Z"})
    assert r.status_code == 422 and "future" in r.json()["detail"]
    assert (await repo.get("DEAL-P1")).parked_until is None


async def test_an_ended_standing_order_stays_ended(api, monkeypatch):
    from shared.orchestration import standing_orders
    monkeypatch.setattr(standing_orders, "get", AsyncMock(return_value=SimpleNamespace(status="ended")))
    change = AsyncMock()
    monkeypatch.setattr(standing_orders, "_change", change)
    r = api.post("/deals/standing-orders/SO-1/resume")
    assert r.status_code == 409 and "has ended" in r.json()["detail"]
    change.assert_not_awaited()


async def test_a_crash_while_continuing_a_deal_is_not_reported_as_done(api, repo, monkeypatch):
    await _deal(repo)
    monkeypatch.setattr("shared.orchestration.resume.resume", AsyncMock(side_effect=RuntimeError("boom")))
    assert api.post("/deals/DEAL-P1/resume").status_code == 500
    assert await _audited("deal.resumed") == []


def test_the_rate_feed_is_read_on_request(api, monkeypatch):
    from shared import fx_rates
    monkeypatch.setattr(fx_rates, "refresh_from_source", AsyncMock(return_value={"updated": ["AED"]}))
    assert api.post("/deals/fx/reference/refresh").json() == {"updated": ["AED"]}


# ── what the deal page shows ────────────────────────────────────────────────

async def test_profit_needs_both_prices_and_works_without_an_escrow(api, repo, monkeypatch):
    await _deal(repo, DealStatus.PI_SENT)
    pi = make(PiRecord, deal_id="DEAL-P1", agreed_price=900.0, quantity_mt=10.0, total_value=9000.0)
    monkeypatch.setattr(dm_mod, "get_repository", lambda: SimpleNamespace(get_pi_by_deal=AsyncMock(return_value=pi)))
    monkeypatch.setattr(supplier_legs, "orders_of", AsyncMock(return_value=([], None, None, False)))
    _session(monkeypatch, None)
    assert api.get("/deals/DEAL-P1/profit").status_code == 404
    _session(monkeypatch, make(NegotiationSession, deal_id="DEAL-P1", supplier_last_quote=700.0))
    monkeypatch.setattr("services.escrow_guard.service.get_deal_ledger", AsyncMock(side_effect=LookupError("none")))
    body = api.get("/deals/DEAL-P1/profit").json()
    assert (body["sale_value"], body["supplier_cost"], body["gross_spread"]) == (9000.0, 7000.0, 2000.0)
    assert body["supplier_basis"] == "supplier quote" and body["realized_margin"] is None


async def test_the_market_check_is_shown(api, repo, monkeypatch):
    from shared.orchestration import market_check
    await _deal(repo)
    found = make(market_check.MarketCheck, verdict="caution", reasons=["port strike"])
    asked = AsyncMock(return_value=found)
    monkeypatch.setattr(market_check, "for_deal", asked)
    body = api.get("/deals/DEAL-P1/market-check?refresh=true").json()
    assert body["verdict"] == "caution" and body["reasons"] == ["port strike"]
    assert asked.await_args.args == ("DEAL-P1", "10063020", "AE") and asked.await_args.kwargs == {"refresh": True}


async def test_the_mail_log_tells_sent_from_never_left(api, repo, monkeypatch):
    await _deal(repo)
    mails = [make(email_history.EmailHistoryRecord, email_id=f"E{i}", deal_id="DEAL-P1", party="buyer", kind="negotiation",
                  direction="outbound", status=s) for i, s in enumerate(("sent", "failed"))]
    monkeypatch.setattr(email_history, "get_email_repository",
                        lambda: SimpleNamespace(list_by_deal=AsyncMock(return_value=mails)))
    body = api.get("/deals/DEAL-P1/notifications").json()
    assert sum(body["summary"]["buyer"].values()) == 2 and body["summary"]["buyer"]["failed"] == 1
