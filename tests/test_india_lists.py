"""India's own warning lists (Home Ministry): reading, comparing, and where a match stops a trade."""
from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from shared.orchestration import compliance, denied_list, india_lists as il
from tests.factories import make
from shared.domain.models import Party

NOW = datetime(2026, 12, 31, tzinfo=UTC)
SCHEDULE = """THE FIRST SCHEDULE
1. BABBAR KHALSA INTERNATIONAL
2. LASHKAR-E-TAIBA/PASBAN-E-AHLE HADIS and all its manifestations
3. HARKAT-UL-MUJAHIDEEN or HARKAT-UL-ANSAR
4. Organisations listed in the Schedule to the U.N. Order
"""


def _titles(*names):
    return "".join(f'<div class="documentRecordTitle"><span>{n}</span></div>' for n in names)


@pytest.fixture(autouse=True)
def _mem(monkeypatch):
    monkeypatch.setattr(il, "_collection", lambda: None)
    il.reset_for_tests()
    yield
    il.reset_for_tests()


@pytest.fixture
def site(monkeypatch):
    """The ministry's site: the PDF is given as text."""
    s = SimpleNamespace(people=["Masood Azhar @ Wali Adam Isah", "Hafiz Muhammad Saeed"], pdf=SCHEDULE, down=set(), asked=[])
    monkeypatch.setattr("pypdf.PdfReader", lambda data: SimpleNamespace(pages=[SimpleNamespace(extract_text=lambda: s.pdf)]))

    def answer(request):
        path = request.url.path
        s.asked.append(str(request.url))
        if any(d in path for d in s.down):
            return httpx.Response(503)
        if path.endswith(".pdf"):
            return httpx.Response(200, content=b"%PDF")
        if "counter-terrorism" in path:
            return httpx.Response(200, text='<b>Terrorist Organisations Listed in the First Schedule</b><a href="/files/list.pdf">x</a>')
        if "fourth-schedule" in path:
            n = int(request.url.params.get("page", 0))
            return httpx.Response(200, text=_titles(*s.people[n * 10:n * 10 + 10]))
        return httpx.Response(200, text=_titles("Islamic Research Foundation (IRF)") if "page" not in request.url.params else "")
    s.transport = httpx.MockTransport(answer)
    return s


def test_the_schedule_is_read_into_names():
    assert il.schedule_names(SCHEDULE) == ["BABBAR KHALSA INTERNATIONAL", "LASHKAR-E-TAIBA/PASBAN-E-AHLE HADIS", "HARKAT-UL-MUJAHIDEEN or HARKAT-UL-ANSAR"]
    assert il.schedule_link("nothing here") is None
    assert il.schedule_link('Terrorist Organizations Listed in the First Schedule <a href="https://x.in/a.pdf">') == "https://x.in/a.pdf"


async def test_the_three_lists_are_read_and_paged(site):
    site.people = [f"Person Number{chr(65 + i)}" for i in range(13)]
    out = await il.run(transport=site.transport, now=NOW)
    assert out == {"read": {"organisations": 3, "associations": 1, "individuals": 13}, "failed": {}}
    assert any(u.endswith("?page=2") for u in site.asked)
    st = await il.status(NOW)
    assert st["current"] and [r["count"] for r in st["lists"]] == [3, 1, 13]
    assert not (await il.status(NOW + timedelta(days=15)))["current"]


async def test_a_bad_answer_never_replaces_a_good_list(site):
    await il.run(transport=site.transport, now=NOW)
    site.down, site.pdf = {"fourth-schedule"}, "1. ONLY ONE NAME\n"
    out = await il.run(transport=site.transport, now=NOW + timedelta(days=1))
    assert set(out["failed"]) == {"organisations", "individuals"} and out["read"] == {"associations": 1}
    lists = await il.stored()
    assert il.match("Hafiz Muhammad Saeed", lists) and il.match("Babbar Khalsa International", lists)
    assert "only 1 entries" in lists["organisations"]["problem"] and lists["organisations"]["read_at"] == NOW.isoformat()


async def test_the_day_job_reads_once_a_day_and_can_be_switched_off(site, monkeypatch):
    runs = []

    async def run(now=None):
        runs.append(now)
        return {}
    monkeypatch.setattr(il, "run", run)
    assert await il.daily(NOW) is None and not runs  # off in tests
    monkeypatch.setenv("INDIA_LISTS_ENABLED", "true")
    await il.daily(NOW)
    await il.daily(NOW + timedelta(hours=1))
    await il.daily(NOW + timedelta(days=1))
    assert len(runs) == 2


@pytest.mark.parametrize("name, listed", [
    ("Lashkar e Taiba", "organisations"), ("PASBAN-E-AHLE HADIS", "organisations"),
    ("Babbar Khalsa International Trading LLC", "organisations"), ("Islamic Research Foundation Trust", "associations"),
    ("Wali Adam Isah", "individuals"), ("Hafiz Muhammad Saeed", "individuals"),
    ("Hafiz Muhammad Saeed Foods", None), ("Khalsa Rice Mills", None), ("Al Badr Trading LLC", None), ("Hamza", None), ("", None), (None, None)])
async def test_who_matches(site, name, listed):
    await il.run(transport=site.transport, now=NOW)
    hit = il.match(name, await il.stored())
    assert (hit or {}).get("list") == listed


def _deal(buyer="Gulf Foods", supplier="Rice Mill"):
    return SimpleNamespace(deal_id="D-1", supplier_legs=[], parties=[
        make(Party, role="buyer", legal_name=buyer), make(Party, role="supplier", legal_name=supplier)])


async def test_a_match_asks_a_person_and_an_unread_list_is_said(site, monkeypatch):
    assert await compliance.check_india_lists(_deal()) == []  # switched off, nothing read: silent
    monkeypatch.setenv("INDIA_LISTS_ENABLED", "true")
    assert [(f.code, f.severity) for f in await compliance.check_india_lists(_deal())] == [("india_lists_not_read", "info")]
    await il.run(transport=site.transport, now=NOW)
    assert await compliance.check_india_lists(_deal()) == []
    found = await compliance.check_india_lists(_deal(buyer="Islamic Research Foundation"))
    assert [(f.code, f.severity) for f in found] == [("india_list_buyer_islamic_research_foundation", "review")]
    assert "unlawful associations" in found[0].message

    async def broken():
        raise RuntimeError("store down")
    monkeypatch.setattr(il, "stored", broken)
    assert (await compliance.check_india_lists(_deal()))[0].code == "india_lists_not_read"  # never "clear"


async def test_the_company_check_of_a_scan_sends_a_match_to_the_review(site):
    from services.trade_min import validation
    await il.run(transport=site.transport, now=NOW)

    def subject(name, sanctions):
        return SimpleNamespace(name=name, v=SimpleNamespace(sanctions=sanctions, sanctions_reason=None))
    listed, clean, blocked = (subject("Babbar Khalsa International", "clear"), subject("Gulf Foods", "clear"),
                              subject("Babbar Khalsa International", "block"))
    await validation._india([listed, clean, blocked])
    assert [s.v.sanctions for s in (listed, clean, blocked)] == ["review", "clear", "block"]
    assert "banned terrorist organisations" in listed.v.sanctions_reason


def test_routes(monkeypatch, site):
    from services.deals.router import router
    from shared.auth.dependencies import AuthUser, require_portless
    app = FastAPI()
    app.include_router(router)
    client = TestClient(app)
    for method, path in (("GET", "india-lists"), ("POST", "india-lists/read"), ("PUT", "dgft-denied/0400012345")):
        assert client.request(method, f"/deals/compliance/{path}", json={"denied": True}).status_code in (401, 403)
    monkeypatch.setattr(denied_list, "_iec_collection", lambda: None)
    denied_list.reset_for_tests()
    user = make(AuthUser, email="ops@portless.in", is_portless=True)
    app.dependency_overrides[require_portless] = lambda: user
    monkeypatch.setenv("AUTH_COMPLIANCE_OFFICER_EMAILS", "co@portless.in")

    async def run():
        return {"read": {"individuals": 1}, "failed": {}}
    monkeypatch.setattr(il, "run", run)
    assert client.get("/deals/compliance/india-lists").json()["current"] is False
    assert client.post("/deals/compliance/india-lists/read").json()["read"] == {"individuals": 1}
    url = "/deals/compliance/dgft-denied/"
    assert client.put(url + "0400012345", json={"denied": True}).json()["denied"] is True  # anyone may block
    assert client.put(url + "0400012345", json={"denied": False}).status_code == 403  # clearing needs the officer
    assert client.put(url + "12", json={"denied": True}).status_code == 422
    user.email = "co@portless.in"
    assert client.put(url + "0400012345", json={"denied": False}).json()["denied"] is False
    denied_list.reset_for_tests()
