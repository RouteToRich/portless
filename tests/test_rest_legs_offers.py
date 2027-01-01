"""Firm offers and deal composition: dates read, offers that count, requests, reminders, replies of suppliers, sweeps."""
from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

import agents.negotiation_agent.repository  # noqa: F401
import services.deals.service  # noqa: F401
import services.hitl_approval.service  # noqa: F401
from agents.negotiation_agent.repository import InMemoryNegotiationRepository
from services.deals.repository import InMemoryFallbackRepository
from services.deals.schemas import (
    BuyerCandidate,
    BuyerRequirement,
    DealRecord,
    DealStatus,
    FirmOffer,
    SupplierLeg,
    SupplierOffer,
)
from shared.orchestration import composition as comp
from shared.orchestration import firm_offers as fo

NOW = datetime.now(UTC)
ID = "DEAL-F1"


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    monkeypatch.setenv("DEAL_COMPOSITION_ENABLED", "true")
    monkeypatch.setenv("OUTCOMES_MONGO", "false")
    monkeypatch.setenv("PRICEBOOK_MONGO", "false")
    for name in ("LANDED_FREIGHT_USD_PER_MT", "COMPOSITION_MIN_SCORE", "MATCH_MIN_PROBABILITY", "FIRM_OFFER_VALIDITY_DAYS",
                 "COMPOSITION_MAX_SUPPLIERS", "COMPOSITION_QTY_TOLERANCE_PCT", "COMPOSITION_REQUIRE_VERIFIED",
                 "FIRM_OFFER_REMIND_HOURS_BEFORE", "SUPPLIER_CONFIRMATION_HOURS"):
        monkeypatch.delenv(name, raising=False)
    from shared.orchestration import outcomes
    outcomes.reset_for_tests()
    monkeypatch.setattr("shared.orchestration.matchmaking._costs", AsyncMock(return_value=(None, None, 0.0)))
    monkeypatch.setattr("shared.orchestration.matchmaking.offers_for",
                        AsyncMock(side_effect=lambda deal: list(deal.supplier_offers)))
    yield
    outcomes.reset_for_tests()


@pytest.fixture
def repo(monkeypatch):
    repo = InMemoryFallbackRepository()
    monkeypatch.setattr("services.deals.repository._repository", repo)
    return repo


@pytest.fixture
def sessions(monkeypatch):
    repo = InMemoryNegotiationRepository()
    monkeypatch.setattr("agents.negotiation_agent.repository.get_repository", lambda: repo)
    return repo


@pytest.fixture
def gates(monkeypatch):
    box = SimpleNamespace(created=[], pending=[], withdraw=AsyncMock(return_value=[]))

    async def _create(req):
        box.created.append(req)
        return SimpleNamespace(approval_id=f"APPR-{len(box.created)}", callback_payload=req.callback_payload)

    async def _list(status=None, deal_id=None):
        return list(box.pending)

    monkeypatch.setattr("services.hitl_approval.service.create_approval", _create)
    monkeypatch.setattr("services.hitl_approval.service.list_approvals", _list)
    monkeypatch.setattr("services.hitl_approval.service.withdraw_pending", box.withdraw)
    return box


@pytest.fixture
def mails(monkeypatch):
    box = SimpleNamespace(sent=[], outcome="sent", history=AsyncMock())

    async def _send(req):
        box.sent.append(req)
        return SimpleNamespace(outcome=box.outcome)

    monkeypatch.setattr("services.email_gateway.sender.send_email", _send)
    monkeypatch.setattr("agents.negotiation_agent.email_history.record_deal_email", box.history)
    return box


@pytest.fixture
def published(monkeypatch):
    events = []

    class _Pub:
        async def publish(self, event):
            events.append(event)

    monkeypatch.setattr("shared.bus.get_publisher", lambda: _Pub())
    return events


@pytest.fixture
def reruns(monkeypatch):
    run = AsyncMock(return_value={})
    monkeypatch.setattr(comp, "run", run)
    return run


def _mail(name):
    return f"desk@{name.lower()}.invalid"


def _fo(side, cid, price, qty=None, **kw):
    base = dict(offer_id=f"FO-{cid}", side=side, counterparty_id=cid, company_name=f"{cid} Trading House", email=_mail(cid),
                price_usd_per_mt=price, quantity_mt=qty, incoterm="CIF" if side == "buyer" else "FOB", verified=True,
                received_at=NOW, valid_until=NOW + timedelta(days=10))
    return FirmOffer(**(base | kw))


def _sup(sid, fob, **kw):
    base = dict(offer_id=f"OFR-{sid}", supplier_id=sid, company_name=f"{sid} Foods", email=_mail(sid), fob_price_usd_per_mt=fob,
                gst_verified=True, iec_active=True, received_at=NOW, origin_deal_id=ID, validity_days=20)
    return SupplierOffer(**(base | kw))


def _cand(cid, **kw):
    base = dict(candidate_id=cid, legal_name=f"{cid} Trading House", country="AE", email=_mail(cid), status="interested",
                validation_status="verified")
    return BuyerCandidate(**(base | kw))


def _need(**kw):
    return BuyerRequirement(**(dict(quantity_mt=1000, target_price_usd_per_mt=700, target_price_basis="stated",
                                    target_price_incoterm="CIF", updated_at=NOW) | kw))


def _deal(**kw):
    base = dict(deal_id=ID, operator_id="op", org_id="portless", hs_code="100630", market="AE", status=DealStatus.MATCHING,
                created_at=NOW, updated_at=NOW, quantity_mt=1000.0)
    return DealRecord(**(base | kw))


BUYER = _fo("buyer", "BUYONE", 700.0, 1000.0)
ALFA = _fo("supplier", "ALFAMILL", 500.0, 800.0, port="Mundra")
BETA = _fo("supplier", "BETAMILL", 510.0, 200.0, port="Mundra")


def _ready(**kw):
    """A prospect with one buyer and three suppliers; the first two cover the order."""
    return _deal(**(dict(buyer_candidates=[_cand("BUYONE", requirement=_need())],
                         supplier_offers=[_sup("ALFAMILL", 500, capacity_mt_per_month=800, port_of_loading="Mundra"),
                                          _sup("BETAMILL", 510, capacity_mt_per_month=200, port_of_loading="Mundra"),
                                          _sup("GAMAMILL", 520, capacity_mt_per_month=900, port_of_loading="Mundra")],
                         firm_offers=[BUYER.model_copy(update={"valid_until": NOW + timedelta(hours=20)})]) | kw))


# ------------------------------------------------------------------ settings and dates


@pytest.mark.parametrize("name,call,default", [
    ("FIRM_OFFER_VALIDITY_DAYS", fo.default_validity_days, 7),
    ("FIRM_OFFER_REMIND_HOURS_BEFORE", fo.remind_hours_before, 24.0),
    ("COMPOSITION_MAX_SUPPLIERS", comp.max_suppliers, 3),
    ("COMPOSITION_MIN_SCORE", comp.min_score, 0.45),
])
def test_a_setting_that_is_no_number_uses_the_default(monkeypatch, name, call, default):
    monkeypatch.setenv(name, "a few")
    assert call() == default


@pytest.mark.parametrize("text,expected", [
    ("2027-02-10", (2027, 2, 10)), ("Dec 5, 2027", (2027, 12, 5)), ("December 5th", (2027, 12, 5)),
    ("3 January", (2028, 1, 3)),  # already over this year: the next one
    ("", None), ("2027-13-40", None), ("5 Foomber", None), ("31 February 2027", None), ("next week", None),
])
def test_dates_are_read_or_refused(text, expected):
    got = fo.parse_date(text, datetime(2027, 6, 1, tzinfo=UTC))
    assert (got and (got.year, got.month, got.day)) == expected


@pytest.mark.parametrize("text", ["valid until 45 December", "valid for 0 days", None])
def test_an_unreadable_validity_is_no_validity(text):
    assert fo.parse_validity(text, NOW) is None


# ------------------------------------------------------------------ offers that count


def test_only_firm_facts_of_the_board_become_offers():
    asked = NOW - timedelta(days=25)
    deal = _deal(
        buyer_candidates=[_cand("B1", requirement=_need()), _cand("B2", requirement=_need(target_price_usd_per_mt=None)),
                          _cand("B3", requirement=_need(quantity_mt=None)), _cand("B4", requirement=_need(), status="contacted")],
        supplier_offers=[_sup("S1", 500, received_at=asked, reconfirmed_at=NOW), _sup("S2", 500, price_basis="usual"),
                         _sup("S3", 500, verification_failed=True), _sup("S4", 500, reconfirm_status="expired"),
                         _sup("S5", 500, gst_verified=None, iec_active=None), _sup("S6", 500, iec_active=False)])
    offers = {o.counterparty_id: o for o in fo.derived_offers(deal)}
    assert set(offers) == {"B1", "S1", "S5", "S6"}
    assert offers["S1"].valid_until == NOW + timedelta(days=20)  # counted from the day it was confirmed again
    assert offers["S5"].verified is None and offers["S6"].verified is False and offers["S1"].verified is True


async def test_the_newest_stored_price_wins_and_a_used_or_priceless_one_hides_nothing():
    deal = _deal(supplier_offers=[_sup("S1", 500), _sup("S2", 505), _sup("S4", 520, received_at=NOW - timedelta(days=60))],
                 firm_offers=[_fo("supplier", "S3", 480.0, 100), _fo("supplier", "S3", 470.0, 100, received_at=NOW - timedelta(days=2)),
                              _fo("supplier", "S1", 400.0, 100, status="used")])
    live = {o.counterparty_id: o.price_usd_per_mt for o in await fo.live_offers(deal)}
    assert live == {"S3": 480.0, "S1": 500.0, "S2": 505.0}  # S4's quote ran out
    assert fo.is_live(_fo("supplier", "S9", None)) is False


async def test_offers_of_other_prospects_missing_do_not_stop_this_one(monkeypatch):
    monkeypatch.setattr("shared.orchestration.matchmaking.offers_for", AsyncMock(side_effect=OSError("down")))
    live = await fo.live_offers(_deal(supplier_offers=[_sup("S1", 500)]))
    assert [o.counterparty_id for o in live] == ["S1"]


async def test_recording_an_offer(repo, reruns):
    with pytest.raises(ValueError, match="not found"):
        await fo.record("DEAL-NONE", BUYER)
    await repo.save(_deal())
    deal = await fo.record(ID, {"offer_id": "X", "side": "buyer", "counterparty_id": "B1", "price_usd_per_mt": 700.0}, rerun=False)
    saved = deal.firm_offers[0]
    assert saved.valid_until - saved.received_at == timedelta(days=7)
    assert reruns.await_count == 0


async def test_an_offer_is_kept_when_the_new_composition_fails(repo, reruns):
    reruns.side_effect = RuntimeError("boom")
    await repo.save(_deal())
    await fo.record(ID, BUYER)
    assert len((await repo.get(ID)).firm_offers) == 1


async def test_no_composition_runs_while_it_is_switched_off(repo, reruns, monkeypatch):
    monkeypatch.setenv("DEAL_COMPOSITION_ENABLED", "false")
    await repo.save(_deal())
    await fo.record(ID, BUYER)
    assert reruns.await_count == 0
    assert await fo.capture_from_reply(_deal(), "buyer", "B1", "USD 700", base={"price_usd_per_mt": 700}) is None
    assert await fo.sweep(NOW) == {"reminded": 0, "expired": 0}


async def test_no_price_bounds_without_cover():
    assert fo.supply_mix_fob([], 100) is None and fo.supply_mix_fob([ALFA], 0) is None
    bounds = await fo.thread_bounds(_deal(), "buyer", "BUYONE", offers=[BUYER, BETA])
    assert bounds["min_offer_usd_per_mt"] is None and "no supply mix" in bounds["basis"]


# ------------------------------------------------------------------ replies and requests


async def test_a_reply_with_a_price_becomes_a_firm_offer(repo, reruns, mails):
    deal = _deal(buyer_candidates=[_cand("B1", requirement=_need())])
    await repo.save(deal)
    until = NOW + timedelta(days=12)
    await fo.capture_from_reply(deal, "buyer", "B1", f"Price agreed, valid until {until:%Y-%m-%d}. Shipment by {until:%Y-%m-%d}.",
                                base={"price_usd_per_mt": 705.0, "quantity_mt": 900, "source": "ignored", "unknown": 1})
    offer = (await repo.get(ID)).firm_offers[0]
    assert (offer.price_usd_per_mt, offer.quantity_mt, offer.source) == (705.0, 900, "reply")
    assert offer.valid_until.date() == offer.date_by.date() == until.date()
    assert mails.sent == []  # the validity is known: nothing to ask


async def test_a_reply_without_a_validity_is_asked_for_it_once(repo, reruns, mails):
    deal = _deal(buyer_candidates=[_cand("B1", requirement=_need())])
    await repo.save(deal)
    await fo.capture_from_reply(deal, "buyer", "B1", "We pay USD 705.", base={"price_usd_per_mt": 705.0})
    mail, = mails.sent
    assert mail.to_address == _mail("B1") and "[BUY:DEAL-F1:B1]" in mail.subject and "until which date it is valid" in mail.body
    stored = await repo.get(ID)
    assert list(stored.composition["firm_offer_requests"]) == ["buyer:B1:validity"]
    assert await fo.request_firm_offer(stored, "buyer", "B1", reason="validity") is False and len(mails.sent) == 1


async def test_a_supplier_is_asked_on_its_own_quote_thread(repo, mails, monkeypatch):
    monkeypatch.setattr("services.sourcing.service.get_quote", AsyncMock(return_value=SimpleNamespace(rfq_id="RFQ-7")))
    monkeypatch.setattr("shared.orchestration.contact_guard.blocked_supplier_keys", AsyncMock(return_value=set()))
    deal = _deal(supplier_offers=[_sup("S1", 500, quote_id="Q1", capacity_mt_per_month=300), _sup("S2", 500)])
    await repo.save(deal)
    assert await fo.request_firm_offer(deal, "supplier", "S1") is True
    mail, = mails.sent
    assert "[RFQ:RFQ-7]" in mail.subject and "your FOB price per MT" in mail.body and mail.to_address == _mail("S1")
    assert await fo.request_firm_offer(deal, "supplier", "S2") is False  # entered by hand: it has no thread
    assert await fo.request_firm_offer(deal, "supplier", "UNKNOWN") is False
    assert len(mails.sent) == 1


async def test_a_quote_that_is_gone_or_a_supplier_that_said_stop_is_not_written_to(repo, mails, monkeypatch):
    monkeypatch.setattr("shared.orchestration.contact_guard.blocked_supplier_keys",
                        AsyncMock(return_value={"e:" + _mail("S2")}))
    monkeypatch.setattr("services.sourcing.service.get_quote", AsyncMock(side_effect=LookupError("gone")))
    deal = _deal(supplier_offers=[_sup("S1", 500, quote_id="Q1"), _sup("S2", 500, quote_id="Q2")])
    await repo.save(deal)
    assert await fo.request_firm_offer(deal, "supplier", "S1") is False
    assert await fo.request_firm_offer(deal, "supplier", "S2") is False
    assert mails.sent == []


async def test_a_request_that_names_another_company_is_not_sent(repo, mails):
    deal = _deal(buyer_candidates=[_cand("B1", legal_name="Agents of ALFAMILL Foods")], supplier_offers=[_sup("ALFAMILL", 500)])
    await repo.save(deal)
    assert await fo.request_firm_offer(deal, "buyer", "B1") is False
    assert mails.sent == [] and not (await repo.get(ID)).composition


# ------------------------------------------------------------------ validity sweep


async def test_an_offer_near_its_end_is_reminded_once_then_expires(repo, reruns, mails):
    soon = NOW + timedelta(hours=5)
    await repo.save(_deal(buyer_candidates=[_cand("B1"), _cand("B2"), _cand("B3")],
                          firm_offers=[_fo("buyer", "B1", 700.0, 100, valid_until=soon), _fo("buyer", "B2", 690.0, 100),
                                       _fo("buyer", "B3", 680.0, 100, valid_until=soon, email=None)]))
    assert await fo.sweep(NOW) == {"reminded": 1, "expired": 0}
    mail, = mails.sent
    assert mail.to_address == _mail("B1") and mail.subject.endswith("please reconfirm") and f"{soon:%d %B %Y}" in mail.body
    assert mails.history.await_args.kwargs["kind"] == "firm_offer_reminder"
    assert await fo.sweep(NOW) == {"reminded": 0, "expired": 0}  # already reminded
    assert reruns.await_count == 0
    assert await fo.sweep(NOW + timedelta(hours=6)) == {"reminded": 0, "expired": 2}
    offers = {o.counterparty_id: o for o in (await repo.get(ID)).firm_offers}
    assert [offers[c].status for c in ("B1", "B2", "B3")] == ["expired", "live", "expired"]
    assert offers["B1"].expired_at == NOW + timedelta(hours=6)
    assert reruns.await_args.kwargs["reason"] == "2 firm offer(s) expired"


async def test_a_reminder_held_or_failing_leaves_the_offer_as_it_is(repo, reruns, mails, monkeypatch):
    soon = NOW + timedelta(hours=5)
    await repo.save(_deal(buyer_candidates=[_cand("B1")], supplier_offers=[_sup("ALFAMILL", 500)],
                          firm_offers=[_fo("buyer", "B1", 700.0, 100, valid_until=soon, company_name="Agents of ALFAMILL Foods")]))
    assert await fo.sweep(NOW) == {"reminded": 0, "expired": 0} and mails.sent == []
    await repo.save(_deal(buyer_candidates=[_cand("B1")], firm_offers=[_fo("buyer", "B1", 700.0, 100, valid_until=soon)]))
    monkeypatch.setattr("services.email_gateway.sender.send_email", AsyncMock(side_effect=OSError("down")))
    assert await fo.sweep(NOW) == {"reminded": 0, "expired": 0}
    offer = (await repo.get(ID)).firm_offers[0]
    assert offer.status == "live" and offer.reminder_sent_at is None


async def test_offers_of_an_agreed_deal_are_left_alone(repo, reruns):
    await repo.save(_deal(status=DealStatus.NEGOTIATING, firm_offers=[_fo("buyer", "B1", 700.0, 1, valid_until=NOW - timedelta(days=1))]))
    assert await fo.sweep() == {"reminded": 0, "expired": 0}
    assert (await repo.get(ID)).firm_offers[0].status == "live"


async def test_sweeps_survive_an_unreadable_store(monkeypatch):
    monkeypatch.setattr("services.deals.repository.get_repository",
                        lambda: SimpleNamespace(list_active=AsyncMock(side_effect=OSError("down"))))
    assert await fo.sweep() == {"reminded": 0, "expired": 0}
    assert await comp.sweep() == {"legs_replaced": 0, "rerun": 0}


# ------------------------------------------------------------------ building combinations


@pytest.mark.parametrize("offers,why", [
    ([BUYER.model_copy(update={"quantity_mt": None}), ALFA], "no quantity or price"),
    ([BUYER.model_copy(update={"verified": None}), ALFA], "buyer not verified"),
    ([BUYER.model_copy(update={"email": "x@alfamill.invalid"}), ALFA], "share the domain alfamill.invalid"),
    ([BUYER.model_copy(update={"company_name": "Kaveri Agro"}), ALFA.model_copy(update={"company_name": "Kaveri Agro"})],
     "look like one company"),
    ([BUYER, ALFA.model_copy(update={"min_quantity_mt": 900.0})], "MOQ 900 MT above its offer"),
])
def test_a_combination_is_refused_with_its_reason(offers, why):
    combos, rejected = comp.combinations(_deal(), offers)
    assert combos == [] and any(why in r for r in rejected)


def test_a_known_ready_date_leaves_no_open_note():
    ready = ALFA.model_copy(update={"quantity_mt": 1000.0, "date_by": datetime(2027, 1, 20)})
    combo = comp.combinations(_deal(), [BUYER, ready])[0][0]
    assert combo.notes == [] and combo.legs[0].ready_by == datetime(2027, 1, 20)
    assert comp._aware(None) is None


@pytest.mark.parametrize("estimate,pending,gain", [
    (SimpleNamespace(median=500.0), ["X", "Y"], round((502.0 - 475.0) * 1000 * 0.6, 2)),  # 95 % of the usual price
    (SimpleNamespace(median=500.0), ["A", "B", "C", "D"], round(27.0 * 1000 * 0.9, 2)),  # never above 90 %
    (SimpleNamespace(median=600.0), ["X"], 0.0),
    (SimpleNamespace(median=None), ["X"], 0.0),
    (RuntimeError("no price book"), ["X"], 0.0),
    (SimpleNamespace(median=500.0), [], 0.0),
])
async def test_what_waiting_for_open_quotes_could_add(monkeypatch, estimate, pending, gain):
    ask = AsyncMock(side_effect=estimate) if isinstance(estimate, Exception) else AsyncMock(return_value=estimate)
    monkeypatch.setattr("shared.pricebook.estimate", ask)
    best = comp.combinations(_deal(), [BUYER, ALFA, BETA])[0][0]
    assert await comp._expected_gain(_deal(), best, pending) == gain


def test_a_weak_combination_waits(monkeypatch):
    monkeypatch.setenv("COMPOSITION_MIN_SCORE", "0.99")
    best = comp.combinations(_deal(), [BUYER, ALFA, BETA])[0][0]
    decision, why = comp.decide(best, now=NOW, pending=0, expected_gain=0.0)
    assert decision == "wait" and "below 99%" in why


# ------------------------------------------------------------------ running and the gate


async def test_a_better_combination_replaces_the_waiting_one(repo, gates, mails):
    await repo.save(_ready())
    gates.pending = [SimpleNamespace(approval_id="OLD", action=comp.ACTION, callback_payload={"signature": "old"})]
    out = await comp.run(ID)
    assert gates.withdraw.await_args.args[:2] == (ID, {comp.ACTION})
    assert out["approval_id"] == "APPR-1" and "best single supplier" in gates.created[0].summary
    gates.pending = [SimpleNamespace(approval_id="APPR-1", action=comp.ACTION, callback_payload=gates.created[0].callback_payload)]
    assert "approval_id" not in await comp.run(ID)  # the same one still waits: nothing new
    assert len(gates.created) == 1 and gates.withdraw.await_count == 1


async def test_a_deal_past_matching_is_neither_composed_nor_approved(repo, gates):
    await repo.save(_ready(status=DealStatus.NEGOTIATING))
    assert await comp.run(ID) == {"skipped": "deal is NEGOTIATING"}
    assert await comp.approve(ID, {}) == {"skipped": "deal is NEGOTIATING, not MATCHING"}
    assert gates.created == []


async def test_the_gate_opens_when_waiting_approvals_cannot_be_read(repo, gates, mails, monkeypatch):
    monkeypatch.setattr("services.hitl_approval.service.list_approvals", AsyncMock(side_effect=OSError("down")))
    await repo.save(_ready())
    assert (await comp.run(ID))["approval_id"] == "APPR-1"


async def test_a_failing_question_does_not_stop_the_composition(repo, gates, monkeypatch):
    monkeypatch.setattr(fo, "request_firm_offer", AsyncMock(side_effect=OSError("mail down")))
    await repo.save(_ready(supplier_offers=[_sup("ALFAMILL", 500, capacity_mt_per_month=1000, validity_days=None)]))
    assert (await comp.run(ID))["decision"] == "close_now"
    assert fo.request_firm_offer.await_args.args[1:] == ("supplier", "ALFAMILL")


async def test_declining_the_same_combination_twice_is_kept_once(repo):
    await comp.note("DEAL-NONE", {"x": 1})
    assert await repo.get("DEAL-NONE") is None
    await repo.save(_deal(composition={"proposed": {"approval_id": "A"}}))
    for payload in ({"signature": "s1"}, {"signature": "s1"}, {}):
        assert (await comp.reject(ID, payload))["status"] == "declined"
    assert (await repo.get(ID)).composition == {"proposed": None, "rejected_signatures": ["s1"]}


@pytest.fixture
def service(monkeypatch, repo):
    """The deal service's writes that have tests of their own, watched."""
    names = ("update_party", "set_supplier_party", "record_match_result", "update_financials")
    box = SimpleNamespace(**{n: AsyncMock() for n in names})
    for n in names:
        monkeypatch.setattr(f"services.deals.service.{n}", getattr(box, n))

    async def _status(deal_id, req):
        deal = await repo.get(deal_id)
        await repo.save(deal.model_copy(update={"status": req.target_status}))

    monkeypatch.setattr("services.deals.service.update_status", _status)
    return box


async def test_an_approved_combination_goes_on_when_others_cannot_be_withdrawn(repo, gates, mails, sessions, service, published):
    await repo.save(_ready())
    await comp.run(ID)
    gates.withdraw.side_effect = OSError("down")
    out = await comp.approve(ID, gates.created[0].callback_payload)
    deal = await repo.get(ID)
    assert out["composed"] and deal.status == DealStatus.NEGOTIATING and len(mails.sent) == 2
    assert all(x.request_delivered for x in deal.supplier_legs)
    # approving again opens no second session
    before = await sessions.get_session_by_deal(ID)
    await comp._open_session(deal, comp.Combination(**deal.composition["approved"]["combination"]), deal.supplier_legs[0])
    assert (await sessions.get_session_by_deal(ID)).negotiation_id == before.negotiation_id


async def test_a_supplier_that_changed_its_price_makes_the_approval_stale(repo, gates, mails):
    deal = _ready()
    await repo.save(deal)
    await comp.run(ID)
    moved = [o.model_copy(update={"fob_price_usd_per_mt": 530.0}) if o.supplier_id == "ALFAMILL" else o for o in deal.supplier_offers]
    await repo.save((await repo.get(ID)).model_copy(update={"supplier_offers": moved}))
    out = await comp.approve(ID, gates.created[0].callback_payload)
    assert out == {"stale": ["supplier ALFAMILL Foods"]}
    after = await repo.get(ID)
    assert after.supplier_legs == [] and "no longer live" in after.composition["latest"]["reason"]


# ------------------------------------------------------------------ requests to the suppliers and their replies


def _leg(sid, mt, price, **kw):
    base = dict(leg_id=f"LEG-{sid[:4]}", supplier_id=sid, company_name=f"{sid} Foods", email=_mail(sid), quantity_mt=mt,
                price_usd_per_mt=price, status="requested", requested_at=NOW)
    return SupplierLeg(**(base | kw))


def _ordered(**kw):
    return _deal(**(dict(status=DealStatus.NEGOTIATING, supplier_legs=[_leg("ALFAMILL", 800, 500), _leg("BETAMILL", 200, 510)]) | kw))


@pytest.mark.parametrize("case,note", [("no address", "no e-mail address"), ("names another", "names another company"),
                                       ("paused", "platform is paused")])
async def test_an_order_request_that_cannot_go_out_is_marked(repo, mails, monkeypatch, case, note):
    change = {"no address": {"email": None}, "names another": {"company_name": "Agents of BETAMILL Foods"}, "paused": {}}[case]
    monkeypatch.setattr("shared.orchestration.kill_switch.is_paused", AsyncMock(return_value=case == "paused"))
    await repo.save(_ordered(supplier_legs=[_leg("ALFAMILL", 800, 500, **change), _leg("BETAMILL", 200, 510)]))
    assert await comp.send_leg_request(ID, "LEG-ALFA") is False
    leg = (await repo.get(ID)).supplier_legs[0]
    assert leg.request_delivered is False and note in leg.note and mails.sent == []
    assert await comp.send_leg_request(ID, "LEG-NONE") is False


async def _reply(body, leg="LEG-ALFA", sender=None):
    return await comp.handle_leg_reply(ID, leg, sender or _mail("ALFAMILL"), body, "IN-1")


async def test_the_address_in_a_reply_is_kept(repo, gates, mails):
    await repo.save(_ordered())
    out = await _reply("We confirm the order.\n\nFacility address: Plot 4, GIDC Estate, Mundra, Gujarat 370421")
    assert out["verdict"] == "confirmed" and "370421" in (await repo.get(ID)).supplier_legs[0].facility_address
    gates.pending = [SimpleNamespace(approval_id="OTHER", action="CONFIRM_SUPPLIER_ORDER", callback_payload={"leg_id": "LEG-BETA"}),
                     SimpleNamespace(approval_id="APPR-1", action="CONFIRM_SUPPLIER_ORDER", callback_payload={"leg_id": "LEG-ALFA"})]
    assert (await _reply("Yes, we confirm."))["approval_id"] == "APPR-1"  # its own open approval, no second one
    assert len(gates.created) == 1


async def test_a_reply_that_breaks_the_address_reader_is_still_read(repo, gates, monkeypatch):
    monkeypatch.setattr("shared.orchestration.supplier_address.parse", lambda body: 1 / 0)
    await repo.save(_ordered())
    assert (await _reply("We confirm the order."))["verdict"] == "confirmed"


@pytest.mark.parametrize("body,status,reason,text", [
    ("Can you pay USD 540 per MT?", "requested", "unclear", "something else"),
    ("Hello again", "declined", "leg is declined", "wrote again after it was declined"),
])
async def test_an_unclear_or_late_reply_goes_to_a_person(repo, gates, body, status, reason, text):
    await repo.save(_ordered(supplier_legs=[_leg("ALFAMILL", 800, 500, status=status), _leg("BETAMILL", 200, 510)]))
    assert await _reply(body) == {"handled": False, "reason": reason}
    gate, = gates.created
    assert gate.action == "PARSE_INBOUND_EMAIL" and gate.autonomy_level == "L0" and text in gate.summary and body in gate.summary
    assert (await repo.get(ID)).supplier_legs[0].status == status


async def test_a_reply_for_an_unknown_leg_or_with_the_approvals_down_changes_nothing(repo, monkeypatch):
    await repo.save(_ordered())
    assert await _reply("We confirm", leg="LEG-NONE") == {"handled": False, "reason": "unknown leg"}
    monkeypatch.setattr("services.hitl_approval.service.create_approval", AsyncMock(side_effect=OSError("down")))
    assert (await _reply("We confirm", sender="x@stranger.invalid"))["reason"] == "sender_not_verified"
    assert (await repo.get(ID)).supplier_legs[0].status == "requested"


async def test_after_the_order_a_reply_acknowledges_it_or_names_the_ready_date(repo, gates, monkeypatch):
    monkeypatch.setattr("shared.orchestration.supplier_legs.book_qc_when_ready", AsyncMock(return_value=[]))
    done = dict(status="confirmed", po_id="PO-1", po_ack="awaiting")
    await repo.save(_ordered(status=DealStatus.PO_ISSUED,
                             supplier_legs=[_leg("ALFAMILL", 800, 500, **done), _leg("BETAMILL", 200, 510, **done)]))
    first, second = (datetime.now(UTC) + timedelta(days=d) for d in (20, 30))
    assert (await _reply("We acknowledge your purchase order."))["verdict"] == "po_acknowledged"
    leg = (await repo.get(ID)).supplier_legs[0]
    assert leg.po_ack == "acknowledged" and leg.ready_date is None
    assert (await _reply(f"Goods will be ready on {first:%Y-%m-%d}."))["verdict"] == "ready_date"
    assert (await repo.get(ID)).supplier_legs[0].ready_date == f"{first:%Y-%m-%d}"
    out = await comp.handle_leg_reply(ID, "LEG-BETA", _mail("BETAMILL"), f"PO received the purchase order, we accept. Ready on {second:%Y-%m-%d}")
    assert out["verdict"] == "po_acknowledged" and (await repo.get(ID)).supplier_legs[1].ready_date == f"{second:%Y-%m-%d}"
    assert (await _reply("Thank you."))["reason"] == "leg is confirmed"
    assert len(gates.created) == 1


async def test_the_last_confirmation_waits_for_a_session_and_the_right_status(repo, sessions, published):
    ok = [_leg("ALFAMILL", 800, 500, status="confirmed", note="first"), _leg("BETAMILL", 200, 510, status="confirmed")]
    await repo.save(_ordered(supplier_legs=ok))
    assert await comp.confirm_leg(ID, "LEG-ALFA") == {"leg_id": "LEG-ALFA", "confirmed": True, "all_confirmed": True,
                                                       "skipped": "no session"}
    assert (await repo.get(ID)).supplier_legs[0].note == "first"  # confirmed before: not written again
    await repo.save(_ordered(supplier_legs=ok, status=DealStatus.PI_SENT))
    assert (await comp.confirm_leg(ID, "LEG-ALFA"))["skipped"] == "PI_SENT"
    assert published == []


async def test_a_leg_is_not_replaced_without_an_approved_combination(repo, published):
    await repo.save(_ordered())
    assert (await comp.replace_leg(ID, "LEG-NONE", "declined"))["reason"] == "unknown leg"
    assert (await comp.replace_leg(ID, "LEG-ALFA", "declined"))["reason"] == "no approved composition"
    assert (await repo.get(ID)).supplier_legs[0].status == "declined" and published == []


async def test_when_the_main_supplier_drops_out_the_next_largest_becomes_the_party(repo, mails, service):
    deal = _ready()
    combo = comp.combinations(deal, [BUYER, ALFA, BETA])[0][0]
    await repo.save(_ordered(supplier_offers=deal.supplier_offers, winning_supplier_id="ALFAMILL",
                             composition={"approved": {"combination": combo.model_dump(mode="json")}}))
    out = await comp.replace_leg(ID, "LEG-ALFA", "declined")
    assert out["replaced"]
    assert service.set_supplier_party.await_args.args == (ID, "GAMAMILL")
    new = (await repo.get(ID)).supplier_legs[-1]
    assert (new.supplier_id, new.quantity_mt, new.replaced_leg_id) == ("GAMAMILL", 800.0, "LEG-ALFA")
    assert mails.sent[-1].to_address == _mail("GAMAMILL")


# ------------------------------------------------------------------ deal watcher


@pytest.mark.parametrize("latest,again", [
    ({"decision": "wait", "best": {"earliest_validity": (NOW + timedelta(hours=10)).isoformat()}}, True),
    ({"decision": "wait", "best": {"shipment_by": (NOW + timedelta(days=3)).isoformat().replace("+00:00", "Z")}}, True),
    ({"decision": "wait", "best": {"earliest_validity": (NOW + timedelta(days=9)).isoformat()}}, False),
    ({"decision": "close_now", "best": {"earliest_validity": (NOW + timedelta(hours=10)).isoformat()}}, False),
    ({}, False),
])
async def test_a_waiting_combination_is_looked_at_again_near_its_deadline(repo, reruns, latest, again):
    await repo.save(_deal(composition={"latest": latest}))
    assert await comp.sweep(NOW) == {"legs_replaced": 0, "rerun": int(again)}
    assert reruns.await_count == int(again)


async def test_one_broken_deal_does_not_stop_the_sweep(repo, reruns):
    near = {"decision": "wait", "best": {"earliest_validity": (NOW + timedelta(hours=10)).isoformat()}}
    await repo.save(_deal(composition={"latest": {"best": {"earliest_validity": "soon"}}}))
    await repo.save(_deal(deal_id="DEAL-F2", composition={"latest": near}))
    assert (await comp.sweep(NOW))["rerun"] == 1
    assert reruns.await_args.args == ("DEAL-F2",)
