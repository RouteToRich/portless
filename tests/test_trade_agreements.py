"""India's trade agreements: in force or only signed, the certificate that gets the lower duty, and what
the radar, the papers and the buyer's first e-mail say about it (C29)."""
from __future__ import annotations

from datetime import date, datetime, timezone
from types import SimpleNamespace

import pytest

from shared import country_profiles
from shared import trade_agreements as ta
from shared.orchestration import destination_rules, export_certs, outreach

NOW = date(2027, 1, 1)


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    destination_rules.reset_for_tests()
    for a in ta.TABLE:
        monkeypatch.delenv(f"TRADE_AGREEMENT_IN_FORCE_{a.id}", raising=False)
    yield
    destination_rules.reset_for_tests()


def _row(market, *prefs, mfn=8.0, hs="090422"):
    destination_rules._rows[f"{hs}:{market}"] = {
        "mfn_pct": mfn, "preferential": [{"agreement": n, "rate_pct": r} for n, r in prefs], "read_on": "2026-12-20"}


@pytest.mark.parametrize("market,day,name", [
    ("GB", date(2026, 7, 14), None), ("GB", date(2026, 7, 15), "India–UK CETA"),
    ("OM", date(2026, 5, 31), None), ("OM", NOW, "India–Oman CEPA"),
    ("NZ", date(2026, 10, 19), None), ("NZ", NOW, "India–New Zealand FTA"),
    ("CH", NOW, "India–EFTA TEPA"), ("AE", NOW, "India–UAE CEPA"), ("VN", NOW, "ASEAN–India FTA"),
    ("DE", NOW, None), ("US", NOW, None), ("SA", NOW, None), ("", NOW, None), (None, NOW, None)])
def test_an_agreement_counts_from_its_first_day(market, day, name):
    live = ta.in_force(market, day)
    assert (live[0].name if live else None) == name


def test_the_eu_waits_until_its_date_is_set(monkeypatch):
    assert [a.id for a in ta.waiting("DE", NOW)] == ["EU"] and ta.certificate("DE", on=NOW) is None
    monkeypatch.setenv("TRADE_AGREEMENT_IN_FORCE_EU", "2027-05-01")
    assert ta.waiting("DE", date(2027, 4, 30)) and ta.in_force("DE", date(2027, 5, 1))[0].id == "EU"
    assert "from 01 May 2027" in ta.hint("DE", NOW)
    monkeypatch.setenv("TRADE_AGREEMENT_IN_FORCE_EU", "next spring")
    assert ta.in_force("DE", date(2030, 1, 1)) == []     # a slip of the pen never lowers a duty


@pytest.mark.parametrize("name,market,ok", [
    ("India-EU Free Trade Agreement", "DE", False), ("Free Trade Agreement", "DE", False), ("CEPA", "AE", True),
    ("Comprehensive Economic and Trade Agreement", "GB", True), ("something new", "KE", True), (None, "AE", True)])
def test_a_rate_of_a_signed_agreement_is_not_believed(name, market, ok):
    assert ta.believable(name, market, NOW) is ok


def test_the_lowest_rate_in_force_is_taken():
    _row("DE", ("India-EU FTA", 0.0))
    assert destination_rules.preferential("090422", "DE") is None
    _row("MY", ("ASEAN-India FTA", 4.0), ("India-Malaysia CECA", 2.0))
    got = destination_rules.preferential("09042211", "MY")
    assert got["agreement"] == "India–Malaysia CECA" and got["rate_pct"] == 2.0 and got["certificate"].endswith("India–Malaysia CECA")


def test_no_certificate_where_nothing_can_be_saved():
    assert export_certs.agreement_for("090422", "GB").id == "GB"       # not read yet: most goods are covered
    _row("GB", mfn=0.0)
    assert export_certs.agreement_for("090422", "GB") is None          # read: no lower rate for this product
    assert export_certs.agreement_for("090422", "SG") is None          # no duty at all
    assert export_certs.agreement_for("090422", "BR") is None          # a short list only: known per product
    _row("BR", ("India-MERCOSUR PTA", 7.2))
    assert export_certs.agreement_for("090422", "BR").id == "MERCOSUR"
    assert export_certs.agreement_for(None, "GB") is None and export_certs.agreement_for("090422", "DE") is None


async def test_one_certificate_serves_as_both():
    export_certs.reset_for_tests()
    deal = SimpleNamespace(deal_id="DEAL-AGREE0000001", hs_code="29054500", market="GB", parties=[], insurance=None, packing=None)
    st = await export_certs.status(deal)
    label = next(r["label"] for r in st["required"] if r["kind"] == "preferential_coo")
    assert "India–UK CETA" in label and "declare the origin ourselves" in label
    assert {"preferential_coo", "certificate_of_origin"} <= set(st["missing"])
    await export_certs.record(deal.deal_id, "preferential_coo", number="EIC/2027/1", issued_on=None, issuer="EIC", evidence=None, by="ops")
    assert not {"preferential_coo", "certificate_of_origin"} & set((await export_certs.status(deal))["missing"])
    await export_certs.record(deal.deal_id, "preferential_coo", number=None, issued_on=None, issuer=None, evidence=None, by="ops",
                              not_needed="the buyer does not claim it")
    assert "certificate_of_origin" in (await export_certs.status(deal))["missing"]   # put aside is no proof of origin
    export_certs.reset_for_tests()


def test_the_country_profile_names_the_agreement():
    assert country_profiles.get("GB").trade_agreement == "India–UK CETA"
    assert country_profiles.get("DE").trade_agreement == "India–EU FTA (signed, not in force)"
    assert country_profiles.get("US").trade_agreement is None


def test_the_buyer_is_told_only_a_saving_that_is_real():
    deal = SimpleNamespace(hs_code="090422", market="GB")
    assert outreach.duty_fact(deal) is None
    _row("GB", ("CETA", 0.0), mfn=8.0)
    line = outreach.duty_fact(deal)
    assert "United Kingdom at 0% import duty instead of 8%" in line and "India–UK CETA" in line
    _row("GB", ("CETA", 0.0), mfn=0.5)
    assert outreach.duty_fact(deal) is None
    _row("DE", ("India-EU FTA", 0.0))
    assert outreach.duty_fact(SimpleNamespace(hs_code="090422", market="DE")) is None


def test_old_duty_facts_are_read_again():
    assert ta.started_after("NZ", date(2026, 10, 1), NOW) and not ta.started_after("NZ", date(2026, 11, 1), NOW)
    assert not ta.started_after("DE", date(2026, 1, 1), NOW)


async def test_the_portal_is_asked_again_after_the_start(monkeypatch):
    from services.trade_min import profit_inputs as pi
    pi.reset_for_tests()
    asked: list = []

    async def ask(name, req):
        asked.append(req["countries"])
        return {"requirements": []}

    monkeypatch.setattr(pi, "_ask", ask)
    monkeypatch.setattr(pi, "_age_days", lambda d: 1.0)
    pi._facts["asked:trade_portal:090422:NZ"] = {"at": datetime(2026, 10, 10, tzinfo=timezone.utc).isoformat()}
    pi._facts["asked:trade_portal:090422:AU"] = {"at": datetime(2026, 10, 10, tzinfo=timezone.utc).isoformat()}
    await pi._step_trade_portal([SimpleNamespace(hs_code="090422", market=m) for m in ("NZ", "AU", "US")], False)
    assert asked == [["NZ"]]
    pi.reset_for_tests()


async def test_the_certificate_application_names_the_agreement():
    from services.docugen import service as docs
    f = {"hs_code": "090422", "market": "GB"}

    def common() -> dict:
        return {"buyer": {"address": "x"}, "goods": [{"hs_code": "090422"}]}

    ctx, _, _ = await docs._coo(SimpleNamespace(country_of_origin="India", coo_chamber=None), f, common())
    assert ctx["agreement"].id == "GB" and ctx["chamber_name"] == "Export Inspection Council (EIC)"
    ctx, _, _ = await docs._coo(SimpleNamespace(country_of_origin="India", coo_chamber=None), {**f, "market": "US"}, common())
    assert ctx["agreement"] is None and "FIEO" in ctx["chamber_name"]
