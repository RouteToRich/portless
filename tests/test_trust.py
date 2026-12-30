"""Automation that grows with trust: when it asks, what it never offers, and how it is taken back."""
from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from mongomock_motor import AsyncMongoMockClient

from services.hitl_approval import router as hitl_router, service, telegram_approvals as ta
from services.hitl_approval.repository import get_repository
from services.hitl_approval.schemas import ApprovalRecord, ResolveApprovalRequest
from shared.auth.dependencies import require_portless
from shared.orchestration import autonomy_policy, trust
from tests.factories import make
from tests.test_telegram_approvals import STAFF, _env, _gate, _linked, _press, audit, tg  # noqa: F401 - fixtures

MAIL = "SEND_NEGOTIATION_EMAIL"
T0 = datetime(2026, 12, 1, tzinfo=UTC)


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    trust.reset_for_tests()
    monkeypatch.setenv("TRUST_APPROVALS_NEEDED", "4")
    monkeypatch.setenv("TRUST_DEALS_NEEDED", "2")
    for a in trust.ELIGIBLE:
        monkeypatch.delenv(f"AUTONOMY_{a}", raising=False)
    monkeypatch.setattr(autonomy_policy, "_overrides", {}, raising=False)
    yield
    trust.reset_for_tests()
    autonomy_policy._overrides = {}


def _row(i, status="APPROVED", **kw):
    kw = {"action": MAIL, "deal_id": f"D-{i % 3}", "resolved_by": STAFF, "risk_flags": [], **kw}
    return make(ApprovalRecord, approval_id=f"A-{i}", status=status, resolved_at=T0 + timedelta(hours=i), **kw)


async def _past(n=4, **kw):
    for i in range(n):
        await get_repository().save(_row(i, **kw))


async def _look(action=MAIL):
    return next(r for r in await trust.overview() if r["action"] == action)


def test_only_clean_decisions_by_people_in_a_row_count():
    ok = [_row(i) for i in range(4)]
    assert trust.streak(ok, None) == {"approvals": 4, "deals": 3}
    for broken in (_row(1, "REJECTED"), _row(1, modified_body="x"), _row(1, callback_state="FAILED")):
        assert trust.streak([ok[0], broken, ok[2], ok[3]], None)["approvals"] == 2
    ignored = [_row(5, resolved_by="system:deal_limits"), _row(6, risk_flags=["price_out_of_band"]), _row(7, "TIMED_OUT")]
    assert trust.streak(ok + ignored, None)["approvals"] == 4
    assert trust.streak(ok, T0 + timedelta(hours=1))["approvals"] == 2


def test_money_compliance_and_commitments_are_never_offered():
    never = {"ISSUE_PO", "BOOK_FREIGHT", "FILE_CUSTOMS", "RELEASE_ESCROW_TRANCHE", "RELEASE_SUPPLIER_PAYOUT", "REFUND_ESCROW",
                          "CONFIRM_BUYER_ACCEPTANCE", "CONFIRM_TRADE_COMPLIANCE", "CONFIRM_COUNTERPARTY_RISK", "CONFIRM_MATCH",
                          "CONFIRM_NEGOTIATION_AGREEMENT", "CONFIRM_DEAL_COMPOSITION", "RESOLVE_EXCEPTION", "SUBMIT_VGM"}
    assert not never & set(trust.ELIGIBLE)


async def test_after_enough_it_asks_once_and_a_yes_needs_two_presses(tg, audit):  # noqa: F811
    await ta.connect(STAFF)
    await _linked()
    await _past(3)
    a = await _gate(MAIL, autonomy_level="L0")
    done = await service.resolve_approval(a.approval_id, ResolveApprovalRequest(decision="APPROVE", resolved_by=STAFF))
    await trust.after_decision(await get_repository().get(a.approval_id))
    await trust.after_decision(await get_repository().get(a.approval_id))
    asked = [b for n, b in tg.sent if n == "sendMessage" and "by itself from now on" in b["text"]]
    assert len(asked) == 1 and "last 4" in asked[0]["text"] and done
    assert await ta.handle_update(_press(f"ty:{MAIL}")) == "asked_again"
    assert autonomy_policy.resolve_level(MAIL) == "L0"
    assert await ta.handle_update(_press(f"TY:{MAIL}")) == "trusted"
    assert autonomy_policy.resolve_level(MAIL) == "L2" and "trust.granted" in [r[0] for r in audit]
    assert await ta.handle_update(_press("TY:RELEASE_SUPPLIER_PAYOUT")) == "ignored"
    # it now runs alone, but a draft with a warning still waits
    assert (await _gate(MAIL, autonomy_level="L2", risk_flags=[])).status == "AUTO_APPROVED"
    warned = await _gate(MAIL, autonomy_level="L2", risk_flags=["price_out_of_band"])
    assert warned.status == "PENDING" and warned.autonomy_level == "L0"


async def test_a_no_waits_for_as_many_again(tg, audit):  # noqa: F811
    await ta.connect(STAFF)
    await _linked()
    await _past()
    assert (await _look())["ready"]
    assert await ta.handle_update(_press(f"tn:{MAIL}")) == "keeps_asking"
    look = await _look()
    assert look["approvals"] == 0 and not look["ready"] and look["answer"] == "no"
    assert await ta.handle_update(_press(f"TY:{MAIL}")) == "refused"
    assert autonomy_policy.resolve_level(MAIL) == "L0"


async def test_a_stranger_cannot_answer(tg):  # noqa: F811
    await ta.connect(STAFF)
    await _past()
    await ta.handle_update(_press(f"TY:{MAIL}", uid=99))
    assert autonomy_policy.resolve_level(MAIL) == "L0"


async def test_a_rejection_or_a_failure_takes_it_back(tg, audit):  # noqa: F811
    from services.hitl_approval import callbacks
    await _past()
    await trust.answer(MAIL, True, STAFF)
    await trust.after_decision(_row(9, "REJECTED"))
    look = await _look()
    assert not look["by_itself"] and look["answer"] == "taken_back" and "rejected" in look["note"]
    assert "asks you again" in tg.last("sendMessage")["text"]
    assert not await trust.take_back(MAIL, "again")

    trust.reset_for_tests()
    await trust.answer(MAIL, True, STAFF)

    assert (await _look())["by_itself"]
    await callbacks.execute_callback(MAIL, "D-1", {}, "A-1")  # no e-mail id: it fails
    assert not (await _look())["by_itself"]


async def test_a_level_set_by_hand_is_left_alone(tg, audit):  # noqa: F811
    await _past()
    await trust.answer(MAIL, True, STAFF)
    await autonomy_policy.set_policy({MAIL: "L1"}, updated_by=STAFF)
    assert await trust.take_back(MAIL, "x")
    assert autonomy_policy.resolve_level(MAIL) == "L1"
    # a step staff put on L2 themselves was never trust, so nothing takes it back
    trust.reset_for_tests()
    await autonomy_policy.set_policy({MAIL: "L2"}, updated_by=STAFF)
    await trust.after_decision(_row(9, "REJECTED"))
    assert autonomy_policy.resolve_level(MAIL) == "L2" and not await trust.must_ask(MAIL, ["price_out_of_band"])
    assert (await trust.answer(MAIL, True, STAFF))["by_itself"]


async def test_trouble_never_reaches_the_decision(monkeypatch):
    async def down(*_a):
        raise RuntimeError("db")
    monkeypatch.setattr(trust, "_look", down)
    await trust.after_decision(_row(1))
    await trust.after_decision(_row(1, action="ISSUE_PO"))


async def test_answers_are_kept_in_the_database(monkeypatch, audit):  # noqa: F811
    col = AsyncMongoMockClient()["t"]["trust_answers"]
    monkeypatch.setattr(trust, "_collection", lambda: col)
    monkeypatch.setenv("TRUST_APPROVALS_NEEDED", "many")
    assert trust.needed() == 20
    await trust.answer(MAIL, False, STAFF)
    assert (await col.find_one({"_id": MAIL}))["answer"] == "no" and (await _look())["answer"] == "no"


def test_the_console_routes(monkeypatch, audit):  # noqa: F811
    from tests.factories import run
    app = FastAPI()
    app.include_router(hitl_router.router)
    c = TestClient(app)
    app.dependency_overrides[require_portless] = lambda: SimpleNamespace(email=STAFF, user_id="u")
    base = "/hitl-approval/trust"
    assert len(c.get(base).json()) == len(trust.ELIGIBLE)
    assert c.post(f"{base}/ISSUE_PO", json={"answer": "yes"}).status_code == 404
    assert c.post(f"{base}/{MAIL}", json={"answer": "maybe"}).status_code == 422
    assert c.post(f"{base}/{MAIL}", json={"answer": "yes"}).status_code == 409
    run(_past())
    row = next(r for r in c.post(f"{base}/{MAIL}", json={"answer": "yes"}).json() if r["action"] == MAIL)
    assert row["by_itself"] and row["answered_by"] == STAFF
    row = next(r for r in c.post(f"{base}/{MAIL}", json={"answer": "take_back"}).json() if r["action"] == MAIL)
    assert not row["by_itself"]
