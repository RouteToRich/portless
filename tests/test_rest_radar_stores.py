"""The radar's own stores (lane rates, mandi prices, scan reports) kept in Mongo, and what they answer
when the database does not: a wrong setting or a lost connection falls back, it never stops a scan."""
from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from mongomock_motor import AsyncMongoMockClient

from services.trade_min import freight_lanes as fl
from services.trade_min import mandi_history as mh
from services.trade_min import repository as repo_mod
from services.trade_min import scan_reports as sr
from services.trade_min.schemas import ScanReport

NOW = datetime.now(UTC)


@pytest.fixture(autouse=True)
def _fresh(monkeypatch):
    saved = repo_mod._repository
    repo_mod._repository = repo_mod.InMemoryFallbackRepository()
    for mod in (fl, mh, sr):
        mod.reset_for_tests()
    monkeypatch.delenv("DATA_GOV_IN_API_KEY", raising=False)
    yield
    repo_mod._repository = saved
    for mod in (fl, mh, sr):
        mod.reset_for_tests()


@pytest.fixture
def db():
    """The opportunities live in Mongo, so the other radar stores do too."""
    database = AsyncMongoMockClient()["radar"]
    repo_mod._repository = repo_mod.MongoOpportunityRepository(database["opportunities"])
    return database


class _Broken:
    """A collection whose every call fails, as when the connection is lost."""

    def __getattr__(self, name):
        if name == "database":
            return {fl._HISTORY: self}

        def fail(*_a, **_k):
            raise ConnectionError("no primary")
        return fail


# ── freight lanes ───────────────────────────────────────────────────────────

async def test_a_lane_rate_survives_a_restart_in_mongo(db):
    await fl.save(fl.LaneRate(market="AE", usd_per_container=900.0))
    await fl.save(fl.LaneRate(market="ae", usd_per_container=1100.0, provider="cogoport"))
    fl.reset_for_tests()  # another instance: nothing in memory

    rate = await fl.lane("AE")
    assert rate.usd_per_container == 1100.0 and rate.provider == "cogoport"
    assert await db["freight_lane_history"].count_documents({"lane": "AE:dry"}) == 2
    assert len(await fl.list_rates()) == 1  # the lane is replaced, the history keeps both
    assert [p["usd_per_container"] for p in await fl.history("AE")] == [900.0, 1100.0]
    assert await fl.history("DE") == []


async def test_a_quote_is_compared_with_the_history_in_mongo(db, monkeypatch):
    for usd in (1000.0, 1000.0, 1000.0):
        await fl.save(fl.LaneRate(market="AE", usd_per_container=usd))
    fl.reset_for_tests()
    out = await fl.check_quote("AE", 1500.0)
    assert out["verdict"] == "above_market" and out["deviation_pct"] == 50.0 and out["points"] == 3
    monkeypatch.setenv("LANE_QUOTE_DEVIATION_PCT", "60")
    assert (await fl.check_quote("AE", 1500.0))["verdict"] == "in_line"


async def test_an_old_history_point_no_longer_counts(db):
    await fl.save(fl.LaneRate(market="AE", usd_per_container=700.0, quoted_at=NOW - timedelta(days=200)))
    await fl.save(fl.LaneRate(market="AE", usd_per_container=900.0))
    assert [p["usd_per_container"] for p in await fl.history("AE")] == [900.0]


async def test_lanes_answer_from_memory_when_mongo_is_lost(monkeypatch):
    await fl.save(fl.LaneRate(market="AE", usd_per_container=900.0))
    monkeypatch.setattr(fl, "_collection", AsyncMock(return_value=_Broken()))
    assert [r.usd_per_container for r in await fl.list_rates()] == [900.0]
    assert [p["usd_per_container"] for p in await fl.history("AE")] == [900.0]


async def test_a_lost_history_write_keeps_the_rate(db, monkeypatch):
    class History:
        async def insert_one(self, _doc):
            raise ConnectionError("no primary")

    class Lanes:
        database = {fl._HISTORY: History()}

        def __init__(self, col):
            self.replace_one = col.replace_one

    monkeypatch.setattr(fl, "_collection", AsyncMock(return_value=Lanes(db["freight_lane_rates"])))
    await fl.save(fl.LaneRate(market="AE", usd_per_container=900.0))
    assert (await db["freight_lane_rates"].find_one({"_id": "AE:dry"}))["usd_per_container"] == 900.0


@pytest.mark.parametrize("mod", [fl, mh, sr])
async def test_an_unreachable_repository_means_memory(mod, monkeypatch):
    monkeypatch.setattr(repo_mod, "get_repository", AsyncMock(side_effect=RuntimeError("down")))
    assert await mod._collection() is None


def test_a_setting_that_is_not_a_number_keeps_the_default(monkeypatch):
    for name in ("LANE_QUOTE_MAX_AGE_DAYS", "REEFER_FREIGHT_FACTOR", "LANE_QUOTE_DEVIATION_PCT"):
        monkeypatch.setenv(name, "two weeks")
    assert fl.max_age() == timedelta(days=14)
    assert fl.reefer_factor() == 1.6
    assert fl.deviation_pct() == 20.0


async def test_a_wrong_minimum_of_points_keeps_three(monkeypatch):
    monkeypatch.setenv("LANE_INDEX_MIN_POINTS", "many")
    for _ in range(2):
        await fl.save(fl.LaneRate(market="AE", usd_per_container=1000.0))
    assert (await fl.check_quote("AE", 1000.0))["verdict"] == "no_index"
    await fl.save(fl.LaneRate(market="AE", usd_per_container=1000.0))
    assert (await fl.check_quote("AE", 1000.0))["verdict"] == "in_line"


async def test_a_failed_freight_quote_leaves_the_estimate(monkeypatch):
    conn = SimpleNamespace(quote=AsyncMock(side_effect=RuntimeError("timeout")))
    monkeypatch.setattr(fl, "provider", lambda: "cogoport")
    monkeypatch.setattr("shared.connectors.registry.get_connector", lambda _name: conn)
    assert await fl.refresh("AE", "100630") is None
    assert await fl.list_rates() == []
    conn.quote = AsyncMock(return_value={"rate_usd": 950})
    assert (await fl.refresh("AE", "100630")).usd_per_container == 950.0


# ── mandi price history ─────────────────────────────────────────────────────

async def test_mandi_prices_are_kept_one_per_day_in_mongo(db):
    today = NOW.date()
    for back, price in ((20, 2000), (19, 2000), (1, 2400), (0, 2300), (0, 2400)):
        await mh.record({"commodity": "Onion", "modal_inr_per_quintal": price}, day=today - timedelta(days=back))
    await mh.record({"commodity": "Onion", "modal_inr_per_quintal": None})
    await mh.record({"modal_inr_per_quintal": 99})
    mh.reset_for_tests()

    pts = await mh.points("Onion")
    assert [p["modal_inr_per_quintal"] for p in pts] == [2000, 2000, 2400, 2400]  # the day's last fetch wins
    assert await db[mh._COLLECTION].count_documents({}) == 4
    trend = await mh.trend("Onion")
    assert trend["direction"] == "rising" and trend["change_pct"] == 20.0


async def test_mandi_history_answers_from_memory_when_mongo_is_lost(monkeypatch):
    monkeypatch.setattr(mh, "_collection", AsyncMock(return_value=_Broken()))
    await mh.record({"commodity": "Onion", "modal_inr_per_quintal": 2100})
    assert [p["modal_inr_per_quintal"] for p in await mh.points("Onion")] == [2100.0]


async def test_no_trend_is_claimed_without_enough_days():
    today = NOW.date()
    pts = [{"day": (today - timedelta(days=d)).isoformat(), "modal_inr_per_quintal": 2000} for d in (1, 0)]
    assert mh.trend_of(pts) is None
    assert await mh.trend(None) is None
    assert await mh.trend("Unknown commodity") is None


def test_harvest_months_setting(monkeypatch):
    assert mh.harvest_months(None) == ()
    usual = mh.harvest_months("Onion")
    assert usual
    monkeypatch.setenv("HARVEST_MONTHS_ONION", "3,4")
    assert mh.harvest_months("Onion") == (3, 4)
    for wrong in ("March", "13"):
        monkeypatch.setenv("HARVEST_MONTHS_ONION", wrong)
        assert mh.harvest_months("Onion") == usual


def _agmarknet(status=200, **body):
    return httpx.MockTransport(lambda _r: httpx.Response(status, json=body))


async def test_backfill_skips_rows_it_cannot_read(monkeypatch):
    monkeypatch.setenv("DATA_GOV_IN_API_KEY", "k-1")
    day = (NOW.date() - timedelta(days=3))
    stamp = day.strftime("%d/%m/%Y")
    out = await mh.backfill("Onion", transport=_agmarknet(records=[
        {"Arrival_Date": stamp, "Modal_Price": "2000"}, {"Arrival_Date": stamp, "Modal_Price": "2200"},
        {"Arrival_Date": "yesterday", "Modal_Price": "9999"}, {"Arrival_Date": stamp, "Modal_Price": "NR"},
        {"Arrival_Date": stamp, "Modal_Price": "0"}, {"Arrival_Date": "01/01/2001", "Modal_Price": "5"}]))
    assert out["added"] == 1 and out["records"] == 6
    assert [(p["day"], p["modal_inr_per_quintal"]) for p in await mh.points("Onion")] == [(day.isoformat(), 2100.0)]


async def test_backfill_says_why_it_added_nothing(monkeypatch):
    assert "not set" in (await mh.backfill("Onion"))["reason"]
    monkeypatch.setenv("DATA_GOV_IN_API_KEY", "k-1")
    assert (await mh.backfill("Onion", transport=_agmarknet(403)))["reason"] == "HTTP 403"

    def down(_request):
        raise httpx.ConnectError("no route")
    out = await mh.backfill("Onion", transport=httpx.MockTransport(down))
    assert out["added"] == 0 and "no route" in out["reason"]
    assert await mh.points("Onion") == []


# ── scan reports ────────────────────────────────────────────────────────────

async def _scan(scan_id, *rows):
    token = sr.start(scan_id)
    for market, result in rows:
        sr.record("100630", market, result, "because")
    return await sr.finish(token)


async def test_scan_reports_are_kept_in_mongo(db):
    await _scan("SCAN-1", ("AE", "opportunity"), ("DE", "dropped"))
    await _scan("SCAN-2", ("US", "error"))
    await db[sr._COLLECTION].insert_one({"_id": "OLD", **ScanReport(
        scan_id="OLD", started_at=NOW - timedelta(days=90)).model_dump(mode="json")})
    sr.reset_for_tests()

    latest = await sr.latest()
    assert latest.scan_id == "SCAN-2" and latest.errors == 1
    recent = await sr.recent(30)
    assert [r.scan_id for r in recent] == ["SCAN-2", "SCAN-1"]
    assert (recent[1].opportunities, recent[1].dropped) == (1, 1)


async def test_one_corridor_per_call_adds_to_the_days_report(db):
    await _scan("SCHED-1", ("AE", "opportunity"))
    sr.reset_for_tests()  # the next call runs on another instance
    report = await _scan("SCHED-1", ("DE", "dropped"))
    assert {c.market for c in report.corridors} == {"AE", "DE"}
    assert await db[sr._COLLECTION].count_documents({}) == 1


async def test_a_report_never_fails_the_scan(monkeypatch):
    monkeypatch.setattr(sr, "_collection", AsyncMock(return_value=_Broken()))
    report = await _scan("SCAN-3", ("AE", "opportunity"))
    assert report.opportunities == 1
    assert (await sr.latest()).scan_id == "SCAN-3"
    assert [r.scan_id for r in await sr.recent()] == ["SCAN-3"]


async def test_finish_without_a_running_report_answers_nothing():
    token = sr._current.set(None)
    assert await sr.finish(token) is None
    assert await sr.latest() is None
