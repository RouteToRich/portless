"""The bill of lading leaves us only against the whole payment, and reaches the buyer before the ship."""
from __future__ import annotations

from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from services.deals.router import router as deals_router
from services.shield_link.schemas import ThirdPartyOrderRecord
from shared.auth.dependencies import AuthUser, get_current_user, require_portless
from shared.orchestration import bill_of_lading as bl, cargo_insurance, compliance, evidence, export_certs, kill_switch, notifications
from tests.factories import make, run
from tests.test_daily_list import full  # noqa: F401
from tests.test_private_pages import NOW, _deal, _hold, _url, world  # noqa: F401

TODAY = NOW.date().isoformat()
COURIER = {"form": "original", "sent_on": TODAY, "courier": "DHL", "tracking": "123", "by": "ops"}


@pytest.fixture
def sea(world, monkeypatch):  # noqa: F811
    """Goods at sea, the bill issued, all money in escrow, arrival in five days."""
    world.mail = AsyncMock()
    monkeypatch.setattr(notifications, "notify_party", world.mail)
    monkeypatch.setattr(compliance, "open_blocks", AsyncMock(return_value=[]))
    run(_deal(world, "IN_TRANSIT"))
    _hold(world)
    ship(world)
    return world


def ship(w, **kw):
    kw = {"status": "BOOKED", "transport_document_reference": "MAEU123", "ebl_status": "ISSUED", "last_milestone": "DEPARTED",
          "eta": (NOW + timedelta(days=5)).isoformat(), **kw}
    run(w.orders.save(make(ThirdPartyOrderRecord, tpo_id="F-1", deal_id="D-1", order_type="FREIGHT", provider="maersk", **kw)))


async def _state(w):
    return await bl.state(await w.deals.get("D-1"))


async def test_ready_when_issued_and_paid(sea):
    s = await _state(sea)
    assert s["number"] == "MAEU123" and s["wait_for"] == [] and s["handover"] is None


@pytest.mark.parametrize("what, said", [
    ("draft", "has not issued"), ("partly", "not complete in escrow"), ("dispute", "dispute"), ("block", "compliance block"),
    ("paused", "paused")])
def test_what_keeps_it_with_us(sea, monkeypatch, what, said):
    if what == "draft":
        ship(sea, ebl_status="DRAFT")
    elif what == "partly":
        _hold(sea, status="PARTIALLY_FUNDED")
    elif what == "dispute":
        _hold(sea, disputed=True)
    elif what == "block":
        monkeypatch.setattr(compliance, "open_blocks", AsyncMock(return_value=["x"]))
    else:
        monkeypatch.setattr(kill_switch, "is_paused", AsyncMock(return_value=True))
    assert said in run(_state(sea))["wait_for"][0]

    async def hand():
        await bl.hand_over(await sea.deals.get("D-1"), **COURIER)
    with pytest.raises(ValueError, match="not yet"):
        run(hand())
    assert not run(sea.deals.get("D-1")).bl_handover and not sea.mail.await_count


def test_the_number_of_an_issued_bill():
    assert bl.issued(None) is None
    assert bl.issued(SimpleNamespace(transport_document_reference="X", ebl_status=None)) == "X"  # a forwarder gives only the number


async def test_originals_by_courier_then_received(sea):
    deal = await sea.deals.get("D-1")
    for wrong in ({"form": "fax"}, {"tracking": " "}, {"sent_on": "soon"}, {"sent_on": (NOW + timedelta(days=3)).date().isoformat()}):
        with pytest.raises(ValueError):
            await bl.hand_over(deal, **{**COURIER, **wrong})
    with pytest.raises(ValueError, match="no original"):
        await bl.received(deal, TODAY, by="ops")
    out = await bl.hand_over(deal, **COURIER)
    assert out["handover"]["originals"] == 3
    kind, ctx = sea.mail.await_args.args[2:4]
    subject, body = notifications._TEMPLATES[kind]({**ctx, "deal_id": "D-1"})
    assert "MAEU123" in subject and "by DHL, tracking number 123" in body and "Rice Mill" not in body
    with pytest.raises(ValueError, match="already"):
        await bl.hand_over(await sea.deals.get("D-1"), **COURIER)
    with pytest.raises(ValueError, match="before it was sent"):
        await bl.received(await sea.deals.get("D-1"), "2020-01-01", by="ops")
    await bl.received(await sea.deals.get("D-1"), TODAY, by="ops")
    assert (await sea.deals.get("D-1")).bl_handover["received_on"] == TODAY


@pytest.mark.parametrize("form, mail, page", [("telex_release", "telex release", "without an original bill of lading"),
                                              ("sea_waybill", "sea waybill", "no original is needed")])
def test_without_paper(sea, form, mail, page):
    async def hand():
        await bl.hand_over(await sea.deals.get("D-1"), form=form, sent_on=TODAY, by="ops", courier="DHL", tracking="1")
    run(hand())
    deal = run(sea.deals.get("D-1"))
    assert deal.bl_handover["courier"] is None and deal.bl_handover["originals"] is None
    ctx = sea.mail.await_args.args[3]
    assert mail in notifications._TEMPLATES["bill_released"]({**ctx, "deal_id": "D-1"})[1]
    assert page in sea.client.get(_url(sea)).text
    assert "Release of the goods" not in sea.client.get(_url(sea, "supplier")).text


async def test_the_daily_list_asks_in_time(sea, full, monkeypatch):  # noqa: F811
    from tests.test_daily_list import _items
    items = [i for i in await _items() if i["kind"] == "paper"]
    assert [(i["id"], i["answer"]) for i in items] == [("D-1:bill_of_lading", "do")] and "in 5 days" in items[0]["why"]
    monkeypatch.setenv("BL_HANDOVER_DAYS_BEFORE_ARRIVAL", "3")
    assert not [i for i in await _items() if i["kind"] == "paper"]
    monkeypatch.setenv("BL_HANDOVER_DAYS_BEFORE_ARRIVAL", "x")  # not a number: 10
    deal = await sea.deals.get("D-1")
    order = (await sea.orders.list_by_deal("D-1"))[0]
    for eta, said in ((None, "not known"), ("later", "not known"), (NOW.isoformat(), "has arrived")):
        await sea.orders.save(order.model_copy(update={"eta": eta}))
        assert said in (await bl.open_papers(deal, NOW))[0]["why"]
    hold = await sea.money.get_hold_by_deal("D-1")
    await sea.money.save_hold(hold.model_copy(update={"disputed": True}))
    assert (await bl.open_papers(deal, NOW))[0]["ready"] is False


async def test_the_insurer_is_told_before_the_ship_leaves(sea, monkeypatch):
    monkeypatch.setenv("EXPORT_CERTS_REQUIRED", "true")
    monkeypatch.setattr(export_certs, "_collection", lambda: None)
    export_certs.reset_for_tests()
    order = (await sea.orders.list_by_deal("D-1"))[0]

    async def why(**kw):
        await sea.orders.save(order.model_copy(update=kw))
        return next((p["why"] for p in await bl.open_papers(await sea.deals.get("D-1"), NOW) if p["paper"] == "insurance"), None)
    assert "has left" in await why()
    assert "booked on a ship" in await why(last_milestone=None)
    assert await why(last_milestone=None, etd="2027-01-09T00:00:00") == "The ship leaves on 2027-01-09."
    assert await why(last_milestone="DELIVERED") is None
    await cargo_insurance.record_declaration("D-1", certificate_no="POL-1", insurer="NIA", sum_insured_usd=None, by="ops")
    assert await why(last_milestone="DEPARTED") is None


async def test_it_is_in_the_evidence_pack(sea):
    await bl.hand_over(await sea.deals.get("D-1"), **COURIER)
    pack = await evidence.build_evidence_pack("D-1")
    assert pack["shipping_papers"]["bill_of_lading_handover"]["tracking"] == "123"
    assert any("Bill of lading handed over (original)" in str(e) for e in pack["timeline"])


def test_routes(sea, monkeypatch):
    sea.app.include_router(deals_router)
    url = "/deals/D-1/bill-of-lading"
    assert sea.client.get(url).status_code in (401, 403)
    user = make(AuthUser, email="ops@portless.in", is_portless=True, org_id="ORG")
    sea.app.dependency_overrides[require_portless] = sea.app.dependency_overrides[get_current_user] = lambda: user
    assert sea.client.get(url).json()["number"] == "MAEU123"
    assert sea.client.post(f"{url}/received", json={"received_on": TODAY}).status_code == 409
    body = {k: v for k, v in COURIER.items() if k != "by"}
    assert sea.client.post(f"{url}/handover", json=body).json()["handover"]["by"]
    assert sea.client.post(f"{url}/handover", json=body).status_code == 409
    assert sea.client.post(f"{url}/received", json={"received_on": TODAY}).json()["handover"]["received_on"] == TODAY
    assert {"shipment.bill_of_lading_handed_over", "shipment.bill_of_lading_received"} <= set(sea.audit)
