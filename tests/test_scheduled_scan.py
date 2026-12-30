"""Scheduled scans on the deployed (serverless) app: one due job per call, GitHub's token as proof."""
from __future__ import annotations

import asyncio
import re
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi import FastAPI
from fastapi.testclient import TestClient
from mongomock_motor import AsyncMongoMockClient

from scripts import run_scheduled_scans as runner
from services.trade_min import profit_inputs, rescreen, scan_plan, scan_reports, scheduled_scan, service
from services.trade_min.schemas import ScanCorridorResult
from shared import catalogue, leader_lock
from shared.auth import scheduler_token
from shared.auth.identity import IdentityError
from shared.auth.middleware import AuthMiddleware

NOW = datetime.now(UTC)
ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def plan(monkeypatch):
    """Two due corridors; a scanned one leaves the plan, as its report makes it do."""
    leader_lock.set_collection_for_tests(AsyncMongoMockClient()["t"]["watcher_locks"])
    scheduled_scan.reset_for_tests()
    due = [("090422", "DE"), ("090422", "US")]
    usage = {"runs_today": 0, "max_runs_per_day": 40, "budget_left": True}

    async def build(now=None):
        return {"corridors": [{"hs_code": h, "market": m, "action": "scan"} for h, m in due]
                + [{"hs_code": "100630", "market": "KP", "action": "skip"}]}

    async def scan(hs, market):
        due.remove((hs, market))
        return ScanCorridorResult(hs_code=hs, market=market, result="opportunity", reason="expected profit $5")
    scanner = AsyncMock(side_effect=scan)
    monkeypatch.setattr(scan_plan, "build_plan", build)
    monkeypatch.setattr(service, "scan_corridor", scanner)
    monkeypatch.setattr("shared.connectors.apify.apify_enabled", lambda: True)
    monkeypatch.setattr("shared.connectors.apify_usage.usage_today", AsyncMock(return_value=usage))
    monkeypatch.setattr(profit_inputs, "enabled", lambda: True)
    monkeypatch.setattr(profit_inputs, "run", AsyncMock(return_value={"changed": 2}))
    monkeypatch.setattr(rescreen, "run", AsyncMock(return_value={"skipped": None, "due": 1, "checked": 1}))
    yield SimpleNamespace(due=due, usage=usage, scan=scanner)
    leader_lock.set_collection_for_tests(None)
    scheduled_scan.reset_for_tests()


async def test_one_job_per_call_until_nothing_is_due(plan):
    jobs = []
    while not (out := await scheduled_scan.step())["done"]:
        jobs.append((out["job"], out.get("market"), out["result"]))
    assert jobs == [("scan", "DE", "opportunity"), ("scan", "US", "opportunity"),
                    ("trade_min_prices", None, "ok"), ("trade_min_rescreen", None, "ok")]
    assert out["detail"] == "nothing is due"
    scheduled_scan.reset_for_tests()  # another instance: the lease in Mongo still says "done today"
    assert (await scheduled_scan.step())["done"]


async def test_two_callers_never_scan_the_same_corridor(plan):
    started = asyncio.Event()

    async def slow(hs, market):
        started.set()
        await asyncio.sleep(0.05)
        return ScanCorridorResult(hs_code=hs, market=market, result="dropped", reason="x")
    plan.scan.side_effect = slow
    a, b = await asyncio.gather(scheduled_scan.step(), scheduled_scan.step())
    assert {a["market"], b["market"]} == {"DE", "US"}


async def test_a_corridor_cut_off_by_the_time_limit_is_left_for_later(plan, monkeypatch):
    async def endless(hs, market):
        await asyncio.sleep(30)
    plan.scan.side_effect = endless
    monkeypatch.setattr(scheduled_scan, "step_seconds", lambda: 0.02)
    assert (await scheduled_scan.step())["result"] == "timeout"
    assert (await scheduled_scan.step())["market"] == "US"  # not the same one again
    assert (await scheduled_scan.step())["job"] == "trade_min_prices"


async def test_scans_leave_apify_runs_for_the_operators(plan):
    plan.usage["runs_today"] = 30
    while not (out := await scheduled_scan.step())["done"]:
        assert out["job"] != "scan"
    assert out["waiting"] == 2 and plan.scan.await_count == 0


async def test_without_an_apify_token_or_switched_off_nothing_runs(plan, monkeypatch):
    monkeypatch.setattr("shared.connectors.apify.apify_enabled", lambda: False)
    out = await scheduled_scan.step()
    assert out["done"] and out["problem"] and plan.scan.await_count == 0
    monkeypatch.setenv("SCHEDULED_SCANS_ENABLED", "false")
    assert "switched off" in (await scheduled_scan.step())["detail"]


async def test_a_failing_daily_job_does_not_stop_the_next(plan, monkeypatch):
    plan.due.clear()
    monkeypatch.setattr(profit_inputs, "run", AsyncMock(return_value={"error": "Apify is down"}))
    out = await scheduled_scan.step()
    assert (out["result"], out["detail"]) == ("error", "Apify is down")
    assert (await scheduled_scan.step())["job"] == "trade_min_rescreen"


async def test_the_timer_of_a_long_running_server_does_every_step(plan):
    assert await scheduled_scan.run_all() == 4 and plan.due == []


async def test_scan_corridor_adds_to_the_reports_of_the_day(monkeypatch):
    scan_reports.reset_for_tests()

    async def one(hs, market, config):
        scan_reports.record(hs, market, "dropped", f"no gap in {market}")
    monkeypatch.setattr(service, "_scan_one", one)
    monkeypatch.setattr(service, "_worldwide_counterparties", AsyncMock(side_effect=RuntimeError("search down")))
    assert (await service.scan_corridor("090422", "DE")).reason == "no gap in DE"
    await service.scan_corridor("090422", "US")
    await service.scan_corridor("090422", "DE")  # scanned again: replaced, not listed twice
    reports = await scan_reports.recent()
    assert len(reports) == 1 and reports[0].dropped == 2
    assert [c.market for c in reports[0].corridors] == ["US", "DE"]

    async def silent(hs, market, config):
        return None
    monkeypatch.setattr(service, "_scan_one", silent)
    assert (await service.scan_corridor("090422", "GB")).result == "error"
    scan_reports.reset_for_tests()


def _report(days: float, *rows):
    return SimpleNamespace(started_at=NOW - timedelta(days=days), corridors=[
        ScanCorridorResult(hs_code=h, market=m, result=r, reason=why) for h, m, r, why in rows])


def _opp(days: float, market: str = "DE", hs: str = "090422"):
    return SimpleNamespace(hs_code=hs, market=market, scanned_at=NOW - timedelta(days=days), opportunity_id="O",
                           scan_cost=None, profit=None)


def test_plan_reads_every_recent_report_not_only_the_last():
    last, at = scan_plan._last_scans([
        _report(1, ("090422", "US", "dropped", "net gap under the floor")),
        _report(2, ("090422", "AE", "error", "scan failed")),
        _report(3, ("090422", "DE", "dropped", "net gap under the floor"), ("090422", "US", "opportunity", "old")),
        _report(8, ("090422", "GB", "dropped", "net gap under the floor")),
    ], NOW)
    corridors = [("090422", m) for m in ("US", "AE", "DE", "GB")]
    rows = {r["market"]: r for r in scan_plan.plan_rows(corridors, [_opp(20)], last, budget_usd=None, now=NOW, scanned=at)}
    assert rows["US"]["action"] == "skip" and "under the floor" in rows["US"]["reason"]
    assert rows["AE"]["action"] == "scan"  # a failed scan is tried again the next day
    assert rows["DE"]["action"] == "skip"  # its old opportunity was dropped by a newer scan
    assert rows["GB"]["action"] == "scan"


def test_an_opportunity_is_rescanned_before_it_leaves_the_radar():
    assert scan_plan.plan_rows([("090422", "DE")], [_opp(6.1)], None, budget_usd=None, now=NOW)[0]["action"] == "rescan"


async def test_without_a_catalogue_hand_scanned_corridors_stay_watched(monkeypatch):
    catalogue.reset_for_tests()
    repo = SimpleNamespace(list_active=AsyncMock(return_value=[_opp(7, "US", "030617"), _opp(90, "FR", "070320")]))
    monkeypatch.setattr("services.trade_min.repository.get_repository", AsyncMock(return_value=repo))
    keys = {(r["hs_code"], r["market"]) for r in (await scan_plan.build_plan(NOW))["corridors"]}
    assert ("030617", "US") in keys and ("070320", "FR") not in keys


async def test_a_price_refresh_is_awaited_to_its_end(monkeypatch):
    profit_inputs.reset_for_tests()
    monkeypatch.setattr(profit_inputs, "refresh", AsyncMock(return_value={"changed": 3}))
    out = await profit_inputs.run(by="schedule")
    assert out["changed"] == 3 and out["running"] is False
    profit_inputs.reset_for_tests()


# ── who may call it ─────────────────────────────────────────────────────────

KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)
WORKFLOW = scheduler_token.DEFAULT_WORKFLOWS.split(",")[0].strip()


def _token(key=KEY, **over):
    claims = {"iss": scheduler_token.ISSUER, "aud": scheduler_token.AUDIENCE, "iat": NOW, "exp": NOW + timedelta(minutes=5),
              "repository": "RouteToRich/portless", "workflow_ref": WORKFLOW, "event_name": "schedule"} | over
    return jwt.encode(claims, key, algorithm="RS256")


@pytest.fixture
def client(monkeypatch):
    from services.trade_min.router import router
    app = FastAPI()
    app.add_middleware(AuthMiddleware)
    app.include_router(router)
    monkeypatch.setattr(scheduler_token, "_signing_key", lambda token: KEY.public_key())
    monkeypatch.setattr("shared.auth.middleware.resolve_user", AsyncMock(side_effect=IdentityError(401, "not signed in")))
    monkeypatch.setattr(scheduled_scan, "step", AsyncMock(return_value={"done": True, "detail": "nothing is due"}))
    return TestClient(app)


def _run(client, token):
    return client.post("/trade-min/scheduled/run", headers={"Authorization": f"Bearer {token}"})


def test_our_workflow_may_run_the_schedule_and_nothing_else(client):
    assert _run(client, _token()).json() == {"done": True, "detail": "nothing is due"}
    assert client.get("/trade-min/scan/plan", headers={"Authorization": f"Bearer {_token()}"}).status_code == 401
    assert client.post("/trade-min/scheduled/run").status_code == 401


@pytest.mark.parametrize("over", [
    {"aud": "someone-else"}, {"iss": "https://evil.example"}, {"exp": NOW - timedelta(minutes=1)},
    {"event_name": "pull_request"}, {"repository": "fork/portless"},
    {"workflow_ref": "fork/portless/.github/workflows/scheduled-scans.yml@refs/heads/main"},
    {"workflow_ref": WORKFLOW.replace("refs/heads/main", "refs/heads/other")},
    {"workflow_ref": WORKFLOW.replace("scheduled-scans", "ci")},
])
def test_any_other_token_is_refused(client, over):
    assert _run(client, _token(**over)).status_code == 401
    assert scheduled_scan.step.await_count == 0


def test_a_token_github_did_not_sign_is_refused(client, monkeypatch):
    other = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    assert _run(client, _token(other)).status_code == 401
    monkeypatch.setenv("SCHEDULER_GITHUB_WORKFLOW", "")  # the door closed
    assert _run(client, _token()).status_code == 401


def test_the_key_comes_from_github(monkeypatch):
    made = MagicMock()
    monkeypatch.setattr(scheduler_token, "_jwks", None)
    monkeypatch.setattr(jwt, "PyJWKClient", made)
    scheduler_token._signing_key("t")
    assert made.call_args.args[0] == "https://token.actions.githubusercontent.com/.well-known/jwks"
    assert not scheduler_token.is_github_token("") and not scheduler_token.is_github_token("abc")


@pytest.mark.parametrize(("staff", "status"), [(True, 200), (False, 403)])
def test_staff_may_call_it_an_org_user_not(monkeypatch, staff, status):
    from services.trade_min.router import router
    app = FastAPI()
    app.include_router(router)
    monkeypatch.setattr(scheduled_scan, "step", AsyncMock(return_value={"done": True}))
    monkeypatch.setattr("shared.auth.dependencies.get_current_user",
                        AsyncMock(return_value=SimpleNamespace(is_portless=staff, email="x@y.invalid")))
    assert TestClient(app).post("/trade-min/scheduled/run").status_code == status


# ── the workflow and its script ─────────────────────────────────────────────

def _drive(answers, clock=None):
    it = iter(answers)
    return runner.run("https://b.invalid", token=lambda: "t", post=lambda b, t: next(it), sleep=lambda s: None,
                      clock=clock or (lambda: 0.0))


def test_the_script_calls_until_done(capsys):
    step = (200, {"done": False, "job": "scan", "hs_code": "090422", "market": "DE", "result": "dropped", "detail": "x"})
    assert _drive([step, (0, {"detail": "timeout"}), step, (200, {"done": True, "detail": "nothing is due"})]) == 0
    assert "scan 090422 DE dropped: x" in capsys.readouterr().out


def test_the_script_fails_loudly():
    assert _drive([(401, {"detail": "no"})]) == 1
    assert _drive([(502, {})] * 3) == 1
    assert _drive([(200, {"done": True, "problem": True, "detail": "no Apify token"})]) == 1
    assert _drive([], clock=iter([0.0, 9999.0]).__next__) == 0


def test_workflow_and_backend_name_the_same_file_and_audience():
    text = (ROOT / ".github/workflows/scheduled-scans.yml").read_text(encoding="utf8")
    assert re.search(r"id-token:\s*write", text) and "scripts/run_scheduled_scans.py" in text
    assert WORKFLOW.endswith("/.github/workflows/scheduled-scans.yml@refs/heads/main")
    assert runner.AUDIENCE == scheduler_token.AUDIENCE
