"""Real prices behind the radar's profit (services/trade_min/profit_inputs.py) and the Apify actor contracts
they rest on. The rows below are cut from live runs of the PortLess actors on 2026-12-30."""
from __future__ import annotations

import asyncio
from datetime import UTC, date, datetime, timedelta
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from services.trade_min import directory as dr
from services.trade_min import directory_sources, freight_lanes, incentives, india_exports
from services.trade_min import profit as pf
from services.trade_min import profit_inputs as pi
from services.trade_min import repository as repo_mod
from services.trade_min import router as trade_router
from services.trade_min import service as svc
from services.trade_min.schemas import EnrichedOpportunity, ScanRequest, SellerCandidate, TariffData
from shared import pricebook
from shared.connectors import apify as ap
from shared.connectors import apify_more as more
from shared.connectors import registry
from shared.orchestration import destination_rules
from tests.factories import make

EXPORT_ROW = {"hsCode": "090422", "country": "US", "period": "2026-10", "status": "final", "valueUsd": 7920000,
              "quantity": 2406543, "unit": "KGS", "quantityMt": 2406.543, "unitValueUsdPerMt": 3291.03, "yoyGrowthPct": 50.48}
RODTEP_ROW = {"hsCode": "090422", "scheme": "rodtep", "ratePct": 0.9, "capPerUnit": 1.5, "unit": "KG",
              "notification": "Appendix 4R", "effectiveTo": "2099-12-31", "flags": []}
DRAWBACK_ROW = {"hsCode": "090422", "scheme": "drawback", "ratePct": 0.15, "capPerUnit": None, "unit": None,
                "notification": "77/2023-Customs (N.T.)", "effectiveTo": None, "flags": ["heading_match"]}
TARIFF_ROW = {"hsCode": "090422", "hsCode8": "09042220", "description": "Pepper › Crushed or ground › Paprika",
              "origin": "IN", "mfnRate": "3¢/kg", "mfnRatePct": None,
              "additionalDuties": [{"measure": "301", "programme": "Section 301 forced-labour action",
                                    "heading": "9903.05.44", "ratePct": 10, "effectiveFrom": "2026-07-28"}]}
INDEX_ROW = {"lane": "Middle East", "usdPerFeu": 9333, "change4wPct": 12.4, "weekOf": "2026-12-28", "origin": "Busan (Korea)"}
PORTAL_ROW = {"hsCode": "090422", "country": "AE", "mfnTariffPct": 5,
              "preferentialTariffs": [{"agreement": "Comprehensive Economic Partnership Agreement", "agreementShort": "CEPA",
                                       "ratePct": 0, "rulesOfOriginText": "CTSH + VA 40%"}],
              "spsMeasures": [{"title": "Note On Food Product Registration", "url": "https://x"}]}


def _listing(name: str, price: float | None, title: str = "Red Chilli Powder", **extra) -> dict:
    return {"name": name, "site": "tradeindia", "productTitle": title, "productQuery": "chilli powder", "city": "Guntur",
            "priceUsdPerMt": price, "url": f"https://www.tradeindia.com/{name}", "flags": [], **extra}


@pytest.fixture(autouse=True)
def _fresh(monkeypatch):
    def reset() -> None:
        pi.reset_for_tests()
        pf.reset_for_tests()
        pricebook.reset_for_tests()
        dr.reset_directory()
        for mod in (incentives, india_exports, freight_lanes, destination_rules, directory_sources):
            if hasattr(mod, "reset_for_tests"):
                mod.reset_for_tests()
    reset()
    repo_mod._repository = repo_mod.InMemoryFallbackRepository()
    monkeypatch.setattr(svc, "get_publisher", lambda: MagicMock(publish=AsyncMock()))
    monkeypatch.setenv("PROFIT_INPUTS_ENABLED", "true")
    yield
    repo_mod._repository = None
    reset()


def _opp(**kw) -> EnrichedOpportunity:
    base = {"hs_code": "090422", "market": "US", "expires_at": None, "price_benchmark_usd_per_mt": 4000.0,
            "india_to_market_usd_per_mt": 3500.0, "data_period": "2025", "price_gap_pct": 60.0, "net_price_gap_pct": 55.0,
            "buyer_signals": [], "seller_shortlist": [],
            "tariff_data": make(TariffData, applied_duty_pct=0.0, total_landed_cost_add_pct=0.0, verified=False)}
    return make(EnrichedOpportunity, **{**base, **kw})


ANSWERS = {
    "apify_india_export_stats": lambda: {"rows": [more.ApifyIndiaExportStatsConnector.row(EXPORT_ROW)], "total": 1},
    "apify_india_b2b": lambda: {"companies": [more.ApifyIndiaB2BConnector().company(_listing(n, p))
                                              for n, p in (("a", 2600.0), ("b", 2900.0), ("c", 3200.0))], "total": 3},
    "apify_export_incentives": lambda: {"incentives": [more.ApifyExportIncentivesConnector.incentive(r)
                                                       for r in (RODTEP_ROW, DRAWBACK_ROW)], "total": 2},
    "apify_us_tariff": lambda: {"tariffs": [more.ApifyUsTariffConnector.tariff(TARIFF_ROW)], "total": 1},
    "apify_india_trade_portal": lambda: {"requirements": [more.ApifyIndiaTradePortalConnector.requirement(PORTAL_ROW)], "total": 1},
    "apify_freight_index": lambda: {"lanes": [more.ApifyFreightIndexConnector.lane({**INDEX_ROW, "lane": lane})
                                              for lane in ("Middle East", "USEC", "Mediterranean")], "total": 3},
}


class _Actor:
    def __init__(self, name: str, asked: list[str], answer=None, last_run=None):
        self.name, self.asked, self.answer, self.last_run = name, asked, answer, last_run or {"status": "SUCCEEDED"}

    async def quote(self, _request):
        self.asked.append(self.name)
        if isinstance(self.answer, Exception):
            raise self.answer
        return self.answer if self.answer is not None else ANSWERS[self.name]()


@pytest.fixture
def actors(monkeypatch):
    asked: list[str] = []
    special: dict[str, _Actor] = {}
    monkeypatch.setattr(registry, "get_connector", lambda name: special.get(name) or _Actor(name, asked))
    return asked, special


# ── What the actors return ──────────────────────────────────────────────────

def test_only_verified_actors_run_by_default(monkeypatch):
    for key in ("IMPORT_REFUSALS", "CARRIER_TRACKING"):
        monkeypatch.delenv(f"APIFY_ACTOR_{key}_BUILT", raising=False)
    assert more._built("IMPORT_REFUSALS") and not more._built("CARRIER_TRACKING")
    monkeypatch.setenv("APIFY_ACTOR_IMPORT_REFUSALS_BUILT", "false")
    monkeypatch.setenv("APIFY_ACTOR_CARRIER_TRACKING_BUILT", "true")
    assert not more._built("IMPORT_REFUSALS") and more._built("CARRIER_TRACKING")


@pytest.mark.parametrize("name", ["apify_export_incentives", "apify_us_tariff", "apify_india_export_stats",
                                  "apify_india_trade_portal", "apify_india_b2b"])
async def test_an_actor_is_never_started_without_a_filter(monkeypatch, name):
    """Started empty, the actors answer with demo rows."""
    conn = registry.get_connector(name)
    monkeypatch.setattr(type(conn), "configured", property(lambda _self: True))
    run = AsyncMock()
    monkeypatch.setattr(type(conn), "run", run)
    res = await conn.quote({})
    assert res["total"] == 0 and res["skipped"]
    run.assert_not_awaited()


async def test_sample_rows_are_dropped(monkeypatch):
    conn = more.ApifyUsTariffConnector()
    monkeypatch.setattr(type(conn), "configured", property(lambda _self: True))
    monkeypatch.setattr(type(conn), "run", AsyncMock(return_value=[TARIFF_ROW, {**TARIFF_ROW, "sample": True}]))
    assert (await conn.quote({"hs_codes": ["090422"]}))["total"] == 1


def test_specific_us_duty_becomes_usd_per_tonne():
    t = more.ApifyUsTariffConnector.tariff(TARIFF_ROW)
    assert t["mfn_usd_per_mt"] == 30.0 and t["mfn_pct"] is None
    assert t["additional"][0]["rate_pct"] == 10.0


def test_portal_basic_customs_duty_is_the_normal_rate_not_a_preference():
    row = {**PORTAL_ROW, "country": "DE", "mfnTariffPct": None,
           "preferentialTariffs": [{"agreement": "Basic Customs Duty", "agreementShort": "BCD", "ratePct": 9.6}]}
    out = more.ApifyIndiaTradePortalConnector.requirement(row)
    assert out["mfn_pct"] == 9.6 and out["preferential"] == []


def test_price_outlier_listing_keeps_the_seller_but_not_the_price():
    conn = more.ApifyIndiaB2BConnector()
    assert conn.company(_listing("x", 90000.0, flags=["price_outlier"]))["price_usd_per_mt"] is None
    assert conn.company(_listing("x", 2900.0))["price_usd_per_mt"] == 2900.0


# ── Listings ────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("title,hs,fits", [
    ("Red Chilli Powder", "090422", True), ("Chilli Powder Making Machine", "090422", False),
    ("Paprika Oleoresin", "090422", False), ("Fresh Garlic", "070320", True), ("Garlic Powder", "070320", False),
    ("Dehydrated Onion Flakes", "070310", False), ("Fresh Onion in Mesh Bag", "070310", True), ("", "090422", False)])
def test_listing_must_sell_the_product_itself(title, hs, fits):
    assert pi.listing_fits(title, hs) is fits


def test_listing_summary_counts_each_seller_once_and_needs_three():
    rows = [{"name": n, "price_usd_per_mt": p, "listing_title": "Chilli Powder", "source": "b2b:tradeindia"}
            for n, p in (("A", 3000), ("a", 2000), ("B", 3000), ("C", 4000))]
    out = pi.summarise_listings(rows, "090422")
    assert out["sellers"] == 3 and out["median"] == 3000 and out["sites"] == ["tradeindia"]
    assert pi.summarise_listings(rows[:3], "090422") is None


async def test_listing_price_is_fob_and_expires():
    await pi._put("listings:090422", {"median": 2900.0, "low": 2600.0, "high": 3200.0, "sellers": 5, "sites": ["tradeindia"]})
    out = pi.listing_price("09042211")
    assert out["median"] > 2900.0 and "not a quote" in out["note"]
    pi._facts["listings:090422"]["at"] = (datetime.now(UTC) - timedelta(days=46)).isoformat()
    assert pi.listing_price("090422") is None


# ── Duty ────────────────────────────────────────────────────────────────────

async def test_us_duty_adds_the_extra_duty_and_moves_the_gap():
    await pi._put("us_duty:090422", {"lines": [more.ApifyUsTariffConnector.tariff(TARIFF_ROW)]})
    opp = _opp()
    assert pi.apply_duty(opp)
    assert opp.tariff_data.applied_duty_pct == pytest.approx(10.86, abs=0.01)  # 30 / 3,500 + 10 %
    assert opp.tariff_data.extra_duty_pct == 10.0 and opp.tariff_data.verified
    assert opp.net_price_gap_pct == pytest.approx(44.14, abs=0.01)
    assert "Section 301" in opp.tariff_data.note
    gap = opp.net_price_gap_pct
    pi.apply_duty(opp)
    assert opp.net_price_gap_pct == gap  # a second pass takes nothing off twice


async def test_us_duty_without_a_price_says_it_is_partial():
    await pi._put("us_duty:090422", {"lines": [more.ApifyUsTariffConnector.tariff(TARIFF_ROW)]})
    duty = pi.us_duty("090422", None)
    assert duty["partial"] and duty["total_pct"] == 10.0 and "not in the percentage" in pi.duty_note(duty)


async def test_trade_agreement_duty_is_used_but_never_gsp():
    await destination_rules.apply_itp(more.ApifyIndiaTradePortalConnector.requirement(PORTAL_ROW))
    ae = _opp(market="AE", tariff_data=make(TariffData, applied_duty_pct=5.0, total_landed_cost_add_pct=5.0))
    assert pi.apply_duty(ae) and ae.tariff_data.applied_duty_pct == 0.0 and "instead of 5%" in ae.tariff_data.note
    gsp = {**PORTAL_ROW, "country": "DE", "mfnTariffPct": 8,
           "preferentialTariffs": [{"agreement": "GSP", "agreementShort": "GSP", "ratePct": 0}]}
    await destination_rules.apply_itp(more.ApifyIndiaTradePortalConnector.requirement(gsp))
    de = _opp(market="DE")
    assert pi.apply_duty(de) and de.tariff_data.applied_duty_pct == 8.0
    # The UK's scheme for developing countries ended for India when CETA came into force (15 July 2026).
    uk = {**PORTAL_ROW, "country": "GB", "mfnTariffPct": 6, "preferentialTariffs": [
        {"agreement": "Developing Countries Trading Scheme (DCTS)", "agreementShort": "DCTS", "ratePct": 0},
        {"agreement": "India - United Kingdom CETA", "agreementShort": "CETA", "ratePct": 2}]}
    await destination_rules.apply_itp(more.ApifyIndiaTradePortalConnector.requirement(uk))
    gb = _opp(market="GB")
    assert pi.apply_duty(gb) and gb.tariff_data.applied_duty_pct == 2.0 and "CETA" in gb.tariff_data.note


async def test_an_unread_or_unstarted_agreement_is_said_in_the_note():
    gb = _opp(market="GB")
    duty = gb.tariff_data.applied_duty_pct
    assert not pi.apply_duty(gb) and "India–UK CETA" in gb.tariff_data.note and gb.tariff_data.applied_duty_pct == duty
    said = gb.tariff_data.note
    pi.apply_duty(gb)
    assert gb.tariff_data.note == said                         # said once
    eu = {**PORTAL_ROW, "country": "DE", "mfnTariffPct": 8,
          "preferentialTariffs": [{"agreement": "India - European Union FTA", "agreementShort": "FTA", "ratePct": 0}]}
    await destination_rules.apply_itp(more.ApifyIndiaTradePortalConnector.requirement(eu))
    de = _opp(market="DE")
    pi.apply_duty(de)
    assert de.tariff_data.applied_duty_pct == 8.0 and "not in force" in de.tariff_data.note


def test_no_duty_read_changes_nothing():
    assert not pi.apply_duty(_opp()) and not pi.apply_duty(_opp(tariff_data=None))


# ── Incentives ──────────────────────────────────────────────────────────────

def _rates(*rows):
    return [more.ApifyExportIncentivesConnector.incentive(r) for r in rows]


async def test_incentive_is_proposed_and_counts_only_after_confirmation():
    entry = await incentives.propose("090422", _rates(RODTEP_ROW, DRAWBACK_ROW))
    assert (entry.rodtep_pct, entry.drawback_pct, entry.eligible_confirmed) == (0.9, 0.15, False)
    assert incentives.income_per_mt(entry, 3000.0)[0] is None
    potential, basis = incentives.potential_per_mt(entry, 3000.0)
    assert 0 < potential <= 31.5 and "RoDTEP" in basis
    confirmed = await incentives.set_entry(entry.model_copy(update={"eligible_confirmed": True}))
    assert incentives.potential_per_mt(confirmed, 3000.0) == (None, None)
    assert incentives.income_per_mt(confirmed, 3000.0)[0] == potential


async def test_confirmation_survives_the_same_rate_and_falls_with_a_new_one():
    entry = await incentives.propose("090422", _rates(RODTEP_ROW, DRAWBACK_ROW))
    await incentives.set_entry(entry.model_copy(update={"eligible_confirmed": True}))
    again = await incentives.propose("090422", _rates({**RODTEP_ROW, "effectiveTo": "2099-06-30"}, DRAWBACK_ROW))
    assert again.eligible_confirmed and again.rodtep_valid_until == date(2099, 6, 30)
    assert not (await incentives.propose("090422", _rates({**RODTEP_ROW, "ratePct": 0.5}, DRAWBACK_ROW))).eligible_confirmed
    assert await incentives.propose("090422", []) is None


async def test_lapsed_rodtep_is_no_longer_income():
    entry = await incentives.propose("090422", _rates({**RODTEP_ROW, "effectiveTo": "2020-12-31"}, DRAWBACK_ROW))
    assert incentives.lapsed(entry)
    assert (await incentives.entry_for("090422")).rodtep_pct == 0.0
    assert (await incentives.entry_for("090422", as_stored=True)).rodtep_pct == 0.9


# ── Freight index ───────────────────────────────────────────────────────────

async def test_freight_index_is_a_stress_test_per_region():
    assert pi.freight_benchmark("AE") is None
    await pi._put("freight_index:kcci", {"lanes": [more.ApifyFreightIndexConnector.lane(INDEX_ROW)]})
    ae = pi.freight_benchmark("AE")
    assert ae["usd_per_mt"] == round(9333 / 26.5, 2) and "Korea" in ae["note"]
    assert pi.freight_benchmark("AE", "reefer")["usd_per_mt"] > ae["usd_per_mt"]
    assert pi.freight_benchmark("DE") is None  # no lane read for it


async def test_export_rows_without_a_unit_give_no_price_and_are_asked_again(actors):
    asked, special = actors
    blank = more.ApifyIndiaExportStatsConnector.row({**EXPORT_ROW, "unit": None, "quantityMt": None, "unitValueUsdPerMt": None})
    special["apify_india_export_stats"] = _Actor("apify_india_export_stats", asked, {"rows": [blank], "total": 1})
    await (await repo_mod.get_repository()).save(_opp())
    out = await pi.refresh()
    assert "no quantity for HS 090422" in out["steps"]["india_exports"]["detail"]
    stats = india_exports.latest("090422", "US")
    assert stats["unit_value_usd_per_mt"] is None and stats["ships_already"]
    special.clear()
    assert (await pi.refresh())["steps"]["india_exports"]["status"] == "ok"
    assert india_exports.latest("090422", "US")["unit_value_usd_per_mt"] == pytest.approx(3291, abs=1)


async def test_exports_are_read_per_product_and_one_failure_does_not_stop_the_others(monkeypatch):
    seen: list[str] = []

    async def ask(_connector, request):
        assert len(request["hs_codes"]) == 1
        seen.append(request["hs_codes"][0])
        if request["hs_codes"] == ["070320"]:
            raise RuntimeError("timeout")
        return {"rows": [more.ApifyIndiaExportStatsConnector.row(EXPORT_ROW)]}

    monkeypatch.setattr(pi, "_ask", ask)
    opps = [_opp(), _opp(hs_code="070320"), _opp(market="GB")]
    assert "1 run(s) failed" in await pi._step_india_exports(opps, False)
    seen.clear()
    with pytest.raises(RuntimeError):
        await pi._step_india_exports(opps, False)
    assert seen == ["070320"]


async def test_a_listing_far_below_the_export_price_is_another_grade():
    """Real case: shrimp listed at 4,058 USD/MT while India's exporters are paid 6,910."""
    await pi._put("listings:030617", {"median": 3990.0, "low": 3000.0, "high": 5000.0, "sellers": 20, "sites": ["tradeindia"]})
    opp = _opp(hs_code="030617", india_world_fob_usd_per_mt=6910.0)
    got = await pf.supplier_inputs(opp)
    assert got["basis"] == "india_export_average" and got["price"] == 6910.0 and "export grade" in got["note"]
    # Nor through the price-book estimate a rescore leaves on the suppliers, which the same listings feed.
    opp.seller_candidates = [make(SellerCandidate, fob_estimate_usd_per_mt=4566.0, flags=[], price_floor_usd_per_mt=None)]
    assert (await pf.supplier_inputs(opp))["basis"] == "india_export_average"
    opp.seller_candidates = []
    opp.india_world_fob_usd_per_mt = 4500.0
    assert (await pf.supplier_inputs(opp))["basis"] == "supplier_listings"


# ── Refresh → profit ────────────────────────────────────────────────────────

async def test_refresh_puts_real_prices_behind_the_profit(actors):
    asked, _ = actors
    repo = await repo_mod.get_repository()
    await repo.save(_opp(opportunity_id="us"))
    out = await pi.refresh()
    assert {s: v["status"] for s, v in out["steps"].items()} == {
        "india_exports": "ok", "listings": "ok", "incentives": "ok", "us_duty": "ok", "freight_index": "ok",
        "trade_portal": "fresh"}  # a US opportunity has nothing to ask the portal
    o = (await svc.open_opportunities(limit=5))[0]
    p = o.profit
    assert p.buyer_price_basis == "india_exports" and p.buyer_price_usd_per_mt > 3291.03  # FOB brought to CIF
    assert "MT there in" in p.buyer_price_note
    assert p.supplier_price_basis == "supplier_listings" and 2900 < p.supplier_price_usd_per_mt < 3100
    assert p.incentive_usd_per_mt is None and p.incentive_potential_usd_per_mt > 0
    assert p.margin_at_freight_benchmark_usd_per_mt < p.margin_usd_per_mt
    assert pi.EXTRA_DUTY in o.flags
    n = len(asked)
    again = await pi.refresh()
    assert len(asked) == n and {v["status"] for v in again["steps"].values()} == {"fresh"} and again["changed"] == 0
    await pi.refresh(force=True)
    assert len(asked) == 2 * n


async def test_one_failing_actor_is_reported_and_asked_again(actors):
    asked, special = actors
    special["apify_us_tariff"] = _Actor("apify_us_tariff", asked, RuntimeError("no answer"))
    special["apify_freight_index"] = _Actor("apify_freight_index", asked, {"lanes": [], "total": 0, "stub": True})
    special["apify_export_incentives"] = _Actor("apify_export_incentives", asked, {"incentives": [], "total": 0},
                                                {"status": "FAILED", "statusMessage": "source down"})
    await (await repo_mod.get_repository()).save(_opp())
    steps = (await pi.refresh())["steps"]
    assert steps["us_duty"] == {"status": "failed", "detail": "no answer"}
    assert "switched off" in steps["freight_index"]["detail"] and steps["incentives"]["detail"] == "source down"
    assert steps["listings"]["status"] == "ok"
    special.clear()
    assert (await pi.refresh())["steps"]["us_duty"]["status"] == "ok"


async def test_refresh_without_open_opportunities_asks_nothing(actors):
    asked, _ = actors
    out = await pi.refresh()
    assert out["opportunities"] == 0 and out["steps"] == {} and asked == []


async def test_a_loss_at_index_freight_is_flagged(actors):
    await (await repo_mod.get_repository()).save(_opp(market="AE", india_to_market_usd_per_mt=3500.0))
    await pi._put("freight_index:kcci", {"lanes": [more.ApifyFreightIndexConnector.lane({**INDEX_ROW, "usdPerFeu": 60000})]})
    await pi._put("listings:090422", {"median": 2600.0, "low": 2500.0, "high": 2700.0, "sellers": 5, "sites": []})
    await pi.recompute()
    o = (await svc.open_opportunities(limit=5))[0]
    assert o.profit.margin_usd_per_mt > 0 > o.profit.margin_at_freight_benchmark_usd_per_mt
    assert pf.FREIGHT_SENSITIVE in o.flags and o.profit.expected_profit_low_usd < 0


async def test_confirming_the_incentive_raises_the_profit_at_once(actors):
    await (await repo_mod.get_repository()).save(_opp())
    await pi.refresh()
    before = (await svc.open_opportunities(limit=5))[0].profit
    entry = await incentives.entry_for("090422")
    await trade_router.put_incentive("090422", trade_router.IncentiveUpdate(
        **{k: v for k, v in entry.model_dump().items() if k in trade_router.IncentiveUpdate.model_fields} | {"eligible_confirmed": True}),
        MagicMock(email="staff@portless.example"))
    after = (await svc.open_opportunities(limit=5))[0].profit
    assert after.incentive_usd_per_mt == before.incentive_potential_usd_per_mt
    assert after.margin_usd_per_mt > before.margin_usd_per_mt and after.incentive_potential_usd_per_mt is None


# ── Background job, scan hook, watcher, endpoints ───────────────────────────

async def test_start_runs_once_and_reports_its_end(monkeypatch):
    gate = asyncio.Event()

    async def slow(_id=None, *, force=False):
        await gate.wait()
        return {"opportunities": 2, "changed": 1, "steps": {}, "runs": 3, "usd": 0.01}

    monkeypatch.setattr(pi, "refresh", slow)
    assert pi.start()["running"]
    task = pi._task
    assert pi.start(by="scan")["by"] == "operator" and pi._task is task
    gate.set()
    await task
    assert pi.state()["running"] is False and pi.state()["changed"] == 1 and pi.state()["finished_at"]


async def test_a_crash_ends_the_job_with_its_error(monkeypatch):
    monkeypatch.setattr(pi, "refresh", AsyncMock(side_effect=RuntimeError("store down")))
    pi.start()
    await pi._task
    assert pi.state()["running"] is False and pi.state()["error"] == "store down"


async def test_a_scan_refreshes_its_prices(monkeypatch):
    started: list[str] = []
    monkeypatch.setattr(pi, "start", lambda *a, by="operator", **k: started.append(by))
    monkeypatch.setattr(ap, "apify_enabled", lambda: True)
    monkeypatch.setattr(svc, "_scan_opportunities", AsyncMock(return_value=[]))
    await svc.scan_opportunities(ScanRequest())
    assert started == []  # nothing found, nothing to price
    monkeypatch.setattr(svc, "_scan_opportunities", AsyncMock(return_value=[_opp()]))
    await svc.scan_opportunities(ScanRequest())
    monkeypatch.setenv("PROFIT_INPUTS_ENABLED", "false")
    await svc.scan_opportunities(ScanRequest())
    assert started == ["scan"]


async def test_watcher_starts_it_at_most_once_a_day(monkeypatch):
    started: list[str] = []
    monkeypatch.setattr(pi, "start", lambda *a, by="operator", **k: started.append(by))
    now = datetime.now(UTC)
    monkeypatch.setattr(ap, "apify_enabled", lambda: False)
    assert await pi.weekly(now) == {"stub": True}
    monkeypatch.setattr(ap, "apify_enabled", lambda: True)
    assert await pi.weekly(now + timedelta(hours=2)) is None
    assert await pi.weekly(now + timedelta(hours=25)) == {"started": True} and started == ["deal watcher"]
    monkeypatch.setenv("PROFIT_INPUTS_ENABLED", "off")
    assert await pi.weekly(now + timedelta(days=9)) is None


async def test_endpoints(monkeypatch):
    monkeypatch.setattr(pi, "refresh", AsyncMock(return_value={"opportunities": 0, "changed": 0, "steps": {}}))
    app = FastAPI()
    app.include_router(trade_router.router)
    staff = next(r for r in trade_router.router.routes if getattr(r, "path", "") == "/trade-min/profit-inputs/refresh")
    for dep in staff.dependant.dependencies:
        app.dependency_overrides[dep.call] = lambda: None
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        assert (await c.get("/trade-min/profit-inputs")).json() == {"running": False}
        r = await c.post("/trade-min/profit-inputs/refresh")
        assert r.status_code == 202 and r.json()["running"]
        await pi._task
        assert (await c.get("/trade-min/profit-inputs")).json()["running"] is False
        assert (await c.post("/trade-min/profit-inputs/refresh?opportunity_id=nope")).status_code == 404


async def test_supplier_sites_are_asked_once_per_product(monkeypatch):
    """Indian sellers do not depend on the market: three markets must not cost three runs."""
    from shared import catalogue
    asked: list[tuple[str, str | None]] = []

    async def fake_run(conn, _hs, market, **_kw):
        asked.append((conn, market))
        return {"connector": conn}

    line = MagicMock(hs_code="090422", markets=["US", "AE", "GB"])
    line.name = "chilli powder"
    monkeypatch.setattr(catalogue, "active_lines", lambda: [line])
    monkeypatch.setattr(directory_sources, "enabled", lambda: True)
    monkeypatch.setattr(directory_sources, "run", fake_run)
    await directory_sources.weekly()
    for conn in directory_sources.SUPPLIER_CONNECTORS:
        assert [m for c, m in asked if c == conn] == ["US"]
    others = [c for c in directory_sources.LIST_CONNECTORS if c not in directory_sources.SUPPLIER_CONNECTORS]
    assert others and all(len([1 for c, _ in asked if c == o]) == 3 for o in others)


async def test_the_same_listing_read_twice_is_one_price():
    row = more.ApifyIndiaB2BConnector().company(_listing("a", 2600.0))
    await directory_sources.ingest([row], "090422", None)
    await directory_sources.ingest([row], "090422", None)
    listed = [o for o in await pricebook.observations("090422", "supplier") if o.kind == "supplier_listed"]
    assert len(listed) == 1 and listed[0].price_usd_per_mt > 2600.0  # at the port, not at the seller's door


async def test_trade_portal_step_fills_the_agreement_duty(actors):
    await (await repo_mod.get_repository()).save(_opp(market="AE", tariff_data=make(
        TariffData, applied_duty_pct=5.0, total_landed_cost_add_pct=5.0)))
    out = await pi.refresh()
    assert out["steps"]["trade_portal"]["detail"] == "duty and import rules for 1 of 1 product × market pairs"
    assert (await svc.open_opportunities(limit=5))[0].tariff_data.applied_duty_pct == 0.0


async def test_facts_survive_a_restart(monkeypatch):
    from mongomock_motor import AsyncMongoMockClient
    col = AsyncMongoMockClient()["t"]["profit_inputs"]
    monkeypatch.setattr(pi, "_collection", lambda: col)
    await pi._put("listings:090422", {"median": 2900.0, "low": 2600.0, "high": 3200.0, "sellers": 5, "sites": []})
    pi.reset_for_tests()
    assert pi.listing_price("090422") is None
    await pi.load()
    assert pi.listing_price("090422")["sellers"] == 5


async def test_an_unreachable_store_keeps_the_facts_in_memory(monkeypatch):
    monkeypatch.setattr(pi, "_collection", lambda: MagicMock(
        replace_one=AsyncMock(side_effect=RuntimeError("down")), find=MagicMock(side_effect=RuntimeError("down"))))
    await pi._put("asked:listings:090422", {})
    await pi.load()
    assert "asked:listings:090422" in pi._facts


async def test_the_sanctions_check_leaves_out_the_slow_register_reading(monkeypatch):
    """With it a run with Indian suppliers took over four minutes and was cut off: nobody was ever verified."""
    conn = ap.ApifyCounterpartyCheckConnector()
    run = AsyncMock(return_value=[{"name": "A", "country": "IN", "verdict": "clear"}])
    monkeypatch.setattr(type(conn), "run", run)
    assert (await conn.quote({"counterparties": [{"name": "A", "country": "IN"}]}))["results"][0]["verdict"] == "clear"
    assert run.await_args.args[0]["extraChecks"] == ["registers", "domain", "media"]


async def test_progress_is_seen_from_every_instance_and_a_cut_off_run_says_so(monkeypatch):
    from mongomock_motor import AsyncMongoMockClient
    col = AsyncMongoMockClient()["t"]["profit_inputs"]
    monkeypatch.setattr(pi, "_collection", lambda: col)
    assert await pi.current() == {"running": False}
    monkeypatch.setattr(pi, "refresh", AsyncMock(return_value={"opportunities": 3, "changed": 2, "steps": {}}))
    pi.start()
    await pi._task
    pi.reset_for_tests()  # another instance answers the next request
    seen = await pi.current()
    assert seen["running"] is False and seen["changed"] == 2 and "key" not in seen
    old = (datetime.now(UTC) - timedelta(minutes=pi.STALLED_MINUTES + 1)).isoformat()
    steps = {"listings": {"status": "ok", "detail": "x"}, "us_duty": {"status": "running", "detail": ""}}
    await col.replace_one({"key": "state"}, {"key": "state", "at": old, "running": True, "steps": steps})
    cut = await pi.current()
    assert cut["running"] is False and "stopped before the end" in cut["error"] and list(cut["steps"]) == ["listings"]
    await col.update_one({"key": "state"}, {"$set": {"at": datetime.now(UTC).isoformat()}})
    assert (await pi.current())["running"]
    await pi.load()
    assert "state" not in pi._facts


async def test_an_unreadable_state_store_answers_from_memory(monkeypatch):
    monkeypatch.setattr(pi, "_collection", lambda: MagicMock(
        find_one=AsyncMock(side_effect=RuntimeError("down")), replace_one=AsyncMock(side_effect=RuntimeError("down"))))
    await pi._save_state()
    assert await pi.current() == {"running": False}
