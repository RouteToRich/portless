"""US customs records upload: file reading, the actor's rows, the buyer directory, contacts, routes."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from services.trade_min import customs_records as cr
from services.trade_min import directory as dr
from services.trade_min import relationships
from services.trade_min.schemas import CounterpartyRecord
from shared.connectors import apify_more as am
from shared.connectors.apify import ApifyError

NOW = datetime.now(timezone.utc)
CSV = b"Arrival Date,Consignee,Shipper\n2026-11-10,LAKEVIEW FOODS LLC,KAVERI RICE\n"
# Rows as the actor returned them for its sample files (live run, 2026-12-31).
IMPORTER = {"rowType": "importer", "consigneeName": "LAKEVIEW FOODS LLC", "consigneeCountry": "US", "shipments12m": 7,
            "totalMt12m": 144.23, "typicalShipmentMt": 20.15, "frequencyDays": 63.4, "lastShipmentDate": "2026-11-10",
            "consigneeAddress": "55 DEMO ST", "isForwarder": False, "periodFrom": "2025-11-11", "periodTo": "2026-11-10",
            "topShippers": [{"name": "KAVERI RICE", "country": "IN", "shipments": 6}, {"name": None}]}
PAIR = {"rowType": "exporter_client", "clientName": "COPPERLEAF INC", "clientCountry": "US", "shipments": 3, "totalMt": 45.9,
        "exporterName": "NILGIRI SPICES", "exporterCountry": "IN", "lastShipmentDate": "2026-11-03",
        "clientOtherSuppliers": [{"name": "OTHER CO", "country": "VN", "shipments": 1}]}


@pytest.fixture(autouse=True)
async def _directory(monkeypatch):
    store = dr.InMemoryDirectory()
    monkeypatch.setattr(dr, "get_directory", AsyncMock(return_value=store))
    return store


def _connectors(monkeypatch, **results):
    """connector name → its answer; returns what each was asked."""
    asked: dict[str, dict] = {}

    def get(name):
        async def quote(request):
            asked[name] = request
            answer = results[name]
            if isinstance(answer, Exception):
                raise answer
            return answer
        return SimpleNamespace(quote=quote)
    monkeypatch.setattr("shared.connectors.registry.get_connector", get)
    return asked


def _company(name="LAKEVIEW FOODS LLC", mt=144.0, **kw):
    return {"name": name, "role": "buyer", "country": "US", "source": cr.SOURCE, "annual_volume_mt": mt, "shipments_12m": 7,
            "last_import_date": "2026-11-10", "current_suppliers": [{"name": "KAVERI RICE", "country": "IN", "shipments": 6}],
            "flags": [], **kw}


def _rec(name, website=None, **kw):
    return CounterpartyRecord(id=dr.record_key("buyer", name, website), role="buyer", name=name, country="US", website=website,
                              source="apify_company_search", first_seen_at=NOW, last_seen_at=NOW, **kw)


# ── The upload ──────────────────────────────────────────────────────────────

@pytest.mark.parametrize(("content", "name", "says"), [
    (b"  ", "a.csv", "empty"), (b"x" * (cr.MAX_BYTES + 1), "a.csv", "4 MB"), (b"not a zip", "a.xlsx", "real Excel"),
    (b"a,b\n1,2", "a.pdf", "CSV, Excel"), (b"only a header", "a.csv", "header line")],
    ids=["empty", "too_big", "not_excel", "wrong_type", "header_only"])
def test_unusable_uploads_say_why(content, name, says):
    with pytest.raises(cr.UploadRefused, match=says):
        cr.read_upload(content, name)


def test_uploads_become_a_table_or_a_file():
    assert cr.read_upload(b"\xef\xbb\xbf" + CSV, "a.CSV") == {"table": CSV.decode()}
    assert cr.read_upload(b"Name,Town\nCaf\xe9,X", "") == {"table": "Name,Town\nCaf\u00e9,X"}
    assert cr.read_upload(b"PK\x03\x04", "b.xlsx") == {"file": b"PK\x03\x04", "extension": ".xlsx"}


# ── The actor ───────────────────────────────────────────────────────────────

def test_rows_of_both_views():
    c = am.ApifyImportRecordsConnector.company(IMPORTER)
    assert (c["name"], c["annual_volume_mt"], c["frequency_days"], c["flags"]) == ("LAKEVIEW FOODS LLC", 144.23, 63, [])
    assert c["current_suppliers"] == [{"name": "KAVERI RICE", "country": "IN", "shipments": 6}]
    p = am.ApifyImportRecordsConnector.company({**PAIR, "clientIsForwarder": True})
    assert (p["name"], p["shipments_12m"], p["annual_volume_mt"], p["flags"]) == ("COPPERLEAF INC", 3, 45.9, ["forwarder"])
    assert [s["name"] for s in p["current_suppliers"]] == ["NILGIRI SPICES", "OTHER CO"]
    assert am.ApifyImportRecordsConnector.company({"rowType": "exporter_client", "exporterName": "X"})["name"] == ""


def _live(monkeypatch, rows, last_run=None, output=None):
    monkeypatch.setenv("APIFY_TOKEN", "t")
    conn = am.ApifyImportRecordsConnector()
    conn.last_run = last_run
    monkeypatch.setattr(conn, "run", AsyncMock(return_value=rows))
    monkeypatch.setattr(conn, "run_output", AsyncMock(return_value=output))
    return conn


async def test_a_table_is_sent_with_its_filters(monkeypatch):
    conn = _live(monkeypatch, [IMPORTER])
    out = await conn.quote({"table": "t", "products": ["basmati"], "hs_codes": ["100630"], "company": "X", "company_role": "supplier"})
    sent = conn.run.await_args.args[0]
    assert sent["pastedTable"] == "t" and sent["products"] == ["basmati"] and sent["hsCodes"] == ["100630"]
    assert sent["view"] == "exporter_clients" and sent["fileCompanyRole"] == "supplier" and sent["enableAi"] is False
    assert out["total"] == 1 and out["period"] == {"from": "2025-11-11", "to": "2026-11-10"} and "problem" not in out
    await conn.quote({"table": "t", "company_role": "supplier"})  # no company named: the normal view
    assert conn.run.await_args.args[0]["view"] == "importers" and "fileCompany" not in conn.run.await_args.args[0]


@pytest.mark.parametrize(("last_run", "output", "says"), [
    ({"status": "BUDGET_REFUSED"}, None, "budget"), ({"statusMessage": "columns not recognised"}, {"ok": False}, "columns not recognised"),
    ({"status": "SUCCEEDED"}, {"ok": True}, None)])
async def test_why_nothing_came_back(monkeypatch, last_run, output, says):
    out = await _live(monkeypatch, [], last_run, output).quote({"table": "t"})
    assert out["total"] == 0 and (says in out["problem"] if says else "problem" not in out)


async def test_no_token_and_no_file(monkeypatch):
    assert (await am.ApifyImportRecordsConnector().quote({"table": "t"}))["stub"]
    assert (await _live(monkeypatch, []).quote({}))["skipped"]


def _http(monkeypatch, handler):
    real = httpx.AsyncClient
    monkeypatch.setattr(am.httpx, "AsyncClient", lambda **kw: real(transport=httpx.MockTransport(handler), **kw))


async def test_a_workbook_is_stored_for_the_run_and_deleted_again(monkeypatch):
    calls = []

    def handler(request):
        calls.append(request.method)
        return httpx.Response(200, json={"data": {"id": "ST"}})
    conn = _live(monkeypatch, [IMPORTER])
    _http(monkeypatch, handler)
    await conn.quote({"file": b"PK1", "extension": ".xlsx"})
    sent = conn.run.await_args.args[0]
    assert sent["keyValueStoreId"] == "ST" and sent["recordKeys"][0].endswith("-xlsx") and "pastedTable" not in sent
    assert calls == ["POST", "PUT", "DELETE"]
    calls.clear()
    conn.run = AsyncMock(side_effect=ApifyError("x"))
    with pytest.raises(ApifyError):
        await conn.quote({"file": b"PK1", "extension": ".zip"})
    assert calls[-1] == "DELETE"  # also after a failed run


@pytest.mark.parametrize("fails", ["POST", "PUT", "DELETE"])
async def test_store_failures(monkeypatch, fails):
    def handler(request):
        if request.method == fails == "DELETE":
            raise httpx.ConnectError("down")
        return httpx.Response(500 if request.method == fails else 200, json={"data": {"id": "ST"}})
    conn = _live(monkeypatch, [IMPORTER])
    _http(monkeypatch, handler)
    if fails == "DELETE":  # the result still counts
        assert (await conn.quote({"file": b"PK1"}))["total"] == 1
    else:
        with pytest.raises(ApifyError):
            await conn.quote({"file": b"PK1"})


# ── The buyer directory ─────────────────────────────────────────────────────

async def test_importers_join_the_directory(monkeypatch, _directory):
    asked = _connectors(monkeypatch, apify_import_records={"companies": [
        _company("SMALL CO", 10), _company(), _company("FWD LINES", flags=["forwarder"])], "period": {"from": "a", "to": "b"}})
    out = await cr.import_file(CSV, "a.csv", "100630", product="basmati")
    assert (out["added"], out["updated"], out["skipped"], out["note"]) == (2, 0, 1, None)
    assert [r["name"] for r in out["importers"]] == ["LAKEVIEW FOODS LLC", "SMALL CO"]  # biggest first
    assert out["find_contacts"] == [r["id"] for r in out["importers"]]
    assert asked["apify_import_records"]["products"] == ["basmati"] and asked["apify_import_records"]["table"]
    rec = await _directory.get(out["importers"][0]["id"])
    assert rec.volume_source == "customs_records" and rec.hs_codes == ["100630"] and rec.markets == ["US"]
    assert rec.current_suppliers[0]["name"] == "KAVERI RICE"


async def test_a_known_buyer_is_updated_not_doubled(monkeypatch, _directory):
    await _directory.upsert(_rec("Lakeview Foods", "lakeview.com", email="buy@lakeview.com", do_not_contact=True))
    _connectors(monkeypatch, apify_import_records={"companies": [_company()]})
    out = await cr.import_file(CSV, "a.csv", "100630")
    rows = await _directory.list("buyer")
    assert (out["added"], out["updated"], out["find_contacts"]) == (0, 1, []) and len(rows) == 1
    assert rows[0].name == "Lakeview Foods" and rows[0].email == "buy@lakeview.com" and rows[0].do_not_contact
    assert rows[0].annual_volume_mt == 144.0


async def test_a_later_scan_keeps_the_import_record(_directory):
    await _directory.upsert(_rec("A Co", annual_volume_mt=5.0, current_suppliers=[{"name": "S"}]))
    kept = await _directory.upsert(_rec("A Co"))
    assert kept.current_suppliers == [{"name": "S"}] and kept.annual_volume_mt == 5.0


def test_rows_of_one_buyer_add_up():
    a = _company(mt=45.0, shipments_12m=3, last_import_date="2026-05-05")
    b = _company("Lakeview Foods, LLC", mt=12.0, shipments_12m=1, last_import_date="2026-08-18",
                 current_suppliers=[{"name": "KAVERI RICE", "shipments": 1}, {"name": "VN CO", "shipments": None}])
    (one,) = cr.combine([b, a])
    assert (one["annual_volume_mt"], one["shipments_12m"], one["last_import_date"]) == (57.0, 4, "2026-08-18")
    assert [(s["name"], s["shipments"]) for s in one["current_suppliers"]] == [("KAVERI RICE", 7), ("VN CO", 0)]


@pytest.mark.parametrize(("answer", "says"), [({"stub": True}, "token"), ({"problem": "bad columns"}, "bad columns")])
async def test_reader_problems_reach_the_person(monkeypatch, answer, says):
    _connectors(monkeypatch, apify_import_records=answer)
    with pytest.raises(cr.UploadRefused, match=says):
        await cr.import_file(CSV, "a.csv", "100630")


async def test_a_file_without_the_product(monkeypatch):
    _connectors(monkeypatch, apify_import_records={"companies": []})
    out = await cr.import_file(CSV, "a.csv", "100630")
    assert out["added"] == 0 and "No importer of this product" in out["note"]


@pytest.mark.parametrize(("days", "bonus"), [(30, True), (500, False), (None, False)])
def test_a_proven_importer_ranks_higher(days, bonus):
    last = (NOW - timedelta(days=days)).date().isoformat() if days else "unknown"
    plain, _ = relationships.score_of(_rec("A"), {}, None)
    score, basis = relationships.score_of(_rec("A", last_import_date=last), {}, None)
    assert score - plain == (15 if bonus else 0) and any("really imports" in b for b in basis) is bonus


# ── Contacts ────────────────────────────────────────────────────────────────

async def test_found_contacts_are_stored_once_per_company(monkeypatch, _directory):
    for name in ("New Co", "Same Co", "Mail Co", "Ghost Co"):
        await _directory.upsert(_rec(name, current_suppliers=[{"name": "S"}]))
    await _directory.upsert(_rec("Same Company", "same.com"))
    await _directory.upsert(_rec("Has Mail", email="a@has.com"))
    asked = _connectors(monkeypatch, apify_contact_finder={"contacts": [
        {"input_name": "New Co", "website": "https://newco.com", "email": "buy@newco.com"},
        {"input_name": "Same Co", "website": "https://same.com", "email": "buy@same.com"},
        {"input_name": "Mail Co", "email": "info@mailco.com"}, {"input_name": "Ghost Co", "not_found": True}]})
    ids = [r.id for r in await _directory.list("buyer")] + ["buyer:gone"]
    assert await cr.find_contacts(ids) == {"asked": 5, "found": 3}
    assert len(asked["apify_contact_finder"]["companies"]) == 5
    by_id = {r.id: r for r in await _directory.list("buyer")}
    assert by_id["buyer:newco.com"].email == "buy@newco.com" and "buyer:new-co" not in by_id
    assert by_id["buyer:same.com"].current_suppliers == [{"name": "S"}] and "buyer:same-co" not in by_id
    assert by_id["buyer:mail-co"].email == "info@mailco.com" and by_id["buyer:ghost-co"].email is None


async def test_contact_search_limits_and_failure(monkeypatch, _directory):
    await _directory.upsert(_rec("A Co"))
    _connectors(monkeypatch, apify_contact_finder=ApifyError("down"))
    assert "error" in await cr.find_contacts(["buyer:a-co"])
    monkeypatch.setenv("DIRECTORY_SOURCES_CONTACT_LOOKUPS", "0")
    assert await cr.find_contacts(["buyer:a-co"]) == {"asked": 0, "found": 0}
    monkeypatch.setenv("DIRECTORY_SOURCES_CONTACT_LOOKUPS", "many")
    assert cr._lookups() == 10


# ── Routes ──────────────────────────────────────────────────────────────────

def test_routes(monkeypatch):
    from services.trade_min.router import router
    from shared.auth.dependencies import require_portless
    app = FastAPI()
    app.include_router(router)
    client = TestClient(app)
    url = "/trade-min/buyers/customs-records"
    assert client.post(f"{url}?hs_code=100630", content=CSV).status_code in (401, 403)  # staff only
    app.dependency_overrides[require_portless] = lambda: SimpleNamespace(email="s@portless.in")
    load = AsyncMock(return_value={"added": 1})
    monkeypatch.setattr(cr, "import_file", load)
    r = client.post(f"{url}?hs_code=100630&filename=a.csv&product=basmati&company=X&company_role=importer", content=CSV)
    assert r.json() == {"added": 1} and load.await_args.args == (CSV, "a.csv", "100630")
    assert client.post(f"{url}?hs_code=rice", content=CSV).status_code == 422
    load.side_effect = cr.UploadRefused("The file is empty.")
    r = client.post(f"{url}?hs_code=100630", content=b"")
    assert r.status_code == 422 and r.json()["detail"] == "The file is empty."
    load.side_effect = ApifyError("secret detail")
    r = client.post(f"{url}?hs_code=100630", content=CSV)
    assert r.status_code == 502 and "secret" not in r.text
    monkeypatch.setattr(cr, "find_contacts", AsyncMock(return_value={"asked": 1, "found": 1}))
    assert client.post(f"{url}/contacts", json={"ids": ["buyer:a"]}).json()["found"] == 1
    assert client.post(f"{url}/contacts", json={"ids": []}).status_code == 422
