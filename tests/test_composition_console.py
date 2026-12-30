"""The several-suppliers screen (todo 13.3): the console switch, offers and supplier answers
heard by phone, a request that never left, and what the page reads."""
from __future__ import annotations

from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from shared import platform_switches
from shared.auth.dependencies import get_current_user, require_portless
from shared.orchestration import composition, firm_offers, supplier_legs
from shared.orchestration.outreach import composition_enabled
from tests.factories import run
from tests.test_deal_composition import (  # noqa: F401 - fixtures
    NOW, _approve, _cand, _composed_deal, _deal, _env, _sup, deals_repo, gates, mails, neg_repo, published,
)

STAFF = SimpleNamespace(user_id="u-ops", email="ops@portless.test", name="Ops", org_id=None, is_portless=True)


@pytest.fixture(autouse=True)
def _no_switch():
    platform_switches.reset_for_tests()
    yield
    platform_switches.reset_for_tests()


@pytest.fixture
def audit(monkeypatch):
    rows = []

    async def _relay(user, action, subject, **detail):
        rows.append((action, subject, detail))
    monkeypatch.setattr("shared.audit_log.staff_relay", _relay)
    return rows


@pytest.fixture
def api(deals_repo, audit):  # noqa: F811
    from services.deals.router import router
    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[require_portless] = lambda: STAFF
    app.dependency_overrides[get_current_user] = lambda: STAFF
    return TestClient(app)


@pytest.fixture
def store(monkeypatch):
    from mongomock_motor import AsyncMongoMockClient
    col = AsyncMongoMockClient()["portless"]["platform_switches"]
    monkeypatch.setattr(platform_switches, "_collection", lambda: col)
    return col


# ── the switch ──────────────────────────────────────────────────────────────

def test_the_console_switch_wins_over_the_environment(api, audit, monkeypatch):
    monkeypatch.setenv("DEAL_COMPOSITION_ENABLED", "false")
    first = api.get("/deals/composition/settings").json()
    assert (first["enabled"], first["source"]) == (False, "environment")
    assert api.put("/deals/composition/settings", json={"enabled": True, "reason": ""}).status_code == 422
    on = api.put("/deals/composition/settings", json={"enabled": True, "reason": "large orders"}).json()
    assert (on["enabled"], on["source"], on["updated_by"]) == (True, "console", "ops@portless.test")
    assert composition_enabled() and composition.enabled()
    assert audit[-1][0] == "composition.switched"
    monkeypatch.setenv("DEAL_COMPOSITION_ENABLED", "true")
    api.put("/deals/composition/settings", json={"enabled": False, "reason": "not yet"})
    assert not composition_enabled()


async def test_the_switch_reaches_another_instance(store, monkeypatch):
    monkeypatch.setenv("DEAL_COMPOSITION_ENABLED", "false")
    await platform_switches.turn(platform_switches.COMPOSITION, True, by="ops", reason="go")
    platform_switches.reset_for_tests()  # another instance: nothing in memory
    assert not composition_enabled()
    await platform_switches.load()
    assert composition_enabled()


async def test_a_switch_that_cannot_be_saved_is_not_changed(api, monkeypatch):
    monkeypatch.setenv("DEAL_COMPOSITION_ENABLED", "false")
    monkeypatch.setattr(platform_switches, "_collection",
                        lambda: SimpleNamespace(replace_one=AsyncMock(side_effect=ConnectionError("away"))))
    assert api.put("/deals/composition/settings", json={"enabled": True, "reason": "go now"}).status_code == 503
    assert not composition_enabled()
    with pytest.raises(ValueError):
        await platform_switches.turn("nonsense", True, by="x", reason="y")


# ── offers heard by phone ───────────────────────────────────────────────────

def _offer(**kw):
    return {"side": "supplier", "counterparty_id": "S9", "price_usd_per_mt": 480.0, "quantity_mt": 300, **kw}


def test_a_phone_offer_takes_the_check_from_the_prospect(api, deals_repo, gates, mails):  # noqa: F811
    run(deals_repo.save(_deal(supplier_offers=[_sup("S9", None, port_of_loading="Mundra", moq_mt=50),
                                               _sup("S8", None, gst_verified=None, iec_active=None)],
                              buyer_candidates=[_cand("B1")])))
    rows = api.post("/deals/DEAL-C1/firm-offers", json=_offer()).json()["firm_offers"]
    assert rows[0]["verified"] is True and rows[0]["port"] == "Mundra" and rows[0]["company_name"] == "S9 Co"
    assert rows[0]["min_quantity_mt"] == 50 and rows[0]["source"] == "staff"
    rows = api.post("/deals/DEAL-C1/firm-offers", json=_offer(counterparty_id="S8")).json()["firm_offers"]
    assert next(r for r in rows if r["counterparty_id"] == "S8")["verified"] is None
    rows = api.post("/deals/DEAL-C1/firm-offers", json=_offer(side="buyer", counterparty_id="B1")).json()["firm_offers"]
    assert next(r for r in rows if r["side"] == "buyer")["email"] == "desk@b1.com"
    assert firm_offers.known_facts(_deal(), "buyer", "X") == {} == firm_offers.known_facts(_deal(), "supplier", "X")


def test_a_wrong_phone_offer_is_refused(api, deals_repo):  # noqa: F811
    run(deals_repo.save(_deal()))
    assert api.post("/deals/DEAL-C1/firm-offers", json=_offer(price_usd_per_mt=0)).status_code == 422
    past = (NOW - timedelta(days=1)).isoformat()
    assert api.post("/deals/DEAL-C1/firm-offers", json=_offer(valid_until=past)).status_code == 422


def test_withdraw_hides_a_quote_that_was_never_stored(api, deals_repo, gates, mails, audit):  # noqa: F811
    run(deals_repo.save(_deal(supplier_offers=[_sup("SA", 500.0, received_at=NOW - timedelta(hours=2))])))
    offers = lambda: api.get("/deals/DEAL-C1/composition").json()["live_offers"]  # noqa: E731
    assert [o["counterparty_id"] for o in offers()] == ["SA"]
    body = {"side": "supplier", "counterparty_id": "SA", "reason": "sold the lot"}
    assert api.post("/deals/DEAL-C1/firm-offers/withdraw", json=body).status_code == 200
    assert offers() == []
    assert api.post("/deals/DEAL-C1/firm-offers/withdraw", json=body).status_code == 409
    assert audit[-1][0] == "firm_offer.withdrawn"


# ── supplier shares ─────────────────────────────────────────────────────────

async def test_answers_by_phone(api, deals_repo, gates, mails, neg_repo, published, audit, monkeypatch):  # noqa: F811
    await _approve(deals_repo, gates, monkeypatch)
    big, small = sorted((await deals_repo.get("DEAL-C1")).supplier_legs, key=lambda x: -x.quantity_mt)
    url = f"/deals/DEAL-C1/legs/{big.leg_id}"
    out = api.post(f"{url}/answer", json={"answer": "confirmed", "reason": "called at noon"}).json()
    gate = gates[-1]
    assert out["approval_id"] and gate.action == "CONFIRM_SUPPLIER_ORDER" and gate.callback_payload["leg_id"] == big.leg_id
    assert (await deals_repo.get("DEAL-C1")).supplier_legs[0].status == "requested"  # the approval decides
    assert api.post(f"{url}/po-ack", json={}).status_code == 409
    assert api.post("/deals/DEAL-C1/legs/NOPE/po-ack", json={}).status_code == 404
    # the same answer twice opens one approval
    monkeypatch.setattr("services.hitl_approval.service.list_approvals", AsyncMock(return_value=[
        SimpleNamespace(action=gate.action, callback_payload=gate.callback_payload, approval_id="APPR-9")]))
    again = api.post(f"{url}/answer", json={"answer": "confirmed", "reason": "called again"}).json()
    assert again["approval_id"] == "APPR-9"

    no = api.post(f"/deals/DEAL-C1/legs/{small.leg_id}/answer", json={"answer": "declined", "reason": "no stock"}).json()
    assert no["replaced"]
    # an approval still open for the supplier who has been replaced orders nothing
    late = await composition.confirm_leg("DEAL-C1", small.leg_id)
    assert late["confirmed"] is False
    legs = {x["leg_id"]: x for x in api.get("/deals/DEAL-C1/legs").json()["legs"]}
    assert legs[small.leg_id]["status"] == "declined"
    new = next(x for x in legs.values() if x["replaced_leg_id"] == small.leg_id)
    assert new["status"] == "requested" and new["request_delivered"] is True and new["port_of_loading"]
    assert "supplier_leg.declined_relayed" in [a[0] for a in audit]


async def test_a_request_that_never_left_is_sent_again_not_replaced(
        api, deals_repo, gates, mails, neg_repo, published, monkeypatch):  # noqa: F811
    monkeypatch.setattr("services.email_gateway.sender.send_email", AsyncMock(side_effect=ConnectionError("refused")))
    await _approve(deals_repo, gates, monkeypatch)
    legs = (await deals_repo.get("DEAL-C1")).supplier_legs
    assert len(legs) == 2 and all(x.request_delivered is False and "refused" in x.note for x in legs)
    # switched off meanwhile: orders already placed are still followed up
    monkeypatch.setenv("DEAL_COMPOSITION_ENABLED", "false")
    send = AsyncMock(return_value=SimpleNamespace(outcome="logged"))
    monkeypatch.setattr("services.email_gateway.sender.send_email", send)
    assert (await composition.sweep(NOW + timedelta(days=3)))["legs_replaced"] == 0
    assert send.await_count == 2
    monkeypatch.setattr("services.email_gateway.sender.send_email", AsyncMock(return_value=SimpleNamespace(outcome="sent")))
    assert api.post(f"/deals/DEAL-C1/legs/{legs[0].leg_id}/request").json() == {"sent": True}
    leg = supplier_legs.leg(await deals_repo.get("DEAL-C1"), legs[0].leg_id)
    assert leg.request_delivered is True and leg.note is None


async def test_paid_amounts_come_from_the_payouts(monkeypatch):
    from services.deals.schemas import SupplierLeg
    deal = _deal(supplier_legs=[SupplierLeg(leg_id="L1", supplier_id="SA", quantity_mt=10, price_usd_per_mt=500,
                                            status="confirmed", po_id="PO-1")])
    pay = SimpleNamespace(payee_id="SUPPLIER-SA", status="COMPLETED", amount=1200.0)
    repo = SimpleNamespace(list_payouts_by_deal=AsyncMock(return_value=[pay]))
    monkeypatch.setattr("services.escrow_guard.repository.get_repository", lambda: repo)
    assert (await supplier_legs.summary_with_payments(deal))[0]["paid_usd"] == 1200.0
    repo.list_payouts_by_deal = AsyncMock(side_effect=ConnectionError("away"))
    assert (await supplier_legs.summary_with_payments(deal))[0]["paid_usd"] is None


def test_privacy_check_stays_on_for_a_deal_with_shares(monkeypatch):
    from agents.negotiation_agent.email_safety import _many_parties
    from services.deals.schemas import SupplierLeg
    monkeypatch.setenv("DEAL_COMPOSITION_ENABLED", "false")
    assert not _many_parties(None) and not _many_parties(_deal())
    assert _many_parties(_deal(supplier_legs=[SupplierLeg(leg_id="L", supplier_id="S", quantity_mt=1, price_usd_per_mt=1)]))
    monkeypatch.setenv("DEAL_COMPOSITION_ENABLED", "true")
    assert _many_parties(_deal())
