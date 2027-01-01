"""Money worked out by hand and compared to the cent. Written for the mistakes scripts/mutation_check.py put into the
money modules and no test noticed (TRACKER C34): edges of a comparison, a default nobody set, a sign."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

import pytest
from mongomock_motor import AsyncMongoMockClient

from agents.negotiation_agent import pricing
from services.escrow_guard import journal
from shared import currency, fx_rates, price_reader
from shared.orchestration import chargebacks, escrow_interest, order_lines, trade_costs

NOW = datetime(2027, 1, 10, 12, tzinfo=timezone.utc)
D = [NOW + timedelta(days=n) for n in range(6)]


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    fx_rates.reset_for_tests()
    escrow_interest.reset_for_tests()
    chargebacks.set_collection_for_tests(None)
    yield
    fx_rates.reset_for_tests()
    escrow_interest.reset_for_tests()
    chargebacks.set_collection_for_tests(None)


# ── prices of an offer ──────────────────────────────────────────────────────

def _buyer(**kw):
    return pricing.buyer_band(**{**dict(buyer_offer=900.0, supplier_price=800.0, costs=100.0, floor_pct=10.0, target_pct=25.0,
                                        last_offer_to_buyer=None, round_no=0, max_rounds=4), **kw})


@pytest.mark.parametrize("offer,low,high,price,why", [
    (900.0, 1000.0, 1200.0, 1200.0, "anchor at the ideal"),       # below the floor of 900 / 0.9 = 1,000
    (1000.0, 1000.0, 1200.0, 1100.0, "halfway"),                  # exactly the floor is enough to meet halfway
    (1100.0, 1100.0, 1200.0, 1150.0, "halfway"),
    (1200.0, 1200.0, 1200.0, 1200.0, "meet the buyer's own"),     # exactly the ideal price of 900 / 0.75
    (1300.0, 1300.0, 1300.0, 1300.0, "meet the buyer's own"),
])
def test_first_price_to_a_buyer(offer, low, high, price, why):
    band = _buyer(buyer_offer=offer)
    assert (band.low, band.high, band.recommended, band.final_offer) == (low, high, price, False) and why in band.basis


@pytest.mark.parametrize("round_no,price,final", [(0, 1100.0, False), (2, 1100.0, False), (3, 1000.0, True), (4, 1000.0, True)])
def test_later_prices_to_a_buyer_split_the_gap_until_the_last_round(round_no, price, final):
    band = _buyer(last_offer_to_buyer=1200.0, round_no=round_no)
    assert (band.low, band.high, band.recommended, band.final_offer) == (1000.0, 1200.0, price, final)


@pytest.mark.parametrize("last,final", [(1001.9, True), (1002.1, False), (1010.0, False)])
def test_a_gap_of_a_fifth_of_a_percent_makes_the_offer_final(last, final):
    assert _buyer(last_offer_to_buyer=last).final_offer is final


def test_costs_that_grow_with_the_price_raise_the_floor():
    band = _buyer(pct_costs=5.0)
    assert band.low == pytest.approx(900 / 0.85, abs=0.01) and band.high == pytest.approx(900 / 0.70, abs=0.01)


def _supplier(**kw):
    return pricing.supplier_band(**{**dict(supplier_quote=1000.0, ceiling=1100.0, last_offer_to_supplier=None, round_no=0, max_rounds=4), **kw})


def test_first_price_to_a_supplier():
    band = _supplier()
    assert (band.low, band.high, band.recommended, band.final_offer) == (920.0, 1000.0, 960.0, False) and "4% under" in band.basis
    tight = _supplier(ceiling=900.0)     # 900 x 0.98
    assert (tight.low, tight.high, tight.recommended) == (882.0, 900.0, 882.0) and "above our ceiling" in tight.basis
    assert "room to move" in _supplier(ceiling=1000.0).basis


@pytest.mark.parametrize("last,round_no,price,final", [
    (900.0, 1, 950.0, False), (900.0, 3, 1000.0, True), (998.1, 1, 999.05, True), (997.9, 1, 998.95, False)])
def test_later_prices_to_a_supplier(last, round_no, price, final):
    band = _supplier(last_offer_to_supplier=last, round_no=round_no)
    assert (band.low, band.high, band.recommended, band.final_offer) == (last, 1000.0, price, final)


def test_the_range_of_the_first_mail_is_rounded_up_to_five():
    band = pricing.PriceBand(1001.0, 1200.0, 1101.0, False, "")
    assert pricing.indicative_range(band) == (1055.0, 1105.0)        # 1,101 - 50 = 1,051
    assert pricing.indicative_range(band, floor=901.0) == (1005.0, 1105.0)
    assert pricing.indicative_range(pricing.PriceBand(1100.0, 1100.0, 1100.0, True, "")) == (1100.0, 1100.0)


def test_the_steps_down_to_the_walk_away_price():
    steps = pricing.concession_ladder(ask=1200.0, walk_away=1000.0)
    assert [(s["move"], s["price"], s["concede_usd"]) for s in steps["steps"]] == [(1, 1100.0, 100.0), (2, 1040.0, 60.0), (3, 1000.0, 40.0)]
    two = pricing.concession_ladder(ask=1200.0, walk_away=1000.0, counter=1100.0, moves=2)
    assert [s["price"] for s in two["steps"]] == [1140.0, 1100.0] and "meets the buyer's counter" in two["note"]
    assert "meets the buyer's counter" in pricing.concession_ladder(ask=1200.0, walk_away=1000.0, counter=1000.0)["note"]
    low = pricing.concession_ladder(ask=1200.0, walk_away=1000.0, counter=900.0)
    assert low["stop"] == 1000.0 and "do not go lower" in low["note"]
    assert pricing.concession_ladder(ask=1000.0, walk_away=1000.0)["steps"] == []
    for bad in ({"ask": 0.0, "walk_away": 5.0}, {"ask": 5.0, "walk_away": 0.0}):
        with pytest.raises(ValueError):
            pricing.concession_ladder(**bad)
    assert pricing.concession_ladder(ask=1.0, walk_away=0.5)["stop"] == 0.5


def test_a_price_just_outside_the_band_still_fits():
    band = pricing.PriceBand(1000.0, 1200.0, 1100.0, False, "")      # half a percent of 1,200 = 6
    assert [band.contains(p) for p in (993.9, 994.0, 1206.0, 1206.1)] == [False, True, True, False]
    assert [pricing.PriceBand(10.0, 20.0, 15.0, False, "").contains(p) for p in (8.9, 9.0, 21.0, 21.1)] == [False, True, True, False]
    assert [band.clamp(p) for p in (900.0, 1100.126, 1300.0)] == [1000.0, 1100.13, 1200.0]


# ── the books ───────────────────────────────────────────────────────────────

def _tranche(n, amount, day=None, **kw):
    return NS(**{**dict(tranche_id=f"T{n}", trigger=f"STEP{n}", amount=amount, pct=0.4, status="RELEASED" if day else "PENDING",
                        released_at=day, ext_ref=None), **kw})


def _hold(**kw):
    return NS(**{**dict(deal_id="D", escrow_id="E", currency="USD", provider="tazapay", amount=1000.0, funded_amount=1000.0,
                        funded_at=D[0], status="FUNDED", shortfall=0.0, ext_ref="X", fee_pct=None, fees_total=0.0, released_total=0.0,
                        refunded_total=0.0, tranches=[], money_back=[], provider_payload={}, updated_at=D[5]), **kw})


def _ledger(**kw):
    return NS(**{**dict(supplier_owed=None, outstanding=0.0, payouts=[], portless_costs={}, portless_costs_basis={}, issues=[]), **kw})


def _rows(j, *events):
    return [(e.event, e.debit, e.credit, e.amount) for e in j.entries if not events or e.event.startswith(events)]


def test_every_posting_of_an_order():
    hold = _hold(tranches=[_tranche(2, None, D[2]), _tranche(1, 300.0, D[1]), _tranche(3, 300.0)], fees_total=14.0, released_total=700.0)
    charged = [{"kind": "short_loaded", "amount_usd": 30.0, "reason": "less", "ref": "R1"}, {"kind": "reinspection", "amount_usd": 20.0}]
    payouts = [NS(payout_id="P2", kind="balance", status="COMPLETED", amount=100.0, completed_at=D[4], created_at=D[2], ext_ref="B2", payee_id="S"),
               NS(payout_id="P1", kind="advance", status="COMPLETED", amount=200.0, completed_at=None, created_at=D[3], ext_ref=None, payee_id="S"),
               NS(payout_id="P0", kind="advance", status="FAILED", amount=99.0, completed_at=None, created_at=D[1], ext_ref=None, payee_id="S")]
    j = journal.journal_from(hold, _ledger(supplier_owed=500.0, outstanding=300.0, payouts=payouts, portless_costs={"ocean_freight": 80.0}),
                             now=D[5], chargebacks=charged)
    assert _rows(j) == [
        ("escrow_funded", "escrow_trust", "buyer_deposits", 1000.0),
        ("po_issued", "cogs", "supplier_payable", 550.0),                       # 500 still owed + 50 charged back
        ("tranche_released:T1", "portless_cash", "escrow_trust", 294.0),        # 2 % fee = 14 of 700
        ("provider_fee:T1", "provider_fees", "escrow_trust", 6.0),
        ("revenue_recognised:T1", "buyer_deposits", "sales_revenue", 300.0),
        ("tranche_released:T2", "portless_cash", "escrow_trust", 392.0),        # 40 % of 1,000 when no amount is stored
        ("provider_fee:T2", "provider_fees", "escrow_trust", 8.0),
        ("revenue_recognised:T2", "buyer_deposits", "sales_revenue", 400.0),
        ("supplier_chargeback:short_loaded", "supplier_payable", "cogs", 30.0),
        ("supplier_chargeback:reinspection", "supplier_payable", "trade_costs", 20.0),
        ("trade_cost:ocean_freight", "trade_costs", "service_payables", 80.0),
        ("supplier_payout:advance", "supplier_payable", "portless_cash", 200.0),
        ("supplier_payout:balance", "supplier_payable", "portless_cash", 100.0)]
    assert [e.seq for e in j.entries] == list(range(1, 14)) and j.entries[1].at == D[1]
    assert j.balanced and j.debits_total == j.credits_total == 3380.0
    assert j.balances == {"escrow_trust": 300.0, "buyer_deposits": -300.0, "portless_cash": 386.0, "provider_fees": 14.0, "sales_revenue": -700.0,
                          "cogs": 520.0, "supplier_payable": -200.0, "trade_costs": 60.0, "service_payables": -80.0, "fx_gain_loss": 0.0,
                          "interest_income": 0.0}


def test_the_books_say_when_the_escrow_does_not_fit():
    assert journal.journal_from(_hold(), _ledger(outstanding=1000.0), now=NOW).issues == []
    assert journal.journal_from(_hold(), _ledger(outstanding=999.99), now=NOW).balanced
    bad = journal.journal_from(_hold(), _ledger(outstanding=999.0, issues=["x"]), now=NOW)
    assert not bad.balanced and bad.issues == ["escrow_trust balance 1000.00 != ledger outstanding 999.00", "ledger: x"]
    unfunded = journal.journal_from(_hold(funded_amount=None, status="PENDING"), _ledger(outstanding=5.0), now=NOW)
    assert unfunded.entries == [] and unfunded.balanced
    assert _rows(journal.journal_from(_hold(funded_amount=None), _ledger(outstanding=1000.0), now=NOW))[0][3] == 1000.0


def test_interest_is_income_only_when_it_is_ours():
    rows = [{"interest_id": "I1", "belongs_to": "portless", "amount_usd": 7.0, "at": D[1].isoformat(), "period": "Dec", "ref": "S1"},
            {"interest_id": "I2", "belongs_to": "buyer", "amount_usd": 3.0}]
    j = journal.journal_from(_hold(), _ledger(outstanding=1000.0), now=NOW, interest=rows)
    assert _rows(j, "escrow_interest") == [("escrow_interest:I1", "portless_cash", "interest_income", 7.0),
                                           ("escrow_interest:I2", "portless_cash", "buyer_deposits", 3.0)]
    ours, theirs = j.entries[1:]
    assert ours.memo == "Interest on escrow funds Dec" and ours.at == D[1] and theirs.memo.endswith("owed to the buyer") and theirs.at is None


def test_money_that_went_back():
    part = [NS(status="PAID", paid_by="bank", paid_at=D[3], kind="partly_bad", amount=40.0, ref="B", money_back_id="M1", reason="bad"),
            NS(status="PAID", paid_by="escrow", paid_at=D[2], kind="short_loaded", amount=60.0, ref=None, money_back_id="M2", reason="less"),
            NS(status="ASKED", paid_by=None, paid_at=None, kind="partly_bad", amount=5.0, ref=None, money_back_id="M3", reason="")]
    hold = _hold(money_back=part, refunded_total=160.0, status="REFUNDED", provider_payload={"refund": {"refunded_at": D[4].isoformat()}})
    j = journal.journal_from(hold, _ledger(outstanding=840.0), now=NOW)
    assert _rows(j, "money_back", "refund") == [("money_back:partly_bad", "sales_revenue", "portless_cash", 40.0),
                                                ("money_back:short_loaded", "buyer_deposits", "escrow_trust", 60.0),
                                                ("refund_to_buyer", "buyer_deposits", "escrow_trust", 100.0)]
    assert j.balanced and j.entries[-1].at == D[4] and j.entries[2].ref == "M2"
    hold.refunded_total = 60.0
    assert _rows(journal.journal_from(hold, _ledger(outstanding=940.0), now=NOW), "refund") == []
    assert journal.journal_from(_hold(refunded_total=1.0, status="REFUNDED"), _ledger(outstanding=999.0), now=NOW).entries[-1].at == D[5]


def test_the_fee_of_one_stage():
    assert journal._fee_share(NS(fee_pct=1.5), 300.0) == 4.5
    assert journal._fee_share(NS(fee_pct=None, fees_total=0.5, released_total=0.5), 0.5) == 0.5
    assert journal._fee_share(NS(fee_pct=None, fees_total=0.0, released_total=10.0), 5.0) == 0.0
    assert journal._fee_share(NS(fee_pct=None, fees_total=5.0, released_total=0.0), 5.0) == 0.0
    b = journal._Builder("USD")
    for amount in (0.0, None, 0.01, -1.0):
        b.add(None, "e", "cogs", "supplier_payable", amount)
    assert [e.amount for e in b.entries] == [0.01]


# ── exchange rates ──────────────────────────────────────────────────────────

def test_the_dollar_pegs_and_the_limits_of_a_rate():
    assert fx_rates.PEGS == {"AED": 3.6725, "SAR": 3.75, "QAR": 3.64, "OMR": 0.3845, "BHD": 0.376}
    for cur, (lo, hi) in {"INR": (60, 130), "QAR": (3, 4.5), "MYR": (3, 6), "CNY": (5, 9), "EUR": (0.6, 1.4)}.items():
        assert fx_rates.plausible(cur, lo) and fx_rates.plausible(cur.lower(), hi)
        assert not fx_rates.plausible(cur, lo - 0.01) and not fx_rates.plausible(cur, hi + 0.01)


def test_a_rate_is_fresh_for_seven_days():
    for days, minutes, fresh in ((7, 0, True), (7, 1, False), (0, 0, True)):
        assert fx_rates._fresh({"as_of": (NOW - timedelta(days=days, minutes=minutes)).isoformat()}, NOW) is fresh
    assert fx_rates._fresh({}, NOW) is False


def test_a_pegged_currency_has_a_rate_of_its_own(monkeypatch):
    monkeypatch.setenv("FX_PEGS_ENABLED", "true")
    assert fx_rates.cached("aed") == {"currency": "AED", "rate": 3.6725, "source": "peg", "as_of": None, "kind": "peg"}
    assert fx_rates.cached("EUR") is None and fx_rates.has_rate("usd") and not fx_rates.has_rate("EUR")
    monkeypatch.setenv("FX_RATE_AED", "3.7")
    assert fx_rates.cached("AED")["kind"] == "setting"
    monkeypatch.setenv("FX_RATE_AED", "37")                           # a typo is refused, the peg stays
    assert fx_rates.cached("AED")["kind"] == "peg"
    monkeypatch.setenv("FX_PEGS_ENABLED", "false")
    assert fx_rates.cached("AED") is None


async def test_a_peg_that_moved_is_reported(monkeypatch):
    monkeypatch.setattr(fx_rates, "_collection", lambda: None)
    monkeypatch.setenv("FX_PEGS_ENABLED", "true")
    told = AsyncMock()
    monkeypatch.setattr("shared.telegram.send_message", told)
    await fx_rates.record("SAR", 3.76, source="bank", by="ops", as_of=NOW)            # 0.267 % away
    await fx_rates.record("AED", 3.70, source="bank", by="ops", as_of=NOW)            # 0.749 %
    out = await fx_rates.monthly_peg_check(NOW)
    assert out["moved"] == ["AED"] and {c["currency"]: c["deviation_pct"] for c in out["checked"]} == {"AED": 0.749, "SAR": 0.267}
    assert "AED recorded 3.7 vs peg 3.6725" in told.await_args.args[0] and "SAR" not in told.await_args.args[0]
    assert await fx_rates.monthly_peg_check(NOW + timedelta(days=29)) is None
    assert await fx_rates.monthly_peg_check(NOW + timedelta(days=30)) is not None


@pytest.mark.parametrize("store", ["memory", "mongo"])
async def test_the_newest_rate_wins(store, monkeypatch):
    col = AsyncMongoMockClient()["t"]["fx"] if store == "mongo" else None
    monkeypatch.setattr(fx_rates, "_collection", lambda: col)
    for day, rate in ((2, 0.92), (3, 0.93), (1, 0.91)):
        await fx_rates.record("EUR", rate, source="ECB", by="ops", as_of=D[day])
    await fx_rates.record("GBP", 0.8, source="ECB", by="ops", as_of=D[5])
    assert (await fx_rates.latest("eur"))["rate"] == 0.93
    assert [r["rate"] for r in await fx_rates.history("eur")] == [0.93, 0.92, 0.91]
    assert [r["rate"] for r in await fx_rates.history(limit=2)] == [0.8, 0.93]


async def test_the_rates_are_fetched_once_a_day(monkeypatch):
    monkeypatch.setenv("FX_REFERENCE_AUTO_REFRESH", "true")
    fetch = AsyncMock(return_value={"ok": True})
    monkeypatch.setattr(fx_rates, "refresh_from_source", fetch)
    assert await fx_rates.daily_refresh(NOW) == {"ok": True}
    assert await fx_rates.daily_refresh(NOW + timedelta(hours=23, minutes=59)) is None
    assert await fx_rates.daily_refresh(NOW + timedelta(hours=24)) == {"ok": True}


@pytest.mark.parametrize("code,ok", [("EUR", True), ("EURO", False), ("EU", False), ("USD", False)])
async def test_only_a_currency_code_is_recorded(code, ok, monkeypatch):
    monkeypatch.setattr(fx_rates, "_collection", lambda: None)
    if ok:
        assert (await fx_rates.record(code, 0.9, source="ECB", by="ops"))["rate"] == 0.9
    else:
        with pytest.raises(ValueError):
            await fx_rates.record(code, 0.9, source="ECB", by="ops")


# ── the currency of a party ─────────────────────────────────────────────────

def test_each_country_is_written_to_in_the_currency_we_have_a_rate_for(monkeypatch):
    monkeypatch.setattr(fx_rates, "has_rate", lambda c: c in ("EUR", "AED"))
    for country, cur in (("IN", "INR"), ("India", "INR"), ("bharat", "INR"), ("de", "EUR"), ("AE", "AED"), ("GB", "USD"), ("Germany", "USD"), (None, "USD")):
        assert currency.party_currency(country) == cur, country
    monkeypatch.setattr("shared.country_profiles.get", lambda iso: NS(currency="EUR", convertible=iso == "XA"))
    assert currency.party_currency("XA") == "EUR" and currency.party_currency("XB") == "USD"
    monkeypatch.setattr("shared.country_profiles.get", lambda iso: None)
    assert currency.party_currency("XA") == "USD"


async def test_the_rupee_rate_falls_back_step_by_step(monkeypatch):
    monkeypatch.setattr(fx_rates, "_collection", lambda: None)
    monkeypatch.setattr("agents.negotiation_agent.market_intel.get_usd_inr_rate", AsyncMock(return_value=95.5))
    assert await currency.usd_rate("USD") == 1.0 and await currency.usd_rate("INR") == 95.5
    monkeypatch.setattr("agents.negotiation_agent.market_intel.get_usd_inr_rate", AsyncMock(side_effect=RuntimeError("down")))
    monkeypatch.setattr("agents.negotiation_agent.config.settings", NS(fallback_usd_inr_rate=94.0))
    assert await currency.usd_rate("INR") == 94.0 and currency.fallback_rate("EUR") is None
    monkeypatch.setattr("agents.negotiation_agent.config.settings", NS())
    assert currency.fallback_rate("INR") == 96.0
    await fx_rates.record("INR", 97.0, source="RBI", by="ops")
    assert currency.fallback_rate("INR") == 97.0
    assert await currency.usd_rate("EUR") is None
    await fx_rates.record("EUR", 0.9, source="ECB", by="ops")
    assert await currency.usd_rate("EUR") == 0.9


async def test_the_console_names_where_a_rate_comes_from(monkeypatch):
    monkeypatch.setattr(fx_rates, "_collection", lambda: None)
    live = AsyncMock(return_value=95.5)
    monkeypatch.setattr("agents.negotiation_agent.market_intel.fetch_usd_inr_rate", live)
    assert await currency.rate_info() == {"currency": "INR", "rate": 95.5, "source": "live"}
    assert await currency.rate_info("EUR") == {"currency": "EUR", "rate": None, "source": "none"}
    live.return_value = None
    assert (await currency.rate_info())["source"] == "fallback"
    await fx_rates.record("INR", 97.0, source="RBI", by="ops")
    info = await currency.rate_info()
    assert (info["rate"], info["source"], info["reference"]) == (97.0, "reference", "RBI")


def test_money_in_two_currencies():
    assert currency.money(910, "INR", 96.0) == "INR 87,360 (USD 910.00)"
    assert currency.money(910, "USD", 96.0) == currency.money(910, "INR") == "USD 910.00"
    assert currency.money("?") == "USD ?"
    assert currency.rate_note("INR", 96.0).startswith("INR figures are at 96.00 INR per USD")
    assert currency.rate_note("USD", 1.0) == currency.rate_note("INR", None) == ""
    for text, cur in (("Rs 900", "INR"), ("USD 9", "USD"), ("Rs 900 or USD 9", None), ("nine", None), ("", None)):
        assert currency.quoted_currency(text) == cur


# ── what is added to and taken from the supplier ────────────────────────────

@pytest.mark.parametrize("store", ["memory", "mongo"])
async def test_what_a_supplier_is_charged(store):
    chargebacks.set_collection_for_tests(AsyncMongoMockClient()["t"]["cb"] if store == "mongo" else None)
    assert await chargebacks.record("D", "reinspection", 0.0, reason="x") is None
    first = await chargebacks.record("D", "reinspection", 100.005, reason="x", ref="R1", leg_id="L1")
    assert (await chargebacks.record("D", "reinspection", 50.0, reason="x", ref="R1", leg_id="L1"))["chargeback_id"] == first["chargeback_id"]
    await chargebacks.record("D", "short_loaded", 0.5, reason="x", ref="R1", leg_id="L1")        # another kind
    await chargebacks.record("D", "reinspection", 20.25, reason="x", ref="R1", leg_id="L2")       # another supplier
    await chargebacks.record("D", "reinspection", 7.0, reason="x")
    await chargebacks.record("D", "reinspection", 7.0, reason="x")                                # no reference: two visits
    await chargebacks.record("OTHER", "reinspection", 999.0, reason="x", ref="R1")
    assert await chargebacks.by_leg("D") == {"L1": 100.5, "L2": 20.25} and await chargebacks.total("D") == 134.75
    assert await chargebacks.net_owed("D", 1000.0) == 865.25 and await chargebacks.net_owed("D", 100.0) == 0.0
    assert await chargebacks.net_owed("D", None) is None
    await chargebacks.withdraw("D", "R1")
    assert await chargebacks.total("D") == 14.0 and await chargebacks.total("OTHER") == 999.0
    await chargebacks.close("D", "ended")
    assert await chargebacks.total("D") == 0.0 and await chargebacks.total("OTHER") == 999.0


async def test_what_a_second_inspection_costs(monkeypatch):
    sheet = {"quantity_mt": 20.0, "inspection_phases": 2, "lines": [{"key": "x"}, {"key": "inspection", "usd_per_mt": 31.117}]}
    monkeypatch.setattr("agents.negotiation_agent.repository.get_repository",
                        lambda: NS(get_session_by_deal=AsyncMock(side_effect=lambda _d: NS(cost_sheet=sheet))))
    monkeypatch.setattr("shared.orchestration.landed_cost.inspection_usd_per_shipment", lambda: 350.123)
    cost = chargebacks.reinspection_cost
    assert await cost("D", NS(provider_payload={"fee_usd": 0, "total_usd": 280.456})) == 280.46
    assert await cost("D", NS(provider_payload={"fee_usd": 0.5})) == 0.5
    assert await cost("D") == 311.17                                   # 31.117 x 20 / 2
    sheet.pop("inspection_phases")
    assert await cost("D") == 622.34
    sheet["quantity_mt"] = 0
    assert await cost("D") == 350.12


async def test_only_our_own_interest_counts(monkeypatch):
    monkeypatch.setattr(escrow_interest, "_collection", lambda: None)
    for amount, owner in ((10.126, "portless"), (0.5, "portless"), (99.0, "buyer")):
        row = await escrow_interest.record("D", amount, period=None, ref=" S ", belongs_to=owner, by="ops")
    await escrow_interest.record("OTHER", 5.0, period=None, ref="S", belongs_to="portless", by="ops")
    assert row["ref"] == "S" and await escrow_interest.income("D") == 10.63 and len(await escrow_interest.listed("D")) == 3
    with pytest.raises(ValueError, match="above 0"):
        await escrow_interest.record("D", 0.004, period=None, ref="S", belongs_to="buyer", by="ops")


# ── costs ───────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("mt,small,large,fill,spare,suggest", [
    (0.0, 0, 0, 0.0, 0.0, 0.0), (10.0, 1, 0, 50.0, 10.0, 10.0), (15.0, 1, 0, 75.0, 5.0, 0.0), (20.0, 1, 0, 100.0, 0.0, 0.0),
    (21.0, 0, 1, 95.5, 1.0, 0.0), (22.0, 0, 1, 100.0, 0.0, 0.0), (40.0, 2, 0, 100.0, 0.0, 0.0), (42.0, 1, 1, 100.0, 0.0, 0.0),
    (44.0, 0, 2, 100.0, 0.0, 0.0)])
def test_the_cheapest_containers(mt, small, large, fill, spare, suggest):
    p = trade_costs.container_plan(mt)
    assert (p["containers_20"], p["containers_40"], p["fill_pct"], p["spare_mt"], p["fill_suggestion_mt"]) == (small, large, fill, spare, suggest)


def test_light_goods_fill_more_containers():
    p = trade_costs.container_plan(30.0, 10.0)                          # 10 t and 11 t per box
    assert (p["containers_20"], p["containers_40"], p["capacity_mt"], p["mt_per_20"], p["mt_per_40"]) == (3, 0, 30.0, 10.0, 11.0)


def test_the_road_to_the_port():
    assert trade_costs.exw_to_fob(900.0, "FOB") == trade_costs.exw_to_fob(900.0, None) == 900.0
    assert trade_costs.exw_to_fob(900.0, "exw", 200.0) == 909.9          # (200 x 3.5 + 250) / 96
    assert trade_costs.exw_to_fob(900.0, "EXW") == 924.48                # 600 km when unknown


def _sheet(**kw):
    return trade_costs.build(**{**dict(quantity_mt=10.0, market="AE", freight_usd_per_mt=50.0, freight_is_quote=True, qc_usd_per_mt=30.0,
                                       qc_is_quote=True, supplier_address=None, usd_inr_rate=100.0), **kw})


def test_the_cost_sheet_line_by_line():
    lines = {x.key: x for x in _sheet(supplier_price_basis="EXW").lines}
    assert {k: lines[k].usd_per_mt for k in ("inland_transport", "origin_handling", "customs_agent", "export_documents", "ocean_freight", "inspection")} == {
        "inland_transport": 23.5, "origin_handling": 18.0, "customs_agent": 15.0, "export_documents": 12.0, "ocean_freight": 50.0, "inspection": 30.0}
    fob = {x.key: x for x in _sheet().lines}
    assert fob["inland_transport"].usd_per_mt == fob["origin_handling"].usd_per_mt == 0.0
    assert {x.key: x for x in _sheet(quantity_mt=0).lines}["customs_agent"].usd_per_mt == 7.5     # 20 t when unknown
    assert {x.key: x for x in _sheet(quantity_mt=0.5).lines}["customs_agent"].usd_per_mt == 300.0


def test_an_empty_sheet_costs_nothing():
    assert trade_costs._nums(None) == trade_costs._nums({}) == (0.0, 0.0)
    assert trade_costs._nums({"fixed_usd_per_mt": 9, "pct_of_price": 2}) == (9.0, 2.0)
    assert trade_costs.net_margin_pct({}, 0, 5) == 0.0 and trade_costs.net_margin_pct({}, 0.5, 0.25) == 50.0
    assert trade_costs.net_margin_pct({"fixed_usd_per_mt": 50, "pct_of_price": 2}, 1000.0, 800.0) == 13.0


# ── several products ────────────────────────────────────────────────────────

def _line(**kw):
    return order_lines.OrderLine(**{**dict(product="Rice", hs_code="1006.30", quantity_mt=10, buyer_price=1000, supplier_price=800), **kw})


def test_a_code_of_four_to_ten_digits_and_a_list_of_twelve():
    assert _line(hs_code="1006").hs_code == "1006" and _line(hs_code="1006302011").hs_code == "1006302011"
    for bad in ("10063020111", "100.", "10a6"):
        with pytest.raises(ValueError):
            _line(hs_code=bad)
    many = [_line(product=f"Rice {n}") for n in range(13)]
    assert [x.line_no for x in order_lines.prepare(many[:12])] == list(range(1, 13))
    for bad in (many, [], [_line(supplier_price=1000)], [_line(), _line(product="rice")]):
        with pytest.raises(order_lines.OrderLinesError):
            order_lines.prepare(bad)


def test_prices_per_product_follow_the_agreed_average():
    lines = [_line(), _line(product="Salt", hs_code="250100", quantity_mt=30, buyer_price=200, supplier_price=100)]
    assert order_lines.average(lines, "buyer") == 400.0 and order_lines.total_mt(lines) == 40.0 and order_lines.main_code(lines) == "100630"
    rows = order_lines.priced(lines, "buyer", 440.0)
    assert [(r["unit_price"], r["amount"]) for r in rows] == [(1100.0, 11000.0), (220.0, 6600.0)] and order_lines.amount(rows) == 17600.0


async def test_the_margin_of_each_product(monkeypatch):
    deal = NS(deal_id="D", status="DRAFT", order_lines=[_line(line_no=1), _line(line_no=2, product="Salt", quantity_mt=30, buyer_price=200, supplier_price=190)])
    monkeypatch.setattr(order_lines, "_in_the_way", AsyncMock(return_value=None))
    monkeypatch.setattr("services.dealmaker.repository.get_repository", lambda: NS(get_pi_by_deal=AsyncMock(return_value=None), get_po_by_deal=AsyncMock(return_value=None)))
    monkeypatch.setattr("shared.orchestration.compliance.get_record", AsyncMock(return_value=NS(loading=None)))
    sheet = {"fixed_usd_per_mt": 50.0, "pct_of_price": 2.0}
    monkeypatch.setattr("agents.negotiation_agent.repository.get_repository", lambda: NS(get_session_by_deal=AsyncMock(return_value=NS(cost_sheet=sheet))))
    v = await order_lines.view(deal)
    assert [(r["margin_usd"], r["margin_pct"], r["loses_money"]) for r in v["lines"]] == [(1300.0, 13.0, False), (-1320.0, -22.0, True)]
    assert (v["total_sell"], v["total_buy"], v["average_sell"], v["average_buy"], v["costs_known"]) == (16000.0, 13700.0, 400.0, 342.5, True)
    sheet.clear()
    bare = await order_lines.view(deal)
    assert [r["margin_usd"] for r in bare["lines"]] == [2000.0, 300.0] and bare["costs_known"] is False


# ── prices in a mail ────────────────────────────────────────────────────────

def test_from_ten_thousand_dollars_it_is_the_price_of_the_lot():
    assert "500 per MT" in price_reader.per_mt("USD 10,000 for 20 MT")
    assert "per MT" not in price_reader.per_mt("USD 9,999 for 20 MT")
    assert "60 per MT" in price_reader.per_mt("total USD 1,200 for 20 MT")


# ── what the mistake check of 2027-01-01 found untested ─────────────────────

def test_the_exchange_gain_says_how_it_was_worked_out():
    def one(rate):
        pay = NS(payout_id="P", status="COMPLETED", kind="final", amount=1000.0, completed_at=D[2], created_at=D[1], ext_ref=None, payee_id="S")
        j = journal.journal_from(_hold(), _ledger(outstanding=1000.0, payouts=[pay]), now=NOW, fx={"po": 90.0, "payout": {"P": rate}})
        return [(e.event, e.at, e.memo) for e in j.entries if e.event.startswith("fx_")]
    assert one(95.0) == [("fx_gain:P", D[2], "Exchange gain — INR 95,000.00 at 95.0 (PO rate 90.0)")]
    assert one(85.0) == [("fx_loss:P", D[2], "Exchange loss — INR 85,000.00 at 85.0 (PO rate 90.0)")]
    assert one(90.0) == [] == one(None)


def test_the_price_of_each_of_several_inspections():
    lines = {x.key: x for x in _sheet(inspection_types=["DUPRO", "PSI"], qc_usd_per_mt=0.5).lines}
    assert lines["inspection"].usd_per_mt == 1.0 and lines["inspection"].note == "2 inspections, 5.0 USD each"
    assert lines["value_added_services"].usd_per_mt == 0.07                     # 15 % of the 0.5 for the extra one
    assert "value_added_services" not in {x.key for x in _sheet().lines}


def test_half_a_tonne_is_a_loading():
    deal = NS(order_lines=[_line(line_no=1), _line(line_no=2, product="Salt")])
    given = [{"line_no": 1, "loaded_mt": 0.5}, {"line_no": 2, "loaded_mt": 0}]
    assert order_lines.loaded_lines(deal, given) == [{"line_no": 1, "loaded_mt": 0.5}, {"line_no": 2, "loaded_mt": 0.0}]
    given[0]["loaded_mt"] = 0
    with pytest.raises(order_lines.OrderLinesError, match="nothing was loaded"):
        order_lines.loaded_lines(deal, given)


def test_only_part_of_an_export_incentive_is_counted():
    line = {x.key: x for x in _sheet(incentive_pct=2.0).lines}["export_incentive"]
    assert line.pct_of_price == -1.8 and line.note.startswith("2 % of FOB")
