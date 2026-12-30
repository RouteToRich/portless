"""The pages of the customs agent and the freight forwarder: what each sees, what it can enter, what goes to a person."""
from __future__ import annotations

import re
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from services.docugen.schemas import DocumentRecord
from services.portal import links
from services.shield_link.schemas import ThirdPartyOrderRecord
from shared.auth.dependencies import require_portless
from shared.orchestration import cha, compliance
from tests.factories import make, run
from tests.test_portal_reader import STAFF, mail  # noqa: F401
from tests.test_private_pages import _deal, _gates, _press, _set, _url, world  # noqa: F401

AGENT, FWD, OTHER = "docs@nhavacha.test", "rates@fwd.test", "sales@otherfwd.test"
TODAY = datetime.now(UTC).date()
SOON, LATER = (TODAY + timedelta(days=5)).isoformat(), (TODAY + timedelta(days=30)).isoformat()
CHA = {"agent_firm": "Nhava CHA", "agent_email": AGENT, "incentives_to_declare": ["rodtep"], "status": "pack_sent"}
RFQ = {"boxes": {"20GP": 4}, "ready_date": SOON, "quotes": [], "requests": [
    {"forwarder_id": "F1", "name": "Fast Freight", "email": FWD}, {"forwarder_id": "F2", "name": "Other Freight", "email": OTHER}]}


@pytest.fixture
def out(world, mail, monkeypatch):  # noqa: F811
    """The same deal, its goods inspected, given to a customs agent and offered to two forwarders."""
    monkeypatch.setattr("shared.orchestration.continuations._publish_exception", AsyncMock())
    monkeypatch.setattr("services.docugen.service._freight_split", lambda f, value: (0, 0, round(value * 0.9, 2)))
    monkeypatch.setattr(compliance, "open_blocks", AsyncMock(return_value=[]))
    monkeypatch.setattr("shared.telegram.send_message", AsyncMock())
    world.app.dependency_overrides[require_portless] = lambda: STAFF
    world.mail = mail
    world.at = lambda status, **kw: run(_deal(world, status, **{"cha": dict(CHA), "freight_rfq": dict(RFQ), **kw}))
    world.at("QC_PASSED")
    return world


def _again(w):
    return run(w.deals.get("D-1"))


# -- customs agent -----------------------------------------------------------------

def test_the_agent_sees_what_it_files_with_and_nothing_else(out):
    for i, (kind, draft) in enumerate((("CI", False), ("PL", True), ("SALES_CONTRACT", False))):
        run(out.papers.save(make(DocumentRecord, doc_id=f"DOC-{i}", deal_id="D-1", doc_type=kind, status="RENDERED", draft=draft)))
    text = out.client.get(_url(out, "customs")).text
    assert "Nhava CHA" in text and "USD 100,000.00" in text and "USD 90,000.00" in text and "RoDTEP" in text
    assert "DOC-0" in text and "DOC-1" not in text and "DOC-2" not in text
    for secret in ("Rice Mill Secret", "sales@ricemill.test", "77,700", "Fast Freight"):
        assert secret not in text
    assert 'lang="en"' in out.client.get(_url(out, "customs") + "?lang=ar", headers={"accept-language": "ar"}).text


def _checklist(out, **kw):
    return _press(out, "checklist", "customs", **{"name": "Ravi", "hs_code": "1006.30", "fob_value": "90,000", "rodtep": "yes", **kw})


def test_a_checklist_equal_to_our_papers_still_waits_for_a_person(out):
    assert _checklist(out).status_code == 303
    [gate] = _gates(out, "APPROVE_SB_CHECKLIST")
    assert gate.status == "PENDING" and "checklist_equals_papers" in gate.risk_flags and "equal our papers" in gate.summary
    assert "We are checking it" in out.client.get(_url(out, "customs")).text
    assert _checklist(out).status_code == 303 and len(_gates(out, "APPROVE_SB_CHECKLIST")) == 1  # pressed twice


def test_every_difference_of_the_checklist_is_named(out):
    _checklist(out, hs_code="09041100", fob_value="80000", rodtep="", text="please hurry")
    [gate] = _gates(out, "APPROVE_SB_CHECKLIST")
    assert "checklist_differs" in gate.risk_flags and "please hurry" in gate.callback_payload["checklist"]
    for part in ("HS code 09041100 instead of", "FOB value USD 80,000.00 instead of USD 90,000.00", "RoDTEP is not declared"):
        assert part in gate.summary


@pytest.mark.parametrize("form", [{"hs_code": "12"}, {"fob_value": "many"}, {"fob_value": "-5"}, {"name": ""}])
def test_a_checklist_that_cannot_be_right_is_sent_back(out, form):
    assert _checklist(out, **form).status_code == 409 and not _gates(out, "APPROVE_SB_CHECKLIST")


def test_no_checklist_before_the_inspection_and_no_filing_before_the_approval(out):
    assert _press(out, "shipping-bill", "customs", number="7654321", date=TODAY.isoformat()).status_code == 409
    out.at("PO_ISSUED")
    assert _checklist(out).status_code == 409
    assert "opens here once the goods have passed" in out.client.get(_url(out, "customs")).text


def test_the_shipping_bill_now_and_the_export_order_later(out, monkeypatch):
    manual = AsyncMock()
    monkeypatch.setattr("services.shield_link.service.record_manual_customs", manual)
    out.at("IN_TRANSIT", cha={**CHA, "checklist_approved_at": "2027-01-01T00:00:00+00:00", "status": "filing_approved"})
    day = (TODAY - timedelta(days=1)).isoformat()
    bill = lambda **kw: _press(out, "shipping-bill", "customs", **{"number": "765 4321", "date": day, "port_code": "innsa1", "rodtep": "yes", **kw})  # noqa: E731
    for wrong in ({"number": "12"}, {"date": "soon"}, {"date": SOON}, {"leo_date": (TODAY - timedelta(days=9)).isoformat()}):
        assert bill(**wrong).status_code == 409
    assert bill().status_code == 303
    kept = _again(out).cha["shipping_bill"]
    assert (kept["number"], kept["port_code"], kept["declared"]) == ("7654321", "INNSA1", ["rodtep"]) and manual.await_count == 0
    assert "Let Export Order date when customs gives it" in out.client.get(_url(out, "customs")).text
    assert "Another Shipping Bill number" in bill(number="1112223").text
    assert bill(leo_date=TODAY.isoformat()).status_code == 303 and manual.await_count == 1
    assert manual.await_args.kwargs["by"] == f"cha:{AGENT}" and manual.await_args.kwargs["let_export_order_date"] == TODAY.isoformat()
    assert "Let Export Order on" in out.client.get(_url(out, "customs")).text


def test_the_agents_invoice_once_in_its_own_currency(out, monkeypatch):
    monkeypatch.setattr("shared.currency.usd_rate", AsyncMock(return_value=100.0))
    charge = lambda **kw: _press(out, "charges", "customs", **{"amount": "15000", "currency": "INR", **kw})  # noqa: E731
    assert charge().status_code == 409  # nothing filed yet
    out.at("IN_TRANSIT", cha={**CHA, "status": "leo", "shipping_bill": {"number": "7654321", "date": SOON}})
    assert charge(amount="0").status_code == 409
    assert charge().status_code == 303 and _again(out).cha["invoice"]["amount_usd"] == 150.0
    assert charge(amount="99999").status_code == 303 and _again(out).cha["invoice"]["amount_usd"] == 150.0
    monkeypatch.setattr("shared.currency.usd_rate", AsyncMock(return_value=None))
    out.at("IN_TRANSIT", cha={**CHA, "status": "leo", "shipping_bill": {"number": "7654321", "date": SOON}})
    assert "could not convert" in charge().text


# -- forwarder -----------------------------------------------------------------------

F1, F2 = "freight-F1", "freight-F2"


def _quote(out, role=F1, **kw):
    return _press(out, "quote", role, **{"rate_20GP": "1,000", "valid_until": LATER, "transit_days": "12", **kw})


def _booking(out, **kw):
    return _press(out, "booking", F1, **{"carrier": "Maersk", "booking_reference": "BK-77", "etd": SOON, "eta": LATER, "vessel": "Star", **kw})


def test_the_forwarder_sees_the_shipment_never_the_price_of_the_goods(out):
    text = out.client.get(_url(out, F1)).text
    assert "Fast Freight" in text and "4 × 20&#39; container" in text and "100 MT" in text
    for secret in ("100,000", "1,000.00", "Rice Mill Secret", "Gulf Foods", "Other Freight", "Nhava CHA"):
        assert secret not in text
    assert out.client.get(_url(out, F1).replace("freight-F1", "freight-F2")).status_code == 404


def test_rates_can_be_changed_until_somebody_is_chosen(out):
    for wrong in ({"rate_20GP": ""}, {"rate_20GP": "x"}, {"valid_until": "2020-01-01"}, {"valid_until": ""}, {"transit_days": "400"}):
        assert _quote(out, **wrong).status_code == 409
    assert _quote(out).status_code == 303 and _quote(out, rate_20GP="900").status_code == 303
    [q] = _again(out).freight_rfq["quotes"]
    assert q["total_usd"] == 3600 and q["forwarder_id"] == "F1"
    assert "USD 3,600.00" in out.client.get(_url(out, F1)).text and "3,600" not in out.client.get(_url(out, F2)).text


def test_staff_choose_one_and_only_it_may_book(out):
    _quote(out)
    _quote(out, F2, rate_20GP="1500")
    choose = lambda f: out.client.post(f"/portal/deals/D-1/forwarders/{f}/choose")  # noqa: E731
    pages = {p["role"]: p for p in out.client.get("/portal/deals/D-1").json()["pages"]}
    assert pages[F1]["quote"]["can_choose"] and pages[F1]["quote"]["total_usd"] == 4000 and pages[F1]["name"] == "Fast Freight"
    assert pages["customs"]["name"] == "Nhava CHA" and pages["buyer"]["quote"] is None
    assert _booking(out).status_code == 409  # nobody chosen
    assert choose("F2").json()["total_usd"] == 6000 and out.mail[-1].to_address == OTHER
    assert choose("F1").json()["delivered"] is True  # staff changed their mind: the first one is told
    assert [m.to_address for m in out.mail[-2:]] == [FWD, OTHER] and "do not book" in out.mail[-1].body
    assert choose("F1").status_code == 200 and choose("F9").status_code == 404
    assert "gone to another forwarder" in out.client.get(_url(out, F2)).text
    assert "We take your quote of <b>USD 4,000.00</b>" in out.client.get(_url(out, F1)).text
    assert _quote(out, F2).status_code == 409


def test_nobody_is_chosen_too_early_too_late_or_during_a_hold(out, monkeypatch):
    _quote(out)
    choose = lambda: out.client.post("/portal/deals/D-1/forwarders/F1/choose")  # noqa: E731
    quoted = _again(out).freight_rfq
    out.at("PO_ISSUED", freight_rfq=quoted)
    assert choose().status_code == 409
    out.at("QC_PASSED", freight_rfq={**quoted, "quotes": [{**quoted["quotes"][0], "valid_until": "2020-01-01"}]})
    assert "ask for a new one" in choose().json()["detail"]
    out.at("QC_PASSED", freight_rfq=quoted)
    monkeypatch.setattr(compliance, "open_blocks", AsyncMock(return_value=["seal_mismatch"]))
    assert "seal_mismatch" in choose().json()["detail"] and out.mail == []


def test_the_booking_goes_through_the_same_checks_as_ours(out, monkeypatch):
    from services.shield_link.service import InvalidDealState
    _quote(out)
    out.client.post("/portal/deals/D-1/forwarders/F1/choose")
    book = AsyncMock(side_effect=InvalidDealState("D-1", "QC_PASSED", "a loading record"))
    monkeypatch.setattr("services.shield_link.service.book_freight_by_hand", book)
    for wrong in ({"eta": SOON}, {"etd": ""}, {"carrier": "M"}, {"booking_reference": "1"}):
        assert _booking(out, **wrong).status_code == 409
    assert book.await_count == 0
    r = _booking(out)
    assert r.status_code == 409 and "a check on our side is open" in r.text and "loading record" not in r.text
    book.side_effect = None
    assert _booking(out).status_code == 303
    req = book.await_args.args[1]
    assert req.cost_usd == 4000 and req.booking_reference == "BK-77" and book.await_args.kwargs["by"] == "forwarder:F1"


def test_news_of_the_voyage_and_the_delivery_goes_to_a_person(out, monkeypatch):
    chosen = {**RFQ, "chosen": {"forwarder_id": "F1", "forwarder": "Fast Freight", "email": FWD, "total_usd": 4000.0}}
    out.at("IN_TRANSIT", freight_rfq=chosen)
    order = make(ThirdPartyOrderRecord, tpo_id="T1", deal_id="D-1", order_type="FREIGHT", provider="manual", status="BOOKED", ext_ref="BK-77",
                 carrier="Maersk", etd=SOON, eta=LATER, last_milestone=None)
    run(out.orders.save(order))
    told = AsyncMock()
    monkeypatch.setattr("services.shield_link.service.record_milestone", told)
    news = lambda what, **kw: _press(out, "news", F1, what=what, date=TODAY.isoformat(), **kw)  # noqa: E731
    assert news("SUNK").status_code == 409 and news("DEPARTED").status_code == 303
    assert told.await_args.args[0] == "BK-77" and told.await_args.args[1].milestone == "DEPARTED"
    assert news("DELIVERED").status_code == 303 and told.await_count == 1
    [gate] = _gates(out, "PARSE_INBOUND_EMAIL")
    assert gate.status == "PENDING" and "reports the delivery" in gate.summary
    run(out.orders.save(order.model_copy(update={"last_milestone": "ARRIVED"})))
    text = out.client.get(_url(out, F1)).text
    assert "The goods were delivered" in text and "The ship has left" not in text
    assert "BK-77" not in out.client.get(_url(out, F2)).text


# -- the links -----------------------------------------------------------------------

async def test_the_agent_gets_its_link_by_email(out):
    body = links.with_paragraph("Hello", await links.paragraph("D-1", links.CUSTOMS, AGENT))
    path = re.search(r"https://\S+", body).group(0)[len("https://api.portless.test"):]
    assert out.client.get(path).status_code == 200
    await cha.approve_filing("D-1", {})
    assert out.mail[-1].to_address == AGENT and "/p/D-1/customs/" in out.mail[-1].body


def test_a_page_ends_with_the_job(out):
    url = _url(out, "customs")
    out.at("QC_PASSED", cha={**CHA, "agent_email": "new@agent.test"})
    assert out.client.get(url).status_code == 404 and out.client.get(_url(out, "customs")).status_code == 200
    _set(out, "QC_PASSED")
    assert out.client.get(url).status_code == 404
