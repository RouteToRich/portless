"""Escrow routes over the real service and an in-memory store: gates opened, refusals, statements, provider reads."""
from __future__ import annotations

import json
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock
from urllib.parse import urlsplit

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from services.escrow_guard import repository as repo_mod
from services.escrow_guard import service as svc
from services.escrow_guard.repository import InMemoryEscrowGuardRepository, get_repository
from services.escrow_guard.router import router
from services.escrow_guard.schemas import EscrowHoldRecord, TrancheSpec
from services.hitl_approval import repository as hitl_repo
from shared import audit_log
from shared.auth.dependencies import require_portless
from shared.connectors.payments import ConnectorError
from shared.orchestration import escrow_interest, escrow_proof, fee_check, provider_reconciliation

NOW = datetime.now(UTC)
STAFF = SimpleNamespace(user_id="u-ops", email="ops@portless.test", org_id=None, is_portless=True)


@pytest.fixture(autouse=True)
def _fresh(monkeypatch):
    monkeypatch.setattr(repo_mod, "_repository", InMemoryEscrowGuardRepository())
    monkeypatch.setattr(hitl_repo, "_repository", hitl_repo.InMemoryHitlApprovalRepository())
    monkeypatch.setattr(svc, "_transition_deal", AsyncMock())
    monkeypatch.setattr(svc, "_emit", AsyncMock())
    for name in ("TAZAPAY_WEBHOOK_SECRET", "ESCROW_COM_WEBHOOK_SECRET"):
        monkeypatch.delenv(name, raising=False)

    def clean():
        fee_check.set_collection_for_tests(None)
        escrow_interest.reset_for_tests()
        provider_reconciliation.reset_for_tests()
        audit_log.set_collection_for_tests(None)
    clean()
    yield
    clean()


@pytest.fixture
def api():
    app = FastAPI()

    @app.middleware("http")
    async def signed_in(request, call_next):
        request.state.user = STAFF
        return await call_next(request)

    app.include_router(router)
    app.dependency_overrides[require_portless] = lambda: STAFF
    return TestClient(app, raise_server_exceptions=False)


def _stages(**states):
    plan = [("T1", "PO_ISSUED", 0.3), ("T2", "QC_PASSED", 0.4), ("T3", "CLEARED", 0.2), ("T4", "ACCEPTED", 0.1)]
    return [TrancheSpec(tranche_id=t, trigger=g, pct=p, amount=1000 * p, status=states.get(t, "PENDING")) for t, g, p in plan]


async def _hold(**kw):
    base = dict(escrow_id="ESC-1", deal_id="D1", provider="tazapay", amount=1000.0, currency="USD", status="FUNDED",
                ext_ref="esc_1", created_at=NOW, updated_at=NOW, funded_amount=1000.0, tranches=_stages())
    hold = EscrowHoldRecord(**{**base, **kw})
    await get_repository().save_hold(hold)
    return hold


def _provider(monkeypatch, status=None, fails=False, **view):
    """A provider that reports ``view``; its calls are recorded on the returned object."""
    empty = {"funded": False, "funded_amount": None, "released": [], "rejected": [], "cancelled": False,
             "refunded": False, "provider_status": status}
    conn = SimpleNamespace(
        status=AsyncMock(side_effect=ConnectorError("provider down") if fails else None, return_value={"id": "esc_1"}),
        interpret_status=lambda body, tranches, event: {**empty, **view},
        event_reference=lambda body: body.get("ref"),
        webhook_verify=AsyncMock(return_value=True),
    )
    monkeypatch.setattr(svc, "_payment_connector", lambda provider: conn)
    return conn


# -- gates an operator opens ---------------------------------------------------------------------

async def test_a_relayed_acceptance_opens_one_gate_in_the_name_of_the_caller(api):
    await _hold(tranches=_stages(T1="RELEASED", T2="RELEASED", T3="RELEASED"))
    first = api.post("/escrow-guard/escrows/ESC-1/request-acceptance", json={"accepted_by": "somebody else", "notes": "by phone"})
    assert first.status_code == 202
    gate = (await hitl_repo.get_repository().list_by_deal("D1"))[0]
    assert (gate.action, gate.status, gate.financial_impact_usd) == ("CONFIRM_BUYER_ACCEPTANCE", "PENDING", 100.0)
    assert gate.callback_payload["accepted_by"] == STAFF.email
    again = api.post("/escrow-guard/escrows/ESC-1/request-acceptance", json={})
    assert again.json()["approval_id"] == first.json()["approval_id"]
    assert len(await hitl_repo.get_repository().list_by_deal("D1")) == 1


async def test_a_refund_request_opens_a_gate_for_the_money_still_held(api):
    await _hold(tranches=_stages(T1="RELEASED"), released_total=300.0)
    out = api.post("/escrow-guard/escrows/ESC-1/request-refund", json={"reason": "supplier gone", "requested_by": "x"})
    assert out.status_code == 202
    gate = (await hitl_repo.get_repository().list_by_deal("D1"))[0]
    assert (gate.action, gate.financial_impact_usd) == ("REFUND_ESCROW", 700.0)
    assert gate.callback_payload["requested_by"] == STAFF.email and "supplier gone" in gate.summary


@pytest.mark.parametrize("state, path, body, code", [
    (None, "request-acceptance", {}, 404),
    ({"disputed": True}, "request-acceptance", {}, 422),
    ({"status": "PENDING"}, "request-acceptance", {}, 422),
    (None, "request-refund", {"reason": "r"}, 404),
    ({}, "request-refund", {"reason": "  "}, 422),
    ({"status": "REFUNDED"}, "request-refund", {"reason": "r"}, 422),
    (None, "dispute", {"reason": "r"}, 404),
    ({"status": "REFUNDED"}, "dispute", {"reason": "r"}, 422),
])
async def test_an_impossible_request_opens_no_gate(api, state, path, body, code):
    if state is not None:
        await _hold(**state)
    assert api.post(f"/escrow-guard/escrows/ESC-1/{path}", json=body).status_code == code
    assert await hitl_repo.get_repository().list_by_deal("D1") == []


async def test_a_dispute_by_staff_is_stored_and_audited(api):
    await _hold()
    out = api.post("/escrow-guard/escrows/ESC-1/dispute", json={"reason": "broken bags", "raised_by": "x"})
    assert out.status_code == 200
    assert (await get_repository().get_hold("ESC-1")).disputed is True
    rows = await audit_log.entries(subject="D1")
    assert any(r["action"] == "escrow.dispute_raised" and STAFF.email in json.dumps(r, default=str) for r in rows)


# -- statements ----------------------------------------------------------------------------------

async def test_a_bank_charge_nobody_priced_in_shows_as_over(api):
    await _hold(tranches=_stages(T1="RELEASED"), released_total=300.0)
    out = api.post("/escrow-guard/deals/D1/fees", json={"kind": "bank", "amount_usd": 30, "ref": "ADV-1"})
    assert out.status_code == 200
    line = next(x for x in out.json()["lines"] if x["kind"] == "bank")
    assert (line["actual_usd"], line["over"], line["over_usd"]) == (30.0, True, 30.0)
    saved = api.get("/escrow-guard/deals/D1/fees").json()
    assert [(r["ref"], r["by"]) for r in saved["recorded"]] == [("ADV-1", STAFF.email)]
    assert api.get("/escrow-guard/fees/over").json() == [{"deal_id": "D1", "over_usd": 30.0, "kinds": ["bank"]}]


def test_escrow_interest_needs_a_statement_reference(api):
    assert api.post("/escrow-guard/deals/D1/interest", json={"amount_usd": 5, "ref": "  "}).status_code == 422
    assert api.get("/escrow-guard/deals/D1/interest").json() == []
    ok = api.post("/escrow-guard/deals/D1/interest", json={"amount_usd": 5, "ref": "ST-9", "belongs_to": "buyer"})
    assert ok.status_code == 200
    rows = api.get("/escrow-guard/deals/D1/interest").json()
    assert [(r["amount_usd"], r["ref"], r["belongs_to"]) for r in rows] == [(5.0, "ST-9", "buyer")]


@pytest.mark.parametrize("target, head", [("tally", "Date,Voucher Type,Voucher Number"), ("zoho", "Journal Date,Journal Number")])
async def test_the_journal_downloads_in_the_accountants_layout(api, target, head):
    await _hold()
    for path, name in ((f"/escrow-guard/deals/D1/journal?format={target}", f"journal-D1-{target}.csv"),
                       (f"/escrow-guard/journals?format={target}", f"journals-{target}.csv")):
        out = api.get(path)
        assert out.status_code == 200 and out.text.startswith(head) and len(out.text.splitlines()) >= 3
        assert name in out.headers["content-disposition"]


# -- provider reads ------------------------------------------------------------------------------

async def test_the_daily_comparison_is_shown_again_and_runs_anew_only_on_request(api, monkeypatch):
    await _hold()
    conn = _provider(monkeypatch, funded=True, funded_amount=1000.0)
    first = api.get("/escrow-guard/reconciliation/providers").json()
    assert first["escrows_checked"] == 1 and first["differences"] == []
    assert api.get("/escrow-guard/reconciliation/providers").json() == first
    assert conn.status.await_count == 1
    api.get("/escrow-guard/reconciliation/providers?run=true")
    assert conn.status.await_count == 2


async def test_reading_an_escrow_now_stores_what_the_provider_says(api, monkeypatch):
    await _hold()
    _provider(monkeypatch, status="in_progress", funded=True, funded_amount=1000.0)
    assert api.post("/escrow-guard/escrows/ESC-1/poll").status_code == 200
    saved = await get_repository().get_hold("ESC-1")
    assert saved.provider_status == "in_progress" and saved.provider_checked_at is not None


async def test_a_read_that_fails_changes_nothing(api, monkeypatch):
    await _hold()
    _provider(monkeypatch, fails=True)
    assert api.post("/escrow-guard/escrows/ESC-404/poll").status_code == 404
    assert api.post("/escrow-guard/escrows/ESC-1/poll").status_code == 502
    assert (await get_repository().get_hold("ESC-1")).provider_checked_at is None


async def test_staff_confirm_only_a_stage_the_provider_already_has(api):
    await _hold(tranches=_stages(T1="SUBMITTED"))
    body = {"provider_ref": "PAY-77", "reason": "seen on the dashboard"}
    url = "/escrow-guard/escrows/{}/tranches/{}/provider-confirmed"
    assert api.post(url.format("ESC-1", "T2"), json=body).status_code == 409
    assert api.post(url.format("ESC-1", "T9"), json=body).status_code == 404
    assert api.post(url.format("ESC-1", "T1"), json=body).status_code == 200
    saved = await get_repository().get_hold("ESC-1")
    assert [t.status for t in saved.tranches] == ["RELEASED", "PENDING", "PENDING", "PENDING"]
    assert saved.provider_payload["staff_confirmations"][0]["confirmed_by"] == STAFF.email


# -- provider webhooks ---------------------------------------------------------------------------

async def test_a_provider_event_is_applied_once(api, monkeypatch):
    await _hold()
    conn = _provider(monkeypatch, status="paid", funded=True, funded_amount=1000.0)
    event = {"id": "evt_1", "ref": "esc_1"}
    assert api.post("/escrow-guard/webhooks/tazapay", json=event).json()["escrow_status"] == "FUNDED"
    assert api.post("/escrow-guard/webhooks/tazapay", json=event).json()["replayed"] is True
    assert conn.status.await_count == 1
    assert (await get_repository().get_hold("ESC-1")).processed_events == ["evt_1"]


async def test_the_link_token_reaches_the_signature_check(api, monkeypatch):
    await _hold(provider="escrow_com")
    conn = _provider(monkeypatch)
    assert api.post("/escrow-guard/webhooks/escrow-com?token=tok-1", json={"ref": "esc_1"}).status_code == 200
    headers = conn.webhook_verify.await_args.args[0]
    assert headers["x-portless-webhook-token"] == "tok-1"


async def test_a_provider_event_that_cannot_be_used_is_refused(api, monkeypatch):
    await _hold()
    conn = _provider(monkeypatch, fails=True)
    url = "/escrow-guard/webhooks/tazapay"
    assert api.post(url, json={"ref": "esc_unknown"}).status_code == 404
    assert api.post(url, json={"id": "evt_2", "ref": "esc_1"}).status_code == 502
    conn.webhook_verify.return_value = False
    assert api.post(url, json={"ref": "esc_1"}).status_code == 401
    assert (await get_repository().get_hold("ESC-1")).processed_events == [], "a failed read is sent again by the provider"


# -- proof sheet ---------------------------------------------------------------------------------

async def test_the_proof_sheet_opens_only_with_its_own_signature(api, monkeypatch):
    monkeypatch.setenv("PORTLESS_PUBLIC_BASE_URL", "https://desk.portless.invalid")
    monkeypatch.setenv("ESCROW_PROOF_LINK_SECRET", "proof-secret")
    await _hold()

    def link(escrow, stage):
        parts = urlsplit(escrow_proof.signed_url(escrow, stage))
        return f"{parts.path}?{parts.query}"

    page = api.get(link("ESC-1", "T1"))
    assert page.status_code == 200 and "300.00 USD" in page.text and "D1" in page.text
    assert api.get(link("ESC-1", "T1").replace("/T1?", "/T2?")).status_code == 403
    assert api.get("/escrow-guard/proof/ESC-1/T1").status_code == 403
    assert api.get(link("ESC-1", "T9")).status_code == 404
