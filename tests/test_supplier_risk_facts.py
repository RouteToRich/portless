"""Refused shipments and APEDA's exporter list in the company check (C28)."""
from __future__ import annotations

import asyncio
from datetime import UTC, date, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from services.trade_min import pair_match, relationships, validation
from services.trade_min.schemas import CounterpartyRecord, CounterpartyValidation, SellerCandidate
from shared.orchestration import matchmaking, refusals
from tests.factories import make

TODAY = datetime.now(UTC).date()


def _refusal(exporter, days=30, **kw):
    return {"country": "JP", "authority": "mhlw", "date": (TODAY - timedelta(days=days)).isoformat(), "product": "CUMIN SEEDS",
            "hazard": "irradiated", "reference": f"r{days}", "exporter": exporter, **kw}


@pytest.fixture(autouse=True)
def _rows(monkeypatch):
    refusals.reset_for_tests()
    monkeypatch.setenv("REGISTRATION_CHECKS_ENABLED", "true")
    yield
    refusals.reset_for_tests()


def _seller(name="Gandhi Spices Private Limited", hs="090931", **kw):
    return make(SellerCandidate, company_name=name, hs_code=hs, country="IN", **{"validation": None, "flags": [], **kw})


def _registry(monkeypatch, answers):
    asked = AsyncMock(return_value=answers)
    monkeypatch.setattr(validation, "_connector", lambda n: SimpleNamespace(quote=asked) if n == "apify_registry_lookup" else None)
    return asked


async def test_a_refused_shipment_is_named_and_costs_trust(monkeypatch):
    _registry(monkeypatch, {"stub": True})
    await refusals.store([_refusal("GANDHI SPICES PVT.LTD."), _refusal("GANDHI SPICES PVT.LTD.", 5), _refusal("Other Foods"),
                          _refusal("GANDHI SPICES PVT.LTD.", 900)])
    s = _seller()
    await validation._run([validation._seller_subject(s)], datetime.now(UTC))
    assert len(s.validation.import_refusals) == 2 and s.validation.status == "unverified"  # a fact, never a made-up "failed"
    assert s.validation.import_refusals[0] == f"JP mhlw {TODAY - timedelta(days=5)}: CUMIN SEEDS, irradiated"
    assert any(r.startswith("2 shipment(s) refused at a foreign border") for r in s.validation.reasons)
    clean = s.model_copy(update={"validation": s.validation.model_copy(update={"import_refusals": []}), "iec": "1", "gstin": "2"})
    bad = clean.model_copy(update={"validation": s.validation})
    assert pair_match.supplier_trust(bad)[0] < pair_match.supplier_trust(clean)[0]
    assert "refused abroad" in pair_match.supplier_trust(bad)[1]
    rec = make(CounterpartyRecord, role="supplier", name=s.company_name, validation=s.validation, do_not_contact=False, flags=[])
    score, basis = relationships.score_of(rec, {}, None)
    assert "2 shipment(s) refused abroad (−20)" in basis
    assert await matchmaking._refusal_flag("Gandhi Spices Pvt Ltd") == ["supplier_import_refusal"]
    assert await matchmaking._refusal_flag("Clean Foods") == []


async def test_a_buyer_is_never_checked_for_them():
    await refusals.store([_refusal("Same Name Foods")])
    subject = validation._Subject(role="buyer", name="Same Name Foods", country="AE")
    await validation._refused([subject])
    assert subject.v.import_refusals == []
    v = CounterpartyValidation(status="verified")
    assert await validation._with_new_refusals(v, "buyer", None) is v


async def test_a_stored_check_gets_a_refusal_found_since(monkeypatch):
    s = _seller()
    old = CounterpartyValidation(status="verified", sanctions="clear", email="ok", checked_at=datetime.now(UTC))
    assert await validation._with_new_refusals(old, "supplier", s) is old
    await refusals.store([_refusal("Gandhi Spices")])
    new = await validation._with_new_refusals(old, "supplier", s)
    assert new.status == "verified" and new.import_refusals and not old.import_refusals


@pytest.mark.parametrize("answer,word", [("active", "listed"), ("not_found", "not_listed"), ("unknown", "unchecked")])
async def test_apeda_list(monkeypatch, answer, word):
    asked = _registry(monkeypatch, {"lookups": [{"asked": "KRBL Limited", "status": answer}]})
    s, fish, steel = _seller("KRBL Limited", "100630"), _seller("Fish Co", "030617"), _seller("Steel Co", "720711")
    subjects = [validation._seller_subject(x) for x in (s, fish, steel)]
    await validation._export_board(subjects)
    assert [x.v.export_board for x in subjects] == [word, None, None]
    assert asked.call_args.args[0] == {"lookups": [{"kind": "apeda_rcmc", "name": "KRBL Limited"}]}
    text = validation.decide(subjects[0].v, role="supplier", country="IN").reasons
    assert any("APEDA" in r for r in text) is (word == "not_listed")
    assert ("on APEDA's exporter list" in validation.existence(subjects[0].v)) is (word == "listed")


async def test_a_listed_supplier_is_not_asked_again(monkeypatch):
    asked = _registry(monkeypatch, {"lookups": []})
    s = _seller("KRBL Limited", "100630", validation=CounterpartyValidation(export_board="listed"))
    subject = validation._seller_subject(s)
    await validation._export_board([subject])
    assert subject.v.export_board == "listed" and not asked.called


@pytest.mark.parametrize("how", ["error", "stub", "off"])
async def test_no_answer_is_said_as_such(monkeypatch, how):
    asked = _registry(monkeypatch, {"stub": True})
    if how == "error":
        asked.side_effect = RuntimeError("down")
    if how == "off":
        monkeypatch.setenv("REGISTRATION_CHECKS_ENABLED", "false")
    subject = validation._seller_subject(_seller("KRBL Limited", "100630"))
    await validation._export_board([subject])
    assert subject.v.export_board == (None if how == "off" else "unchecked")
    assert pair_match.supplier_trust(_seller(iec="1", validation=CounterpartyValidation(export_board="listed")))[1].startswith("IEC, APEDA listed")


async def test_rows_of_another_copy_are_read_again(monkeypatch):
    load = AsyncMock()
    monkeypatch.setattr(refusals, "load", load)
    monkeypatch.setattr(refusals, "_loaded_at", -1e9)
    await refusals.fresh()
    monkeypatch.setattr(refusals, "_loaded_at", refusals.time.monotonic())
    await refusals.fresh()
    assert load.await_count == 1


async def test_every_refused_indian_exporter_is_read(monkeypatch):
    quote = AsyncMock(return_value={"refusals": [_refusal("Zeel Packaging")]})
    monkeypatch.setenv("REFUSALS_ENABLED", "true")
    monkeypatch.setattr("shared.connectors.registry.get_connector", lambda n: SimpleNamespace(quote=quote))
    out = await refusals.daily(datetime.now(UTC))
    assert out["actor_new"] == 1
    asked = quote.call_args.args[0]
    assert set(asked) == {"since"} and date.fromisoformat(asked["since"]) < TODAY - timedelta(days=700)
    assert refusals.in_words({"country": "US"}) == "US : shipment refused"
    await asyncio.sleep(0)
