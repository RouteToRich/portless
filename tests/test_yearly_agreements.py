"""Yearly agreements: the price rule, made by staff, accepted by the buyer, priced again for each delivery."""
from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from unittest.mock import AsyncMock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import ValidationError

from services.portal import links
from services.trade_min import mandi_history
from shared.auth.dependencies import get_current_user, require_portless
from shared.orchestration import contracts as ct
from shared.orchestration import reorder_agent
from shared.orchestration import standing_orders as so
from tests.factories import run
from tests.test_portal_reader import STAFF, mail  # noqa: F401
from tests.test_private_pages import BUYER, _deal, _press, _set, _url, world  # noqa: F401

TODAY = datetime.now(UTC).date()
BASE = {"quantity_mt": 50, "start": TODAY + timedelta(days=10), "end": TODAY + timedelta(days=375), "base_price_usd": 1000}
NAMED = {**BASE, "rule": "indexed", "index": "named", "index_name": "FAO Rice Index", "index_value": 100, "share_pct": 50,
         "floor_usd": 900, "ceiling_usd": 1200}


@pytest.fixture(params=["memory", "mongo"], autouse=True)
def store(request, monkeypatch):
    """Both backends keep the same promises."""
    ct.reset_for_tests()
    so.reset_for_tests()
    mandi_history.reset_for_tests()
    if request.param == "mongo":
        from mongomock_motor import AsyncMongoMockClient
        db = AsyncMongoMockClient()["t"]
        monkeypatch.setattr(ct, "_collection", lambda: db["yearly_contracts"])
        monkeypatch.setattr(so, "_collection", lambda: db["standing_orders"])
    yield
    ct.reset_for_tests()
    so.reset_for_tests()
    mandi_history.reset_for_tests()


@pytest.fixture
def paid(world, mail, monkeypatch):  # noqa: F811
    """A completed deal, all facts the document needs, and the supplier's price of today."""
    _set(world, "PAID")
    monkeypatch.setenv("PORTLESS_CONTRACT_LAW", "Laws of India; arbitration in Chennai.")
    monkeypatch.setenv("PORTLESS_LEGAL_NAME", "PortLess Exports Private Limited")
    monkeypatch.setenv("PORTLESS_ADDRESS", "1 Anna Salai, Chennai 600002")
    monkeypatch.setattr(reorder_agent, "_prices", AsyncMock(return_value={"buyer": 1000.0, "supplier_then": 700.0, "supplier_now": 700.0}))
    monkeypatch.setattr("services.trade_min.relationships.blocked_contacts", AsyncMock(return_value=set()))
    world.told = AsyncMock()
    monkeypatch.setattr("shared.telegram.send_message", world.told)
    world.mail = mail
    return world


async def _made(body=None, **kw):
    return await ct.create("D-1", ct.ContractIn(**{**(body or BASE), **kw}), by="ops@portless.test")


async def _sent(body=None, **kw):
    c = await _made(body, **kw)
    await ct.send(c.contract_id)
    return await ct.get(c.contract_id)


# -- the rule ------------------------------------------------------------------------

@pytest.mark.parametrize("change", [
    {"end": BASE["start"]}, {"end": BASE["start"] + timedelta(days=800)}, {"rule": "indexed"}, {"quantity_mt": 0},
    {**NAMED, "floor_usd": 1100}, {**NAMED, "ceiling_usd": 950}, {**NAMED, "index_name": None}, {**NAMED, "index_value": None},
    {**NAMED, "share_pct": 101}])
def test_terms_that_cannot_work_are_refused(change):
    with pytest.raises(ValidationError):
        ct.ContractIn(**{**BASE, **change})


@pytest.mark.parametrize("now, price", [(100, 1000.0), (110, 1050.0), (90, 950.0), (300, 1200.0), (10, 900.0), (None, None)])
def test_half_of_every_move_inside_the_two_limits(now, price):
    assert ct.price_at(ct.ContractIn(**NAMED), 100, now) == price


def test_a_fixed_price_needs_no_index():
    assert ct.price_at(ct.ContractIn(**BASE), None, None) == 1000.0


# -- making it -------------------------------------------------------------------------

async def test_only_from_a_paid_deal_with_a_price_that_covers_the_costs(paid):
    for body, why in (({"base_price_usd": 600}, "does not cover"), ({"start": TODAY - timedelta(days=1)}, "in the past")):
        with pytest.raises(ct.ContractError, match=why):
            await _made(**body)
    await _deal(paid, "CLEARED")
    with pytest.raises(ct.ContractError, match="PAID"):
        await _made()
    deal = await _deal(paid, "PAID")
    deal.parties[0].email = None
    await paid.deals.save(deal)
    with pytest.raises(ct.ContractError, match="no e-mail"):
        await _made()


async def test_one_agreement_or_standing_order_per_buyer_and_product(paid):
    c = await _made()
    with pytest.raises(ct.ContractError, match="already being prepared"):
        await _made()
    assert (await ct.end(c.contract_id)).status == "withdrawn"
    await so.create("D-1", so.StandingOrderIn(quantity_mt=50, next_date=TODAY), by="ops")
    with pytest.raises(ct.ContractError, match="already has a standing order"):
        await _made()


async def test_the_wholesale_price_as_index_needs_enough_days(paid):
    body = {**NAMED, "index": "mandi", "index_name": None, "index_value": None}
    commodity = ct._commodity("100630")
    for i in range(4):
        await mandi_history.record({"commodity": commodity, "modal_inr_per_quintal": 4000}, TODAY - timedelta(days=i))
    with pytest.raises(ct.ContractError, match="fewer than 5"):
        await _made(body)
    await mandi_history.record({"commodity": commodity, "modal_inr_per_quintal": 4000}, TODAY - timedelta(days=5))
    c = await _made(body)
    assert c.index_base == 4000 and commodity in await ct.document(c.contract_id)
    for i in range(6):
        await mandi_history.record({"commodity": commodity, "modal_inr_per_quintal": 4400}, TODAY - timedelta(days=i))
    price, basis = await ct.price_now(c)
    assert price == 1050.0 and "+10.0%" in basis
    assert await ct._mandi_now("99999999", TODAY) is None


async def test_the_document_says_the_rule_and_misses_nothing(paid):
    c = await _made(NAMED)
    html = await ct.document(c.contract_id)
    for part in ("FAO Rice Index", "50%", "USD 900.00", "USD 1,200.00", "Laws of India", "PortLess Exports", "Gulf Foods", "Jebel Ali"):
        assert part in html
    assert "Rice Mill Secret" not in html and "700.00" not in html
    d = await ct.describe(c)
    assert d["price_now_usd"] == 1000.0 and d["misses_facts"] is False and "_id" not in d and "html" not in d


async def test_an_agreement_with_missing_facts_is_never_sent(paid, monkeypatch):
    monkeypatch.delenv("PORTLESS_CONTRACT_LAW")
    c = await _made()
    assert (await ct.describe(c))["misses_facts"]
    with pytest.raises(ct.ContractError, match="misses facts"):
        await ct.send(c.contract_id)
    assert paid.mail == []


# -- sending and accepting -----------------------------------------------------------------

async def test_it_goes_to_the_buyers_page_and_mailbox(paid):
    c = await _sent()
    assert c.status == "sent" and paid.mail[0].to_address == BUYER and "/p/D-1/buyer/" in paid.mail[0].body
    text = paid.client.get(await _path(paid)).text
    assert c.contract_id in text and "USD 1,000.00" in text and "every month" in text
    doc = paid.client.get(await _path(paid) + "/doc/contract")
    assert doc.status_code == 200 and doc.text == await ct.document(c.contract_id) and "sandbox" in doc.headers["content-security-policy"]


async def _path(w):
    return (await links.link(await w.deals.get("D-1"), "buyer"))[len("https://api.portless.test"):]


async def test_it_is_not_sent_to_a_changed_or_unwilling_buyer(paid, monkeypatch):
    c = await _made()
    monkeypatch.setattr("services.trade_min.relationships.blocked_contacts", AsyncMock(return_value={"gulf.test"}))
    with pytest.raises(ct.ContractError, match="not to be contacted"):
        await ct.send(c.contract_id)
    monkeypatch.setattr("services.trade_min.relationships.blocked_contacts", AsyncMock(return_value=set()))
    monkeypatch.setattr(links, "recipient", AsyncMock(return_value="new@gulf.test"))
    with pytest.raises(ct.ContractError, match="address changed"):
        await ct.send(c.contract_id)
    monkeypatch.setattr(links, "recipient", AsyncMock(return_value=BUYER))
    monkeypatch.delenv("PORTLESS_PUBLIC_BASE_URL")
    with pytest.raises(ct.ContractError, match="private page"):
        await ct.send(c.contract_id)
    await ct.end(c.contract_id)
    with pytest.raises(ct.ContractError, match="withdrawn"):
        await ct.send(c.contract_id)
    with pytest.raises(ct.ContractError, match="withdrawn"):
        await ct.end(c.contract_id)


def _accept(w, **kw):
    c = run(ct.for_page("D-1"))
    return _press(w, "accept-contract", **{"name": "Ali", "agree": "yes", "document": c.document_hash, **kw})


def test_the_buyer_accepts_once_and_the_deliveries_start(paid):
    c = run(_sent())
    assert _accept(paid, agree="").status_code == 409 and _accept(paid, document="another").status_code == 409
    assert _accept(paid).status_code == 303 and _accept(paid).status_code == 303
    done = run(ct.get(c.contract_id))
    [order] = run(so.list_all())
    assert done.status == "accepted" and done.order_id == order.order_id and done.accepted_by == f"Ali <{BUYER}>" and done.problem is None
    assert order.contract_id == c.contract_id and order.next_date == BASE["start"] and order.end_date == BASE["end"]
    assert "contract_accepted" in " ".join(paid.audit) and paid.told.await_count == 1
    assert "accept-contract" not in paid.client.get(_url(paid)).text


async def test_a_late_answer_is_no_acceptance(paid):
    c = await _sent()
    assert ct.can_accept(c) and not ct.can_accept(c, datetime.now(UTC) + timedelta(days=22))
    await ct.end(c.contract_id)
    with pytest.raises(ct.ContractError, match="no longer open"):
        await ct.accept(c.contract_id, by="Ali")
    assert await so.list_all() == []


async def test_an_acceptance_stands_even_when_the_deliveries_do_not_start(paid, monkeypatch):
    c = await _sent()
    monkeypatch.setattr(so, "create", AsyncMock(side_effect=ValueError("no supplier")))
    done = await ct.accept(c.contract_id, by="Ali")
    assert done.status == "accepted" and "no supplier" in done.problem
    [p] = await ct.problems()
    assert p["contract_id"] == c.contract_id and p["money_usd"] == 50000


async def test_a_start_that_passed_while_waiting_moves_to_the_next_date(paid):
    c = await _sent(start=TODAY, every="week", interval=2)
    await ct._change(c.contract_id, {"start": (TODAY - timedelta(days=3)).isoformat()})
    await ct.accept(c.contract_id, by="Ali")
    [order] = await so.list_all()
    assert order.next_date == TODAY + timedelta(days=11)


async def test_ending_it_ends_the_deliveries(paid):
    c = await _sent()
    await ct.accept(c.contract_id, by="Ali")
    assert (await ct.end(c.contract_id)).status == "ended"
    assert (await so.list_all())[0].status == "ended" and await ct.problems() == []


# -- a delivery -----------------------------------------------------------------------------

async def test_each_delivery_is_offered_at_the_price_of_its_day(paid, monkeypatch):
    offer = AsyncMock(return_value={"offered": True, "new_deal_id": "D-2"})
    monkeypatch.setattr(reorder_agent, "offer_repeat", offer)
    c = await _sent({**NAMED, "start": TODAY})
    await ct.accept(c.contract_id, by="Ali")
    [order] = await so.list_all()
    await ct.add_index_value(c.contract_id, 120, TODAY, by="ops")
    ran = await so.open_next(order.order_id)
    assert ran.problem is None and offer.await_args.kwargs["buyer_price_usd"] == 1100.0
    assert c.contract_id in offer.await_args.kwargs["price_basis"] and "+20.0%" in offer.await_args.kwargs["price_basis"]


async def test_without_a_fresh_index_value_no_offer_goes_out(paid, monkeypatch):
    offer = AsyncMock()
    monkeypatch.setattr(reorder_agent, "offer_repeat", offer)
    c = await _sent({**NAMED, "start": TODAY})
    await ct.accept(c.contract_id, by="Ali")
    [order] = await so.list_all()
    later = TODAY + timedelta(days=60)
    await so._change(order.order_id, {"next_date": later.isoformat()})
    price, why = await ct.price_now(await ct.get(c.contract_id), later)
    assert price is None and "enter it on the agreement" in why
    assert (await ct.problems(later))[0]["why"] == why and await ct.problems(TODAY) == []
    monkeypatch.setattr(ct, "price_now", AsyncMock(return_value=(None, "there is no fresh value")))
    ran = await so.open_next(order.order_id, now=datetime.combine(later, datetime.min.time(), UTC))
    assert "no fresh value" in ran.problem and offer.await_count == 0


async def test_index_values_are_checked(paid):
    c = await _made(NAMED)
    for value, on, why in ((300, TODAY, "far from"), (0, TODAY, "above zero"), (100, TODAY + timedelta(days=1), "future")):
        with pytest.raises(ct.ContractError, match=why):
            await ct.add_index_value(c.contract_id, value, on, by="ops")
    assert len((await ct.add_index_value(c.contract_id, 105, TODAY, by="ops")).index_values) == 2
    await ct.end(c.contract_id)
    with pytest.raises(ct.ContractError, match="takes no"):
        await ct.add_index_value(c.contract_id, 105, TODAY, by="ops")


# -- staff routes ------------------------------------------------------------------------------

@pytest.fixture
def api(paid, monkeypatch):
    from services.deals.router import router
    monkeypatch.setattr("shared.audit_log.staff_relay", AsyncMock())
    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[require_portless] = lambda: STAFF
    app.dependency_overrides[get_current_user] = lambda: STAFF
    return TestClient(app)


def test_staff_make_read_send_and_end_it(api):
    body = {k: v.isoformat() if isinstance(v, date) else v for k, v in NAMED.items()}
    made = api.post("/deals/D-1/agreement", json=body)
    assert made.status_code == 201 and made.json()["status"] == "draft"
    base = f"/deals/agreements/{made.json()['contract_id']}"
    assert api.post("/deals/D-1/agreement", json=body).status_code == 409
    assert api.post("/deals/D-1/agreement", json={**body, "floor_usd": None}).status_code == 422
    doc = api.get(base + "/document")
    assert "FAO Rice Index" in doc.text and "sandbox" in doc.headers["content-security-policy"]
    assert api.post(base + "/index-value", json={"value": 102, "on": TODAY.isoformat()}).json()["price_now_usd"] == 1010.0
    assert api.post(base + "/index-value", json={"value": 900, "on": TODAY.isoformat()}).status_code == 409
    assert api.post(base + "/send").json()["delivered"] is True
    [row] = api.get("/deals/agreements?deal_id=D-1").json()
    assert row["status"] == "sent" and api.get("/deals/agreements?deal_id=D-9").json() == []
    assert api.post(base + "/end").json()["status"] == "withdrawn"
    assert api.get("/deals/agreements/YA-0/document").status_code == 404 and api.post("/deals/agreements/YA-0/end").status_code == 404
