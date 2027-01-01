"""Rescore and expected profit: what a contact finder adds, what a failed source leaves alone, and which
facts move the chance of closing (policy block, news caution, price book, resolved matches)."""
from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from services.trade_min import directory as dr
from services.trade_min import profit as pf
from services.trade_min import repository as repo_mod
from services.trade_min import rescore
from services.trade_min import service as svc
from services.trade_min.config import DEFAULT_CONFIG as CONFIG
from services.trade_min.schemas import (
    BuyerSignal,
    CounterpartyRecord,
    CounterpartyValidation,
    EnrichedOpportunity,
    SellerCandidate,
)
from shared import catalogue, pricebook
from shared.orchestration import outcomes
from tests.factories import make

NOW = datetime.now(UTC)


@pytest.fixture(autouse=True)
def _fresh(monkeypatch):
    saved_repo, saved_cat = repo_mod._repository, catalogue._state.model_copy(deep=True)
    repo_mod._repository = repo_mod.InMemoryFallbackRepository()
    dr.reset_directory()
    for mod in (pf, pricebook):
        mod.reset_for_tests()
    monkeypatch.setattr(svc, "_safe_quote", AsyncMock(return_value=None))
    monkeypatch.setattr("services.trade_min.accuracy.factor_for", AsyncMock(return_value=(None, None)))
    yield
    catalogue._state, repo_mod._repository = saved_cat, saved_repo
    dr.reset_directory()
    for mod in (pf, pricebook):
        mod.reset_for_tests()


def _buyer(**kw) -> BuyerSignal:
    return BuyerSignal(**{**dict(buyer_name="Nord Import", buyer_country="DE", signal_type="web_search",
                                 source="apify_company_search", urgency_tier=1, hs_codes=["090422"]), **kw})


def _seller(**kw) -> SellerCandidate:
    return SellerCandidate(**{**dict(candidate_id="s1", company_name="Malabar Mills", location_city="", location_state="",
                                     hs_code="090422", source="apify_company_search"), **kw})


def _opp(**kw) -> EnrichedOpportunity:
    return EnrichedOpportunity(**{**dict(
        opportunity_id="OPP-X", hs_code="090422", market="DE", scanned_at=NOW, demand_index=60.0, price_gap_pct=30.0,
        source="apify_export_markets", net_price_gap_pct=20.0, arbitrage_rank=50.0, confidence_score=40.0,
        price_benchmark_usd_per_mt=3000.0, india_to_market_usd_per_mt=3000.0), **kw})


def _finder(monkeypatch, **answer):
    conn = SimpleNamespace(quote=AsyncMock(**answer))
    monkeypatch.setattr(rescore, "_connector", lambda _name: conn)
    return conn


# ── contact finder ──────────────────────────────────────────────────────────

async def test_contacts_found_fill_only_what_is_missing(monkeypatch):
    _finder(monkeypatch, return_value={"contacts": [
        {"input_name": "Malabar Mills", "phone": "+91 484 1", "email": "sales@malabar.invalid", "email_status": "ok",
         "vat_id": "not a GSTIN"},
        {"input_name": "Nord Import", "phone": "+49 40 1", "email": "buy@nord.invalid", "email_status": "ok",
         "address": "Hafen 1, Hamburg"},
        {"input_name": "Known Trader", "email": "other@known.invalid", "phone": "+49 40 9"},
        {"input_name": "Silent Mills", "not_found": True, "phone": "000"},
    ]})
    mill, silent = _seller(), _seller(candidate_id="s2", company_name="Silent Mills")
    nord, known = _buyer(), _buyer(buyer_name="Known Trader", email="first@known.invalid")
    missing = _buyer(buyer_name="Nobody Found")

    changes = await rescore._find_contacts([mill, silent], [nord, known, missing])

    assert (mill.phone, mill.email, mill.email_status, mill.gstin) == ("+91 484 1", "sales@malabar.invalid", "ok", None)
    assert (nord.phone, nord.email, nord.address) == ("+49 40 1", "buy@nord.invalid", "Hafen 1, Hamburg")
    assert known.email == "first@known.invalid" and known.phone == "+49 40 9"  # the known address is never replaced
    assert silent.phone is None and missing.email is None
    assert changes == ["Malabar Mills: phone found", "Malabar Mills: e-mail found", "Nord Import: e-mail found",
                       "Nord Import: phone found", "Known Trader: phone found"]


async def test_complete_companies_cost_no_search(monkeypatch):
    conn = _finder(monkeypatch, return_value={"contacts": []})
    full = _seller(address="Plot 4, Kochi 682001", gstin="32AAAAA0000A1Z5", email="a@b.invalid", phone="+91 1")
    assert await rescore._find_contacts([full], [_buyer(email="b@c.invalid", phone="+49 1")]) == []
    conn.quote.assert_not_awaited()


async def test_a_failed_search_changes_nothing(monkeypatch):
    _finder(monkeypatch, side_effect=RuntimeError("actor failed"))
    mill = _seller()
    assert await rescore._find_contacts([mill], []) == [] and mill.email is None


def test_the_road_is_worked_out_only_where_it_is_unknown():
    known = _seller(supplier_to_port_km=42)
    abroad = _seller(country="VN", address="Plot 4, Kochi 682001")
    new = _seller(address="Plot 4, Kochi 682001")
    changes = rescore._route([known, abroad, new])
    assert known.supplier_to_port_km == 42 and abroad.supplier_to_port_km is None
    assert new.supplier_to_port_km == 120 and len(changes) == 1


async def test_a_price_is_estimated_only_for_a_supplier_without_one(monkeypatch):
    estimate = AsyncMock(side_effect=RuntimeError("store down"))
    monkeypatch.setattr(pricebook, "estimate", estimate)
    assert await rescore._price_estimates(_opp(), [_seller(estimated_fob_price_usd=1900)]) == []
    estimate.assert_not_awaited()
    bare = _seller()
    assert await rescore._price_estimates(_opp(), [bare]) == [] and bare.fob_estimate_usd_per_mt is None


async def test_new_checks_reach_the_directory(monkeypatch):
    store = await dr.get_directory()
    rid = dr.record_key("supplier", "Malabar Mills", "https://malabar.invalid")
    await store.upsert(make(CounterpartyRecord, id=rid, role="supplier", name="Malabar Mills"))
    check = CounterpartyValidation(status="verified", checked_at=NOW)
    mill = _seller(website="https://malabar.invalid", validation=check)
    await rescore._store_checks([_buyer()], [mill, _seller(company_name="Not Listed", validation=check)])
    assert (await store.get(rid)).validation.status == "verified"
    assert [r.name for r in await store.list("supplier")] == ["Malabar Mills"]  # no record is invented

    monkeypatch.setattr(dr, "get_directory", AsyncMock(side_effect=RuntimeError("down")))
    await rescore._store_checks([], [mill])
    assert mill.validation is check  # the check stays on the opportunity


# ── the whole rescore ───────────────────────────────────────────────────────

def _quiet_rescore(monkeypatch):
    monkeypatch.setattr(rescore, "_connector", lambda _n: None)
    monkeypatch.setattr(rescore.validation, "validate_scan", AsyncMock(return_value={}))
    monkeypatch.setattr("services.trade_min.start_check.annotate", AsyncMock())
    monkeypatch.setattr(pf, "attach", AsyncMock())


async def test_missing_specification_is_listed_per_side(monkeypatch):
    _quiet_rescore(monkeypatch)
    await catalogue.set_catalogue([{"product_id": "chilli", "hs_code": "090422", "name": "Dry chilli", "attributes": [
        {"key": "pungency_shu", "question": "Which pungency?"}]}])
    repo = await repo_mod.get_repository()
    await repo.save(_opp(buyer_signals=[_buyer()], seller_candidates=[_seller()]))
    opp = await rescore.rescore("OPP-X")
    needed = opp.rescore["pairs"][0]["still_needed"]
    assert "buyer pungency shu (specification)" in needed
    assert "supplier pungency shu (specification)" in needed

    monkeypatch.setattr("services.trade_min.product_facts.facts_for", AsyncMock(side_effect=RuntimeError("down")))
    opp = await rescore.rescore("OPP-X")
    assert not any("(specification)" in x for x in opp.rescore["pairs"][0]["still_needed"])


async def test_a_rescore_that_cannot_be_saved_is_still_answered(monkeypatch):
    _quiet_rescore(monkeypatch)
    repo = await repo_mod.get_repository()
    await repo.save(_opp(buyer_signals=[_buyer()], seller_candidates=[_seller()]))
    monkeypatch.setattr(repo, "save", AsyncMock(side_effect=RuntimeError("no primary")))
    opp = await rescore.rescore("OPP-X")
    assert opp.rescored_at is not None and opp.rescore["pairs"]


# ── expected profit ─────────────────────────────────────────────────────────

def _priced(**kw) -> EnrichedOpportunity:
    return _opp(seller_candidates=[_seller(estimated_fob_price_usd=1500.0)], best_match_score=80.0, **kw)


async def test_a_forbidden_export_has_no_expected_profit():
    out, flags = await pf.compute(_priced(export_policy={"severity": "block"}), CONFIG)
    assert pf.EXPORT_BLOCKED in flags
    assert out.p_close == 0.0 and out.expected_profit_usd == 0.0 and out.margin_usd_per_mt > 0
    assert "export policy forbids it" in out.p_close_basis


async def test_a_news_caution_lowers_the_chance_less_than_avoid():
    plain, _ = await pf.compute(_priced(), CONFIG)
    caution, flags = await pf.compute(_priced(market_check={"verdict": "caution"}), CONFIG)
    avoid, _ = await pf.compute(_priced(market_check={"verdict": "avoid"}), CONFIG)
    assert pf.NEWS_CAUTION in flags
    assert caution.p_close == pytest.approx(plain.p_close * 0.85, abs=0.001)
    assert avoid.p_close < caution.p_close < plain.p_close


async def test_real_observations_in_the_price_book_beat_the_statistics():
    for price in (3300.0, 3300.0):
        await pricebook.record(pricebook.PriceObservation(
            hs_code="090422", side="buyer", kind="buyer_target", price_usd_per_mt=price, market="DE"))
    price, basis = await pf.buyer_price(_opp())
    assert (price, basis) == (3300.0, "price_book")


async def test_a_price_source_that_fails_is_skipped(monkeypatch):
    monkeypatch.setattr(pricebook, "estimate", AsyncMock(side_effect=RuntimeError("down")))
    monkeypatch.setattr(svc, "_safe_quote", AsyncMock(side_effect=RuntimeError("down")))
    monkeypatch.setattr(outcomes, "all_outcomes", AsyncMock(side_effect=RuntimeError("down")))
    out, _flags = await pf.compute(_priced(), CONFIG)
    assert out.supplier_price_basis == "supplier_quote" and out.buyer_price_basis != "price_book"
    assert out.expected_profit_usd > 0
    assert await pf._price_book_estimate("090422", "supplier", "DE") is None


async def test_the_catalogue_quantity_is_the_lot(monkeypatch):
    await catalogue.set_catalogue([{"product_id": "chilli", "hs_code": "090422", "name": "Dry chilli",
                                    "default_quantity_mt": 54, "container_mt": 18}])
    out, _ = await pf.compute(_priced(), CONFIG)
    assert (out.lot_mt, out.lot_basis, out.container_mt) == (54.0, "catalogue default quantity", 18.0)

    monkeypatch.setattr(catalogue, "default_quantity_for", lambda _c: 1 / 0)
    monkeypatch.setattr(catalogue, "container_for", lambda _c: 1 / 0)
    assert pf.container_for("090422", CONFIG) == (CONFIG.container_mt, "dry")
    lot, basis = pf.lot_for("090422", [], CONFIG, 3000.0, 20.0)
    assert lot > 0 and basis != "catalogue default quantity"


def _resolved(n, result, **kw):
    return [outcomes.Outcome(deal_id=f"D{i}", candidate_id="c", result=result,
                             **{"hs_code": "100630", "market": "AE", **kw}) for i in range(n)]


async def test_resolved_matches_calibrate_the_chance(monkeypatch):
    monkeypatch.setenv("MATCH_CALIBRATION_MIN", "20")
    opp = _priced()
    raw, _ = await pf.compute(opp, CONFIG)
    pf.reset_for_tests()
    rows = _resolved(30, "failed", predicted_probability=raw.p_close)
    monkeypatch.setattr(outcomes, "all_outcomes", AsyncMock(return_value=rows))
    out, _ = await pf.compute(opp, CONFIG)
    assert out.p_close < raw.p_close
    assert "calibrated on 30 resolved matches" in out.p_close_basis


def test_a_corridor_learns_only_from_enough_of_its_own_matches():
    others = _resolved(10, "failed")
    few = _resolved(CONFIG.corridor_learning_min - 1, "signed", hs_code="090422", market="DE")
    assert pf._corridor_factor([*others, *few], "090422", "DE", CONFIG) == (1.0, None)
    enough = _resolved(CONFIG.corridor_learning_min, "signed", hs_code="090422", market="DE")
    factor, why = pf._corridor_factor([*others, *enough], "090422", "de", CONFIG)
    assert factor == 1.5 and "3/3 signed" in why


async def test_a_profit_that_cannot_be_worked_out_leaves_the_row(monkeypatch):
    monkeypatch.setattr(pf, "compute", AsyncMock(side_effect=ZeroDivisionError))
    opp = _opp()
    assert (await pf.attach(opp)) is opp and opp.profit is None
