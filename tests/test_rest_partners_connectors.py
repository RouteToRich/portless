"""Inspection connectors and our Apify actors: refusals are never a made-up answer, and every answer is read right."""
from __future__ import annotations

from datetime import date, datetime, timezone

import httpx
import pytest

from services.qc_sandbox import main as qc_sandbox
from shared.connectors import apify as ap
from shared.connectors import qc_providers as qc
from shared.connectors.qc_providers import ConnectorError

REQUEST = {"deal_id": "D1", "po_number": "PO-1", "quantity_mt": 20, "hs_code": "100630", "product_name": "Rice",
           "inspection_date": "2030-12-18", "supplier": {"name": "Mill", "address": "1 Road", "country_code": "IN"}}


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    qc_sandbox.reset()
    qc.reset_qima_sessions()
    for var in ("QIMA_API_ACCESS_TOKEN", "QIMA_API_KEY", "QIMA_ACCOUNT", "QIMA_PASSWORD", "QIMA_PASSWORD_MD5", "QIMA_BASE_URL",
                "QIMA_PRODUCT_CATEGORY_ID", "QIMA_PRODUCT_FAMILY_ID", "QIMA_PRODUCT_TYPE_ID", "QC_SANDBOX_URL",
                "QC_SANDBOX_PROVIDERS", "INTERTEK_API_KEY", "INTERTEK_BASE_URL", "COMTRADE_SUBSCRIPTION_KEY"):
        monkeypatch.setenv(var, "")
    yield
    qc_sandbox.reset()
    qc.reset_qima_sessions()


def _web(monkeypatch, module, handler) -> list[httpx.Request]:
    """Every httpx client of *module* answers from *handler*; the calls are returned."""
    calls: list[httpx.Request] = []
    real = httpx.AsyncClient

    def answer(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return handler(request)

    monkeypatch.setattr(module.httpx, "AsyncClient",
                        lambda **kw: real(transport=httpx.MockTransport(answer), base_url=kw.get("base_url", "")))
    return calls


# ---------------------------------------------------------------------------
# Inspection agencies
# ---------------------------------------------------------------------------

@pytest.fixture
def live_qima(monkeypatch):
    monkeypatch.setenv("INTEGRATION_MODE", "live")
    for name, value in {"QIMA_API_ACCESS_TOKEN": "tok-real", "QIMA_ACCOUNT": "acc", "QIMA_PASSWORD_MD5": "d" * 32, "QIMA_BASE_URL": "https://qima.invalid",
                        "QIMA_PRODUCT_CATEGORY_ID": "c", "QIMA_PRODUCT_FAMILY_ID": "f", "QIMA_PRODUCT_TYPE_ID": "t"}.items():
        monkeypatch.setenv(name, value)

    def build(answers):
        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.path == "/auth/v2/token" and "/auth/v2/token" not in answers:
                return httpx.Response(200, json={"content": {"token": {"token": "T", "userId": "U", "validBefore": "9999999999"}}})
            status, body = answers[request.url.path]
            return httpx.Response(status, **({"content": body} if isinstance(body, bytes) else {"json": body}))
        connector = qc.QimaConnector()
        calls = _web(monkeypatch, qc, handler)
        return connector, calls
    return build


def test_an_agency_is_configured_only_with_a_real_key(monkeypatch):
    answers = {}
    for key in ("", "your_intertek_api_key_here", "k-123"):
        monkeypatch.setenv("INTERTEK_API_KEY", key)
        answers[key] = qc.IntertekConnector().is_configured()
    assert answers == {"": False, "your_intertek_api_key_here": False, "k-123": True}
    assert qc.QimaConnector().is_configured() is False
    monkeypatch.setenv("QIMA_API_ACCESS_TOKEN", "a")
    monkeypatch.setenv("QIMA_ACCOUNT", "b")
    monkeypatch.setenv("QIMA_PASSWORD", "c")
    assert qc.QimaConnector().is_configured() is True


async def test_a_report_is_fetched_from_its_address(monkeypatch):
    _web(monkeypatch, qc, lambda r: httpx.Response(200, content=b"%PDF-1", headers={"content-type": "application/pdf; x=1"})
         if r.url.path == "/r.pdf" else httpx.Response(404))
    agency = qc.IntertekConnector()
    assert await agency.download("https://reports.invalid/r.pdf") == (b"%PDF-1", "application/pdf")
    with pytest.raises(ConnectorError, match="report download failed: HTTP 404"):
        await agency.download("https://reports.invalid/gone.pdf")
    with pytest.raises(ConnectorError, match="no file download"):
        await agency.download("FILE-1")
    assert await agency.documents("X") == []
    assert (await qc.QimaConnector().download("https://reports.invalid/r.pdf"))[0] == b"%PDF-1"


async def test_a_running_simulator_is_called_at_its_own_address(monkeypatch):
    monkeypatch.setenv("QC_SANDBOX_PROVIDERS", "sgs")
    monkeypatch.setenv("QC_SANDBOX_URL", "http://127.0.0.1:8014/")
    calls = _web(monkeypatch, qc, lambda r: httpx.Response(201, json={}))
    booked = await qc.SgsConnector().book(REQUEST)
    assert str(calls[0].url) == "http://127.0.0.1:8014/_sandbox/sgs/bookings"
    assert booked["channel"] == "sandbox" and booked["ext_ref"].startswith("SGS-REQ-")


async def test_a_booking_desk_that_refuses_is_an_error_not_a_booking(monkeypatch):
    monkeypatch.setenv("QC_SANDBOX_PROVIDERS", "sgs")
    with pytest.raises(ConnectorError, match="refused the booking: HTTP 422"):
        await qc.SgsConnector().book({**REQUEST, "inspection_date": None})


@pytest.mark.parametrize("value, expected", [
    (None, None), ("", None), (1_924_992_000_000, "2031-01-01"), ("18-DEC-2030", "2030-12-18"), ("18-December-2030", "2030-12-18"),
    ("2030-12-18T10:00:00Z", "2030-12-18"), ("next week", None),
])
def test_every_way_qima_writes_a_date_is_read(value, expected):
    assert qc._iso_from_qima(value) == expected


async def test_qima_without_a_usable_token_is_refused(live_qima):
    qima, _ = live_qima({"/auth/v2/token": (200, {"content": {"token": {"token": "T"}}})})
    with pytest.raises(ConnectorError, match="without content.token"):
        await qima.status("O1")


async def test_a_duplicate_booking_finds_the_order_of_the_same_day_or_fails(live_qima):
    other_day = {"clientReference": "PO-1", "serviceDate": "19-Dec-2030", "orderId": "OLD"}
    same_day = {"clientReference": "PO-1", "serviceDate": "18-DEC-2030", "orderId": "O1"}
    order = {"content": {"orderGeneralInfo": {"orderId": "O1", "orderNumber": "Q1", "status": "20"},
                         "products": [{"productBean": {"productId": "P1"}}]}}
    answers = {"/v1.0/inspection": (409, {"message": "Duplicate"}), "/user/U/inspection-order/O1": (200, order),
               "/user/U/inspection-orders": (200, {"content": {"pageItems": [other_day, same_day]}})}
    qima, calls = live_qima(answers)
    booked = await qima.book(REQUEST)
    assert (booked["ext_ref"], booked["duplicate"], booked["product_ids"]) == ("O1", True, ["P1"])
    answers["/user/U/inspection-orders"] = (200, {"content": {"pageItems": [other_day]}})
    with pytest.raises(ConnectorError, match="order was not found"):
        await qima.book(REQUEST)
    answers["/user/U/inspection-orders"] = (503, {"message": "down"})
    with pytest.raises(ConnectorError, match="order search failed: HTTP 503"):
        await qima.book(REQUEST)


async def test_reports_of_an_order_are_listed_and_downloaded(live_qima):
    order = {"content": {"orderGeneralInfo": {"orderId": "O1", "status": "90", "statusText": "CANCELLED"},
                         "products": [{"productBean": {"productId": "P1"}}]}}
    answers = {"/user/U/inspection-order/O1": (200, order),
               "/user/U/report/P1/pdf-info": (200, {"content": [{"id": "F1", "fileName": "r.pdf", "fileSize": 9}]}),
               "/user/U/file/F1": (200, b"%PDF-1.4"), "/user/U/file/F2": (200, b"PKzip"), "/user/U/file/F3": (404, {})}
    qima, _ = live_qima(answers)
    files = await qima.documents("O1")  # the products are read from the order
    assert [(f["file_id"], f["file_name"], f["product_id"]) for f in files] == [("F1", "r.pdf", "P1")]
    assert await qima.download("F1") == (b"%PDF-1.4", "application/pdf")  # named by its bytes
    assert await qima.download("F2") == (b"PKzip", "application/octet-stream")
    with pytest.raises(ConnectorError, match="file download failed: HTTP 404"):
        await qima.download("F3")


async def test_a_stubbed_qima_has_an_order_but_no_report(monkeypatch):
    qima = qc.QimaConnector()
    assert await qima.status("Q-STUB") == {"ext_ref": "Q-STUB", "status": "BOOKED", "provider": "qima", "stub": True}
    assert await qima.documents("Q-STUB") == []


# ---------------------------------------------------------------------------
# Our Apify actors
# ---------------------------------------------------------------------------

@pytest.fixture
def actor(monkeypatch):
    """``actor(Connector, rows, output)``: a run that ends with *rows* and an OUTPUT record."""
    monkeypatch.setenv("APIFY_TOKEN", "tok")
    monkeypatch.setenv("APIFY_BASE_URL", "https://api.apify.invalid/v2")
    monkeypatch.setenv("APIFY_MAX_RUNS_PER_DAY", "0")
    monkeypatch.setenv("APIFY_MAX_USD_PER_DAY", "0")
    ap.reset_run_budget_for_tests()

    def build(cls, rows=(), *, output=None, run=None):
        finished = {"id": "r1", "status": "SUCCEEDED", "defaultDatasetId": "d1", "defaultKeyValueStoreId": "k1", **(run or {})}

        def handler(request: httpx.Request) -> httpx.Response:
            path = request.url.path
            if path.endswith("/runs"):
                return httpx.Response(201, json={"data": finished})
            if path.endswith("/items"):
                return httpx.Response(200, json=list(rows))
            if path.endswith("/records/OUTPUT"):
                if isinstance(output, Exception):
                    raise output
                return output or httpx.Response(404)
            raise AssertionError(path)
        calls = _web(monkeypatch, ap, handler)
        return cls(), calls
    yield build
    ap.reset_run_budget_for_tests()


async def test_a_run_with_an_unreadable_cost_still_gives_its_rows(actor):
    conn, _ = actor(ap.ApifyExportMarketConnector, [{"a": 1}], run={"usageTotalUsd": "n/a"})
    assert await conn.run({}) == [{"a": 1}]


@pytest.mark.parametrize("output, expected", [
    (httpx.Response(200, json={"ok": False}), {"ok": False}),
    (httpx.Response(200, json=["x"]), None),
    (httpx.Response(500), None),
    (httpx.ConnectError("down"), None),
])
async def test_the_last_word_of_a_run_is_read_or_nothing(actor, output, expected):
    conn, calls = actor(ap.ApifyExportMarketConnector, output=output)
    assert await conn.run_output() is None and not calls  # no run yet: nobody is asked
    await conn.run({})
    assert await conn.run_output() == expected
    assert calls[-1].url.path == "/v2/key-value-stores/k1/records/OUTPUT"


async def test_demand_of_all_markets_is_kept_when_none_was_named(actor):
    rows = [{"marketCountryCode": "US"}, {"marketCountryCode": "AE"}, {"note": "total"}]
    conn, calls = actor(ap.ApifyExportMarketConnector, rows)
    everything = await conn.quote({"hs_code": "100630"})
    assert [m["market"] for m in everything["markets"]] == ["US", "AE"]
    assert b'"markets"' not in calls[0].content
    assert [m["market"] for m in (await conn.quote({"hs_code": "100630", "markets": ["AE"]}))["markets"]] == ["AE"]


async def test_a_contact_is_read_from_every_shape_of_answer(actor):
    rows = [{"name": "A", "bestEmail": "a@a.invalid", "phones": ["+1 2"], "people": ["junk", {"name": "Jo", "role": "Buyer"}]},
            {"name": "B", "bestEmail": "b@b.invalid", "mailboxStatus": "ok", "phones": [{"phone": "+2"}]},
            {"name": "C", "bestEmail": "c@c.invalid", "mailboxStatus": "invalid"},
            {"name": "D", "bestEmail": "d@d.invalid", "mailboxStatus": "catch_all"}]
    conn, calls = actor(ap.ApifyContactFinderConnector, rows)
    found = (await conn.quote({"companies": [{"name": "A"}, {"name": "B", "country": "USA", "website": "b.invalid"}]}))["contacts"]
    assert [c["email_status"] for c in found] == ["unverified", "ok", "invalid", "risky"]
    assert [c["phone"] for c in found] == ["+1 2", "+2", None, None]
    assert [(p["name"], p["title"]) for p in found[0]["people"]] == [("Jo", "Buyer")]
    assert b'"A"' in calls[0].content and b'"B, US, b.invalid"' in calls[0].content


@pytest.mark.parametrize("row, name", [
    ({"domain": "acmefoods.invalid", "legal_name": "There are many good rice mills in town. Acme Foods"}, "Acme Foods"),
    ({"domain": "acme.invalid", "name": "For all your needs of rice come to ACME FOODS LLC in Dubai"}, "ACME FOODS LLC"),
    ({"domain": "acme.invalid", "legal_name": "For many years we send rice from the ACME FOODS LLC"}, "ACME FOODS LLC"),
    ({"name": "https://acme.invalid/start"}, "https://acme.invalid/start"),
])
def test_the_company_name_is_taken_out_of_its_sentence(row, name):
    assert ap._company_name(row) == name


@pytest.mark.parametrize("phone, country", [("0049 30 1", "DE"), ("+971 4 1", "AE"), ("+999 1", None), ("030 1", None)])
def test_the_country_of_a_phone_number(phone, country):
    assert ap.country_from_phone(phone) == country


def test_a_search_without_a_country_is_worldwide():
    lines = ap.ApifyCompanySearchConnector.build_queries("rice", ["IN", "ALL", ""], "supplier")
    assert lines == ["rice exporter, IN", "rice manufacturer, IN", "rice exporter", "rice manufacturer"]


async def test_one_company_is_listed_once_and_gets_its_country_from_its_site(actor):
    rows = [{"name": "Berg Import", "domain": "berg-import.de", "bestEmail": "info@berg-import.de", "foundBy": "search: rice importers"},
            {"name": "Berg Import", "domain": "BERG-IMPORT.de", "bestEmail": "sales@berg-import.de"}]
    conn, _ = actor(ap.ApifyCompanySearchConnector, rows, output=httpx.Response(200, json={
        "queries": ["junk", {"query": "rice importers", "resultsSeen": "7", "dropped": {"directory": "3"}}]}))
    found = await conn.quote({"queries": ["rice importers"], "products": ["rice", "rice", " "], "allowed_countries": ["DEU", "??"]})
    assert [(c["email"], c["country"], c["query"]) for c in found["companies"]] == [("info@berg-import.de", "DE", "rice importers")]
    assert [(d["results_seen"], d["dropped"]) for d in found["diagnostics"]] == [(7, {"directory": 3})]


async def test_an_unclear_screening_is_never_clear(actor):
    rows = [{"name": "A", "verdict": "all good", "sanctionsHits": ["junk", {"listName": "OFAC"}]},
            {"name": "B", "verdict": "clear", "listsUnavailable": ["EU"]}, {"name": "C", "verdict": "clear"}]
    conn, _ = actor(ap.ApifyCounterpartyCheckConnector, rows)
    results = (await conn.quote({"counterparties": [{"name": "A"}, {"name": "B"}, {"name": "C"}]}))["results"]
    assert [r["verdict"] for r in results] == ["review", "review", "clear"]
    assert len(results[0]["hits"]) == 1


async def test_a_checked_mail_row_without_an_address_is_left_out(actor):
    conn, _ = actor(ap.ApifyEmailQualifierConnector, [{"email": ""}, {"email": "A@a.invalid"}])
    checked = await conn.quote({"emails": ["a@a.invalid", "b@b.invalid"]})
    assert "a@a.invalid" in {e["email"] for e in checked["emails"] if e.get("email")}
    assert not [e for e in checked["emails"] if not e.get("email")]


@pytest.mark.parametrize("row, milestone, said", [
    ({"lastEvent": {"description": "Vessel departed Nhava Sheva"}}, "DEPARTED", "Vessel departed Nhava Sheva"),
    ({"latestEvent": "Discharged at Jebel Ali"}, "ARRIVED", "Discharged at Jebel Ali"),
    ({"status": "UNKNOWN", "milestone": "LOAD"}, "DEPARTED", "UNKNOWN"),
    ({"status": "UNKNOWN", "milestone": "LOAD", "milestoneIsActual": False}, None, "UNKNOWN"),  # planned, not done
    ({"lastEvent": {"code": 5}}, None, None),
])
def test_what_a_carrier_says_becomes_our_milestone(row, milestone, said):
    got, raw = ap.ApifyCarrierTrackingConnector._milestone(row)
    if row.get("milestoneIsActual") is False:
        assert got is None
    assert (got, raw) == (milestone, said)


def test_dates_sent_to_qima():
    assert qc._qima_date(date(2030, 12, 18)) == qc._qima_date("2030-12-18T00:00:00") == "18-Dec-2030"
    assert qc._iso_from_qima(datetime(2030, 12, 18, tzinfo=timezone.utc).timestamp() * 1000) == "2030-12-18"
