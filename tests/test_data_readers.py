"""Readers checked live on 2027-01-01 (C30): customs-broker notices, sample couriers, a run that outlives the server."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

import httpx
import mongomock_motor
import pytest

from shared.connectors import apify, apify_usage, tracking_lines
from shared.connectors.apify_more import ApifyCourierTrackingConnector, ApifyCustomsBrokersConnector
from shared.orchestration import cha, daily_list, samples

NOW = datetime(2027, 1, 1, 12, tzinfo=timezone.utc)
# As the actor answered on 2027-01-01 (a published suspension order).
STOPPED = {"firmName": "Broker One Pvt. Ltd.", "licenceNumber": "11/1708", "status": "suspended", "statusSince": "2026-09-16",
           "hireVerdict": "avoid", "lastNoticeNo": "11/2026-27", "lastNoticeUrl": "https://customs.example/Order_No_11.pdf"}
AGENT = {"firm": "Broker One", "licence_no": "CB 11/1708", "licence_valid_until": "2030-01-01", "ports": ["Nhava Sheva"],
         "email": "desk@broker.test"}


@pytest.fixture
def desk(monkeypatch):
    """The agents in a database, the notices of customs, and what was sent to Telegram."""
    db = mongomock_motor.AsyncMongoMockClient()["t"]
    monkeypatch.setattr(cha, "_collection", lambda name="cha_agents": db[name])
    cha._memory.clear()
    w = NS(rows=[STOPPED], asked=[], told=AsyncMock(), stub=None)

    class Reader(ApifyCustomsBrokersConnector):
        configured = True

        async def run(self, actor_input, *, max_items=None):
            w.asked.append(actor_input)
            self.last_run = {"status": w.stub or "SUCCEEDED"}
            return [] if w.stub else w.rows

    monkeypatch.setattr("shared.connectors.registry.get_connector", lambda name: Reader())
    monkeypatch.setattr("shared.telegram.send_message", w.told)
    yield w
    cha._memory.clear()


async def test_a_suspended_agent_gets_no_order(desk):
    agent = await cha.put_agent(AGENT, by="ops")
    assert (await cha.choose("Nhava Sheva"))["firm"] == "Broker One"
    assert await cha.check_notices(NOW) == {"checked": 1, "stopped": ["Broker One"]}
    assert desk.asked[0]["licenceNumbers"] == ["CB 11/1708"] and desk.asked[0]["commissionerates"] == ["mumbai"]
    assert "suspended since 2026-09-16" in desk.told.await_args.args[0]
    assert await cha.choose("Nhava Sheva") is None
    assert (await cha.overview())[0]["licence"]["state"] == "stopped"
    items = await daily_list._registrations(None, NOW)
    assert any("suspended" in i.why and "another agent" in i.suggestion for i in items)
    # Changing the phone number does not lift it; another licence number does.
    await cha.put_agent({**AGENT, "agent_id": agent["agent_id"], "phone": "1"}, by="ops")
    assert await cha.choose("Nhava Sheva") is None
    await cha.put_agent({**AGENT, "agent_id": agent["agent_id"], "licence_no": "11/99"}, by="ops")
    assert await cha.choose("Nhava Sheva") is not None


async def test_a_restored_licence_counts_again_and_silence_changes_nothing(desk):
    await cha.put_agent(AGENT, by="ops")
    await cha.check_notices(NOW)
    assert await cha.check_notices(NOW + timedelta(days=1)) is None      # once a week
    desk.rows = []
    assert (await cha.check_notices(NOW + timedelta(days=8)))["stopped"] == []
    assert await cha.choose("Nhava Sheva") is None and desk.told.await_count == 1
    desk.rows = [{**STOPPED, "status": "restored", "hireVerdict": "ok_to_engage"}]
    await cha.check_notices(NOW + timedelta(days=16))
    assert await cha.choose("Nhava Sheva") is not None


async def test_no_answer_is_not_a_clean_answer(desk):
    await cha.put_agent(AGENT, by="ops")
    desk.stub = "BUDGET_REFUSED"
    assert await cha.check_notices(NOW) == {"stub": True}
    assert not (await cha.agents())[0].get("notice_checked_at")


async def test_an_office_that_is_not_read_is_not_asked(desk):
    await cha.put_agent({**AGENT, "ports": ["Mundra"]}, by="ops")
    assert await cha.check_notices(NOW) is None and desk.asked == []


# ── sample couriers ──

def test_a_courier_needs_its_own_key(monkeypatch):
    for k in ("DHL_API_KEY", "FEDEX_API_KEY", "FEDEX_API_SECRET"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("APIFY_TOKEN", "t")
    assert not ApifyCourierTrackingConnector().configured
    assert "DHL_API_KEY" in tracking_lines.courier_to_do("dhl") and "ask the buyer" in tracking_lines.courier_to_do("india_post")
    monkeypatch.setenv("FEDEX_API_KEY", "a")
    monkeypatch.setenv("FEDEX_API_SECRET", "b")
    assert ApifyCourierTrackingConnector().configured and tracking_lines.courier_key_lines() == "fedex: a:b"


async def test_only_a_readable_parcel_starts_a_run(monkeypatch):
    monkeypatch.setenv("APIFY_TOKEN", "t")
    monkeypatch.setenv("DHL_API_KEY", "k")
    c = ApifyCourierTrackingConnector()
    c.run = AsyncMock(return_value=[{"trackingNumber": "77", "status": "in_transit"}])
    out = await c.quote({"parcels": [{"awb": "77", "courier": "dhl"}, {"awb": "9", "courier": "bluedart"}]})
    sent = c.run.await_args.args[0]
    assert sent["trackingNumbers"] == ["77, dhl"] and sent["carrierApiKeys"] == "dhl: k" and out["parcels"][0]["delivered"] is False


async def test_the_sample_says_what_to_do_and_is_asked_for_twice_a_day(monkeypatch):
    deal = NS(deal_id="D", samples=[{"sample_id": "S1", "status": "shipped", "awb": "1", "courier": "dhl"}])

    async def save(_id, rows):
        deal.samples = rows
    monkeypatch.setattr(samples, "_deal", AsyncMock(return_value=deal))
    monkeypatch.setattr(samples, "_save", save)
    quote = AsyncMock(return_value={"parcels": []})
    monkeypatch.setattr("shared.connectors.registry.get_connector", lambda name: NS(quote=quote))
    monkeypatch.delenv("DHL_API_KEY", raising=False)
    await samples.poll_couriers([deal])
    assert "DHL_API_KEY" in deal.samples[0]["tracking_note"] and quote.await_count == 0
    monkeypatch.setenv("DHL_API_KEY", "k")
    await samples.poll_couriers([deal])
    await samples.poll_couriers([deal])
    assert deal.samples[0]["tracking_note"] is None and quote.await_count == 1


# ── a run that outlives this server process ──

async def test_a_cut_off_run_is_picked_up_and_not_paid_twice(monkeypatch):
    db = mongomock_motor.AsyncMongoMockClient()["t"]
    monkeypatch.setattr(apify_usage, "_cache_collection", lambda: db["c"])
    started, state = [], {"status": "RUNNING"}

    def answer(request):
        if request.method == "POST":
            started.append(str(request.url))
            return httpx.Response(201, json={"data": {"id": "R1", "status": "READY"}})
        if "/datasets/" in request.url.path:
            return httpx.Response(200, json=[{"n": 1}])
        if state["status"] == "CUT":
            raise httpx.ReadError("the host stopped")
        return httpx.Response(200, json={"data": {"id": "R1", "status": state["status"], "defaultDatasetId": "d"}})

    real = httpx.AsyncClient
    monkeypatch.setattr(apify.httpx, "AsyncClient", lambda **kw: real(transport=httpx.MockTransport(answer), **kw))
    monkeypatch.setenv("APIFY_TOKEN", "t")
    state["status"] = "CUT"
    with pytest.raises(httpx.ReadError):
        await ApifyCustomsBrokersConnector().run({"q": 1})
    state["status"] = "SUCCEEDED"
    assert await ApifyCustomsBrokersConnector().run({"q": 1}) == [{"n": 1}] and len(started) == 1
    await ApifyCustomsBrokersConnector().run({"q": 2})
    assert len(started) == 2 and await db["c"].count_documents({"run_id": "R1"}) == 0


async def test_a_run_that_is_gone_is_started_again_and_a_broken_store_costs_nothing(monkeypatch):
    db = mongomock_motor.AsyncMongoMockClient()["t"]
    monkeypatch.setattr(apify_usage, "_cache_collection", lambda: db["c"])
    await apify_usage.note_open_run("k", "R9")
    assert await apify_usage.open_run("k") == "R9"
    real = httpx.AsyncClient
    monkeypatch.setattr(apify.httpx, "AsyncClient", lambda **kw: real(transport=httpx.MockTransport(
        lambda r: httpx.Response(404, json={})), **kw))
    monkeypatch.setenv("APIFY_TOKEN", "t")
    monkeypatch.setattr(apify_usage, "cache_key", lambda *a: "k")
    with pytest.raises(apify.ApifyError):
        await ApifyCustomsBrokersConnector().run({})
    assert await apify_usage.open_run("k") is None

    class Broken:
        async def delete_one(self, *_):
            raise RuntimeError("down")
    monkeypatch.setattr(apify_usage, "_cache_collection", Broken)
    await apify_usage.note_open_run("k", None)
    monkeypatch.setattr(apify_usage, "_cache_collection", lambda: None)
    await apify_usage.note_open_run("k", "R1")
    assert not apify_usage.keeps_open_runs()
