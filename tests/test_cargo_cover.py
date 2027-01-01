"""Every shipment we insure is declared or insured before the ship leaves, once, and never at a surprise price."""
from __future__ import annotations

import base64
from datetime import timedelta
from unittest.mock import AsyncMock

import httpx
import pytest

from services.deals.router import router as deals_router
from services.email_gateway import sender
from services.email_gateway.schemas import SendEmailResult, SendOutcome
from services.email_processor import service as inbox
from services.insurance_sandbox import main as sim_app, redkik as sim
from services.shield_link.schemas import ThirdPartyOrderRecord
from shared import provider_connections, readiness
from shared.auth.dependencies import AuthUser, get_current_user, require_portless
from shared.connectors import redkik
from shared.connectors.payments import ConnectorError
from shared.orchestration import bill_of_lading as bl, cargo_cover as cover, cargo_insurance, compliance, continuations, deal_watcher, export_certs, kill_switch
from tests.factories import make, run
from tests.test_private_pages import NOW, _deal, _hold, world  # noqa: F401

INSURER = "marine@insurer.test"


def ship(w, tpo="F-1", **kw):
    kw = {"status": "BOOKED", "last_milestone": None, "eta": (NOW + timedelta(days=12)).isoformat(), "etd": NOW.isoformat(),
          "vessel": "MAERSK TEST", "voyage": "701W", "ext_ref": "MAEU-77", "origin_port": "Chennai, IN", "destination_port": "Jebel Ali, AE", **kw}
    run(w.orders.save(make(ThirdPartyOrderRecord, tpo_id=tpo, deal_id="D-1", order_type="FREIGHT", provider="maersk", **kw)))


@pytest.fixture
def booked(world, monkeypatch):  # noqa: F811
    """Rice for USD 100,000 CIF Jebel Ali, just booked on a ship; the mailbox works."""
    world.sent, world.events = [], []

    async def send(req):
        world.sent.append(req)
        return SendEmailResult(outcome=SendOutcome.SENT)

    class Bus:
        async def publish(self, event):
            world.events.append(event.payload)
    monkeypatch.setattr(sender, "send_email", send)
    monkeypatch.setattr("shared.bus.get_publisher", lambda: Bus())
    monkeypatch.setenv("PORTLESS_MARINE_POLICY", "OMP-9")
    monkeypatch.setenv("INSURER_DECLARATION_EMAIL", INSURER)
    export_certs.reset_for_tests()
    run(_deal(world, "IN_TRANSIT"))
    ship(world)
    yield world
    export_certs.reset_for_tests()


@pytest.fixture
def api(booked, monkeypatch):
    """The same order with the insurer's API on our simulator."""
    monkeypatch.setenv("INSURANCE_PROVIDER", "redkik")
    monkeypatch.setenv("INSURANCE_SANDBOX_PROVIDERS", "redkik")
    sim_app.reset()
    redkik._TOKENS.clear()
    yield booked
    sim_app.reset()


async def _ins(w):
    return (await w.deals.get("D-1")).insurance


def _asked(what):
    return [r for r in sim.STATE.requests if r["path"].endswith(what)]


# -- by e-mail ---------------------------------------------------------------------

async def test_the_declaration_goes_out_once_and_names_no_purchase_price(booked):
    first = await cover.arrange("D-1")
    assert first["status"] == "declared" and first["sum_insured_usd"] == 110000.0
    await cover.arrange("D-1")
    mail, = booked.sent
    assert mail.to_address == INSURER and cover.parse_token(mail.subject) == "D-1"
    for said in ("OMP-9", "Jebel Ali", "MAERSK TEST / 701W", "USD 110,000.00", "Institute Cargo Clauses (A)", "Gulf Foods"):
        assert said in mail.body
    assert "Rice Mill Secret" not in mail.body
    assert "declared to marine@insurer.test" in cover.todo(await booked.deals.get("D-1"))
    await cover.arrange("D-1", again=True, by="ops")
    assert len(booked.sent) == 2


@pytest.mark.parametrize("sender_, text, ok", [
    ("desk@insurer.test", "Dear team,\nCertificate number: MC/2027-0042\nregards", True),
    (INSURER, "> Certificate number: with the number", False),
    (INSURER, "Certificate no. pending", False),
    ("marine@other.test", "Certificate number: MC/2027-0042", False)])
def test_only_the_insurer_and_only_a_number_count(booked, sender_, text, ok):
    run(cover.arrange("D-1"))
    out = run(cover.handle_reply("D-1", sender_, text))
    assert out["handled"] is ok
    assert (run(_ins(booked)).get("declaration") or {}).get("certificate_no") == ("MC/2027-0042" if ok else None)


def test_a_stranger_on_the_same_free_mail_service_is_not_the_insurer(booked, monkeypatch):
    monkeypatch.setenv("INSURER_DECLARATION_EMAIL", "broker@gmail.com")
    run(cover.arrange("D-1"))
    assert not run(cover.handle_reply("D-1", "other@gmail.com", "Certificate number: MC-1234"))["handled"]
    assert run(cover.handle_reply("D-1", "broker@gmail.com", "Certificate number: MC-1234"))["handled"]


async def test_the_reply_reaches_the_deal_through_the_mailbox(booked, monkeypatch):
    from services.email_processor.repository import InMemoryEmailProcessorRepository
    from services.email_processor.schemas import InboundEmailRecord, InboundRawEmail
    await cover.arrange("D-1")
    monkeypatch.setattr(inbox, "get_repository", lambda _r=InMemoryEmailProcessorRepository(): _r)
    raw = make(InboundRawEmail, from_address=INSURER, subject=f"Re: {booked.sent[0].subject}", body_text="Certificate no: MC-5")
    out = await inbox._third_party_thread(make(InboundEmailRecord), raw)
    assert out.status.value == "processed"
    assert (await _ins(booked))["cover"]["status"] == "insured"


async def test_not_sent_is_tried_again_three_times_then_a_person(booked, monkeypatch):
    monkeypatch.setattr(sender, "send_email", AsyncMock(return_value=SendEmailResult(outcome=SendOutcome.LOGGED)))
    monkeypatch.setattr("shared.leader_lock.once", AsyncMock(return_value=True))
    for _ in range(5):
        await cover.sweep([await booked.deals.get("D-1")])
    c = (await _ins(booked))["cover"]
    assert c["status"] == "failed" and c["tries"] == cover.TRIES and sender.send_email.await_count == cover.TRIES
    assert "no mailbox" in cover.todo(await booked.deals.get("D-1"))


@pytest.mark.parametrize("change", ["fob", "no_ship", "no_address", "no_policy", "unknown", "paused", "recorded"])
def test_when_nothing_is_sent(booked, monkeypatch, change):
    if change == "fob":
        run(booked.docs.save_pi(booked.pi.model_copy(update={"incoterm": "FOB"})))
    elif change == "no_ship":
        ship(booked, status="CANCELLED")
    elif change == "no_address":
        monkeypatch.setenv("INSURER_DECLARATION_EMAIL", "your_insurer_here")
    elif change == "no_policy":
        monkeypatch.setenv("PORTLESS_MARINE_POLICY", "")
    elif change == "unknown":
        monkeypatch.setenv("INSURANCE_PROVIDER", "lloyds")
    elif change == "paused":
        monkeypatch.setattr(kill_switch, "is_paused", AsyncMock(return_value=True))
    else:
        run(cargo_insurance.record_declaration("D-1", certificate_no="HAND-1", insurer="X", sum_insured_usd=None, by="ops"))
    run(cover.arrange("D-1"))
    assert booked.sent == [] and not run(_ins(booked)).get("cover")


async def test_an_invoice_without_a_dollar_value_goes_to_a_person(booked):
    await booked.docs.save_pi(booked.pi.model_copy(update={"currency": "EUR"}))
    assert (await cover.arrange("D-1"))["status"] == "waiting" and booked.sent == []


def test_another_ship_needs_another_certificate(booked):
    run(cover.arrange("D-1"))
    run(export_certs.record("D-1", "insurance", number="MC-1", issued_on=None, issuer="X", evidence=None, by="ops"))
    ship(booked, status="CANCELLED")
    ship(booked, "F-2", vessel="OTHER SHIP")
    run(cover.arrange("D-1"))
    ins = run(_ins(booked))
    assert ins["earlier"][0]["declaration"]["certificate_no"] == "MC-1" and "declaration" not in ins
    assert "replaces our earlier declaration" in booked.sent[-1].body and "OTHER SHIP" in booked.sent[-1].body
    assert not run(export_certs.recorded("D-1"))


async def test_booking_the_ship_tells_the_insurer_also_for_delivery_to_the_door(booked, monkeypatch):
    issued = AsyncMock()
    monkeypatch.setattr(continuations, "_issue_document", issued)
    await booked.docs.save_pi(booked.pi.model_copy(update={"incoterm": "DAP"}))
    await continuations._issue_freight_documents("D-1")
    assert len(booked.sent) == 1 and [c.args[1] for c in issued.await_args_list] == ["SHIPPING_INSTRUCTIONS", "INSURANCE_DECLARATION"]


# -- the bill of lading waits --------------------------------------------------------

def test_the_bill_stays_with_us_without_a_certificate(booked, monkeypatch):
    monkeypatch.setenv("EXPORT_CERTS_REQUIRED", "true")
    monkeypatch.setattr(compliance, "open_blocks", AsyncMock(return_value=[]))
    _hold(booked)
    ship(booked, transport_document_reference="MAEU1", ebl_status="ISSUED", last_milestone="DEPARTED")

    def wait():
        return run(bl.state(run(booked.deals.get("D-1"))))["wait_for"]
    assert len(wait()) == 1 and "no insurance certificate" in wait()[0]
    with pytest.raises(ValueError, match="insurance certificate"):
        run(bl.hand_over(run(booked.deals.get("D-1")), form="telex_release", sent_on=NOW.date().isoformat(), by="ops"))
    run(export_certs.record("D-1", "insurance", number=None, issued_on=None, issuer=None, evidence=None, by="ops",
                            not_needed="The buyer insures the goods itself"))
    assert wait() == []
    export_certs.reset_for_tests()
    run(booked.docs.save_pi(booked.pi.model_copy(update={"incoterm": "FOB"})))
    assert wait() == []


# -- through the API -----------------------------------------------------------------

async def test_a_cover_is_priced_bought_and_recorded(api):
    c = await cover.arrange("D-1")
    # 0.3 % of 110,000 and a fee of 5; the order allowed 0.5 %
    assert c["status"] == "insured" and c["premium_usd"] == 335.0 and c["limit_usd"] == 550.0
    d = (await _ins(api))["declaration"]
    assert d["certificate_no"] == "RK-000001" and d["premium_usd"] == 335.0 and d["ship"] == "F-1"
    ask = _asked("/quotes/quote")[0]["body"]
    assert ask["commodities"] == [{"commodityId": "c-rice", "insuredValue": 110000.0, "currencyId": "USD"}]
    assert ask["loadingSpace"] == "INMAA" and ask["dischargeSpace"] == "AEJEA" and ask["beneficiary"] == "Gulf Foods"
    assert ask["endDate"][:10] == (NOW + timedelta(days=42)).date().isoformat() and "Rice Mill Secret" not in str(ask)
    await cover.arrange("D-1", again=True)
    assert len(_asked("/purchase")) == 1 and api.sent == []
    assert (await redkik.RedkikConnector().certificate(c["booking_id"])).startswith(b"%PDF")


async def test_two_at_once_buy_one_cover(api):
    import asyncio
    await asyncio.gather(*[cover.arrange("D-1") for _ in range(4)])
    assert len(sim.STATE.bookings) == 1


@pytest.mark.parametrize("play, said, can_accept", [
    ({"rate_pct": 2.0}, "the price of the order allowed USD 550.00", True),
    ({"amendments": ["redkik:quote.errors.maxInsuredExceeded"]}, "maxInsuredExceeded", False),
    ({"clause": "Institute Cargo Clauses (C)"}, "weaker cover", False),
    ({"currency": "EUR"}, "not in USD", False)])
def test_what_is_never_bought_without_a_person(api, play, said, can_accept):
    sim.STATE.play.update(play)
    c = run(cover.arrange("D-1"))
    assert c["status"] == "waiting" and said in c["problem"] and c["can_accept"] is can_accept and not sim.STATE.bookings
    run(cover.arrange("D-1"))
    assert len(_asked("/quotes/quote")) == 1  # a waiting one is not asked again and again
    run(cover.arrange("D-1", again=True, max_premium_usd=3000.0))
    assert bool(sim.STATE.bookings) is can_accept


async def test_a_higher_price_than_the_accepted_one_is_not_paid(api):
    sim.STATE.play["rate_pct"] = 2.0
    c = await cover.arrange("D-1", again=True, max_premium_usd=1000.0)
    assert c["status"] == "waiting" and not sim.STATE.bookings


async def test_an_unchecked_policy_asks_a_person_first(api, monkeypatch):
    monkeypatch.setattr(cover, "policy_checked", lambda: False)
    c = await cover.arrange("D-1")
    assert c["can_accept"] and "accepted in India" in c["problem"]
    assert (await cover.arrange("D-1", again=True, max_premium_usd=c["premium_usd"]))["status"] == "insured"


@pytest.mark.parametrize("case", ["departed", "goods"])
def test_what_the_api_cannot_insure(api, monkeypatch, case):
    if case == "departed":
        ship(api, last_milestone="DEPARTED")
    else:
        monkeypatch.setattr(sim, "COMMODITIES", ("Steel",))
    c = run(cover.arrange("D-1", again=True, max_premium_usd=9999.0))
    assert c["status"] == "waiting" and not c["can_accept"] and not _asked("/quotes/quote")


async def test_a_crash_after_the_purchase_does_not_buy_twice(api, monkeypatch):
    real = redkik.RedkikConnector.purchase

    async def cut_off(self, offer_id, metadata):
        await real(self, offer_id, metadata)
        raise ConnectorError("no answer")
    monkeypatch.setattr(redkik.RedkikConnector, "purchase", cut_off)
    assert (await cover.arrange("D-1"))["status"] == "failed"
    monkeypatch.setattr(redkik.RedkikConnector, "purchase", real)
    c = await cover.arrange("D-1")
    assert c["status"] == "insured" and c["problem"] is None and len(sim.STATE.bookings) == 1


async def test_the_insurer_confirms_later(api, monkeypatch):
    monkeypatch.setattr("shared.leader_lock.once", AsyncMock(return_value=True))
    sim.STATE.play["purchase_status"] = "AWAITING_APPROVAL"
    c = await cover.arrange("D-1")
    assert c["status"] == "pending" and not (await _ins(api)).get("declaration")
    assert "awaiting approval" in cover.todo(await api.deals.get("D-1"))
    for b in sim.STATE.bookings.values():
        b["status"] = "ACTIVE"
    assert await cover.sweep([await api.deals.get("D-1")]) == 1
    assert (await _ins(api))["declaration"]["certificate_no"] == "RK-000001"


async def test_a_refused_payment_waits_for_a_person_and_is_not_bought_again(api):
    sim.STATE.play["purchase_status"] = "PAYMENT_FAILED"
    assert (await cover.arrange("D-1"))["status"] == "waiting"
    await cover.arrange("D-1", again=True, max_premium_usd=999.0)
    assert len(sim.STATE.bookings) == 1


@pytest.mark.parametrize("refuses", [False, True])
def test_another_ship_cancels_the_old_cover(api, monkeypatch, refuses):
    old = run(cover.arrange("D-1"))["booking_id"]
    if refuses:
        sim.STATE.bookings[old]["status"] = "CANCELLED"  # the insurer answers 400
    ship(api, status="CANCELLED")
    ship(api, "F-2")
    c = run(cover.arrange("D-1"))
    assert c["status"] == "insured" and c["booking_id"] != old and sim.STATE.bookings[old]["status"] == "CANCELLED"
    assert [e["stage"] for e in api.events] == (["INSURANCE:old_cover_not_cancelled"] if refuses else [])


async def test_the_insurer_is_down(api):
    sim.STATE.play["down"] = True
    c = await cover.arrange("D-1")
    assert c["status"] == "failed" and "HTTP 503" in c["problem"]
    sim.STATE.play["down"] = False
    assert (await cover.arrange("D-1"))["status"] == "insured"


async def test_an_expired_token_is_renewed_once(api):
    c = redkik.RedkikConnector()
    await c.setup()
    sim.STATE.tokens.clear()
    assert (await c.setup())["policies"]


# -- the connector on the real address (mocked network) --------------------------------

async def test_live_calls_go_to_the_insurer_and_a_bad_key_is_said(monkeypatch):
    monkeypatch.setenv("INTEGRATION_MODE", "live")
    monkeypatch.setenv("REDKIK_CLIENT_ID", "id-1")
    monkeypatch.setenv("REDKIK_CLIENT_SECRET", "s-1")
    redkik._TOKENS.clear()
    seen, answers = [], {}

    def handle(req):
        seen.append(str(req.url))
        if req.url.path.endswith("/oauth/token"):
            return httpx.Response(200, json={"access_token": "t"}) if answers.get("ok") else httpx.Response(401)
        return httpx.Response(200, json=answers["certificate"])
    real = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: real(transport=httpx.MockTransport(handle), **kw))
    c = redkik.RedkikConnector()
    with pytest.raises(ConnectorError, match="refused the sign-in"):
        await c.sign_in()
    assert seen == ["https://sales.app.redkik.com/api/v2/user/oauth/token"]
    answers.update(ok=True, certificate=base64.b64encode(b"%PDF-1").decode())
    assert await c.certificate("b") == b"%PDF-1"
    for bad in ("not base64!", base64.b64encode(b"<html>").decode()):
        answers["certificate"] = bad
        with pytest.raises(ConnectorError):
            await c.certificate("b")


async def test_sandbox_without_the_simulator_calls_nobody(booked, monkeypatch):
    monkeypatch.setenv("INSURANCE_PROVIDER", "redkik")
    monkeypatch.setenv("REDKIK_CLIENT_ID", "x")
    monkeypatch.setenv("REDKIK_CLIENT_SECRET", "y")
    c = await cover.arrange("D-1")
    assert c["status"] == "failed" and "never calls a real insurer" in c["problem"]


def test_goods_are_matched_or_left_to_a_person(monkeypatch):
    goods = [{"id": "a", "name": "Basmati rice"}, {"id": "b", "name": "Black pepper"}]
    assert redkik.commodity_for("100630", "Rice", goods) == "a"
    assert redkik.commodity_for("520100", "Cotton", goods) is None
    assert redkik.commodity_for("100630", "Rice", [*goods, {"id": "c", "name": "Rice bran"}]) is None
    monkeypatch.setenv("REDKIK_COMMODITY_IDS", "10=x,1006=y,bad")
    assert redkik.commodity_for("100630", "Rice", goods) == "y" and redkik.commodity_for("100100", "Wheat", goods) == "x"


# -- books, console, health ----------------------------------------------------------

async def test_the_books_carry_the_real_premium(api, monkeypatch):
    from agents.negotiation_agent import repository as neg_repo
    from services.escrow_guard.service import _order_costs
    session = await neg_repo._repo.get_session_by_deal("D-1")
    session.cost_sheet = {"quantity_mt": 100.0, "lines": []}
    await neg_repo._repo.save_session(session)
    monkeypatch.setattr("shared.orchestration.trade_costs.cost_usd", lambda *a: {"marine_insurance": 500.0})
    assert await _order_costs("D-1", 100000.0) == ({"marine_insurance": 500.0}, {"marine_insurance": "estimate"})
    await cover.arrange("D-1")
    assert await _order_costs("D-1", 100000.0) == ({"marine_insurance": 335.0}, {"marine_insurance": "actual"})


def _client(w, email="ops@portless.test"):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    app = FastAPI()
    app.include_router(deals_router)
    user = AuthUser(user_id="u", email=email, org_id="o", role="admin", is_portless=True)
    app.dependency_overrides.update({require_portless: lambda: user, get_current_user: lambda: user})
    return TestClient(app)


def test_staff_see_it_accept_a_price_and_fetch_the_paper(api, monkeypatch):
    client = _client(api)
    sim.STATE.play["rate_pct"] = 2.0
    assert client.get("/deals/D-1/insurance/certificate").status_code == 404
    out = client.post("/deals/D-1/insurance/arrange", json={}).json()
    assert out["status"] == "waiting" and out["premium_usd"] == 2205.0
    view = client.get("/deals/D-1/insurance").json()
    assert view["arrangement"]["needed"] and view["arrangement"]["sum_insured_usd"] == 110000.0 and "Buy it" in view["arrangement"]["todo"]
    monkeypatch.setenv("AUTH_MONEY_APPROVER_EMAILS", "boss@portless.test")
    assert client.post("/deals/D-1/insurance/arrange", json={"max_premium_usd": 2205}).status_code == 403
    monkeypatch.setenv("AUTH_MONEY_APPROVER_EMAILS", "ops@portless.test")
    assert client.post("/deals/D-1/insurance/arrange", json={"max_premium_usd": -1}).status_code == 422
    assert client.post("/deals/D-1/insurance/arrange", json={"max_premium_usd": 2205}).json()["status"] == "insured"
    paper = client.get("/deals/D-1/insurance/certificate")
    assert paper.status_code == 200 and paper.content.startswith(b"%PDF") and "insurance.arranged" in api.audit
    assert client.post("/deals/D-1/insurance/arrange", json={}).status_code in (200, 409)
    sim.STATE.play["down"] = True
    redkik._TOKENS.clear()
    assert client.get("/deals/D-1/insurance/certificate").status_code == 502


def test_arranging_says_why_it_cannot(booked, monkeypatch):
    client = _client(booked)
    monkeypatch.setenv("INSURER_DECLARATION_EMAIL", "")
    r = client.post("/deals/D-1/insurance/arrange", json={})
    assert r.status_code == 409 and "INSURER_DECLARATION_EMAIL" in r.json()["detail"]
    monkeypatch.setenv("INSURER_DECLARATION_EMAIL", INSURER)
    ship(booked, status="CANCELLED")
    assert client.post("/deals/D-1/insurance/arrange", json={}).status_code == 409
    monkeypatch.setattr(kill_switch, "is_paused", AsyncMock(return_value=True))
    assert client.post("/deals/D-1/insurance/arrange", json={}).status_code == 423


def test_health_says_what_is_missing(monkeypatch):
    def line():
        return next(c for c in readiness.evaluate()["checks"] if c["id"] == "cargo_insurance")
    assert line()["status"] == "warn" and "INSURER_DECLARATION_EMAIL" in line()["detail"]
    monkeypatch.setenv("INSURER_DECLARATION_EMAIL", INSURER)
    monkeypatch.setenv("PORTLESS_MARINE_POLICY", "P")
    assert line()["status"] == "ok"
    monkeypatch.setenv("INSURANCE_PROVIDER", "redkik")
    assert "REDKIK_CLIENT_ID" in line()["detail"]


async def test_redkik_is_green_only_after_a_real_cover(monkeypatch):
    provider_connections.reset_for_tests()
    monkeypatch.setenv("INTEGRATION_MODE", "live")
    monkeypatch.setenv("INSURANCE_PROVIDER", "redkik")
    monkeypatch.setenv("REDKIK_CLIENT_ID", "x")
    monkeypatch.setenv("REDKIK_CLIENT_SECRET", "y")
    report = {"ready": True, "checks": [{"id": "cargo_insurance", "label": "I", "status": "ok", "detail": ""}]}
    assert (await provider_connections.with_proof(report))["checks"][0]["status"] == "warn"
    await provider_connections.note_use("redkik")
    assert (await provider_connections.with_proof(report))["checks"][0]["status"] == "ok"
    monkeypatch.setenv("REDKIK_BASE_URL", "https://staging.app.redkik.com/api/v2")
    assert provider_connections.on_test_system("redkik")
    provider_connections.reset_for_tests()


async def test_the_watcher_looks_after_it(booked, monkeypatch):
    seen = AsyncMock(return_value=2)
    monkeypatch.setattr(cover, "sweep", seen)
    assert (await deal_watcher.sweep_stalled_deals(NOW, data_jobs=False))["shipments_insured"] == 2


async def test_the_simulator_refuses_what_the_description_refuses():
    sim_app.reset()
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=sim_app.app), base_url="http://s/redkik") as c:
        assert (await c.get("/api/v2/quote/quotes/setup")).status_code == 401
        assert (await c.post("/api/v2/user/oauth/token", json={"grant_type": "password"})).status_code == 401
        token = (await c.post("/api/v2/user/oauth/token", json={"grant_type": "client_credentials", "client_id": "a", "client_secret": "b"})).json()
        c.headers["Authorization"] = f"Bearer {token['access_token']}"
        who = {"type": "BUSINESS", "address": {"formatted": "x"}}
        good = {"commodities": [{"commodityId": "c-rice", "insuredValue": 10}], "startDate": "2027-01-01", "endDate": "2027-02-01",
                "customer": who, "consignee": who}
        for bad in ({"startDate": ""}, {"commodities": [{"commodityId": "?", "insuredValue": 1}]}, {"endDate": "2026-01-01"}, {"consignee": {}}):
            assert (await c.post("/api/v2/quote/quotes/quote", json={**good, **bad})).status_code == 400
        offer = (await c.post("/api/v2/quote/quotes/quote", json=good)).json()[0]
        assert offer["totalCost"] == 3000  # the smallest premium and the fee, in cents
        assert (await c.post("/_sandbox/play", json={"nonsense": 1})).status_code == 400
        assert (await c.post("/_sandbox/play", json={"rate_pct": 1, "booking_status": "ACTIVE"})).status_code == 200
        assert (await c.get("/api/v2/quote/bookings/none")).status_code == 404
        assert (await c.get("/api/v2/quote/offers/none")).status_code == 404
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=sim_app.app), base_url="http://s") as c:
        assert (await c.get("/health")).json()["status"] == "ok"


async def test_an_unreadable_deal_keeps_the_estimated_premium(monkeypatch):
    from services.deals import repository
    from services.escrow_guard import service as escrow

    def down():
        raise RuntimeError("database away")
    monkeypatch.setattr(repository, "get_repository", down)
    assert await escrow._insurance_premium("D-1") is None
