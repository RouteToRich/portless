"""Standing orders: dates, one order per due day, what happens when it cannot be opened."""
from __future__ import annotations

import asyncio
from datetime import UTC, date, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from services.deals.repository import InMemoryFallbackRepository
from services.deals.schemas import DealRecord
from shared.auth.dependencies import get_current_user, require_portless
from shared.domain.models import Party
from shared.orchestration import deal_limits, reorder_agent
from shared.orchestration import standing_orders as so
from tests.factories import make

BY = "ops@portless.test"
NOW = datetime.now(UTC)
TODAY = NOW.date()
LIMITS = {"min_margin_pct": 10, "max_cost_usd": 90000, "reason": "monthly rice"}


def _party(role, name):
    return make(Party, role=role, legal_name=name, email=f"A@{name.lower()}.test")


def _deal(deal_id="D-1", status="PAID", **kw):
    return make(DealRecord, deal_id=deal_id, status=status, hs_code="100630", market="AE", quantity_mt=50.0,
                parties=[_party("buyer", "Gulf"), _party("supplier", "Rice")], **kw)


@pytest.fixture(params=["memory", "mongo"], autouse=True)
def store(request, monkeypatch):
    """Both backends keep the same promises."""
    so.reset_for_tests()
    if request.param == "mongo":
        from mongomock_motor import AsyncMongoMockClient
        col = AsyncMongoMockClient()["t"]["standing_orders"]
        monkeypatch.setattr(so, "_collection", lambda: col)
    yield
    so.reset_for_tests()


@pytest.fixture(autouse=True)
def deals(monkeypatch):
    repo = InMemoryFallbackRepository()
    monkeypatch.setattr("services.deals.repository._repository", repo)
    return repo


@pytest.fixture(autouse=True)
def told(monkeypatch):
    send = AsyncMock()
    monkeypatch.setattr("shared.telegram.send_message", send)
    return send


@pytest.fixture
def offers(monkeypatch, deals):
    """offer_repeat, as far as the deal it opens."""
    calls = []

    async def offer(deal_id, **kw):
        new = f"D-{len(calls) + 2}"
        calls.append((deal_id, kw))
        await deals.save(_deal(new, "MATCHING"))
        await kw["on_opened"](new)
        return {"offered": True, "new_deal_id": new}
    monkeypatch.setattr(reorder_agent, "offer_repeat", offer)
    return calls


async def _order(deals, **kw):
    await deals.save(_deal())
    return await so.create("D-1", so.StandingOrderIn(**{"quantity_mt": 50, "next_date": TODAY, **kw}), by=BY)


@pytest.mark.parametrize("start, every, n, day, want", [
    (date(2027, 1, 31), "month", 1, 31, date(2027, 2, 28)),
    (date(2027, 2, 28), "month", 1, 31, date(2027, 3, 31)),
    (date(2027, 11, 15), "month", 2, 15, date(2028, 1, 15)),
    (date(2027, 12, 15), "month", 12, 15, date(2028, 12, 15)),
    (date(2027, 12, 28), "week", 2, 28, date(2028, 1, 11)),
])
def test_dates(start, every, n, day, want):
    assert so.step(start, every, n, day) == want


async def test_opens_the_due_order_once(deals, offers):
    o = await _order(deals, buyer_price_usd=900, limits=LIMITS)
    assert await so.sweep(NOW) == {"opened": 1, "problems": 0}
    assert await so.sweep(NOW) == {"opened": 0, "problems": 0}
    source, kw = offers[0]
    assert source == "D-1" and (kw["quantity_mt"], kw["buyer_price_usd"], kw["regular"]) == (50, 900, True)
    o = await so.get(o.order_id)
    assert o.next_date > TODAY and o.opened == 1 and o.runs[0].deal_id == "D-2" and o.running_since is None
    new = await deals.get("D-2")
    assert new.standing_order_id == o.order_id
    assert deal_limits.active(new).min_margin_pct == 10 and deal_limits.active(new).set_by == BY


async def test_two_servers_open_one_order(deals, offers, monkeypatch):
    o = await _order(deals)
    seen = await so.get(o.order_id)
    monkeypatch.setattr(so, "get", AsyncMock(return_value=seen))  # both read it before either acted
    first, second = await so.open_next(o.order_id), await so.open_next(o.order_id)
    assert first.deal_id == "D-2" and second is None and len(offers) == 1


async def test_not_yet_paused_or_ended(deals, offers):
    o = await _order(deals, next_date=TODAY + timedelta(days=3))
    assert (await so.sweep(NOW))["opened"] == 0
    await so.set_status(o.order_id, "paused")
    assert (await so.sweep(NOW + timedelta(days=5)))["opened"] == 0
    await so.set_status(o.order_id, "ended")
    with pytest.raises(so.StandingOrderError):
        await so.set_status(o.order_id, "active")


async def test_months_missed_while_paused_are_not_caught_up(deals, offers):
    o = await _order(deals)
    await so._change(o.order_id, {"next_date": (TODAY - timedelta(days=100)).isoformat(), "status": "paused"})
    assert (await so.set_status(o.order_id, "active")).next_date > TODAY


async def test_waits_for_the_answer_to_the_order_before(deals, offers, told):
    o = await _order(deals, every="week")
    await so.sweep(NOW)
    run = await so.open_next(o.order_id, now=NOW + timedelta(days=7))
    assert "has not answered the order before (D-2)" in run.problem and len(offers) == 1
    assert "not answered" in told.call_args.args[0]


async def test_the_newest_finished_order_is_the_model(deals, offers):
    o = await _order(deals, every="week")
    await so.sweep(NOW)
    await deals.save(_deal("D-2", "PAID"))
    await so.open_next(o.order_id, now=NOW + timedelta(days=7))
    assert [c[0] for c in offers] == ["D-1", "D-2"]


async def test_ends_after_the_last_order(deals, offers):
    o = await _order(deals, max_orders=1)
    await so.sweep(NOW)
    assert (await so.get(o.order_id)).status == "ended"


async def test_ends_on_its_date(deals, offers):
    o = await _order(deals, end_date=TODAY + timedelta(days=5))
    await so.sweep(NOW)
    assert (await so.get(o.order_id)).status == "ended" and len(offers) == 1


async def test_a_problem_is_kept_and_told(deals, told, monkeypatch):
    monkeypatch.setattr(reorder_agent, "offer_repeat", AsyncMock(return_value={"offered": False, "reason": "no price"}))
    o = await _order(deals)
    assert await so.sweep(NOW) == {"opened": 0, "problems": 1}
    assert (await so.get(o.order_id)).runs[0].problem == "No offer sent: no price."
    monkeypatch.setattr(reorder_agent, "offer_repeat", AsyncMock(side_effect=RuntimeError("down")))
    assert "Failed: down" in (await so.open_next(o.order_id)).problem and told.call_count == 2


async def test_cut_off_half_way_is_reported_once(deals, told, monkeypatch):
    monkeypatch.setattr(reorder_agent, "offer_repeat", AsyncMock(side_effect=asyncio.CancelledError))
    o = await _order(deals)
    with pytest.raises(asyncio.CancelledError):  # the server stops in the middle
        await so.open_next(o.order_id, now=NOW)
    assert await so.sweep(NOW) == {"opened": 0, "problems": 0}  # still being opened
    assert (await so.sweep(NOW + timedelta(hours=2)))["problems"] == 1
    assert (await so.sweep(NOW + timedelta(hours=2)))["problems"] == 0
    assert "server stopped" in (await so.get(o.order_id)).runs[0].problem and told.call_count == 1


@pytest.mark.parametrize("deal, body, words", [
    ({"status": "CLEARED"}, {}, "completed"),
    ({}, {"next_date": TODAY - timedelta(days=1)}, "in the past"),
    ({}, {"end_date": TODAY - timedelta(days=1)}, "end date"),
    ({}, {"limits": {**LIMITS, "min_margin_pct": 2}}, "floor"),
])
async def test_refused(deals, deal, body, words):
    await deals.save(_deal(**deal))
    with pytest.raises(so.StandingOrderError, match=words):
        await so.create("D-1", so.StandingOrderIn(**{"quantity_mt": 5, "next_date": TODAY, **body}), by=BY)


async def test_one_per_buyer_and_product(deals):
    await _order(deals)
    with pytest.raises(so.StandingOrderError, match="already has"):
        await _order(deals)
    assert await so.covers("a@gulf.test", "10063020") and not await so.covers("a@gulf.test", "090422")


# -- the offer itself ----------------------------------------------------------

@pytest.fixture
def repeat(monkeypatch, deals):
    gate = AsyncMock(return_value="APR-1")
    monkeypatch.setattr(reorder_agent, "_prices", AsyncMock(
        return_value={"buyer": 900.0, "supplier_then": 600.0, "supplier_now": 600.0}))

    async def reorder(deal_id, **kw):
        await deals.save(_deal("D-9", "MATCHING"))
        return await deals.get("D-9")
    monkeypatch.setattr("shared.orchestration.reorders.reorder", reorder)
    monkeypatch.setattr("shared.orchestration.matchmaking._create_gate", gate)
    monkeypatch.setattr("services.trade_min.relationships.blocked_contacts", AsyncMock(return_value=set()))
    return gate


async def test_the_agreed_price_is_offered_as_it_is(deals, repeat):
    await deals.save(_deal())
    opened = AsyncMock()
    out = await reorder_agent.offer_repeat("D-1", quantity_mt=40, buyer_price_usd=905, regular=True, on_opened=opened)
    assert out["offered"] and opened.call_args.args == ("D-9",)
    p = repeat.call_args.kwargs["payload"]
    assert p["price_low_usd_per_mt"] == p["price_high_usd_per_mt"] == 905 and p["quantity_mt"] == 40
    assert "Your regular order of" in p["body"] and "USD 905 per MT" in p["body"] and "indicative" not in p["body"]
    assert p["supplier_price_usd_per_mt"] == 600.0


async def test_no_order_at_a_price_that_loses_the_margin(deals, repeat):
    await deals.save(_deal())
    out = await reorder_agent.offer_repeat("D-1", buyer_price_usd=610, regular=True)
    assert not out["offered"] and "no longer covers" in out["reason"] and await deals.get("D-9") is None


async def test_nobody_who_declined_is_written_to(deals, repeat, monkeypatch):
    await deals.save(_deal())
    monkeypatch.setattr("services.trade_min.relationships.blocked_contacts", AsyncMock(return_value={"gulf.test"}))
    assert "declined" in (await reorder_agent.offer_repeat("D-1"))["reason"]


async def test_the_reorder_agent_leaves_standing_buyers_alone(deals, monkeypatch):
    monkeypatch.setenv("REORDER_AGENT_ENABLED", "true")
    await _order(deals)
    monkeypatch.setattr("shared.orchestration.reorders.due", AsyncMock(return_value=[{"deal_id": "D-1"}]))
    offer = AsyncMock(return_value={"offered": True})
    monkeypatch.setattr(reorder_agent, "offer_repeat", offer)
    assert (await reorder_agent.sweep(NOW))["offered"] == 0 and not offer.called


# -- over HTTP -----------------------------------------------------------------

async def test_over_http(deals, offers, monkeypatch):
    from services.deals.router import router
    monkeypatch.setattr("shared.audit_log.staff_relay", AsyncMock())
    app = FastAPI()
    app.include_router(router)
    user = SimpleNamespace(user_id="u", email=BY, name="Ops", org_id=None, is_portless=True)
    app.dependency_overrides[require_portless] = app.dependency_overrides[get_current_user] = lambda: user
    api = TestClient(app)
    await deals.save(_deal())
    body = {"quantity_mt": 50, "next_date": (TODAY + timedelta(days=5)).isoformat()}
    made = api.post("/deals/D-1/standing-order", json=body)
    assert made.status_code == 201
    oid = made.json()["order_id"]
    assert api.post("/deals/D-1/standing-order", json=body).status_code == 409
    assert [r["order_id"] for r in api.get("/deals/standing-orders").json()] == [oid]
    assert api.post(f"/deals/standing-orders/{oid}/pause").json()["status"] == "paused"
    assert api.post(f"/deals/standing-orders/{oid}/open-now").status_code == 409
    assert api.post(f"/deals/standing-orders/{oid}/resume").json()["status"] == "active"
    assert api.post(f"/deals/standing-orders/{oid}/open-now").json()["runs"][0]["deal_id"] == "D-2"
    assert api.post("/deals/standing-orders/SO-NONE/pause").status_code == 404
    assert api.post(f"/deals/standing-orders/{oid}/delete").status_code == 422
    monkeypatch.setenv("AUTH_MONEY_APPROVER_EMAILS", "cfo@portless.test")
    paying = {**body, "limits": {**LIMITS, "max_payment_usd": 5000}}
    assert api.post("/deals/D-1/standing-order", json=paying).status_code == 403
