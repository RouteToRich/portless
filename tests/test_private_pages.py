"""Private pages of the buyer and the supplier: the link, what is shown, every button, files, staff."""
from __future__ import annotations

import re
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from mongomock_motor import AsyncMongoMockClient

import agents.negotiation_agent.email_history as mails
import agents.negotiation_agent.repository as neg_repo
from agents.negotiation_agent.schemas import NegotiationSession
from services.deals.repository import InMemoryFallbackRepository
from services.deals.schemas import DealRecord, SupplierLeg
from services.dealmaker.repository import InMemoryDealMakerRepository
from services.dealmaker.schemas import PiRecord, PoRecord
from services.docugen.repository import InMemoryDocuGenRepository
from services.docugen.schemas import DocumentRecord
from services.escrow_guard.repository import InMemoryEscrowGuardRepository
from services.escrow_guard.schemas import EscrowHoldRecord, PayoutRecord, TrancheSpec
from services.hitl_approval import service as hitl
from services.hitl_approval.repository import InMemoryHitlApprovalRepository
from services.portal import actions, facts, files, links, router as portal
from services.shield_link.repository import InMemoryShieldLinkRepository
from services.shield_link.schemas import ThirdPartyOrderRecord
from shared.auth.dependencies import require_portless
from shared.domain.models import Party
from shared.orchestration import supplier_commitment as sc
from tests.factories import make, run

BASE = "https://api.portless.test"
BUYER, SELLER = "desk@gulf.test", "sales@ricemill.test"
NOW = datetime.now(UTC)
JPG = b"\xff\xd8\xff" + b"0" * 50


@pytest.fixture
def world(monkeypatch):
    """One deal at PI_SENT with its invoice, on in-memory stores; approvals are not carried out."""
    monkeypatch.setenv("PORTLESS_PUBLIC_BASE_URL", BASE)
    for v in ("PARTY_PAGE_SECRET", "AUTONOMY_CONFIRM_PI_ACCEPTANCE", "AUTONOMY_CONFIRM_SUPPLIER_ORDER"):
        monkeypatch.delenv(v, raising=False)
    links.reset_for_tests()
    sc.reset_for_tests()
    w = SimpleNamespace(deals=InMemoryFallbackRepository(), docs=InMemoryDealMakerRepository(),
                        papers=InMemoryDocuGenRepository(), money=InMemoryEscrowGuardRepository(),
                        orders=InMemoryShieldLinkRepository(), gates=InMemoryHitlApprovalRepository(), audit=[])
    for name, repo in (("deals", w.deals), ("dealmaker", w.docs), ("docugen", w.papers), ("escrow_guard", w.money),
                       ("shield_link", w.orders), ("hitl_approval", w.gates)):
        monkeypatch.setattr(f"services.{name}.repository._repository", repo)
    monkeypatch.setattr(neg_repo, "_repo", neg_repo.InMemoryNegotiationRepository())
    monkeypatch.setattr(mails, "_email_repo", mails.InMemoryEmailHistoryRepository())
    for name in ("notify", "_emit", "execute_callback"):
        monkeypatch.setattr(hitl, name, AsyncMock())

    async def record(action, actor, subject, detail=None):
        w.audit.append(action)
    monkeypatch.setattr("shared.audit_log.record", record)
    monkeypatch.setattr("services.dealmaker.service._write_document", AsyncMock(return_value="file:///x.html"))
    w.pi = make(PiRecord, pi_id="PI-1", deal_id="D-1", status="SENT", agreed_price=1000.0, currency="USD", quantity_mt=100.0,
                total_value=100000.0, incoterm="CIF", port_of_destination="Jebel Ali", validity_days=14, buyer_name="Gulf Foods",
                content_hash="hash-1", escrow_provider="tazapay", issued_at=NOW, expires_at=NOW + timedelta(days=14))
    run(w.docs.save_pi(w.pi))
    run(_deal(w, "PI_SENT"))
    run(neg_repo._repo.save_session(make(NegotiationSession, deal_id="D-1", quantity_mt=100.0, buyer_email=BUYER,
                                         seller_email=SELLER)))
    app = FastAPI()
    app.include_router(portal.router)
    w.client, w.app = TestClient(app, follow_redirects=False), app
    yield w
    links.reset_for_tests()
    sc.reset_for_tests()


async def _deal(w, status, **kw):
    kw.setdefault("parties", [
        make(Party, role="buyer", legal_name="Gulf Foods", email=BUYER, country="AE", address="Dubai"),
        make(Party, role="supplier", legal_name="Rice Mill Secret", email=SELLER, country="IN", address="Karnal",
             contact_source=None)])
    deal = make(DealRecord, deal_id="D-1", status=status, hs_code="100630", market="AE", quantity_mt=100.0, **kw)
    await w.deals.save(deal)
    return deal


def _url(w, role="buyer"):
    return run(_link(w, role))[len(BASE):]


async def _link(w, role="buyer"):
    return await links.link(await w.deals.get("D-1"), role)


def _press(w, action, role="buyer", url=None, **form):
    return w.client.post(f"{url or _url(w, role)}/{action}", data=form)


def _gates(w, action):
    return [a for a in run(w.gates.list_by_status(None)) if a.action == action]


def _set(w, status):
    run(_deal(w, status))


def _ordered(w, **kw):
    """A firm order request is open with the supplier (deal agreed, no invoice yet)."""
    _set(w, "NEGOTIATION_AGREED")
    run(sc._store(sc.Commitment(deal_id="D-1", agreed_price=1000.0, quantity_mt=100.0, attempts=[
        sc.Attempt(supplier_id="S1", company_name="Rice Mill Secret", email=SELLER, price_usd_per_mt=777.0, requested_at=NOW)], **kw)))


def _po(w, **kw):
    _set(w, "PO_ISSUED")
    run(w.docs.save_po(make(PoRecord, po_id="PO-1", deal_id="D-1", total_value=77700.0, currency="USD", quantity_mt=100.0,
                            port_of_loading="Mundra", **kw)))
    run(sc._store(sc.Commitment(deal_id="D-1", agreed_price=1000.0, quantity_mt=100.0, status="confirmed", po_ack="awaiting")))


def _hold(w, status="FUNDED", **kw):
    run(w.money.save_hold(make(EscrowHoldRecord, escrow_id="E-1", deal_id="D-1", provider="tazapay", amount=100000.0,
                               currency="USD", status=status, tranches=[
                                   TrancheSpec(tranche_id="T4", trigger="ACCEPTED", pct=0.1, amount=10000.0)], **kw)))


# -- the link --------------------------------------------------------------------

def test_the_link_opens_its_own_page_only(world):
    mine, theirs = _url(world), _url(world, "supplier")
    r = world.client.get(mine)
    assert r.status_code == 200 and "Gulf Foods" in r.text and "Accept the invoice" in r.text
    assert "no-store" in r.headers["cache-control"] and "nonce-" in r.headers["content-security-policy"]
    sig = mine.rsplit("/", 1)[1]
    for bad in (mine[:-1] + ("0" if mine[-1] != "0" else "1"), f"/p/D-1/supplier/{sig}", f"/p/D-2/buyer/{sig}",
                f"/p/D-1/leg-x/{sig}", f"/p/D-1/admin/{sig}", "/p/D-1/buyer/short"):
        assert world.client.get(bad).status_code == 404
        assert world.client.post(bad + "/ask", data={"text": "hello"}).status_code == 404
        assert world.client.post(bad + "/files", content=JPG).status_code == 404
        assert world.client.get(bad + "/doc/invoice").status_code == 404
    assert world.client.get(theirs).status_code == 200


def test_a_new_link_or_a_new_address_ends_the_old_one(world):
    old = _url(world)
    run(links.revoke("D-1", "buyer"))
    new = _url(world)
    assert world.client.get(old).status_code == 404 and world.client.get(new).status_code == 200

    async def moved():
        s = await neg_repo._repo.get_session_by_deal("D-1")
        await neg_repo._repo.save_session(s.model_copy(update={"buyer_email": "new@gulf.test"}))
    run(moved())
    assert world.client.get(new).status_code == 404


async def test_no_link_without_a_public_address_or_a_mailbox(world, monkeypatch):
    deal = await world.deals.get("D-1")
    assert await links.link(deal, "leg-unknown") is None
    monkeypatch.setenv("PORTLESS_PUBLIC_BASE_URL", "http://localhost:8081")
    assert await links.link(deal, "buyer") is None
    assert await links.add_to_body("Hello", "D-1", "buyer", BUYER) == "Hello"


async def test_the_link_goes_only_to_the_address_it_belongs_to(world, monkeypatch):
    monkeypatch.setattr("shared.company_profile.signature", lambda: "\n\nBest regards\nTrade Desk")
    out = await links.add_to_body("Hello\n\nBest regards\nTrade Desk", "D-1", "buyer", BUYER.upper())
    assert out.index("/p/D-1/buyer/") < out.index("Best regards") and out.count("Best regards") == 1
    assert "/p/D-1/supplier/" in await links.add_to_body("Hi", "D-1", "supplier", SELLER)
    for side, address in (("buyer", SELLER), ("supplier", BUYER), ("buyer", None)):
        assert await links.add_to_body("Hi", "D-1", side, address) == "Hi"
    assert await links.add_to_body("Hi", "D-404", "buyer", BUYER) == "Hi"


async def test_the_key_is_made_once_and_kept_in_the_database(world, monkeypatch):
    col = AsyncMongoMockClient()["t"]["party_pages"]
    monkeypatch.setattr(links, "_collection", lambda: col)
    first = await links._secret()
    assert first == await links._secret() and len(first) > 40
    await links.change("D-1", "buyer", set_={"whatsapp": {"number": "+1", "email": BUYER}}, inc={"version": 1}, push={"files": {"id": "a"}})
    await links.change("D-1", "buyer", inc={"version": 1}, push={"files": {"id": "b"}})
    s = await links.state("D-1", "buyer")
    assert s["version"] == 2 and [f["id"] for f in s["files"]] == ["a", "b"]
    assert len(await links.states("D-1")) == 1 and len(await links.states_with_phone("+1")) == 1
    assert len(await links.states_with_consent_of({BUYER})) == 1 and not await links.states_with_consent_of({SELLER})
    monkeypatch.setenv("PARTY_PAGE_SECRET", "own")
    assert await links._secret() == b"own"


def test_opening_the_page_changes_nothing_on_the_deal(world):
    before = run(world.deals.get("D-1")).model_dump()
    url = _url(world)
    for _ in range(3):
        world.client.get(url)
    assert run(world.deals.get("D-1")).model_dump() == before and not run(world.gates.list_by_status(None))
    assert run(links.state("D-1", "buyer"))["opens"] == 3


def test_a_failure_shows_a_plain_sentence(world, monkeypatch):
    url = _url(world)
    monkeypatch.setattr(facts, "view", AsyncMock(side_effect=RuntimeError("secret detail")))
    for r in (world.client.get(url), world.client.get(url + "/doc/x"), _press(world, "ask", url=url, text="")):
        assert r.status_code == 503 and "secret detail" not in r.text
    monkeypatch.setattr(files, "save", AsyncMock(side_effect=RuntimeError("secret detail")))
    r = world.client.post(url + "/files", content=JPG)
    assert r.status_code == 503 and "secret" not in r.text


# -- buyer ------------------------------------------------------------------------

def test_the_buyer_accepts_the_exact_invoice(world):
    r = _press(world, "accept-invoice", name="Aisha Khan", agree="yes", document="hash-1")
    assert r.status_code == 303 and r.headers["location"].endswith("?done=invoice_accepted")
    [gate] = _gates(world, "CONFIRM_PI_ACCEPTANCE")
    assert gate.status == "AUTO_APPROVED" and gate.callback_payload["accepted_by"] == f"Aisha Khan <{BUYER}>"
    assert "hash-1" in gate.callback_payload["notes"] and "private_page.invoice_accepted" in world.audit
    assert _press(world, "accept-invoice", name="Aisha Khan", agree="yes", document="hash-1").status_code == 303
    assert len(_gates(world, "CONFIRM_PI_ACCEPTANCE")) == 1
    page = world.client.get(_url(world) + "?done=invoice_accepted").text
    assert "Your acceptance is recorded" in page and "Accept the invoice</button>" not in page


def test_the_acceptance_really_moves_the_deal(world, monkeypatch):
    from services.hitl_approval.callbacks import execute_callback
    monkeypatch.setattr(hitl, "execute_callback", execute_callback)
    assert _press(world, "accept-invoice", name="Aisha", agree="yes", document="hash-1").status_code == 303

    async def settle():
        from shared import background
        await background.drain(10)
        return await world.docs.get_pi("PI-1")
    assert run(settle()).status == "ACCEPTED"


@pytest.mark.parametrize(("form", "says"), [
    ({"agree": "yes", "document": "hash-1"}, "write your name"),
    ({"name": "Aisha", "document": "hash-1"}, "tick the box"),
    ({"name": "Aisha", "agree": "yes", "document": "older"}, "Something changed"),
    ({"name": "Aisha", "agree": "yes"}, "Something changed"),
])
def test_an_incomplete_or_old_acceptance_is_refused(world, form, says):
    r = _press(world, "accept-invoice", **form)
    assert r.status_code == 409 and says in r.text and not _gates(world, "CONFIRM_PI_ACCEPTANCE")


def test_an_expired_invoice_or_another_stage_is_refused(world):
    form = {"name": "Aisha", "agree": "yes", "document": "hash-1"}
    run(world.docs.save_pi(world.pi.model_copy(update={"expires_at": NOW - timedelta(days=1)})))
    r = _press(world, "accept-invoice", **form)
    assert r.status_code == 409 and "no longer valid" in r.text
    run(world.docs.save_pi(world.pi))
    _set(world, "CANCELLED")
    assert _press(world, "accept-invoice", **form).status_code == 409
    assert "This order was closed" in world.client.get(_url(world)).text


def test_a_level_set_by_staff_stands(world, monkeypatch):
    monkeypatch.setenv("AUTONOMY_CONFIRM_PI_ACCEPTANCE", "L0")
    form = {"name": "Aisha", "agree": "yes", "document": "hash-1"}
    _press(world, "accept-invoice", **form)
    [gate] = _gates(world, "CONFIRM_PI_ACCEPTANCE")
    assert gate.status == "PENDING" and "Your acceptance has reached us" in world.client.get(_url(world)).text
    # after a no from us the buyer can answer again
    run(world.gates.save(gate.model_copy(update={"status": "REJECTED"})))
    assert _press(world, "accept-invoice", **form).status_code == 303
    assert len(_gates(world, "CONFIRM_PI_ACCEPTANCE")) == 2


def test_while_paused_nothing_is_recorded_but_questions_arrive(world, monkeypatch):
    monkeypatch.setattr("shared.orchestration.kill_switch.is_paused", AsyncMock(return_value=True))
    r = _press(world, "accept-invoice", name="Aisha", agree="yes", document="hash-1")
    assert r.status_code == 409 and "paused" in r.text and not _gates(world, "CONFIRM_PI_ACCEPTANCE")
    assert _press(world, "ask", text="When?").status_code == 303


def test_the_buyer_picks_who_holds_the_money(world, monkeypatch):
    monkeypatch.setenv("ESCROW_PROVIDERS_ENABLED", "tazapay,escrow_com")
    assert "Escrow.com" in world.client.get(_url(world)).text
    assert _press(world, "escrow", provider="escrow_com").status_code == 303
    pi = run(world.docs.get_pi("PI-1"))
    assert pi.escrow_provider == "escrow_com" and pi.content_hash != "hash-1"
    assert run(world.deals.get("D-1")).escrow_provider == "escrow_com"
    # the old invoice in another tab can no longer be accepted
    assert _press(world, "accept-invoice", name="Aisha", agree="yes", document="hash-1").status_code == 409
    assert _press(world, "escrow", provider="my-bank").status_code == 409
    run(world.docs.save_pi(pi.model_copy(update={"status": "ACCEPTED"})))
    assert _press(world, "escrow", provider="tazapay").status_code == 409


def test_another_inspection_after_the_price_goes_to_a_person(world):
    assert _press(world, "inspection", PSI="yes").headers["location"].endswith("inspection_same")
    assert _press(world, "inspection", DUPRO="yes").headers["location"].endswith("asked")
    [gate] = _gates(world, "PARSE_INBOUND_EMAIL")
    assert gate.status == "PENDING" and "changes our cost" in gate.summary


def test_another_inspection_before_the_price_is_taken_over(world):
    _set(world, "NEGOTIATING")
    world.docs._pis.clear()
    assert _press(world, "inspection", DUPRO="yes").headers["location"].endswith("inspection_chosen")
    assert "DUPRO" in run(world.deals.get("D-1")).inspection_types


def test_payment_and_goods(world):
    _set(world, "ESCROW_PENDING")
    run(world.docs.save_pi(world.pi.model_copy(update={"status": "ACCEPTED", "accepted_at": NOW})))
    _hold(world, "PENDING", checkout_url="https://pay.test/1")
    text = world.client.get(_url(world)).text
    assert 'href="https://pay.test/1"' in text and "USD 100,000.00" in text
    _hold(world, "PENDING", checkout_url="javascript:alert(1)")
    assert "javascript:alert" not in world.client.get(_url(world)).text
    _hold(world, "PARTIALLY_FUNDED", funded_amount=60000.0, shortfall=40000.0, checkout_url="https://pay.test/1")
    assert "USD 40,000.00" in world.client.get(_url(world)).text
    # goods cannot be accepted before they are delivered
    _hold(world)
    assert _press(world, "accept-goods", name="Aisha", agree="yes").status_code == 409
    _hold(world, inspection_opened_at=NOW, inspection_deadline=NOW + timedelta(days=2))
    assert "Accept the goods" in world.client.get(_url(world)).text


def test_accepting_the_goods_asks_a_person_to_release_the_money(world, monkeypatch):
    monkeypatch.setenv("AUTONOMY_CONFIRM_BUYER_ACCEPTANCE", "L2")
    _set(world, "CLEARED")
    _hold(world, inspection_opened_at=NOW, inspection_deadline=NOW + timedelta(days=2))
    assert _press(world, "accept-goods", name="Aisha", agree="yes").status_code == 303
    [gate] = _gates(world, "CONFIRM_BUYER_ACCEPTANCE")
    assert gate.status == "PENDING" and "money_movement" in gate.risk_flags
    assert run(world.money.get_hold("E-1")).tranches[0].status == "PENDING"
    assert _press(world, "accept-goods", name="Aisha", agree="yes").status_code == 303  # twice is once
    assert len(_gates(world, "CONFIRM_BUYER_ACCEPTANCE")) == 1


def test_a_problem_holds_the_remaining_money(world, monkeypatch):
    monkeypatch.setattr("services.escrow_guard.service._emit", AsyncMock(), raising=False)
    _set(world, "CLEARED")
    _hold(world, inspection_opened_at=NOW, inspection_deadline=NOW + timedelta(days=2))
    assert _press(world, "problem", name="Aisha", text="bad").status_code == 409
    assert _press(world, "problem", name="Aisha", text="Twelve bags are wet inside").status_code == 303
    assert run(world.money.get_hold("E-1")).disputed
    assert _press(world, "problem", name="Aisha", text="Twelve bags are wet inside").status_code == 303
    assert _press(world, "accept-goods", name="Aisha", agree="yes").status_code == 409


# -- supplier ----------------------------------------------------------------------

def test_the_supplier_confirms_the_exact_order(world):
    _ordered(world)
    text = world.client.get(_url(world, "supplier")).text
    ref = re.search(r'name="order" value="([^"]+)"', text)[1]
    assert "USD 777.00" in text and "USD 77,700.00" in text
    assert _press(world, "confirm", "supplier", name="Ravi", agree="yes", order="1:700:100").status_code == 409
    assert _press(world, "confirm", "supplier", name="Ravi", agree="yes", order=ref).status_code == 303
    [gate] = _gates(world, "CONFIRM_SUPPLIER_ORDER")
    assert gate.status == "AUTO_APPROVED" and gate.callback_payload["price"] == 777.0
    assert _press(world, "confirm", "supplier", name="Ravi", agree="yes", order=ref).status_code == 303
    assert len(_gates(world, "CONFIRM_SUPPLIER_ORDER")) == 1


def test_a_decline_asks_the_next_supplier_and_ends_the_link(world, monkeypatch):
    _ordered(world)
    url = _url(world, "supplier")
    run(links.change("D-1", "supplier", push={"files": {"id": "x", "name": "old.pdf", "by": SELLER, "at": "", "sha256": "1"}}))

    async def replaced(deal_id, outcome, note=None):
        s = await neg_repo._repo.get_session_by_deal(deal_id)
        await neg_repo._repo.save_session(s.model_copy(update={"seller_email": "next@mill.test"}))
    monkeypatch.setattr(sc, "mark_and_advance", replaced)
    assert _press(world, "decline", url=url, order="1:777:100", text="").status_code == 409
    r = _press(world, "decline", url=url, order="1:777:100", text="We sold the lot")
    assert r.status_code == 200 and "Thank you for telling us" in r.text
    assert world.client.get(url).status_code == 404
    assert "old.pdf" not in world.client.get(_url(world, "supplier")).text


def test_the_purchase_order_is_accepted_with_date_and_address(world, monkeypatch):
    book = AsyncMock(return_value=None)
    monkeypatch.setattr(sc, "book_qc_when_ready", book)
    _po(world)
    soon = (NOW + timedelta(days=12)).date().isoformat()
    form = {"name": "Ravi", "po": "PO-1", "ready_date": soon, "address": "Plot 7, GT Road, Karnal, Haryana 132001"}
    assert _press(world, "acknowledge", "supplier", **{**form, "address": "Karnal somewhere"}).status_code == 409
    assert _press(world, "acknowledge", "supplier", **{**form, "ready_date": "2099-01-01"}).status_code == 409
    assert _press(world, "acknowledge", "supplier", **{**form, "ready_date": "soon"}).status_code == 409
    assert _press(world, "acknowledge", "supplier", **{**form, "po": "PO-0"}).status_code == 409
    assert not book.await_count
    assert _press(world, "acknowledge", "supplier", **form).status_code == 303
    rec = run(sc.get("D-1"))
    assert rec.po_ack == "acknowledged" and rec.qc_ready_date == soon and book.await_count == 1
    assert links.party(run(world.deals.get("D-1")), "supplier").address.startswith("Plot 7")
    assert _press(world, "acknowledge", "supplier", **form).status_code == 303 and book.await_count == 1


def test_the_date_can_follow_later_until_the_inspection_is_booked(world, monkeypatch):
    monkeypatch.setattr(sc, "book_qc_when_ready", AsyncMock(return_value=None))
    _po(world)
    soon = (NOW + timedelta(days=12)).date().isoformat()
    r = _press(world, "site", "supplier", ready_date=soon)
    assert r.status_code == 409 and "accept the purchase order first" in r.text
    run(sc.acknowledge_po("D-1", by="x"))
    assert _press(world, "site", "supplier").status_code == 409
    assert _press(world, "site", "supplier", ready_date=soon).status_code == 303
    assert run(sc.get("D-1")).qc_ready_date == soon
    assert _press(world, "site", "supplier", address="Plot 7, GT Road, Karnal, Haryana 132001").status_code == 303
    run(world.orders.save(make(ThirdPartyOrderRecord, deal_id="D-1", order_type="QC", status="BOOKED")))
    assert _press(world, "site", "supplier", ready_date=soon).status_code == 409


def test_an_address_our_team_entered_is_not_overwritten(world, monkeypatch):
    monkeypatch.setattr(sc, "book_qc_when_ready", AsyncMock(return_value=None))
    _po(world)
    ours = "Plot 1, Mill Road, Karnal, Haryana 132001"
    run(_deal(world, "PO_ISSUED", parties=[make(Party, role="supplier", legal_name="Mill", email=SELLER, country="IN",
                                                address=ours, contact_source="operator")]))
    r = _press(world, "acknowledge", "supplier", name="Ravi", po="PO-1", address="Plot 9, Other Road, Karnal, Haryana 132001")
    assert r.status_code == 409 and "entered by our team" in r.text


def _legs(w, **kw):
    leg = SupplierLeg(**{"leg_id": "L1", "supplier_id": "S1", "company_name": "Mill One", "email": "one@mill.test",
                         "quantity_mt": 60, "price_usd_per_mt": 700, "status": "requested", **kw})
    other = SupplierLeg(leg_id="L2", supplier_id="S2", company_name="Mill Two", email="two@mill.test", quantity_mt=40,
                        price_usd_per_mt=711, status="requested")
    run(_deal(w, "NEGOTIATING", supplier_legs=[leg, other]))


def test_each_of_several_suppliers_has_its_own_page(world, monkeypatch):
    _legs(world)
    assert links.roles(run(world.deals.get("D-1"))) == ["buyer", "leg-L1", "leg-L2"]
    one, two = _url(world, "leg-L1"), _url(world, "leg-L2")
    text = world.client.get(one).text
    assert "USD 700.00" in text and "Mill Two" not in text and "711" not in text
    assert world.client.get(one.replace("leg-L1", "leg-L2")).status_code == 404
    assert _press(world, "confirm", url=one, name="Ravi", agree="yes", order="L1:700:60").status_code == 303
    [gate] = _gates(world, "CONFIRM_SUPPLIER_ORDER")
    assert gate.callback_payload["leg_id"] == "L1" and gate.status == "AUTO_APPROVED"
    replace = AsyncMock()
    monkeypatch.setattr("shared.orchestration.composition.replace_leg", replace)
    assert _press(world, "decline", url=two, order="L2:711:40", text="No stock").status_code == 303
    replace.assert_awaited_once_with("D-1", "L2", "declined")


def test_a_leg_accepts_its_own_purchase_order(world, monkeypatch):
    from shared.orchestration import supplier_legs
    monkeypatch.setattr(supplier_legs, "book_qc_when_ready", AsyncMock(return_value=None))
    _legs(world, status="confirmed", po_id="PO-L1", po_ack="awaiting")
    run(world.docs.save_po(make(PoRecord, po_id="PO-L1", deal_id="D-1", currency="USD", quantity_mt=60.0)))

    async def issued():
        d = await world.deals.get("D-1")
        await world.deals.save(d.model_copy(update={"status": "PO_ISSUED"}))
    run(issued())
    one, soon = _url(world, "leg-L1"), (NOW + timedelta(days=9)).date().isoformat()
    address = "Plot 7, GT Road, Karnal, Haryana 132001"
    assert _press(world, "acknowledge", url=one, name="Ravi", po="PO-L1").status_code == 303
    assert _press(world, "site", url=one, ready_date=soon, address=address).status_code == 303
    leg = supplier_legs.leg(run(world.deals.get("D-1")), "L1")
    assert (leg.po_ack, leg.ready_date, leg.facility_address) == ("acknowledged", soon, address)


# -- what each side must never see ---------------------------------------------------

def test_neither_page_shows_the_other_side(world):
    run(world.docs.save_pi(world.pi.model_copy(update={"status": "ACCEPTED", "accepted_at": NOW})))
    _po(world)
    _set(world, "CLEARED")
    _hold(world, funded_amount=100000.0)
    run(world.orders.save(make(
        ThirdPartyOrderRecord, tpo_id="F1", deal_id="D-1", order_type="FREIGHT", status="BOOKED", provider="maersk", origin_port="Mundra",
        destination_port="Jebel Ali", tracking_events=[
            {"milestone": "GATE_IN", "at": NOW.isoformat(), "location": {"name": "Karnal ICD"}},
            {"milestone": "DEPARTED", "at": NOW.isoformat(), "location": {"name": "Mundra"}},
            {"milestone": "DEPARTED", "at": NOW.isoformat(), "location": {"name": "Mundra"}}])))
    run(world.money.save_payout(make(PayoutRecord, payout_id="P1", deal_id="D-1", amount=70000.0, currency="USD",
                                     status="COMPLETED", kind="supplier_payout")))
    for i, kind in enumerate(("CI", "REMITTANCE_ADVICE", "SDF")):
        run(world.papers.save(make(DocumentRecord, doc_id=f"DOC-{i}", deal_id="D-1", doc_type=kind, status="RENDERED", draft=False)))
    buyer, seller = world.client.get(_url(world)).text, world.client.get(_url(world, "supplier")).text
    for secret in ("Rice Mill", "77,700", "70,000", "Karnal", SELLER, "Payment advice"):
        assert secret not in buyer, secret
    for secret in ("Gulf", "100,000", "1,000.00", "Jebel Ali", BUYER, "Commercial invoice"):
        assert secret not in seller, secret
    assert buyer.count("Left port") == 1 and "Commercial invoice" in buyer and "SDF" not in buyer
    assert "USD 70,000.00" in seller and "Payment advice" in seller


def test_documents_open_only_when_the_page_lists_them(world, monkeypatch):
    monkeypatch.setattr("services.dealmaker.service.get_pi_file", AsyncMock(return_value=(b"<p>inv</p>", "text/html", "x")))
    monkeypatch.setattr("services.dealmaker.service.get_po_file", AsyncMock(return_value=(b"<p>po</p>", "text/html", "x")))
    monkeypatch.setattr("services.docugen.service.load_stored_document", AsyncMock(return_value=(b"adv", "text/html")))
    _po(world)
    run(world.papers.save(make(DocumentRecord, doc_id="DOC-1", deal_id="D-1", doc_type="REMITTANCE_ADVICE", status="RENDERED", draft=False)))
    buyer, seller = _url(world), _url(world, "supplier")
    r = world.client.get(buyer + "/doc/invoice")
    assert r.content == b"<p>inv</p>" and "sandbox" in r.headers["content-security-policy"]
    assert world.client.get(seller + "/doc/order").content == b"<p>po</p>"
    assert world.client.get(seller + "/doc/DOC-1").content == b"adv"
    for bad in (buyer + "/doc/order", buyer + "/doc/DOC-1", seller + "/doc/invoice", buyer + "/doc/nope"):
        assert world.client.get(bad).status_code == 404


def test_text_from_outside_is_shown_as_text(world):
    run(world.docs.save_pi(world.pi.model_copy(update={"packing_spec": "<script>alert(1)</script>"})))
    assert "<script>alert(1)" not in world.client.get(_url(world)).text


# -- questions and files ---------------------------------------------------------------

def test_a_question_reaches_a_person_and_the_correspondence(world, monkeypatch):
    monkeypatch.setattr(actions, "QUESTIONS_PER_DAY", 2)
    for text in ("When does it ship?", "And the vessel?"):
        assert _press(world, "ask", text=text).status_code == 303
    r = _press(world, "ask", text="Third")
    assert r.status_code == 409 and "many messages" in r.text
    gates = _gates(world, "PARSE_INBOUND_EMAIL")
    assert len(gates) == 2 and all(g.status == "PENDING" for g in gates)
    assert _press(world, "ask", "supplier", text="Mine still works").status_code == 303
    assert _press(world, "ask", text="x" * 30000).status_code == 413
    assert _press(world, "launch").status_code == 404 and _press(world, "confirm").status_code == 404


def test_only_photos_and_pdfs_up_to_four_megabytes(world, monkeypatch):
    kept = AsyncMock(return_value="file:///kept")
    monkeypatch.setattr("services.shield_link.qc.store_report", kept)
    url = _url(world, "supplier") + "/files"
    assert world.client.post(url + "?name=../../etc/pa<b>.exe", content=JPG).json() == {"saved": True, "differs": False}
    [row] = run(links.state("D-1", "supplier"))["files"]
    assert row["name"].endswith(".jpg") and "/" not in row["name"] and "<" not in row["name"] and row["mime"] == "image/jpeg"
    assert world.client.post(url, content=JPG).json() == {"saved": False, "differs": False}
    assert world.client.post(url, content=b"<html>").status_code == 422
    assert world.client.post(url, content=JPG + b"0" * files.MAX_BYTES).status_code == 413
    for data in (b"\x89PNG\r\n\x1a\n1", b"RIFF1234WEBP", b"%PDF-1.7"):
        assert world.client.post(url, content=data).json()["saved"]
    monkeypatch.setattr(files, "MAX_FILES", 4)
    assert world.client.post(url, content=JPG + b"5").status_code == 422
    assert kept.await_count == 4 and row["name"] in world.client.get(_url(world, "supplier")).text


# -- staff -------------------------------------------------------------------------------

def test_staff_see_the_pages_and_replace_a_link(world, monkeypatch):
    assert world.client.get("/portal/deals/D-1").status_code in (401, 403)
    world.app.dependency_overrides[require_portless] = lambda: SimpleNamespace(email="ops@portless.test", user_id="u")
    monkeypatch.setattr("services.shield_link.qc.store_report", AsyncMock(return_value="u"))
    monkeypatch.setattr("services.shield_link.qc.load_report", AsyncMock(return_value=(JPG, "x")))
    url = _url(world)
    world.client.get(url)
    world.client.post(url + "/files?name=bags.jpg", content=JPG)
    out = world.client.get("/portal/deals/D-1").json()
    page = out["pages"][0]
    assert out["public_address_ok"] and page["link"] == BASE + url and page["opened_at"] and page["email"] == BUYER
    f = page["files"][0]
    assert "uri" not in f
    r = world.client.get(f"/portal/deals/D-1/buyer/files/{f['id']}")
    assert r.content == JPG and r.headers["content-disposition"] == 'attachment; filename="bags.jpg"'
    assert world.client.get("/portal/deals/D-1/buyer/files/none").status_code == 404
    new = world.client.post("/portal/deals/D-1/buyer/new-link").json()["link"]
    assert world.client.get(url).status_code == 404 and world.client.get(new[len(BASE):]).status_code == 200
    assert world.client.post("/portal/deals/D-1/leg-9/new-link").status_code == 404
    assert world.client.get("/portal/deals/D-9").status_code == 404


async def test_the_order_e_mail_carries_the_page(world):
    from shared.orchestration import notifications
    eid = await notifications.notify_party("D-1", "buyer", "pi_issued", {"pi": world.pi, "product": "Rice"})
    mail = await mails.get_email_repository().get(eid)
    assert await _link(world) in mail.body and "/supplier/" not in mail.body


def test_the_real_app_lets_the_link_in_without_sign_in_and_nothing_else(world):
    from app import app
    c = TestClient(app, follow_redirects=False)
    assert c.get(_url(world)).status_code == 200
    assert c.get("/p/D-1/buyer/" + "0" * 40).status_code == 404
    assert c.get("/portal/deals/D-1").status_code == 401
    assert c.post("/portal/deals/D-1/buyer/new-link").status_code == 401
    assert c.get("/hitl-approval/trust").status_code == 401


async def test_an_erase_request_also_removes_the_whatsapp_number(world):
    from services.trade_min import directory, personal_data
    from tests.test_coverage_batch_modules import _rec
    store = await directory.get_directory()
    await store.upsert(_rec(id="buyer:gulf-erase", email=BUYER))
    await links.change("D-1", "buyer", set_={"whatsapp": {"number": "+971501234567", "email": BUYER}})
    await links.change("D-1", "supplier", set_={"whatsapp": {"number": "+919812345678", "email": SELLER}})
    await personal_data.erase("buyer", "buyer:gulf-erase", by="ops", reason="asked")
    assert not (await links.state("D-1", "buyer"))["whatsapp"] and (await links.state("D-1", "supplier"))["whatsapp"]
