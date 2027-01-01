"""Orders with one route and ship week in one booking: found, asked, compared, taken, and news for all of
them afterwards. No order ever gets another one's containers, delivery or costs (C31)."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from services.shield_link import service as sl
from services.shield_link import space
from services.shield_link.repository import InMemoryShieldLinkRepository
from services.shield_link.schemas import RecordMilestoneRequest, ThirdPartyOrderRecord
from shared.auth.dependencies import require_portless
from shared.orchestration import compliance, daily_list, kill_switch, trade_brief
from shared.orchestration import freight_procurement as fp
from shared.orchestration import shared_booking as sb
from tests.factories import make

NOW = datetime.now(timezone.utc)
TODAY = NOW.date()


def day(n: int) -> str:
    return (TODAY + timedelta(days=n)).isoformat()


@pytest.fixture
def w(monkeypatch):
    """Three orders Mundra to Jebel Ali and a small world around them."""
    sb.reset_for_tests()
    fp.reset_for_tests()
    monkeypatch.setenv("FREIGHT_PROCUREMENT_ENABLED", "true")
    monkeypatch.setenv("SHARED_BOOKING_DAYS", "7")
    world = NS(deals={}, wanted={}, briefs={}, mails=[], orders=InMemoryShieldLinkRepository())

    def add(did, wanted, *, pol="Mundra, IN", pod="Jebel Ali, AE", incoterm="CIF", qty=50.0, status="SUPPLIER_DISPATCH_READY", **kw):
        world.deals[did] = NS(deal_id=did, status=status, hs_code="10063090", market="AE", quantity_mt=qty, freight_rfq=kw.pop("rfq", {}),
                              supplier_legs=[], cost_sheet={"container_choice": {"boxes": {"40HC": int(qty // 25)}}}, **kw)
        world.wanted[did] = TODAY + timedelta(days=wanted)
        world.briefs[did] = {"port_of_loading": pol, "port_of_destination": pod, "incoterm": incoterm, "product": "Rice"}

    world.add = add

    class Deals:
        async def list_active(self, limit=0):
            return list(world.deals.values())

        async def get(self, did):
            return world.deals.get(did)

        async def set_fields(self, did, fields):
            for k, v in fields.items():
                setattr(world.deals[did], k, v)

    async def brief(did):
        return world.briefs[did]

    async def expected(deal):
        return world.wanted[deal.deal_id]

    async def send(req):
        world.mails.append(req)
        return NS(outcome=NS(value="sent"))

    async def url(did, role, email):
        return f"https://x.test/p/{did}/{role}/sig"

    monkeypatch.setattr("services.deals.repository.get_repository", lambda: Deals())
    monkeypatch.setattr("services.shield_link.repository.get_repository", lambda: world.orders)
    monkeypatch.setattr(trade_brief, "brief", brief)
    monkeypatch.setattr(space, "expected", expected)
    monkeypatch.setattr("services.email_gateway.sender.send_email", send)
    monkeypatch.setattr("services.portal.links.url", url)
    monkeypatch.setattr(compliance, "open_blocks", AsyncMock(return_value=[]))
    monkeypatch.setattr(kill_switch, "assert_running", AsyncMock())
    add("DEAL-A00001", 5)
    add("DEAL-B00001", 9, qty=25.0)
    yield world
    sb.reset_for_tests()
    fp.reset_for_tests()


async def _forwarders():
    await fp.put_forwarder({"forwarder_id": "F1", "name": "Alpha", "email": "rates@alpha.test", "lanes": ["AE"]}, by="ops")
    await fp.put_forwarder({"forwarder_id": "F2", "name": "Beta", "email": "rates@beta.test", "lanes": ["ALL"]}, by="ops")


async def _asked(w):
    await _forwarders()
    return (await sb.sweep(NOW))["asked"][0]


def _row(did, start, **kw):
    return {"deal_id": did, "from": day(start), "kind": "dry", "pol": "Mundra, IN", "pod": "Jebel Ali", "boxes": {"40HC": 1}, **kw}


# -- find ------------------------------------------------------------------------------

def test_one_route_one_week():
    rows = [_row("A", 0), _row("B", 7), _row("C", 8), _row("D", 10, pod="Hamburg"), _row("E", 0, kind="reefer")]
    assert [[r["deal_id"] for r in g] for g in sb.together(rows, 7)] == [["A", "B"]]
    assert [[r["deal_id"] for r in g] for g in sb.together([_row("A", 0), _row("C", 8), _row("F", 12)], 7)] == [["C", "F"]]
    assert sb.together([_row("A", 0)], 7) == [] and sb.together([], 7) == []


def test_the_same_port_under_two_names():
    assert len(sb.together([_row("A", 0), _row("B", 1, pod="jebel ali, United Arab Emirates")], 7)) == 1
    assert len(sb.together([_row("A", 0, pod="Little Port, XX"), _row("B", 1, pod="LITTLE  port")], 7)) == 1


@pytest.mark.parametrize("change", [
    {"status": "PO_ISSUED"}, {"status": "IN_TRANSIT"}, {"incoterm": "FOB"}, {"incoterm": "EXW"}, {"pod": None}, {"pol": None},
    {"rfq": {"chosen": {"forwarder_id": "F1"}}}])
async def test_orders_that_cannot_share(w, change):
    w.add("DEAL-C00001", 5, **change)
    assert await sb.candidate(w.deals["DEAL-C00001"], TODAY) is None


async def test_no_inspection_date_booked_freight_or_several_suppliers(w, monkeypatch):
    deal = w.deals["DEAL-A00001"]
    assert (await sb.candidate(deal, TODAY))["from"] == day(5)
    w.wanted["DEAL-A00001"] = None
    assert await sb.candidate(deal, TODAY) is None
    deal.status = "QC_PASSED"                                    # goods ready: any ship from today
    assert (await sb.candidate(deal, TODAY))["from"] == day(0)
    await w.orders.save(make(ThirdPartyOrderRecord, tpo_id="S", deal_id="DEAL-A00001", order_type="SPACE", status="CANCELLED"))
    assert await sb.candidate(deal, TODAY)
    await w.orders.save(make(ThirdPartyOrderRecord, tpo_id="T", deal_id="DEAL-A00001", order_type="SPACE", status="BOOKED"))
    assert await sb.candidate(deal, TODAY) is None
    monkeypatch.setattr("shared.orchestration.supplier_legs.is_multi", lambda d: True)
    assert await sb.candidate(w.deals["DEAL-B00001"], TODAY) is None


# -- ask ----------------------------------------------------------------------------------

async def test_every_forwarder_is_asked_once_for_all_orders(w):
    gid = await _asked(w)
    assert len(w.mails) == 2 and all(f"[FRTS:{gid}]" in m.subject for m in w.mails)
    body = w.mails[0].body
    assert "2 orders" in body and "3 x 40' high cube" in body and f"on or after {day(9)}" in body
    assert "own full containers" in body and "own bill of lading" in body
    assert await sb.sweep(NOW) is None and len(w.mails) == 2     # the same group is not asked again


async def test_switched_off_no_forwarder_or_one_order(w, monkeypatch):
    assert await sb.sweep(NOW) is None and not w.mails            # nobody on the list: nothing is kept either
    assert await sb.view(NOW) == []
    await _forwarders()
    monkeypatch.setenv("SHARED_BOOKING_DAYS", "0")
    assert await sb.sweep(NOW) is None
    monkeypatch.setenv("SHARED_BOOKING_DAYS", "a week")
    assert sb.window_days() == 7
    del w.deals["DEAL-B00001"]
    assert await sb.sweep(NOW) is None and not w.mails


async def test_a_new_order_ends_the_old_request(w):
    first = await _asked(w)
    w.add("DEAL-C00001", 7)
    out = await sb.sweep(NOW)
    assert out["ended"] == [first] and len(out["asked"]) == 1 and len(w.mails) == 4
    assert (await sb.handle_reply(first, "rates@alpha.test", "40HC USD 900"))["handled"] is False
    [g] = await sb.view(NOW)
    assert len(g["orders"]) == 3


async def test_one_mailbox_that_fails_does_not_stop_the_others(w, monkeypatch):
    async def send(req):
        if "alpha" in req.to_address:
            raise OSError("mailbox")
        return NS(outcome=NS(value="logged"))
    monkeypatch.setattr("services.email_gateway.sender.send_email", send)
    await _asked(w)
    [g] = await sb.view(NOW)
    assert g["asked"] == ["Alpha", "Beta"] and g["delivered"] == 0


# -- answers -------------------------------------------------------------------------------

async def test_the_joint_price_is_split_and_compared(w):
    gid = await _asked(w)
    w.deals["DEAL-A00001"].freight_rfq = {"quotes": [{"forwarder_id": "F1", "total_usd": 2400.0}]}
    r = await sb.handle_reply(gid, "Rates@Alpha.test", f"40HC USD 1,000, 14 days free, valid until {day(20)}")
    assert r["handled"] and r["quote"]["per_order"] == {"DEAL-A00001": 2000.0, "DEAL-B00001": 1000.0}
    [g] = await sb.view(NOW)
    assert g["offers"][0]["total_usd"] == 3000.0 and g["offers"][0]["saving_usd"] is None     # B has no price of its own
    w.deals["DEAL-B00001"].freight_rfq = {"quotes": [{"forwarder_id": "F2", "total_usd": 1250.0}]}
    [g] = await sb.view(NOW)
    assert g["alone_usd"] == 3650.0 and g["offers"][0]["saving_usd"] == 650.0
    await sb.handle_reply(gid, "someone@beta.test", f"all in USD 2,999.99 total, valid until {day(-1)}")
    [g] = await sb.view(NOW)
    assert [o["forwarder"] for o in g["offers"]] == ["Alpha", "Beta"]   # the cheaper one lapsed
    assert g["offers"][1]["per_order"] == {"DEAL-A00001": 1999.99, "DEAL-B00001": 1000.0}


async def test_strangers_and_unclear_answers_go_to_a_person(w):
    gid = await _asked(w)
    assert (await sb.handle_reply(gid, "x@other.test", "40HC USD 1,000"))["handled"] is False
    assert (await sb.handle_reply(gid, "rates@alpha.test", "We will come back to you"))["handled"] is False
    assert (await sb.handle_reply(gid, "rates@alpha.test", "20GP USD 700"))["handled"] is False   # not these boxes
    with pytest.raises(LookupError):
        await sb.handle_reply("SHIP-00000000", "rates@alpha.test", "40HC USD 1")


def test_the_subject_is_told_from_a_single_request():
    assert sb.parse_token("Re: quote [frts:ship-0a1b2c3d]") == "SHIP-0A1B2C3D"
    assert sb.parse_token("[FRT:DEAL-ABC123]") is None and fp.parse_token("[FRTS:SHIP-0A1B2C3D]") is None and sb.parse_token(None) is None


async def test_the_reply_arrives_by_mail(w, monkeypatch):
    from services.email_processor import service as ep
    from services.email_processor.schemas import InboundEmailRecord, InboundRawEmail
    gid, saved = await _asked(w), AsyncMock()
    monkeypatch.setattr(ep, "get_repository", lambda: NS(save=saved))
    raw = make(InboundRawEmail, from_address="rates@alpha.test", subject=f"Re: x [FRTS:{gid}]", body_text="40HC USD 1,000")
    res = await ep._third_party_thread(make(InboundEmailRecord, deal_id=None), raw)
    assert "shared_freight_quote: handled" in res.message and (await sb.view(NOW))[0]["offers"]


# -- take it ----------------------------------------------------------------------------------

async def test_taking_it_gives_every_order_its_share(w):
    gid = await _asked(w)
    await sb.handle_reply(gid, "rates@alpha.test", f"40HC USD 1,000 valid until {day(20)}")
    w.mails.clear()
    got = await sb.choose(gid, "F1", by="ops@x")
    assert got["total_usd"] == 3000.0 and got["delivered"] and len(w.mails) == 1
    body = w.mails[0].body
    assert "/p/DEAL-A00001/freight-F1/" in body and "/p/DEAL-B00001/freight-F1/" in body and "same booking number" in body
    a, b = (w.deals[d].freight_rfq for d in ("DEAL-A00001", "DEAL-B00001"))
    assert a["chosen"]["total_usd"] == 2000.0 and b["chosen"]["total_usd"] == 1000.0 and a["boxes"] == {"40HC": 2}
    assert [r["forwarder_id"] for r in a["requests"]] == ["F1"] and a["quotes"][0]["shared"] == gid
    assert await sb.choose(gid, "F1", by="ops@x") and len(w.mails) == 1                    # pressed twice
    with pytest.raises(ValueError, match="given to Alpha already"):
        await sb.choose(gid, "F2", by="ops@x")
    assert await sb.sweep(NOW) is None                                                     # not asked again


async def test_requests_to_decide_come_first(w):
    gid = await _asked(w)
    row = await sb._get(gid)
    taken = {"forwarder_id": "F1", "forwarder": "Alpha", "email": "rates@alpha.test", "total_usd": 1.0, "by": "ops", "at": NOW.isoformat()}
    await sb._save({**row, "status": "chosen", "chosen": taken})
    for other, asked in (("SHIP-00000001", NOW - timedelta(days=2)), ("SHIP-00000002", NOW - timedelta(days=1))):
        await sb._save({**row, "group_id": other, "asked_at": asked.isoformat()})
    assert [g["group_id"] for g in await sb.view(NOW)] == ["SHIP-00000002", "SHIP-00000001", gid]
    with pytest.raises(ValueError, match="given to Alpha already"):   # the other forwarder comes too late
        await sb.choose(gid, "F2", by="ops")


async def test_nothing_is_taken_when_one_order_cannot_go(w, monkeypatch):
    gid = await _asked(w)
    await sb.handle_reply(gid, "rates@alpha.test", f"40HC USD 1,000 valid until {day(20)}")
    with pytest.raises(LookupError):
        await sb.choose(gid, "F2", by="ops")
    monkeypatch.setattr(compliance, "open_blocks", AsyncMock(side_effect=lambda d: ["seal_mismatch"] if "B0" in d else []))
    with pytest.raises(ValueError, match="DEAL-B00001: seal_mismatch"):
        await sb.choose(gid, "F1", by="ops")
    monkeypatch.setattr(compliance, "open_blocks", AsyncMock(return_value=["loading_not_verified"]))
    with pytest.raises(ValueError, match="DEAL-A00001 passed its inspection but is not loaded yet"):   # words, not our code
        await sb.choose(gid, "F1", by="ops")
    monkeypatch.setattr(compliance, "open_blocks", AsyncMock(return_value=[]))
    w.deals["DEAL-B00001"].status = "QC_FAILED"
    with pytest.raises(ValueError, match="DEAL-B00001 changed"):
        await sb.choose(gid, "F1", by="ops")
    assert not w.deals["DEAL-A00001"].freight_rfq.get("chosen")


async def test_a_lapsed_price_is_refused(w):
    gid = await _asked(w)
    await sb.handle_reply(gid, "rates@alpha.test", f"40HC USD 1,000 valid until {day(-1)}")
    with pytest.raises(ValueError, match="valid until"):
        await sb.choose(gid, "F1", by="ops")


async def test_the_daily_list(w):
    gid = await _asked(w)
    book = NS()
    assert await daily_list._shared_bookings(book, NOW) == []
    await sb.handle_reply(gid, "rates@alpha.test", f"40HC USD 1,000 valid until {day(20)}")
    [i] = await daily_list._shared_bookings(book, NOW)
    assert "2 orders can go to Jebel Ali" in i.title and "Alpha" in i.suggestion and i.path == "/partners"
    for d, usd in (("DEAL-A00001", 1900.0), ("DEAL-B00001", 950.0)):
        w.deals[d].freight_rfq = {"quotes": [{"forwarder_id": "F2", "total_usd": usd}]}
    assert await daily_list._shared_bookings(book, NOW) == []       # together it costs more: nothing to do
    await sb.choose(gid, "F1", by="ops")
    assert await daily_list._shared_bookings(book, NOW) == []
    w.deals["DEAL-B00001"].status = "QC_FAILED"
    [i] = await daily_list._shared_bookings(book, NOW)
    assert "DEAL-B00001 does not travel" in i.title and "stays" in i.suggestion
    w.deals["DEAL-A00001"].status = "IN_TRANSIT"
    assert await daily_list._shared_bookings(book, NOW) == []


def test_the_routes(w, monkeypatch):
    from services.deals.router import router
    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[require_portless] = lambda: NS(email="ops@x", user_id="u")
    monkeypatch.setattr("shared.audit_log.staff_relay", AsyncMock())
    http = TestClient(app)
    assert http.get("/deals/freight/shared").json() == {"groups": [], "days": 7}
    url = "/deals/freight/shared/SHIP-00000000/choose/F1"
    assert http.post(url).status_code == 404
    monkeypatch.setattr(sb, "choose", AsyncMock(side_effect=ValueError("lapsed")))
    assert http.post(url).status_code == 409
    monkeypatch.setattr(sb, "choose", AsyncMock(return_value={"total_usd": 1.0}))
    assert http.post(url).json() == {"total_usd": 1.0}


async def test_in_the_database(w, monkeypatch):
    from mongomock_motor import AsyncMongoMockClient
    col = AsyncMongoMockClient()["t"]["shared_bookings"]
    monkeypatch.setattr(sb, "_collection", lambda: col)
    gid = await _asked(w)
    assert (await sb.handle_reply(gid, "rates@alpha.test", f"40HC USD 1,000 valid until {day(20)}"))["handled"]
    assert (await sb.view(NOW))[0]["offers"][0]["total_usd"] == 3000.0
    assert (await sb.choose(gid, "F1", by="ops"))["forwarder"] == "Alpha"
    with pytest.raises(LookupError):
        await sb._get("SHIP-00000000")


# -- one booking number, several orders ------------------------------------------------------------

@pytest.fixture
def booked(w, monkeypatch):
    """A and B under booking BK-9 with Maersk; C has the same number at another line."""
    moved: list = []

    async def transition(did, status, note=""):
        moved.append((did, status))

    monkeypatch.setattr(sl, "get_repository", lambda: w.orders)
    monkeypatch.setattr(sl, "_transition_deal", transition)
    monkeypatch.setattr(sl, "_fetch_deal", AsyncMock(return_value=NS(status="IN_TRANSIT")))
    w.events = []

    async def emit(topic, did, payload):
        w.events.append((did, payload))

    monkeypatch.setattr(sl, "_emit", emit)
    monkeypatch.setattr("shared.orchestration.freight_status.sync", AsyncMock())
    w.moved = moved

    async def put(tpo, did, box, carrier="Maersk", **kw):
        await w.orders.save(make(ThirdPartyOrderRecord, **{
            "tpo_id": tpo, "deal_id": did, "order_type": "FREIGHT", "provider": "manual", "status": "BOOKED", "ext_ref": "BK-9",
            "carrier": carrier, "container_number": box, "containers": [], "last_milestone": None, "delivered_at": None, **kw}))
    w.put = put
    return w


async def _three(w):
    await w.put("T-A", "A", "MSKU0000001")
    await w.put("T-B", "B", "MSKU0000002")
    await w.put("T-C", "C", "HLCU0000003", carrier="Hapag-Lloyd")


async def test_the_ship_leaves_with_both(booked):
    await _three(booked)
    res = await sl.record_milestone("T-A", RecordMilestoneRequest(milestone="DEPARTED", seal_numbers=["S1"], container_number="MSKU0000001"))
    assert res["deal_id"] == "A" and res["also"] == "B"
    last = {t: (await booked.orders.get(t)).last_milestone for t in ("T-A", "T-B", "T-C")}
    assert last == {"T-A": "DEPARTED", "T-B": "DEPARTED", "T-C": None}
    seals = {did: p["seal_numbers"] for did, p in booked.events}
    assert seals == {"A": ["S1"], "B": []}                                   # a seal belongs to one order
    assert (await booked.orders.get("T-B")).container_number == "MSKU0000002"


async def test_one_delivery_is_one_buyers_delivery(booked):
    await booked.put("T-A", "A", "MSKU0000001")
    await booked.put("T-B", "B", None, containers=[{"equipment_reference": "MSKU 0000002"}])
    with pytest.raises(sl.SharedBookingError, match="A, B"):
        await sl.record_milestone("BK-9", RecordMilestoneRequest(milestone="DELIVERED"))
    assert (await sl.record_milestone("BK-9", RecordMilestoneRequest(milestone="DELIVERED", container_number="MSKU0000002")))["deal_id"] == "B"
    assert (await booked.orders.get("T-A")).delivered_at is None and (await booked.orders.get("T-B")).delivered_at
    assert (await sl.record_milestone("T-A", RecordMilestoneRequest(milestone="CLEARED")))["deal_id"] == "A"


async def test_space_or_a_cancelled_order_under_the_number_gets_no_news(booked):
    await booked.put("T-S", "S", None, order_type="SPACE")
    await booked.put("T-X", "X", None, status="CANCELLED")
    with pytest.raises(sl.TpoNotFoundError):
        await sl.record_milestone("T-S", RecordMilestoneRequest(milestone="DEPARTED"))
    await booked.put("T-A", "A", "MSKU0000001")
    assert (await sl.record_milestone("BK-9", RecordMilestoneRequest(milestone="DELIVERED")))["deal_id"] == "A"
    assert {d for d, _ in booked.events} == {"A"}
    with pytest.raises(sl.TpoNotFoundError):
        await sl.record_milestone("BK-NONE", RecordMilestoneRequest(milestone="DEPARTED"))


async def test_giving_one_orders_space_back_keeps_the_others(booked, monkeypatch):
    monkeypatch.setattr(space, "get_repository", lambda: booked.orders)
    cancel = AsyncMock()
    monkeypatch.setattr("shared.connectors.shields.get_freight_connector", lambda p: NS(cancel=cancel))
    await booked.put("T-S", "S", None, order_type="SPACE", provider="maersk")
    await booked.put("T-A", "A", "MSKU0000001", provider="maersk")
    await space._give_back(await booked.orders.get("T-S"), "the inspection failed")
    assert cancel.await_count == 0 and (await booked.orders.get("T-S")).status == "CANCELLED"
    assert "take out only the containers of this order" in booked.events[-1][1]["error"]


def test_the_relay_says_which_order_is_meant(monkeypatch):
    from services.shield_link import router as r
    monkeypatch.setattr(r, "record_milestone", AsyncMock(side_effect=sl.SharedBookingError([NS(deal_id="A"), NS(deal_id="B")], "DELIVERED")))
    app = FastAPI()
    app.include_router(r.router)
    app.dependency_overrides[require_portless] = lambda: NS(email="ops@x", user_id="u")
    res = TestClient(app).post("/shield-link/freight/BK-9/milestone", json={"milestone": "DELIVERED"})
    assert res.status_code == 409 and "A, B" in res.json()["detail"]


