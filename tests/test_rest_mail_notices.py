"""Bounced addresses, notices to buyers and suppliers, and counterparty enrichment: the paths no
test ran (a neighbour service down, a party bounced, old records)."""
from __future__ import annotations

import sys
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

import pytest

from agents.negotiation_agent.email_history import EmailStatus, InMemoryEmailHistoryRepository
from services.deals.repository import InMemoryFallbackRepository
from services.deals.schemas import DealRecord, DealStatus
from shared.domain.events import EventTopic
from shared.domain.models import Party
from shared.orchestration import auto_mail, enrichment, notifications

NOW = datetime.now(UTC)
BUYER, SUPPLIER = "anna@buyer.invalid", "ravi@mill.invalid"


@pytest.fixture
def published(monkeypatch):
    events = []
    monkeypatch.setattr("shared.bus.get_publisher", lambda: NS(publish=AsyncMock(side_effect=lambda e: events.append(e))))
    return events


@pytest.fixture
def deals(monkeypatch):
    repo = InMemoryFallbackRepository()
    monkeypatch.setattr("services.deals.repository.get_repository", lambda: repo)
    monkeypatch.setattr("services.deals.service.get_repository", lambda: repo)
    return repo


def _deal(deal_id="DEAL-RN1", status=DealStatus.ESCROW_FUNDED, parties=None, **kw):
    return DealRecord(deal_id=deal_id, operator_id="op", org_id="portless", hs_code="090422", market="DE", status=status,
                      parties=[Party(role="buyer", legal_name="Acme", country="DE", email=BUYER),
                               Party(role="supplier", legal_name="Mill", country="IN", email=SUPPLIER)] if parties is None else parties,
                      status_history=[], created_at=NOW, updated_at=NOW, **kw)


# ── bounces ─────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("name", ["X-Autoreply", "X-Autorespond"])
def test_old_style_automatic_answers_are_recognised(name):
    assert auto_mail.classify(from_address=BUYER, subject="Re: offer", headers={name: "yes"}, body="") == "auto_reply"


def test_the_dead_address_is_found_when_the_first_places_are_empty():
    body = "Final-Recipient: rfc822; (unknown)\nOriginal-Recipient: rfc822; gone@buyer.invalid"
    assert auto_mail.failed_recipient(headers={"X-Failed-Recipients": "unknown"}, body=body) == "gone@buyer.invalid"
    text = "From mailer-daemon@mx.invalid to desk@portless.invalid: no such user gone@buyer.invalid"
    assert auto_mail.failed_recipient(body=text, own=("desk@portless.invalid",)) == "gone@buyer.invalid"


async def test_a_bounced_supplier_of_a_live_order_is_reported_once(deals, published):
    await deals.save(_deal())
    assert await auto_mail.mark_bounced(SUPPLIER.upper(), "mailbox unavailable") == 1
    parties = {p.role: p for p in (await deals.get("DEAL-RN1")).parties}
    assert parties["supplier"].email_status == "bounced" and parties["buyer"].email_status != "bounced"
    event, = [e for e in published if e.topic == EventTopic.DEAL_EXCEPTION]
    assert event.payload["stage"] == "EMAIL:supplier_bounced" and "mailbox unavailable" in event.payload["error"]
    assert event.payload["action_required"] == "find_another_address_for_the_company"
    await auto_mail.mark_bounced(SUPPLIER, "mailbox unavailable")
    assert len([e for e in published if e.topic == EventTopic.DEAL_EXCEPTION]) == 1


async def test_a_bounce_on_a_finished_order_is_noted_without_an_alarm(monkeypatch, published):
    deal = _deal(status=DealStatus.PAID)
    update = AsyncMock()
    monkeypatch.setattr("services.deals.service.update_party", update)
    monkeypatch.setattr("services.deals.repository.get_repository", lambda: NS(list_active=AsyncMock(return_value=[deal])))
    assert await auto_mail.mark_bounced(BUYER, "no such user") == 1
    assert update.await_args.args == (deal.deal_id, "buyer", {"email_status": "bounced"}) and published == []


async def test_bounces_without_an_address_or_a_store_change_nothing(monkeypatch, deals, published):
    await deals.save(_deal())
    assert await auto_mail.mark_bounced("", "x") == 0
    assert await auto_mail.mark_bounced("other@else.invalid", "x") == 0
    monkeypatch.setattr("services.deals.repository.get_repository", lambda: (_ for _ in ()).throw(RuntimeError("down")))
    assert await auto_mail.mark_bounced(BUYER, "x") == 0
    assert published == []


# ── notices ─────────────────────────────────────────────────────────────────

@pytest.fixture
def notices(monkeypatch):
    mails = InMemoryEmailHistoryRepository()
    session = NS(negotiation_id="NEG-RN1", deal_id="DEAL-RN1", round_no=2, buyer_email=BUYER, seller_email=SUPPLIER,
                 cost_sheet=None, quantity_mt=25.0)
    monkeypatch.setattr("agents.negotiation_agent.email_history._email_repo", mails)
    monkeypatch.setattr("agents.negotiation_agent.repository.get_repository",
                        lambda: NS(get_session_by_deal=AsyncMock(return_value=session)))
    gate = AsyncMock(return_value=NS(approval_id="APPR-1", autonomy_level="L2"))
    monkeypatch.setattr("services.hitl_approval.service.create_approval", gate)
    return NS(mails=mails, gate=gate)


async def _only(notices, email_id=None):
    mail, = await notices.mails.list_by_deal("DEAL-RN1")
    assert email_id is None or mail.email_id == email_id
    return mail


async def test_the_buyer_hears_about_another_ship_once_per_date(notices):
    payload = {"vessel": "Blue Star", "voyage": "12W", "eta": "2027-03-10", "previous_eta": "2027-03-01", "previous_vessel": "Red Star"}
    first = await notifications.notify_shipment_moved(_deal(), payload)
    mail = await _only(notices, first)
    assert (mail.to_address, mail.status) == (BUYER, EmailStatus.PENDING_APPROVAL)
    assert "Blue Star / 12W (before: Red Star)" in mail.body and "2027-03-10 (before: 2027-03-01)" in mail.body
    assert await notifications.notify_shipment_moved(_deal(), payload) == first and notices.gate.await_count == 1
    later = await notifications.notify_shipment_moved(_deal(), {**payload, "eta": "2027-03-14"})
    assert later != first and notices.gate.await_count == 2


@pytest.mark.parametrize(("clock", "subject", "words"), [
    ({"kind": "demurrage", "stage": "soon", "days_used": 3, "free_days": 5, "days_left": 2}, "Free days ending soon", "About 2 day(s) remain"),
    ({"kind": "detention", "stage": "running", "days_used": 9, "free_days": 7, "days_left": -2}, "Free days used up", "empty container returned")])
async def test_the_buyer_is_warned_about_the_free_days(notices, clock, subject, words):
    email_id = await notifications.notify_free_days(_deal(), clock)
    mail = await _only(notices, email_id)
    assert mail.to_address == BUYER and subject in mail.subject and words in mail.body


@pytest.mark.parametrize(("principal", "released", "left"), [(1000.0, 300.0, 700.0), (1000.0, 1200.0, 0.0), ("?", 300.0, None), (None, 300.0, None)])
async def test_what_stays_in_escrow_is_only_named_when_it_is_known(monkeypatch, principal, released, left):
    send = AsyncMock(return_value="EMAIL-1")
    monkeypatch.setattr(notifications, "notify_party", send)
    await notifications.notify_tranche_released(_deal(), {"released_total": released, "amount": 300.0}, principal)
    assert send.await_args.args[3]["remaining"] == left


async def test_a_notice_without_a_thread_is_shown_as_skipped(notices, monkeypatch):
    monkeypatch.setattr(notifications, "_session_for", AsyncMock(side_effect=RuntimeError("store down")))
    assert await notifications.notify_free_days(_deal(), {"kind": "demurrage", "stage": "soon", "days_used": 1, "free_days": 5,
                                                          "days_left": 4}) is None
    mail = await _only(notices)
    assert mail.status == EmailStatus.SKIPPED and "No negotiation thread" in mail.delivery_note
    notices.gate.assert_not_awaited()


async def test_a_skipped_notice_that_cannot_be_noted_stops_nothing(monkeypatch, caplog):
    monkeypatch.setattr(notifications, "_session_for", AsyncMock(return_value=None))
    monkeypatch.setattr("agents.negotiation_agent.email_history.get_email_repository", lambda: (_ for _ in ()).throw(RuntimeError("down")))
    assert await notifications.notify_shipment_moved(_deal(), {"vessel": "Blue Star"}) is None
    assert "could not record skipped shipment_moved" in caplog.text


@pytest.mark.parametrize(("party", "currency"), [("supplier", "INR"), ("buyer", "USD")])
async def test_prices_keep_a_currency_when_the_deal_cannot_be_read(monkeypatch, party, currency):
    monkeypatch.setattr("services.deals.service.get_deal", AsyncMock(side_effect=RuntimeError("down")))
    monkeypatch.setattr("shared.currency.usd_rate", AsyncMock(return_value=90.0))
    ctx = {}
    await notifications._local_terms(ctx, "DEAL-RN1", party, None)
    assert ctx["party_currency"] == currency and ctx["fx_rate"] == (90.0 if currency == "INR" else None)
    assert ctx.get("address_needed") is (True if party == "supplier" else None)


async def test_a_rate_already_agreed_is_not_replaced(monkeypatch):
    rate = AsyncMock(return_value=90.0)
    monkeypatch.setattr("shared.currency.usd_rate", rate)
    ctx = {"fx_rate": 84.5}
    await notifications._local_terms(ctx, "DEAL-RN1", "supplier", _deal())
    assert ctx["fx_rate"] == 84.5
    rate.assert_not_awaited()


async def test_order_and_booking_notices_go_out_without_the_packing(notices, monkeypatch):
    monkeypatch.setattr("services.shield_link.service._buyer_packing", AsyncMock(side_effect=RuntimeError("down")))
    monkeypatch.setattr("shared.orchestration.trade_brief.brief", AsyncMock(return_value={"product": "Chilli"}))
    sent = AsyncMock(side_effect=lambda deal_id, party, kind, ctx, **kw: f"{party}:{kind}")
    monkeypatch.setattr(notifications, "notify_party", sent)
    assert await notifications.notify_order_confirmed(_deal(), NS(quantity_mt=25.0), NS()) == [
        "buyer:order_confirmed_buyer", "supplier:order_confirmed_supplier"]
    assert [c.args[3]["packing"] for c in sent.await_args_list] == ["", ""]
    assert "escrow" not in sent.await_args_list[1].args[3]
    await notifications.notify_qc_booked(_deal(), {"provider": "qima"}, None)
    assert sent.await_args.args[2] == "qc_booked" and sent.await_args.args[3]["packing"] == ""


@pytest.mark.parametrize("broken", [False, True])
def test_release_stages_are_worded_even_for_an_unknown_stage(monkeypatch, broken):
    if broken:
        monkeypatch.setitem(sys.modules, "agents.negotiation_agent.briefing", None)
    assert notifications._release_when("LAB_REPORT") == "at the lab report stage"
    assert ("you accept" in notifications._release_when("ACCEPTED")) is not broken


def test_no_mailbox_is_assumed_when_its_settings_cannot_be_read(monkeypatch):
    monkeypatch.setitem(sys.modules, "services.email_gateway.config", None)
    assert notifications.mailbox_configured() is False


@pytest.mark.parametrize("provider", ["stripe", "tazapay"])
def test_the_payment_request_says_who_releases_the_stages(provider):
    escrow = NS(provider=provider, checkout_url=None, amount=1000.0, currency="USD", escrow_id="ESC-1", ext_ref="X", tranches=[],
                provider_payload={}, inspection_window_hours=72)
    _, body = notifications._TEMPLATES["escrow_opened"]({"deal_id": "DEAL-RN1", "escrow": escrow, "pi_id": "PI-1"})
    assert ("The provider releases each stage only on the schedule above." in body) is (provider == "stripe")
    assert ("checked our documents" in body) is (provider == "tazapay")


# ── enrichment ──────────────────────────────────────────────────────────────

class _Actor:
    actor_ref = "own~actor"

    def __init__(self, answer):
        self.answer, self.asked = answer, []

    async def quote(self, request):
        self.asked.append(request)
        if isinstance(self.answer, Exception):
            raise self.answer
        return self.answer


def _actors(monkeypatch, **answers):
    fakes = {f"apify_{k}": _Actor(v) for k, v in answers.items()}
    monkeypatch.setattr("shared.connectors.registry.get_connector", lambda name: fakes[name])
    return fakes


async def test_without_the_actors_the_party_stays_unchecked(monkeypatch, deals, published):
    await deals.save(_deal())
    _actors(monkeypatch)
    out = await enrichment.enrich_deal_parties("DEAL-RN1")
    assert set(out["warnings"]) == {"contact finder connector unavailable", "counterparty screening connector unavailable"}
    assert out["actors_used"] == [] and enrichment.screening_verdict(out["deal"], "buyer") == "unchecked"
    assert next(p for p in out["deal"].parties if p.role == "buyer").email == BUYER


async def test_nothing_is_paid_for_a_party_without_a_name(monkeypatch):
    fakes = _actors(monkeypatch, contact_finder={}, counterparty_check={}, email_qualifier={})
    nameless = [NS(legal_name="", country="DE")]
    assert await enrichment._find_contacts(nameless) == ({}, [], "own~actor")
    assert await enrichment._screen(nameless) == ({}, [], "own~actor")
    assert await enrichment._qualify_emails([]) == {}
    assert all(f.asked == [] for f in fakes.values())


async def test_rows_without_a_name_are_dropped_and_a_failed_mail_check_keeps_the_status(monkeypatch, deals, published):
    await deals.save(_deal(parties=[Party(role="buyer", legal_name="Acme", country="DE")]))
    _actors(monkeypatch, contact_finder={"contacts": [{"email": "x@nobody.invalid"}, {"input_name": "ACME", "phone": "+49 40 1"},
                                                      {"name": "Acme", "email": BUYER, "email_status": "unverified"}]},
            counterparty_check={"results": [{"verdict": "block"}, {"name": "Acme", "verdict": "clear", "vat_number": "DE999"}]},
            email_qualifier=RuntimeError("actor down"))
    out = await enrichment.enrich_deal_parties("DEAL-RN1")
    buyer, = out["deal"].parties
    assert (buyer.email, buyer.email_status) == (BUYER, "unverified")
    assert (buyer.sanctions_status, buyer.vat_number) == ("clear", "DE999") and out["blocked"] is False


@pytest.mark.parametrize(("source", "known", "contact", "expected"), [
    (None, {}, {"phone": "+49 1"}, {"phone": "+49 1"}),
    (None, {}, {"website": "https://a.invalid", "confidence": 0.5},
     {"website": "https://a.invalid", "contact_source": "apify:finder", "contact_confidence": 0.5}),
    ("operator", {}, {"website": "https://a.invalid", "email": "new@a.invalid"}, {"website": "https://a.invalid"}),
    ("operator", {"website": "https://own.invalid"}, {"website": "https://a.invalid", "email": "new@a.invalid"}, {}),
])
def test_a_contact_typed_by_staff_is_never_replaced(source, known, contact, expected):
    party = NS(contact_source=source, **known)
    assert enrichment._apply_contact(party, contact, "own~finder") == expected


async def test_a_sanctions_hit_is_kept_when_hold_and_events_fail(monkeypatch, deals, caplog):
    await deals.save(_deal())
    _actors(monkeypatch, counterparty_check={"results": [{"name": "Acme", "verdict": "block", "reason": "on a list"}]})
    monkeypatch.setattr("shared.orchestration.compliance.hold_sanctioned", AsyncMock(side_effect=RuntimeError("down")))
    monkeypatch.setattr("shared.bus.get_publisher", lambda: (_ for _ in ()).throw(RuntimeError("bus down")))
    out = await enrichment.enrich_deal_parties("DEAL-RN1", contacts=False, verify_emails=False)
    assert out["blocked"] is True
    assert enrichment.screening_verdict(await deals.get("DEAL-RN1"), "buyer") == "block"
    assert "could not hold deal" in caplog.text and "could not emit sanctions block" in caplog.text


@pytest.mark.parametrize(("checked", "fresh"), [
    (NOW.isoformat().replace("+00:00", "Z"), True), ("last week", False), (datetime.now() - timedelta(days=2), True),
    (datetime.now() - timedelta(days=45), False), ((NOW - timedelta(days=45)).isoformat(), False), (None, False)])
def test_old_screening_dates_are_understood(checked, fresh):
    assert enrichment.screening_is_fresh(NS(parties=[NS(role="buyer", sanctions_checked_at=checked)])) is fresh


async def test_a_notice_whose_approval_failed_is_tried_again_later(notices):
    from datetime import datetime, timedelta, timezone
    payload = {"vessel": "Blue Star", "eta": "2027-03-10"}
    notices.gate.side_effect = RuntimeError("down")
    await notifications.notify_shipment_moved(_deal(), payload)
    mail = await _only(notices)
    assert mail.status == EmailStatus.DRAFT
    notices.gate.side_effect = None
    await notifications.notify_shipment_moved(_deal(), payload)
    assert (await _only(notices)).status == EmailStatus.DRAFT          # perhaps still being written by another copy
    await notices.mails.save(mail.model_copy(update={"created_at": datetime.now(timezone.utc) - timedelta(minutes=10)}))
    await notifications.notify_shipment_moved(_deal(), payload)
    assert (await _only(notices)).status == EmailStatus.PENDING_APPROVAL
