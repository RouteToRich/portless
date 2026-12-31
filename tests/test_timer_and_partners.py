"""One address for an outside timer, what the GitHub checks may read, approval updates on a host that
cannot hold a stream open, and the lists of customs agents and forwarders."""
from __future__ import annotations

from datetime import date, timedelta
from unittest.mock import AsyncMock

import httpx
import pytest
from httpx import ASGITransport, AsyncClient
from mongomock_motor import AsyncMongoMockClient

from shared.auth import scheduler_token
from shared.auth.identity import IdentityError
from shared.orchestration import cha, daily_list, freight_procurement, timer
from tests.test_scheduled_scan import KEY, _token

BASE = scheduler_token.DEFAULT_WORKFLOWS.split(",")[0].replace("scheduled-scans", "{}")
SECRET = "s" * 32


# ── the timer ───────────────────────────────────────────────────────────────

async def test_the_timer_starts_both_jobs_and_does_not_wait(monkeypatch):
    monkeypatch.setenv("PORTLESS_PUBLIC_BASE_URL", "https://own.invalid/")
    seen = []

    def answer(request):
        seen.append((str(request.url), request.headers["authorization"]))
        if "watchers" in request.url.path:
            raise httpx.ReadTimeout("still at work")
        return httpx.Response(200, json={"done": True})
    out = await timer.start("host.invalid", "KEY", transport=httpx.MockTransport(answer))
    assert out["ok"] and out["done"] and out["jobs"] == {"/scheduled/watchers": "started", "/trade-min/scheduled/run": "done"}
    assert sorted(seen) == [("https://own.invalid/scheduled/watchers", "Bearer KEY"), ("https://own.invalid/trade-min/scheduled/run", "Bearer KEY")]


async def test_a_job_that_did_not_start_is_said():
    def answer(request):
        if "watchers" in request.url.path:
            raise httpx.ConnectError("x")
        return httpx.Response(401)
    out = await timer.start("host.invalid", "KEY", transport=httpx.MockTransport(answer))
    assert not out["ok"] and out["jobs"] == {"/scheduled/watchers": "not started: ConnectError", "/trade-min/scheduled/run": "refused (401)"}


def test_the_key_is_sent_to_our_own_address(monkeypatch):
    monkeypatch.delenv("PORTLESS_PUBLIC_BASE_URL", raising=False)
    monkeypatch.delenv("VERCEL_PROJECT_PRODUCTION_URL", raising=False)
    assert timer.own_address("host.invalid") == "https://host.invalid"
    monkeypatch.setenv("VERCEL_PROJECT_PRODUCTION_URL", "prod.invalid")
    assert timer.own_address("host.invalid") == "https://prod.invalid"


@pytest.fixture
async def web(monkeypatch):
    from app import app
    monkeypatch.setattr("shared.auth.middleware.resolve_user", AsyncMock(side_effect=IdentityError(401, "no")))
    monkeypatch.setattr(scheduler_token, "_signing_key", lambda token: KEY.public_key())
    async with AsyncClient(transport=ASGITransport(app=app, raise_app_exceptions=False), base_url="http://t") as c:
        yield c


async def test_the_timer_address(web, monkeypatch):
    monkeypatch.setenv("SCHEDULER_SECRET", SECRET)
    key = {"Authorization": f"Bearer {SECRET}"}
    assert (await web.post("/scheduled/timer")).status_code == 401
    assert "own loops" in (await web.post("/scheduled/timer", headers=key)).json()["detail"]
    monkeypatch.setattr("shared.hosting.serverless", lambda: True)
    start = AsyncMock(return_value={"ok": True, "jobs": {}})
    monkeypatch.setattr(timer, "start", start)
    assert (await web.post("/scheduled/timer", headers=key)).status_code == 200
    assert start.await_args.args == ("t", SECRET)
    start.return_value = {"ok": False, "jobs": {}}
    assert (await web.post("/scheduled/timer", headers=key)).status_code == 502


async def test_health_names_the_running_commit(web, monkeypatch):
    monkeypatch.delenv("VERCEL_GIT_COMMIT_SHA", raising=False)
    assert "commit" not in (await web.get("/health")).json()
    monkeypatch.setenv("VERCEL_GIT_COMMIT_SHA", "abc")
    assert (await web.get("/health")).json()["commit"] == "abc"


# ── the checks ──────────────────────────────────────────────────────────────

@pytest.mark.parametrize("file,event,status", [
    ("uptime", "schedule", 200), ("post-deploy-smoke", "push", 200), ("nightly-automation", "workflow_dispatch", 200),
    ("ci", "push", 401), ("uptime", "pull_request", 401), ("watchers", "schedule", 401)])
async def test_only_our_check_workflows_read_the_health_pages(web, file, event, status):
    head = {"Authorization": f"Bearer {_token(workflow_ref=BASE.format(file), event_name=event)}"}
    assert (await web.get("/health/watchers", headers=head)).status_code == status


async def test_a_check_only_reads_and_only_its_list(web):
    head = {"Authorization": f"Bearer {_token(workflow_ref=BASE.format('uptime'))}"}
    for method, path in (("POST", "/deals"), ("GET", "/deals/D1"), ("GET", "/hitl-approval/audit"), ("POST", "/scheduled/timer")):
        assert (await web.request(method, path, headers=head)).status_code == 401, path


def test_the_checks_may_read_what_they_look_at():
    from tests.test_ops_scripts import _load
    paths = {p.split("?")[0] for p in _load("perf_budget").BUDGETS_MS} - {"/health"}
    smoke = _load("smoke_check")
    text = open(smoke.__file__, encoding="utf8").read()
    assert paths <= scheduler_token.CHECK_PATHS
    assert all(p in scheduler_token.CHECK_PATHS for p in ("/health/readiness", "/health/watchers")) and "/health/readiness" in text


# ── approval updates ────────────────────────────────────────────────────────

async def test_a_serverless_host_tells_the_console_to_ask(monkeypatch):
    from services.hitl_approval.router import api_sse_stream
    monkeypatch.setattr("shared.hosting.serverless", lambda: True)
    answer = await api_sse_stream(None)
    assert [part async for part in answer.body_iterator] == ["event: poll\ndata: 10\n\n"]


# ── customs agents and forwarders ───────────────────────────────────────────

AGENT = {"firm": "Nhava Brokers", "licence_no": "R-1", "licence_valid_until": "2099-01-01", "ports": ["Nhava Sheva"], "email": "d@cha.invalid"}
FORWARDER = {"name": "Alpha", "email": "r@alpha.invalid", "lanes": ["ae"]}


@pytest.fixture(autouse=True)
def _lists():
    cha.reset_for_tests()
    freight_procurement.reset_for_tests()
    yield
    cha.reset_for_tests()
    freight_procurement.reset_for_tests()


@pytest.fixture
def store(monkeypatch):
    db = AsyncMongoMockClient().db
    monkeypatch.setattr(cha, "_collection", lambda name="cha_agents": db[name])
    monkeypatch.setattr(freight_procurement, "_collection", lambda: db.freight_forwarders)
    return db


async def test_one_removed_elsewhere_is_gone_here_too(store):
    a = await cha.put_agent(AGENT, by="o")
    f = await freight_procurement.put_forwarder(FORWARDER, by="o")
    await store.cha_agents.delete_one({"agent_id": a["agent_id"]})
    await store.freight_forwarders.delete_one({"forwarder_id": f["forwarder_id"]})
    assert await cha.agents() == [] and await freight_procurement.forwarders() == []


async def test_removing_takes_the_papers_note_along(store):
    a = await cha.put_agent(AGENT, by="o")
    await cha.record_kyc(a["agent_id"], sent_on="2026-12-01", authorisation_ref="A1", by="o")
    assert (await cha.overview())[0]["kyc"]["authorisation_ref"] == "A1"
    await cha.remove_agent(a["agent_id"])
    assert await store.cha_kyc.count_documents({}) == 0 and await cha.choose("Nhava Sheva") is None
    for gone in (cha.remove_agent(a["agent_id"]), freight_procurement.remove_forwarder("FWD-0")):
        with pytest.raises(LookupError):
            await gone


async def test_the_same_one_is_not_added_twice_but_can_be_changed():
    a = await cha.put_agent(AGENT, by="o")
    f = await freight_procurement.put_forwarder(FORWARDER, by="o")
    with pytest.raises(ValueError, match="already on the list"):
        await cha.put_agent(AGENT | {"licence_no": "r-1"}, by="o")
    with pytest.raises(ValueError, match="already on the list"):
        await freight_procurement.put_forwarder(FORWARDER, by="o")
    await cha.put_agent(AGENT | {"agent_id": a["agent_id"], "ports": ["Mundra"]}, by="o")
    await freight_procurement.put_forwarder(FORWARDER | {"forwarder_id": f["forwarder_id"], "lanes": ["ALL"]}, by="o")
    assert (await cha.agents())[0]["ports"] == ["MUNDRA"] and (await freight_procurement.forwarders("DE"))[0]["name"] == "Alpha"
    with pytest.raises(ValueError, match="two-letter"):
        await freight_procurement.put_forwarder({"name": "B", "email": "b@b.invalid", "lanes": ["Germany"]}, by="o")


async def test_a_port_is_known_by_its_name_or_its_code():
    await cha.put_agent(AGENT, by="o")
    assert await cha.choose("INNSA1") is not None and await cha.choose("INNSA") is not None
    assert await cha.choose("INMUN1") is None and await cha.choose("") is None


async def test_licences_that_end_are_on_todays_list():
    today = daily_list.datetime.now(daily_list.timezone.utc).date()  # the list counts in UTC
    for n, until in enumerate((today - timedelta(days=1), today + timedelta(days=10), today + timedelta(days=400), None)):
        await cha.put_agent(AGENT | {"firm": f"F{n}", "licence_no": str(n), "licence_valid_until": until and until.isoformat()}, by="o")
    items = {i.title: i for i in await daily_list._registrations(None, daily_list.datetime.now(daily_list.timezone.utc)) if i.path == "/partners"}
    assert set(items) == {"Customs agent F0", "Customs agent F1", "Customs agent F3"}
    assert "lapsed" in items["Customs agent F0"].why and "no end date" in items["Customs agent F3"].why


@pytest.fixture
def staff(monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from services.deals.router import router
    from shared.auth.dependencies import AuthUser, require_portless
    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[require_portless] = lambda: AuthUser(user_id="u", email="ops@portless.invalid", is_portless=True)
    noted = []

    async def note(user, action, subject, **detail):
        noted.append(action)
    monkeypatch.setattr("shared.audit_log.staff_relay", note)
    return TestClient(app), noted


def test_the_page_adds_changes_and_removes(staff):
    api, noted = staff
    a = api.put("/deals/cha/agents", json=AGENT).json()
    f = api.put("/deals/freight/forwarders", json=FORWARDER).json()
    row = api.get("/deals/cha/agents").json()["agents"][0]
    assert row["licence"]["state"] == "ok" and row["kyc"]["sent"] is False
    assert api.delete(f"/deals/cha/agents/{a['agent_id']}").json() == {"removed": a["agent_id"]}
    assert api.delete(f"/deals/freight/forwarders/{f['forwarder_id']}").status_code == 200
    assert api.delete("/deals/cha/agents/X").status_code == 404 and api.delete("/deals/freight/forwarders/X").status_code == 404
    assert api.get("/deals/cha/agents").json()["agents"] == [] and api.get("/deals/freight/forwarders").json()["forwarders"] == []
    assert noted == ["customs.agent_saved", "freight.forwarder_saved", "customs.agent_removed", "freight.forwarder_removed"]


def test_a_change_that_was_not_stored_is_said(staff, monkeypatch):
    api, noted = staff
    a = api.put("/deals/cha/agents", json=AGENT).json()["agent_id"]
    f = api.put("/deals/freight/forwarders", json=FORWARDER).json()["forwarder_id"]
    noted.clear()

    class Away:
        def __getattr__(self, name):
            def call(*_a, **_k):
                raise RuntimeError("away")
            return call
    monkeypatch.setattr(cha, "_collection", lambda name="cha_agents": Away())
    monkeypatch.setattr(freight_procurement, "_collection", lambda: Away())
    kyc = {"sent_on": "2026-12-01", "authorisation_ref": "A"}
    answers = [api.put("/deals/cha/agents", json=AGENT | {"agent_id": a}), api.delete(f"/deals/cha/agents/{a}"), api.post(f"/deals/cha/agents/{a}/kyc", json=kyc),
               api.put("/deals/freight/forwarders", json=FORWARDER | {"forwarder_id": f}), api.delete(f"/deals/freight/forwarders/{f}")]
    assert [r.status_code for r in answers] == [503] * 5 and noted == []
    assert len(api.get("/deals/cha/agents").json()["agents"]) == 1  # the list last read is still shown
