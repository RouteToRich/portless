"""Radar and directory routes over the real modules: what is stored, and each refusal in its own status code."""
from __future__ import annotations

import base64
import hashlib
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from services.deals import repository as deals_repo
from services.trade_min import directory as dr
from services.trade_min import freight_lanes as fl
from services.trade_min import mandi_history as mh
from services.trade_min import repository as opp_repo
from services.trade_min import service as svc
from services.trade_min.router import router
from services.trade_min.schemas import CounterpartyRecord, CounterpartyValidation, EnrichedOpportunity
from shared import audit_log, catalogue, pricebook
from shared.auth.dependencies import require_portless
from tests.factories import make

NOW = datetime.now(UTC)
STAFF = SimpleNamespace(user_id="u-ops", email="ops@portless.test", name="Ops", org_id=None, is_portless=True)


@pytest.fixture(autouse=True)
def _fresh(monkeypatch):
    saved = (opp_repo._repository, catalogue._state.model_copy(deep=True))
    opp_repo._repository = opp_repo.InMemoryFallbackRepository()
    monkeypatch.setattr(deals_repo, "_repository", deals_repo.InMemoryFallbackRepository())
    dr.reset_directory()
    audit_log.set_collection_for_tests(None)
    for mod in (fl, mh, pricebook):
        mod.reset_for_tests()
    yield
    opp_repo._repository, catalogue._state = saved
    dr.reset_directory()
    audit_log.set_collection_for_tests(None)
    for mod in (fl, mh, pricebook):
        mod.reset_for_tests()


@pytest.fixture
def api():
    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[require_portless] = lambda: STAFF
    return TestClient(app, raise_server_exceptions=False)


OK = CounterpartyValidation(status="verified", checked_at=NOW)


async def _company(role, slug, **kw):
    rec = make(CounterpartyRecord, **{**dict(
        id=f"{role}:{slug}.invalid", role=role, name=slug.title(), country="IN" if role == "supplier" else "AE",
        website=f"https://{slug}.invalid", email=f"info@{slug}.invalid", hs_codes=["100630"], validation=OK), **kw})
    await (await dr.get_directory()).replace(rec)
    return rec


async def _get(record_id):
    return await (await dr.get_directory()).get(record_id)


async def _rice(**kw):
    await catalogue.set_catalogue([{"product_id": "rice", "hs_code": "100630", "name": "Basmati rice",
                                    "markets": ["SA"], **kw}])


# ── lanes, catalogue, scan plan ─────────────────────────────────────────────

async def test_a_freight_quote_is_judged_against_the_lane(api):
    for _ in range(3):
        await fl.save(fl.LaneRate(market="AE", usd_per_container=1000.0))
    body = api.get("/trade-min/freight-lanes/check?market=ae&usd_per_container=1400").json()
    assert body["verdict"] == "above_market" and body["index_usd"] == 1000.0
    assert api.get("/trade-min/freight-lanes/check?market=ae&usd_per_container=0").status_code == 422


def test_the_scan_plan_is_answered(api, monkeypatch):
    from services.trade_min import scan_plan
    monkeypatch.setattr(scan_plan, "build_plan", AsyncMock(return_value={"scan": [{"market": "AE"}]}))
    assert api.get("/trade-min/scan/plan").json() == {"scan": [{"market": "AE"}]}


async def test_a_market_is_proposed_once_enough_buyers_are_there_and_then_accepted(api, monkeypatch):
    monkeypatch.setenv("WORLDWIDE_MARKET_MIN_BUYERS", "2")
    monkeypatch.setenv("WORLDWIDE_MARKET_STANDARD_EXTRA", "0")
    await _rice()
    await _company("buyer", "one")
    assert api.get("/trade-min/catalogue/proposed-markets").json() == []
    await _company("buyer", "two")
    await _company("buyer", "never", do_not_contact=True)
    [row] = api.get("/trade-min/catalogue/proposed-markets").json()
    assert (row["market"], row["buyers"], row["product_id"]) == ("AE", 2, "rice")

    url = "/trade-min/catalogue/proposed-markets/accept"
    assert api.post(url, json={"product_id": "rice", "market": "ae"}).json()["markets"] == ["AE", "SA"]
    assert catalogue.get_catalogue().updated_by == "ops@portless.test"
    assert api.get("/trade-min/catalogue/proposed-markets").json() == []
    assert api.post(url, json={"product_id": "tea", "market": "AE"}).status_code == 404
    assert api.post(url, json={"product_id": "rice", "market": "A"}).status_code == 422


# ── supplier papers ─────────────────────────────────────────────────────────

async def test_the_bank_is_verified_only_against_a_paper_on_file(api):
    await _company("supplier", "mill")
    docs, bank = "/trade-min/suppliers/supplier:mill.invalid/documents", "/trade-min/suppliers/supplier:mill.invalid/bank-verified"
    gst = api.post(docs, json={"kind": "gst_certificate", "filename": "gst.pdf", "url": "https://drive.invalid/1"}).json()
    assert gst["storage"] == "link" and gst["by"] == "ops@portless.test"
    assert api.post(bank, json={"doc_id": gst["doc_id"]}).status_code == 422  # a GST certificate names no account
    assert (await _get("supplier:mill.invalid")).bank_verified_at is None

    pdf = b"%PDF cheque"
    cheque = api.post(docs, json={"kind": "cancelled_cheque", "filename": "rest-routes-cheque.pdf",
                                  "content_b64": base64.b64encode(pdf).decode()}).json()
    assert cheque["sha256"] == hashlib.sha256(pdf).hexdigest()
    assert api.post(bank, json={"doc_id": cheque["doc_id"], "note": "same account"}).status_code == 200
    rec = await _get("supplier:mill.invalid")
    assert rec.bank_verified_by == "ops@portless.test" and rec.bank_verified_doc == cheque["doc_id"]
    assert [d["kind"] for d in rec.documents] == ["gst_certificate", "cancelled_cheque"]


async def test_papers_are_refused_for_an_unknown_supplier_or_kind(api):
    await _company("supplier", "mill")
    body = {"kind": "iec", "filename": "iec.pdf", "url": "https://drive.invalid/2"}
    assert api.post("/trade-min/suppliers/nobody/documents", json=body).status_code == 404
    assert api.post("/trade-min/suppliers/nobody/bank-verified", json={"doc_id": "SDOC-001"}).status_code == 404
    bad = api.post("/trade-min/suppliers/supplier:mill.invalid/documents", json={**body, "kind": "selfie"})
    assert bad.status_code == 422 and "kind must be one of" in bad.json()["detail"]
    assert (await _get("supplier:mill.invalid")).documents == []


# ── supply first ────────────────────────────────────────────────────────────

async def test_markets_of_a_supplier_count_only_buyers_that_may_be_written_to(api):
    await _company("supplier", "mill")
    await _company("buyer", "gulf")
    await _company("buyer", "stopped", do_not_contact=True)
    await _company("buyer", "silent", country="QA", email=None)
    body = api.get("/trade-min/suppliers/supplier:mill.invalid/markets").json()
    assert [(m["market"], m["buyers"], m["contactable"]) for m in body["markets"]] == [("AE", 2, 1)]
    assert api.get("/trade-min/suppliers/supplier:none.invalid/markets").status_code == 404


async def test_start_prospect_from_a_supplier(api, monkeypatch):
    from services.trade_min import supply_first
    await _company("supplier", "mill")
    await _company("supplier", "blocked", do_not_contact=True)
    url = "/trade-min/suppliers/supplier:{}.invalid/start-prospect"
    assert api.post(url.format("nobody"), json={"market": "AE"}).status_code == 404
    assert api.post(url.format("blocked"), json={"market": "AE"}).status_code == 409
    nobody = api.post(url.format("mill"), json={"market": "AE"})
    assert nobody.status_code == 409 and "no contactable buyer" in nobody.json()["detail"]

    start = AsyncMock(return_value={"deal_id": "DEAL-9"})
    monkeypatch.setattr(supply_first, "start", start)
    out = api.post(url.format("mill"), json={"market": "AE", "hs_code": "100630", "quantity_mt": 40})
    assert out.json() == {"deal_id": "DEAL-9"}
    assert start.await_args.args == ("supplier:mill.invalid", "AE")
    assert start.await_args.kwargs == {"by": "ops@portless.test", "org_id": "portless", "hs_code": "100630",
                                       "quantity_mt": 40.0}


async def test_supplier_performance(api, monkeypatch):
    from shared.orchestration import supplier_performance as sp
    await _company("supplier", "mill")
    await _company("buyer", "gulf")
    monkeypatch.setattr(sp, "for_record", AsyncMock(return_value=None))
    body = api.get("/trade-min/suppliers/supplier:mill.invalid/performance").json()
    assert body["has_history"] is False and body["name"] == "Mill"
    monkeypatch.setattr(sp, "for_record", AsyncMock(return_value={"qc_pass_rate": 0.9}))
    body = api.get("/trade-min/suppliers/supplier:mill.invalid/performance").json()
    assert body["has_history"] is True and body["performance"] == {"qc_pass_rate": 0.9}
    assert api.get("/trade-min/suppliers/buyer:gulf.invalid/performance").status_code == 404


# ── personal data ───────────────────────────────────────────────────────────

async def test_old_contacts_nobody_wrote_to_are_removed(api, monkeypatch):
    monkeypatch.setenv("PERSONAL_DATA_RETENTION_DAYS", "100")
    await _company("buyer", "old", last_seen_at=NOW - timedelta(days=200), phone="+971 4 1")
    await _company("buyer", "new", last_seen_at=NOW)
    seen = api.get("/trade-min/personal-data/retention").json()
    assert seen == {"count": 1, "ids": ["buyer:old.invalid"], "retention_days": 100}
    assert (await _get("buyer:old.invalid")).email  # looking changes nothing

    assert api.post("/trade-min/personal-data/retention").json()["scrubbed"] == 1
    old = await _get("buyer:old.invalid")
    assert (old.email, old.phone, old.name) == (None, None, "Old")
    assert (await _get("buyer:new.invalid")).email == "info@new.invalid"


async def test_erasing_a_person_stops_all_contact(api):
    await _company("buyer", "gulf", phone="+971 4 1")
    url = "/trade-min/buyers/buyer:{}.invalid/erase"
    assert api.post(url.format("gulf"), json={"reason": "no"}).status_code == 422
    assert api.post(url.format("nobody"), json={"reason": "asked by e-mail"}).status_code == 404
    out = api.post(url.format("gulf"), json={"reason": "asked by e-mail"}).json()
    assert out["do_not_contact"] is True and out["held_by_deals"] == []
    rec = await _get("buyer:gulf.invalid")
    assert rec.do_not_contact and rec.email is None and rec.phone is None
    [entry] = await audit_log.entries(subject="buyer:gulf.invalid")
    assert entry["action"] == "personal_data.erased" and entry["detail"]["reason"] == "asked by e-mail"


# ── prices ──────────────────────────────────────────────────────────────────

async def test_mandi_backfill_keeps_the_days_between_1_and_365(api, monkeypatch):
    fill = AsyncMock(return_value={"added": 3})
    monkeypatch.setattr(mh, "backfill", fill)
    assert api.post("/trade-min/mandi/070310/backfill?days=9000").json() == {"added": 3}
    assert fill.await_args.args[0] == "Onion" and fill.await_args.kwargs == {"days": 365}
    assert api.post("/trade-min/mandi/999999/backfill").status_code == 404


def test_an_incentive_rate_that_makes_no_sense_is_refused(api, monkeypatch):
    from services.trade_min import incentives
    saved = AsyncMock()
    monkeypatch.setattr(incentives, "set_entry", saved)

    def refuse(**_kw):
        raise ValueError("HS code must have 4 digits or more")
    monkeypatch.setattr(incentives, "ExportIncentive", refuse)
    r = api.put("/trade-min/incentives/10", json={"rodtep_pct": 1.0})
    assert r.status_code == 422 and "HS code" in r.json()["detail"]
    saved.assert_not_awaited()


async def test_the_directory_is_sorted_by_price(api):
    await _company("supplier", "dear", estimated_fob_price_usd=900.0)
    await _company("supplier", "cheap", estimated_fob_price_usd=700.0)
    await _company("supplier", "unknown")
    for order, first in (("asc", ["Cheap", "Dear"]), ("desc", ["Dear", "Cheap"])):
        body = api.get(f"/trade-min/directory/suppliers/page?sort=price&order={order}").json()
        rows = body.get("items") or body.get("rows")
        assert [r["name"] for r in rows][:2] == first and rows[-1]["name"] == "Unknown"  # no price: always last


# ── staff decisions on a company ────────────────────────────────────────────

async def test_notes_merges_and_reviews_refuse_what_is_empty(api):
    await _company("buyer", "gulf", validation=CounterpartyValidation(status="unverified", sanctions="review", checked_at=NOW))
    base = "/trade-min/buyers/buyer:gulf.invalid"
    assert api.post(f"{base}/notes", json={"text": "   "}).status_code == 422
    assert api.post(f"{base}/screening-review", json={"decision": "fail", "reason": "    "}).status_code == 422
    merge = api.post("/trade-min/directory/buyers/merge", json={"keep": "buyer:gulf.invalid", "merge": ["buyer:gulf.invalid"]})
    assert merge.status_code == 422 and "nothing to merge" in merge.json()["detail"]
    rec = await _get("buyer:gulf.invalid")
    assert rec.notes == [] and rec.validation.sanctions == "review"


async def test_a_note_is_closed_only_under_its_own_role(api):
    await _company("buyer", "gulf")
    note = api.post("/trade-min/buyers/buyer:gulf.invalid/notes", json={"text": "call in May"}).json()["notes"][0]
    assert api.post(f"/trade-min/suppliers/buyer:gulf.invalid/notes/{note['note_id']}/done").status_code == 404
    done = api.post(f"/trade-min/buyers/buyer:gulf.invalid/notes/{note['note_id']}/done")
    assert done.status_code == 200 and done.json()["notes"][0]["text"] == "call in May"


async def test_a_company_deleted_during_the_review_is_a_404(api, monkeypatch):
    from services.trade_min import screening_review
    await _company("buyer", "gulf")
    monkeypatch.setattr(screening_review, "resolve", AsyncMock(return_value=None))
    r = api.post("/trade-min/buyers/buyer:gulf.invalid/screening-review", json={"decision": "fail", "reason": "on the list"})
    assert r.status_code == 404


async def test_a_company_that_may_not_be_contacted_joins_no_prospect(api):
    await _company("buyer", "gulf", do_not_contact=True)
    r = api.post("/trade-min/buyers/buyer:gulf.invalid/add-to-prospect", json={"deal_id": "DEAL-1"})
    assert r.status_code == 422 and "cannot be added" in r.json()["detail"]


def test_a_failed_opt_out_never_looks_done(api, monkeypatch):
    from shared.orchestration import unsubscribe
    monkeypatch.setattr(unsubscribe, "verify", lambda *_a: True)
    monkeypatch.setattr(unsubscribe, "apply", AsyncMock(side_effect=RuntimeError("no such deal at db-7")))
    r = api.post("/trade-min/unsubscribe?d=D&c=C&sig=s")
    assert r.status_code == 404 and r.text == unsubscribe.invalid_page() and "db-7" not in r.text
    monkeypatch.setattr(unsubscribe, "apply", AsyncMock())
    assert api.post("/trade-min/unsubscribe?d=D&c=C&sig=s").text == unsubscribe.done_page()


def test_paid_jobs_run_on_request(api, monkeypatch):
    from services.trade_min import directory_sources, rescreen
    monkeypatch.setattr(rescreen, "run", AsyncMock(return_value={"checked": 2}))
    run = AsyncMock(return_value={"added": 4})
    monkeypatch.setattr(directory_sources, "run", run)
    assert api.post("/trade-min/screening/rescreen").json() == {"checked": 2}
    name = next(iter(directory_sources.LIST_CONNECTORS))
    url = "/trade-min/directory/sources/run"
    assert api.post(f"{url}?connector={name}&hs_code=100630&market=AE").json() == {"added": 4}
    run.assert_awaited_once_with(name, "100630", "AE")
    assert api.post(f"{url}?connector=made_up&hs_code=100630").status_code == 422


# ── suppliers added by hand ─────────────────────────────────────────────────

async def test_editing_a_supplier_by_hand(api):
    await _company("supplier", "mill", source="manual")
    await _company("supplier", "rival", source="manual", phone="+91 98765 43210")
    url = "/trade-min/suppliers/supplier:mill.invalid"
    bad = api.put(url, json={"name": "Mill", "gstin": "123"})
    assert bad.status_code == 422 and bad.json()["detail"][0]["loc"] == ["gstin"]
    twin = api.put(url, json={"name": "Mill", "phone": "+91 98765 43210"})
    assert twin.status_code == 409 and twin.json()["detail"]["existing_id"] == "supplier:rival.invalid"
    assert (await _get("supplier:mill.invalid")).phone is None
    assert api.put("/trade-min/suppliers/supplier:none.invalid", json={"name": "Nobody"}).status_code == 404
    assert api.post("/trade-min/suppliers/import", content="  \n").status_code == 422
    assert api.post("/trade-min/suppliers/supplier:none.invalid/phone-check",
                    json={"whatsapp": "confirmed"}).status_code == 404


async def test_a_supplier_of_a_live_deal_is_not_deleted(api, monkeypatch):
    from services.trade_min import relationships
    await _company("supplier", "mill")

    async def annotate(rows):
        return [r.model_copy(update={"relationship": {"deals_active": 1}}) for r in rows]
    monkeypatch.setattr(relationships, "annotate", annotate)
    r = api.delete("/trade-min/suppliers/supplier:mill.invalid")
    assert r.status_code == 409 and "live deal" in r.json()["detail"]
    assert await _get("supplier:mill.invalid") is not None


# ── opportunities ───────────────────────────────────────────────────────────

def test_sourcing_status_takes_the_ids_as_a_list(api, monkeypatch):
    from services.trade_min import sourcing_status as ss
    asked = AsyncMock(return_value={"O1": {"stage": "quoted"}})
    monkeypatch.setattr(ss, "sourcing_status", asked)
    ids = ",".join(["O1", " O2 ", ""] + [f"X{i}" for i in range(300)])
    assert api.get("/trade-min/opportunities/sourcing-status", params={"ids": ids}).json()["status"]["O1"]["stage"] == "quoted"
    wanted = asked.await_args.args[0]
    assert wanted[:2] == ["O1", "O2"] and len(wanted) == 200


async def test_the_directory_alone_can_make_an_opportunity(api, monkeypatch):
    await _rice()
    for slug in ("b1", "b2", "b3"):
        await _company("buyer", slug)
    await _company("supplier", "s1")
    assert api.get("/trade-min/opportunities/company-led").json() == []  # one supplier is not enough
    await _company("supplier", "s2")
    [group] = api.get("/trade-min/opportunities/company-led").json()
    assert group["market"] == "AE" and len(group["buyers"]) == 3 and len(group["suppliers"]) == 2
    assert await (await opp_repo.get_repository()).list_by_hs_market("100630", "AE") == []

    made = api.post("/trade-min/opportunities/company-led").json()
    assert [c["market"] for c in made["created"]] == ["AE"]
    again = api.post("/trade-min/opportunities/company-led").json()
    assert again["created"] == [] and again["skipped"][0]["reason"] == "a listed opportunity exists"


def test_opportunities_are_counted_and_filtered_by_source(api, monkeypatch):
    rows = [make(EnrichedOpportunity, opportunity_id="O1", found_by="directory"),
            make(EnrichedOpportunity, opportunity_id="O2", found_by="market_statistics")]
    monkeypatch.setattr(svc, "list_opportunities", AsyncMock(return_value=rows))
    listed = api.get("/trade-min/opportunities?found_by=directory").json()
    assert [o["opportunity_id"] for o in listed] == ["O1"]
    body = api.get("/trade-min/opportunities/found-by").json()
    assert body["counts"]["directory"] == 1 and body["counts"]["market_statistics"] == 1
    assert "directory" in body["sources"]
