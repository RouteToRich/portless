"""One list of everything that waits for a person: every source, the order, the suggestion, Telegram, the digest."""
from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from services.exception_resolver import repository as exc_repo
from services.exception_resolver.schemas import AgentAnalysis, ExceptionCategory, ExceptionRecord, ExceptionStatus
from services.hitl_approval.schemas import ApprovalRecord, ApprovalSignature
from services.portal import buyer_requests, links
from shared.auth.dependencies import require_portless
from shared.orchestration import contracts, daily_list as dl, digest, prospect_desk, standing_orders
from tests.factories import make, run
from tests.test_portal_reader import STAFF
from tests.test_private_pages import _deal, world  # noqa: F401

NOW = datetime.now(UTC)
AGO = NOW - timedelta(days=1)


def _a(action="ISSUE_PO", flags=(), **kw):
    return make(ApprovalRecord, approval_id=kw.pop("id", "A-1"), deal_id=kw.pop("deal_id", "D-1"), action=action, status=kw.pop("status", "PENDING"),
                risk_flags=list(flags), summary="Please decide", created_at=kw.pop("created_at", AGO), updated_at=AGO, **kw)


# -- the suggestion ------------------------------------------------------------------------

@pytest.mark.parametrize("a, answer, said", [
    (_a(), "approve", "no warning"),
    (_a("RELEASE_SUPPLIER_PAYOUT", ["money_movement", "supplier_retention_held"]), "approve", "no warning"),
    (_a(flags=["price_out_of_band"]), "look", "outside the allowed range"),
    (_a(flags=["something_new"]), "look", "something new"),
    (_a(flags=["compliance:quantity"]), "look", "compliance: quantity"),
    (_a(flags=["outside_deal_limits"], limits_note="the payment is over the limit of USD 5,000"), "look", "over the limit"),
    (_a(flags=["outside_deal_limits", "counterparty_leak"], limits_note="x"), "look", "names the other side"),
    (_a(flags=["four_eyes_required"]), "look", "two people"),
    (_a("PARSE_INBOUND_EMAIL", ["sender_not_verified"]), "reply", "not a known address"),
    (_a("PARSE_INBOUND_EMAIL"), "reply", "Read the message and answer it."),
    (_a("RESOLVE_EXCEPTION", callback_payload={"playbook": "cancel_unfunded"}), "look", "cancel unfunded"),
    (_a("RESOLVE_EXCEPTION"), "look", "Read the plan first."),
    (_a("CONFIRM_TRADE_COMPLIANCE"), "look", "compliance question"),
    (_a("APPROVE_TRANSPORT_DOCUMENT"), "look", "bill of lading"),
    (_a("APPROVE_SB_CHECKLIST"), "look", "compare it with the invoice"),
    (_a("APPROVE_SB_CHECKLIST", ["checklist_differs"]), "look", "does not match our papers"),
    (_a("APPROVE_SB_CHECKLIST", ["checklist_equals_papers"]), "approve", "match our papers"),
    (_a(approvals=[make(ApprovalSignature, approved_by="cfo@portless.test", approved_at=AGO)]), "approve", "second person")])
def test_what_is_suggested(a, answer, said):
    got, why = dl.suggest(a)
    assert got == answer and said in why


# -- the list --------------------------------------------------------------------------------

@pytest.fixture
def full(world, monkeypatch):  # noqa: F811
    """The deal D-1 (invoice USD 100,000) and one thing waiting in every source."""
    problems = exc_repo.InMemoryExceptionRepository()
    monkeypatch.setattr(exc_repo, "_repository", problems)
    monkeypatch.setattr(exc_repo, "get_repository", lambda: problems)
    for mod in (buyer_requests, contracts, standing_orders):
        mod.reset_for_tests()
    world.problems = problems
    world.desk = AsyncMock(return_value=[])
    monkeypatch.setattr(prospect_desk, "desk", world.desk)
    monkeypatch.setattr("shared.registrations.expiring", AsyncMock(return_value=[]))
    yield world
    for mod in (buyer_requests, contracts, standing_orders):
        mod.reset_for_tests()


async def _items():
    d = await dl.build(NOW)
    assert d["not_read"] == []
    return d["items"]


async def test_nothing_waits(full):
    d = await dl.build(NOW)
    assert d["total"] == 0 and dl.render(d) == "Nothing waits for you."


async def test_the_most_money_first_and_a_deals_worth_when_the_approval_has_no_amount(full):
    await full.gates.save(_a(id="A-small", financial_impact_usd=500.0))
    await full.gates.save(_a("PARSE_INBOUND_EMAIL", id="A-mail", expires_at=NOW))
    await full.gates.save(_a(id="A-none", deal_id="D-404", created_at=AGO - timedelta(days=9)))
    await full.gates.save(_a(id="A-done", status="APPROVED"))
    items = await _items()
    assert [i["id"] for i in items] == ["A-mail", "A-small", "A-none"]
    assert items[0]["money_usd"] == 100000 and items[2]["money_usd"] is None and items[0]["path"] == "/approvals/A-mail"
    text = dl.render(await dl.build(NOW), most=2)
    assert "3 waiting for you" in text and "USD 100,000" in text and "and 1 more" in text and "Suggestion: approve." in text


async def test_an_approved_action_that_was_not_done(full):
    await full.gates.save(_a("RELEASE_SUPPLIER_PAYOUT", id="A-f", status="APPROVED", callback_state="FAILED", callback_error="bank said no",
                             callback_at=AGO, financial_impact_usd=7000.0))
    await full.gates.save(_a(id="A-l", status="APPROVED", callback_state="LOST", callback_at=AGO))
    await full.gates.save(_a(id="A-old", status="APPROVED", callback_state="FAILED", callback_at=NOW - timedelta(days=40)))
    got = {i["id"]: i for i in await _items()}
    assert set(got) == {"A-f", "A-l"} and "at the provider" in got["A-f"]["suggestion"] and got["A-f"]["why"] == "bank said no"
    assert got["A-l"]["why"] == "the server stopped" and got["A-l"]["answer"] == "retry"


async def test_problems_that_have_no_approval_of_their_own(full):
    await full.gates.save(_a("RESOLVE_EXCEPTION", id="A-x"))
    analysis = make(AgentAnalysis, summary="The carrier cancelled", remediation_steps=["Book another ship"])
    for eid, status, kw in (
            ("E-1", "UNRESOLVABLE", {"category": ExceptionCategory.FREIGHT_DELAY, "analysis": analysis}), ("E-2", "ESCALATED", {"approval_id": "A-x"}),
            ("E-3", "ESCALATED", {"approval_id": "A-gone"}), ("E-4", "OPEN", {"raised_at": NOW}), ("E-5", "OPEN", {"raised_at": AGO, "raw_detail": "odd"}),
            ("E-6", "RESOLVED", {})):
        await full.problems.save(ExceptionRecord(exception_id=eid, deal_id="D-1", status=ExceptionStatus(status), **kw))
    got = {i["id"]: i for i in await _items() if i["kind"] == "problem"}
    assert set(got) == {"E-1", "E-5"}
    assert got["E-1"]["suggestion"] == "Book another ship" and "freight delay" in got["E-1"]["title"].lower() and "not sorted" in got["E-5"]["title"]


async def test_files_that_do_not_fit(full):
    row = {"id": "f1", "name": "invoice.pdf", "by": "x@y.test", "at": AGO.isoformat(), "reading": {
        "status": "differs", "kind": "invoice", "differences": [{"field": "quantity", "expected": "100 MT", "found": "90 MT"}]}}
    await links.change("D-1", "supplier", push={"files": row})
    await links.change("D-1", "customs", push={"files": {**row, "id": "f2", "asked_at": "x", "reading": {"status": "look", "why": "scan"}}})
    await links.change("D-404", "buyer", push={"files": row})  # a deal that is over
    got = {i["id"]: i for i in await _items()}
    assert set(got) == {"D-1:supplier:f1", "D-1:customs:f2"}
    assert "90 MT" in got["D-1:supplier:f1"]["why"] and "Ask the supplier" in got["D-1:supplier:f1"]["suggestion"]
    assert "scan" in got["D-1:customs:f2"]["why"] and "asked for a correction" in got["D-1:customs:f2"]["suggestion"]


async def test_requests_prospects_agreements_orders_and_registrations(full, monkeypatch):
    monkeypatch.setattr(buyer_requests, "waiting", AsyncMock(return_value=[{
        "request_id": "RQ-1", "company": "Gulf", "country": "AE", "quantity_mt": 25.0, "product": "Rice", "reasons": [], "status": "new",
        "target_price": 1000.0, "created_at": AGO.isoformat()}]))
    monkeypatch.setattr(contracts, "problems", AsyncMock(return_value=[{"contract_id": "YA-1", "deal_id": "D-1", "buyer": "Gulf", "why": "no value",
                                                                       "money_usd": 5.0}]))
    order = lambda oid, problem: SimpleNamespace(order_id=oid, source_deal_id="D-1", buyer="Gulf", quantity_mt=10, buyer_price_usd=100,  # noqa: E731
                                                 runs=[SimpleNamespace(problem=problem, at=AGO)])
    monkeypatch.setattr(standing_orders, "list_all", AsyncMock(return_value=[order("SO-1", "too low"), order("SO-2", None),
                                                                             SimpleNamespace(runs=[])]))
    act = lambda kind, owner="us": SimpleNamespace(kind=kind, owner=owner, text="Push the supplier")  # noqa: E731
    desk = lambda did, **kw: SimpleNamespace(**{"deal_id": did, "parked": False, "waiting_on": "us", "actions": [act("push")], "hs_code": "1006",  # noqa: E731
                                                "market": "AE", "waiting_detail": "a quote came", "expected_value_usd": 40.0, "last_activity_at": AGO, **kw})
    full.desk.return_value = [desk("P-1"), desk("P-2", parked=True), desk("P-3", waiting_on="buyer"), desk("P-4", actions=[act("confirm")]),
                              desk("P-5", actions=[])]
    monkeypatch.setattr("shared.registrations.expiring", AsyncMock(return_value=[
        {"kind": "apeda", "status": "expired", "days_left": -3}, {"kind": "iec", "status": "expiring", "days_left": 9}]))
    got = {i["id"]: i for i in await _items()}
    assert set(got) == {"RQ-1", "YA-1", "SO-1", "P-1", "apeda", "iec"}
    assert got["RQ-1"]["money_usd"] == 25000 and "could not be sent" in got["RQ-1"]["why"]
    assert got["SO-1"]["money_usd"] == 1000 and got["P-1"]["money_usd"] == 40 and "9 days" in got["iec"]["why"] and "lapsed" in got["apeda"]["why"]


async def test_a_source_that_cannot_be_read_is_named(full, monkeypatch):
    monkeypatch.setattr(buyer_requests, "waiting", AsyncMock(side_effect=OSError("down")))
    monkeypatch.setattr(full.deals, "list_active", AsyncMock(side_effect=OSError("down")))
    await full.gates.save(_a(financial_impact_usd=5.0))
    d = await dl.build(NOW)
    assert d["total"] == 1 and set(d["not_read"]) >= {"deals", "requests"} and "Could not be read: deals" in dl.render(d)


# -- where it is shown ---------------------------------------------------------------------------

def test_the_console_reads_it_and_only_staff(full):
    from services.hitl_approval.router import router
    app = FastAPI()
    app.include_router(router)
    client = TestClient(app)
    assert client.get("/hitl-approval/daily-list").status_code in (401, 403)
    app.dependency_overrides[require_portless] = lambda: STAFF
    run(full.gates.save(_a()))
    got = client.get("/hitl-approval/daily-list").json()
    assert got["total"] == 1 and got["to_approve"] == 1 and got["items"][0]["answer"] == "approve"


async def test_the_daily_message_starts_with_it(full, monkeypatch):
    await full.gates.save(_a())
    out = await digest.build_digest(NOW)
    text = digest.render_digest_text(out)
    assert text.index("1 waiting for you") < text.index("GATES WAITING")
    monkeypatch.setattr(dl, "build", AsyncMock(side_effect=RuntimeError("x")))
    assert any("daily list unavailable" in w for w in (await digest.build_digest(NOW))["warnings"])


async def test_telegram_answers_today_only_to_linked_staff(full, monkeypatch):
    from services.hitl_approval import telegram_approvals as ta
    sent = AsyncMock()
    monkeypatch.setattr(ta.telegram, "send_message", sent)
    monkeypatch.setattr(ta.telegram, "chat_id", lambda: "-100")
    monkeypatch.setattr(ta, "_get", AsyncMock(side_effect=lambda k: {"email": STAFF.email} if k == "user:7" else None))
    staff = {"ok": True}
    monkeypatch.setattr(ta, "_is_staff", lambda e: staff["ok"])
    ask = lambda text="today", uid=7, chat=7, kind="private": ta.handle_update(  # noqa: E731
        {"message": {"text": text, "from": {"id": uid}, "chat": {"id": chat, "type": kind}}})
    await full.gates.save(_a())
    assert await ask() == "today" and "1 waiting for you" in sent.await_args.args[0] and sent.await_args.kwargs["to"] == 7
    assert await ask("/today@portless_bot", chat=-100, kind="group") == "today"
    assert await ask(uid=8) == "ignored" and await ask(chat=-5, kind="group") == "ignored" and await ask("tomorrow") == "ignored"
    staff["ok"] = False
    assert await ask() == "ignored" and sent.await_count == 2


async def test_the_worth_of_a_prospect_without_an_invoice(full):
    await full.deals.save((await _deal(full, "MATCHING")).model_copy(update={"deal_id": "D-2", "buyer_target_price_usd": 900.0}))
    book = dl._Book()
    await book.load()
    assert await book.worth("D-2") == 90000.0 and await book.worth("D-2") == 90000.0 and await book.worth(None) is None
