"""What fails between PortLess and its partners is counted once for all copies of the app, and told (C35)."""
from __future__ import annotations

from datetime import UTC, datetime, timedelta

import httpx
import pytest
from mongomock_motor import AsyncMongoMockClient

from shared import failure_monitor, heartbeat, leader_lock, partner_errors as pe
from shared.background import drain

NOW = datetime(2027, 1, 1, 12, 30, tzinfo=UTC)


@pytest.fixture(autouse=True)
def _reset(monkeypatch):
    monkeypatch.setenv("LLM_GATEWAY_URL", "https://gateway.test")
    failure_monitor.reset_for_tests()
    yield
    failure_monitor.reset_for_tests()


@pytest.fixture
def db(monkeypatch):
    col = AsyncMongoMockClient()["portless"]["partner_calls"]
    monkeypatch.setattr(pe, "_collection", lambda: col)
    return col


def _many(kind, name, failed, ok=0, at=NOW, error="HTTP 503"):
    for _ in range(failed):
        pe.record(kind, name, "failed", error, at=at)
    for _ in range(ok):
        pe.record(kind, name, "ok", at=at - timedelta(minutes=5))


@pytest.mark.parametrize("host,name", [
    ("service.tazapay.com", "Tazapay"), ("api.maersk.com", "Maersk"), ("notmaersk.com", "notmaersk.com"),
    ("gateway.test", "RouteToRich gateway"), ("www.example.org", "example.org")])
def test_partner_names(host, name):
    assert pe.partner_of(host)[0] == name


@pytest.mark.parametrize("status,name,outcome", [
    (200, "Maersk", "ok"), (302, "Maersk", "ok"), (404, "Maersk", "rejected"), (422, "Tazapay", "rejected"), (401, "Maersk", "failed"),
    (429, "Apify", "failed"), (503, "QIMA", "failed"), (401, "RouteToRich gateway", "rejected")])
def test_what_counts_as_a_failure(status, name, outcome):
    assert pe._outcome(status, name)[0] == outcome


async def test_every_real_network_call_is_counted_and_no_test_double(monkeypatch):
    answers = {"api.maersk.com": 503, "api.apify.com": 200}

    async def network(self, request):
        if request.url.host == "api.qima.com":
            raise httpx.ConnectTimeout("no answer from https://api.qima.com/?key=secret")
        return httpx.Response(answers.get(request.url.host, 200), request=request)
    pe.uninstall()
    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", network)
    pe.install()
    pe.install()  # a second start never counts twice
    async with httpx.AsyncClient() as c:
        await c.get("https://api.maersk.com/x?key=secret")
        await c.get("https://api.apify.com/y")
        await c.get("http://127.0.0.1:8081/health")
        with pytest.raises(httpx.ConnectTimeout):
            await c.get("https://api.qima.com/z")
    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda r: httpx.Response(500))) as c:
        await c.get("https://api.payoneer.com/")
    rows = {p["name"]: p for p in (await pe.report())["partners"]}
    assert set(rows) == {"Maersk", "Apify", "QIMA"}
    assert rows["Maersk"]["last_error"] == "HTTP 503" and rows["QIMA"]["last_error"] == "ConnectTimeout"
    assert "secret" not in str(rows) and rows["Apify"]["failing_now"] is False and rows["Maersk"]["failing_now"] is True
    pe.uninstall()
    assert httpx.AsyncHTTPTransport.handle_async_request is network
    pe.uninstall()


async def test_an_answer_that_says_no_is_not_a_failure():
    pe.record("http", "Apify", "failed", "HTTP 503", at=NOW - timedelta(hours=1))
    pe.record("http", "Apify", "rejected", "HTTP 404", at=NOW)
    pe.record("http", "Maersk", "rejected", "HTTP 422", at=NOW)
    rows = {p["name"]: p for p in (await pe.report(now=NOW))["partners"]}
    assert rows["Apify"]["failing_now"] is False and rows["Apify"]["last_error"] == "HTTP 503"
    assert rows["Maersk"]["failing_now"] is False and rows["Maersk"]["last_error"] == "HTTP 422"
    assert rows["Maersk"]["last_24h"] == {"calls": 1, "failed": 0, "rejected": 1, "failed_pct": 0.0}


async def test_two_copies_of_the_app_add_up_in_the_database(db):
    _many("http", "Maersk", 2, 1)
    await drain(5)
    pe.reset_for_tests()  # another copy: an empty memory
    _many("http", "Maersk", 1)
    _many("http", "Maersk", 4, 0, at=NOW - timedelta(days=2))
    (p,) = (await pe.report(now=NOW))["partners"]
    assert p["last_24h"] == {"calls": 4, "failed": 3, "rejected": 0, "failed_pct": 75.0}
    assert [d["failed"] for d in p["days"]] == [0, 0, 0, 0, 4, 0, 3]
    await pe.tidy(NOW + timedelta(days=29))
    assert await db.count_documents({}) == 1


async def test_a_database_that_is_away_never_hurts_the_work(monkeypatch):
    class Down:
        async def update_one(self, *a, **k):
            raise RuntimeError("away")
    monkeypatch.setattr(pe, "_collection", lambda: Down())
    _many("http", "Maersk", 1)
    await drain(5)
    monkeypatch.setattr(pe, "_collection", lambda: 1 / 0)
    pe.record("http", "Maersk", "failed")


def test_counted_outside_the_app_without_a_loop(db):
    _many("http", "Maersk", 1)
    assert pe._pending and not pe._flushing


async def test_a_needed_partner_that_fails_is_told_once_a_day(db, monkeypatch):
    locks = AsyncMongoMockClient()["portless"]["locks"]
    monkeypatch.setattr(leader_lock, "_collection", lambda: locks)
    at, sent = datetime.now(UTC), []

    async def send(m):
        sent.append(m)
    _many("http", "Maersk", 3, 1, at=at)
    _many("http", "example.org", 9, at=at)                  # nobody waits for it
    _many("http", "QIMA", 2, at=at)                         # too few to tell
    _many("http", "Apify", 3, 9, at=at)                     # most calls work
    _many("mail", "Sending e-mail", 3, at=at, error="sign-in refused")
    _many("mail", "Reading the mailbox", 9, at=at)          # the mailbox watcher tells this one
    _many("llm", "buyer_agent", 5, 1, at=at)
    _many("webhook", "Tazapay", 5, at=at)
    await failure_monitor.check_and_alert(send=send, business=[])
    assert [m.split(" — ")[0] for m in sent] == ["PARTNER FAILING: Maersk", "LLM CALLS FAILING: buyer_agent",
                                                 "PARTNER FAILING: Sending e-mail", "WEBHOOKS REFUSED: Tazapay"]
    assert "3 of 4 calls failed in the last two hours (HTTP 503)" in sent[0]
    failure_monitor._last_alert.clear()                     # the next check runs in another copy
    await failure_monitor.check_and_alert(send=send, business=[])
    assert len(sent) == 4


async def test_unreadable_counts_do_not_stop_the_other_alerts(monkeypatch):
    async def down(*a, **k):
        raise RuntimeError("away")
    monkeypatch.setattr(pe, "alerts", down)
    assert await failure_monitor.check_and_alert(business=["EXCEPTIONS PILING UP: 12"]) == ["EXCEPTIONS PILING UP: 12"]


async def test_the_llm_client_and_webhooks_feed_it():
    failure_monitor.record("llm", "buyer_agent", False)
    failure_monitor.record("webhook", "Tazapay", True)
    rows = {p["name"]: p for p in (await pe.report())["partners"]}
    assert rows["buyer_agent"]["last_error"] == "no usable answer" and rows["Tazapay"]["last_24h"]["failed"] == 0


async def test_mail_is_counted_both_ways(monkeypatch):
    from services.email_gateway.imap_poller import ImapPoller
    poller = ImapPoller.__new__(ImapPoller)
    poller._party_hint, poller._label = None, "t"

    async def refused():
        raise RuntimeError("no sign-in")
        yield
    monkeypatch.setattr(poller, "_fetch_new", refused)
    with pytest.raises(RuntimeError):
        await poller.poll_once()

    async def empty():
        return
        yield
    monkeypatch.setattr(poller, "_fetch_new", empty)
    assert await poller.poll_once() == 0
    (p,) = (await pe.report())["partners"]
    assert (p["name"], p["last_24h"]["calls"], p["last_24h"]["failed"]) == ("Reading the mailbox", 2, 1)


def test_bad_setting_keeps_the_default(monkeypatch):
    monkeypatch.setenv("PARTNER_FAILURES_ALERT", "three")
    assert pe._num("PARTNER_FAILURES_ALERT", 3) == 3.0
    heartbeat.reset_for_tests()
