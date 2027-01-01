"""Steps of an order no test ran: orders with several suppliers, steps whose neighbour service is
down (an exception is raised, or the side effect is skipped), and the small "nothing to do" exits."""
from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

import pytest

from services.trade_min.schemas import CounterpartyRecord, CounterpartyValidation
from shared.domain.events import DomainEvent, EventTopic
from shared.orchestration import autonomy_policy, compliance
from shared.orchestration import continuations as c
from tests.factories import make

D = "DEAL-RS1"
NOW = datetime.now(UTC)
DOWN = RuntimeError("neighbour down")


def _down(*_a, **_k):
    raise DOWN


def _ev(deal_id: str | None = D, **payload):
    return DomainEvent(topic=EventTopic.DEAL_EXCEPTION, deal_id=deal_id, payload=payload)


def _deal(status="CLEARED", **kw):
    base = dict(deal_id=D, status=NS(value=status), hs_code="100630", market="DE", quantity_mt=25.0, opportunity_id=None,
                winning_supplier_id="SUP-1", buyer_target_price_usd=1200.0, autonomy_profile=NS(value="L0"), match_results=[],
                parties=[], buyer_candidates=[], supplier_offers=[], supplier_legs=[], order_lines=[])
    return NS(**{**base, **kw})


def _leg(n, mt=10.0, price=1000.0):
    return NS(leg_id=f"L{n}", supplier_id=f"SUP-{n}", company_name=f"Mill {n}", quantity_mt=mt, price_usd_per_mt=price,
              status="confirmed")


@pytest.fixture
def w(monkeypatch):
    """A deal in ``w.deal``, its records in ``w.*``; gates, exceptions and notices are collected."""
    monkeypatch.setenv("EVENT_CONTINUATION_ENABLED", "true")
    monkeypatch.setenv("ENRICHMENT_ON_DEAL_CREATED", "false")
    autonomy_policy.reset_for_tests()
    monkeypatch.setattr(autonomy_policy, "_mongo_collection", lambda: None)
    compliance.reset_for_tests()
    world = NS(deal=_deal(), gate=AsyncMock(return_value=NS(approval_id="APPR-1")), events=[], orders=[], hold=None, pi=None,
               po=None, payouts=[], pending=[],
               session=NS(current_ask=1000.0, supplier_last_quote=1000.0, quantity_mt=25.0, qc_provider=None, cost_sheet=None),
               notify=AsyncMock(), document=AsyncMock(), mp=monkeypatch)
    monkeypatch.setattr("services.deals.service.get_deal", AsyncMock(side_effect=lambda _id: world.deal))
    monkeypatch.setattr("services.hitl_approval.service.create_approval", world.gate)
    monkeypatch.setattr("services.hitl_approval.service.list_approvals", AsyncMock(side_effect=lambda **_k: world.pending))
    monkeypatch.setattr("shared.bus.get_publisher", lambda: NS(publish=AsyncMock(side_effect=lambda e: world.events.append(e))))
    monkeypatch.setattr("agents.negotiation_agent.repository.get_repository",
                        lambda: NS(get_session_by_deal=AsyncMock(side_effect=lambda _id: world.session)))
    monkeypatch.setattr("services.escrow_guard.repository.get_repository", lambda: NS(
        get_hold_by_deal=AsyncMock(side_effect=lambda _id: world.hold),
        list_payouts_by_deal=AsyncMock(side_effect=lambda _id: world.payouts)))
    monkeypatch.setattr("services.dealmaker.repository.get_repository", lambda: NS(
        get_pi=AsyncMock(side_effect=lambda _id: world.pi), get_pi_by_deal=AsyncMock(side_effect=lambda _id: world.pi),
        get_po=AsyncMock(side_effect=lambda _id: world.po), get_po_by_deal=AsyncMock(side_effect=lambda _id: world.po),
        list_pos_by_deal=AsyncMock(return_value=[])))
    monkeypatch.setattr("services.shield_link.repository.get_repository", lambda: NS(
        list_by_deal=AsyncMock(side_effect=lambda _id: world.orders), get_by_idempotency_key=AsyncMock(return_value=None)))
    monkeypatch.setattr("shared.orchestration.notifications.notify_party", world.notify)
    monkeypatch.setattr(c, "_issue_document", world.document)
    yield world
    autonomy_policy.reset_for_tests()
    compliance.reset_for_tests()


def _gates(w):
    return [x.args[0] for x in w.gate.await_args_list]


def _stages(w):
    return [e.payload["stage"] for e in w.events if e.topic == EventTopic.DEAL_EXCEPTION]


def _notices(w):
    return [x.args[1:3] for x in w.notify.await_args_list]


def _ledger(w, **kw):
    base = dict(payouts_total=0.0, payouts_pending=0.0, available_for_payout=0.0, released_total=0.0, supplier_owed=None,
                reconciled=True, retained_until_acceptance=0.0)
    w.mp.setattr("services.escrow_guard.service.get_deal_ledger", AsyncMock(return_value=NS(**{**base, **kw})))


def _hold(*tranches):
    return NS(escrow_id="ESC-1", status="FUNDED", amount=1000.0, currency="USD", overpaid=None, provider_payload={}, tranches=[
        NS(tranche_id=f"T{i}", trigger=t, status=s, pct=0.3, amount=300.0) for i, (t, s) in enumerate(tranches, 1)])


# ── an opportunity becomes a deal ───────────────────────────────────────────

@pytest.fixture
def opp(w):
    from shared.config import settings
    w.mp.setattr(settings, "auto_deal_from_opportunity_enabled", True)
    w.mp.setattr(settings, "auto_deal_min_arbitrage_rank", 50.0)
    w.mp.setattr(settings, "auto_deal_min_confidence", 50.0)
    w.create = AsyncMock(return_value=_deal("MATCHING"))
    w.opp = NS(status="ACTIVE", hs_code="100630", market="DE")
    w.mp.setattr("services.trade_min.service.get_opportunity", AsyncMock(side_effect=lambda _id: w.opp))
    w.mp.setattr("services.deals.service.create_deal", w.create)
    w.existing = []
    w.mp.setattr("services.deals.service.list_deals", AsyncMock(side_effect=lambda **_k: w.existing))
    return w


@pytest.mark.parametrize(("change", "created"), [
    ("nothing in the way", True), ("no id", False), ("gone", False), ("same opportunity", False), ("same product and market", False),
    ("another product", True), ("finished deal", True)])
async def test_an_opportunity_opens_one_deal(opp, change, created):
    event = _ev(None, opportunity_id=None if change == "no id" else "OPP-1", arbitrage_rank=90, confidence_score=90)
    if change == "gone":
        opp.opp = None
    opp.existing = {"same opportunity": [_deal("PAID", opportunity_id="OPP-1")], "same product and market": [_deal("PI_SENT")],
                    "another product": [_deal("PI_SENT", hs_code="090422")], "finished deal": [_deal("PAID")]}.get(change, [])
    await c.on_opportunity_detected(event)
    assert opp.create.await_count == int(created)
    if created:
        req = opp.create.await_args.args[0]
        assert (req.hs_code, req.market, req.opportunity_id) == ("100630", "DE", "OPP-1")


async def test_a_deal_that_cannot_be_created_is_reported(opp):
    opp.create.side_effect = DOWN
    await c.on_opportunity_detected(_ev(None, opportunity_id="OPP-1", arbitrage_rank=90, confidence_score=90))
    assert opp.events[0].payload["stage"] == "OPPORTUNITY_DETECTED→DEAL" and opp.events[0].payload["opportunity_id"] == "OPP-1"


# ── who is asked for a quote ────────────────────────────────────────────────

def test_wrong_settings_fall_back_to_the_standard_numbers(monkeypatch):
    monkeypatch.setenv("RFQ_TRADED_MAX", "two")
    monkeypatch.setenv("RFQ_BASE_SUPPLIERS", "three")
    assert (c.rfq_traded_max(), c.rfq_base_suppliers()) == (2, 3)


def test_quantities_count_only_what_was_said():
    deal = _deal(buyer_candidates=[NS(status="interested", requirement=NS(quantity_mt=40.0)), NS(status="sent", requirement=None),
                                   NS(status="declined", requirement=NS(quantity_mt=500.0))],
                 supplier_offers=[NS(supplier_id="SUP-9", capacity_mt_per_month=7.0), NS(supplier_id="SUP-2", capacity_mt_per_month=30.0)])
    assert c._buyers_quantity_mt(deal) == 40.0 and c._buyers_quantity_mt(_deal()) == 25.0
    assert c._capacity_mt({"supplier_id": "SUP-2"}, deal) == 30.0
    assert c._capacity_mt({"supplier_id": "SUP-3"}, deal) == 0.0


async def test_the_addresses_of_the_scan_are_added_to_the_scored_suppliers(w):
    match = lambda n: NS(supplier_id=f"SUP-{n}", company_name=f"Mill {n}", fob_price_usd=900.0, decision="SOURCE", composite_score=90 - n)  # noqa: E731
    seed = AsyncMock(return_value=NS(top_sellers=[{"supplier_id": "SUP-1", "company_name": "Mill 1", "email": "a@mill.invalid",
                                                   "annual_capacity_mt": 60.0}]))
    w.mp.setattr("services.trade_min.service.get_match_seed", seed)
    w.mp.setattr(c, "_traded_suppliers_first", AsyncMock(side_effect=lambda d, out: out))
    deal = _deal("MATCHING", opportunity_id="OPP-1", match_results=[match(1), match(2)])
    rows = {r["supplier_id"]: r for r in await c._rfq_candidates(deal)}
    assert rows["SUP-1"]["email"] == "a@mill.invalid" and rows["SUP-1"]["capacity_mt"] == 60.0 and "email" not in rows["SUP-2"]
    seed.side_effect = DOWN
    assert {r["supplier_id"] for r in await c._rfq_candidates(deal)} == {"SUP-1", "SUP-2"}


@pytest.mark.parametrize("status", ["verified", None])
async def test_only_checked_suppliers_are_asked_when_that_is_switched_on(w, status):
    w.mp.setenv("RFQ_VERIFIED_ONLY", "true")
    w.mp.setattr(c, "_traded_suppliers_first", AsyncMock(side_effect=lambda d, out: out))
    deal = _deal("MATCHING", parties=[NS(role="buyer", party_id="B", legal_name="Acme", email="b@buyer.invalid"),
                                      NS(role="supplier", party_id="SUP-1", legal_name="Mill", email="a@mill.invalid",
                                         verification_status="scan_verified" if status else None)])
    assert [r["supplier_id"] for r in await c._rfq_candidates(deal)] == (["SUP-1"] if status else [])


def _record(n, **kw):
    base = dict(id=f"supplier:mill{n}.invalid", role="supplier", name=f"Mill {n}", source="x", email=f"a@mill{n}.invalid",
                website=f"https://mill{n}.invalid", hs_codes=["100630"], estimated_fob_price_usd=880.0)
    return make(CounterpartyRecord, **{**base, **kw})


async def test_suppliers_we_traded_with_are_asked_first(w):
    from services.trade_min.relationships import record_keys
    bad = make(CounterpartyValidation, status="failed")
    recs = [_record(1), _record(2, email=None), _record(3, do_not_contact=True), _record(4, validation=bad),
            _record(5, hs_codes=["090422"]), _record(6), _record(7)]
    w.mp.setattr("services.trade_min.directory.get_directory", AsyncMock(return_value=NS(list=AsyncMock(return_value=recs))))
    w.mp.setattr("shared.orchestration.outreach._directory_view", AsyncMock(
        return_value=[(record_keys(r), {"deals_won": 0 if r.name == "Mill 6" else 2}) for r in recs]))
    known = {"supplier_id": "SUP-7", "company_name": "Mill 7", "email": "sales@mill7.invalid", "fob_price_usd": None}
    new = {"supplier_id": "SUP-X", "company_name": "New Mill", "email": "n@new.invalid", "fob_price_usd": 870.0}
    out = await c._traded_suppliers_first(_deal(), [new, known])
    assert [r["supplier_id"] for r in out] == ["supplier:mill1.invalid", "SUP-7", "SUP-X"]
    assert out[1]["traded"] is True and out[1]["email"] == "sales@mill7.invalid" and out[1]["fob_price_usd"] == 880.0
    priced = await c._traded_suppliers_first(_deal(), [{**known, "fob_price_usd": 860.0}])
    assert next(r for r in priced if r["supplier_id"] == "SUP-7")["fob_price_usd"] == 860.0


async def test_the_list_stays_as_it_is_when_the_directory_is_down(w):
    w.mp.setattr("services.trade_min.directory.get_directory", AsyncMock(side_effect=DOWN))
    cands = [{"supplier_id": "SUP-1"}]
    assert await c._traded_suppliers_first(_deal(), cands) is cands


@pytest.mark.parametrize(("estimate", "first"), [
    (AsyncMock(return_value=NS(p25=900.0, p75=1000.0)), "fair"), (AsyncMock(side_effect=DOWN), "odd")])
async def test_a_price_far_from_the_market_is_asked_later(w, estimate, first):
    w.mp.setattr("shared.pricebook.estimate", estimate)
    rows = [{"supplier_id": "odd", "email": "a@x.invalid", "fob_price_usd": 200.0}, {"supplier_id": "fair", "email": "b@x.invalid", "fob_price_usd": 950.0}]
    assert (await c._rank_for_rfq(_deal(), rows))[0]["supplier_id"] == first


async def test_the_buyers_target_is_only_guessed_from_a_price(w):
    save = AsyncMock(side_effect=DOWN)
    w.mp.setattr("services.deals.service.update_financials", save)
    deal = _deal(buyer_target_price_usd=None)
    assert await c._ensure_buyer_target(deal, [{"fob_price_usd": None}]) is None
    save.assert_not_awaited()
    assert await c._ensure_buyer_target(deal, [{"fob_price_usd": 1000.0}, {"fob_price_usd": 800.0}]) == 1000.0
    assert save.await_args.args[1].buyer_target_price_usd == 1000.0


async def test_a_supplier_added_by_hand_is_asked_only_with_an_address(w):
    assert await c.rfq_for_supplier(_deal(), "SUP-5", "Mill 5", None) is None
    w.gate.assert_not_awaited()
    assert await c.rfq_for_supplier(_deal(), "SUP-5", "Mill 5", "a@mill5.invalid") == "APPR-1"
    req, = _gates(w)
    assert req.action == "DISPATCH_RFQ" and [s["email"] for s in req.callback_payload["suppliers"]] == ["a@mill5.invalid"]


# ── a new deal ──────────────────────────────────────────────────────────────

@pytest.fixture
def created(w):
    w.deal = _deal("MATCHING")
    w.outreach = AsyncMock()
    w.mp.setattr("shared.orchestration.outreach.start_outreach", w.outreach)
    w.mp.setattr(c, "_rfq_candidates", AsyncMock(return_value=[
        {"supplier_id": "SUP-1", "company_name": "Mill 1", "source": "other", "contact_id": None, "email": "a@mill.invalid"}]))
    return w


@pytest.mark.parametrize(("verdict", "flag", "level"), [("clear", None, "L2"), ("review", "buyer_sanctions_review", "L2"),
                                                        ("block", "buyer_sanctions_block", "L0")])
async def test_the_screening_of_a_new_deal_reaches_the_quote_request(created, verdict, flag, level):
    created.mp.setenv("ENRICHMENT_ON_DEAL_CREATED", "true")
    screened = _deal("MATCHING", parties=[NS(role="buyer", legal_name="Acme", sanctions_status=verdict)])
    created.mp.setattr("shared.orchestration.enrichment.enrich_deal_parties", AsyncMock(return_value={"deal": screened}))
    await c.on_deal_created(_ev(status="MATCHING"))
    req, = _gates(created)
    assert req.action == "DISPATCH_RFQ" and req.autonomy_level == level and (flag in req.risk_flags if flag else not req.risk_flags)


@pytest.mark.parametrize(("status", "asked"), [("review", True), ("block", False), (None, True)])
async def test_the_trade_check_of_a_new_deal(created, status, asked):
    finding = NS(code="hs_unconfirmed", model_dump=lambda: {"code": "hs_unconfirmed"})
    check = NS(status=status, reviews=[finding], blocks=[finding], summary=lambda: "product not confirmed")
    created.mp.setattr(compliance, "enabled", lambda: True)
    created.mp.setattr(compliance, "check_trade", AsyncMock(return_value=check, side_effect=None if status else DOWN))
    created.mp.setattr("shared.orchestration.enrichment.enrich_deal_parties", AsyncMock(side_effect=DOWN))
    created.mp.setenv("ENRICHMENT_ON_DEAL_CREATED", "true")
    await c.on_deal_created(_ev(status="MATCHING"))
    assert created.outreach.await_count == created.gate.await_count == int(asked)
    if status == "review":
        assert "compliance:hs_unconfirmed" in _gates(created)[0].risk_flags
    assert _stages(created) == ([] if asked else ["DEAL_CREATED→COMPLIANCE_BLOCK"])


async def test_a_quote_request_that_cannot_be_asked_is_reported(created):
    created.gate.side_effect = DOWN
    await c.on_deal_created(_ev(status="MATCHING"))
    assert _stages(created) == ["DEAL_CREATED→DISPATCH_RFQ"] and created.outreach.await_count == 1


async def test_in_an_agreed_trade_nobody_is_introduced_or_asked(created):
    created.deal.prearranged_by = "ops"
    await c.on_deal_created(_ev(status="MATCHING"))
    created.outreach.assert_not_awaited()
    created.gate.assert_not_awaited()


# ── a quote came in ─────────────────────────────────────────────────────────

@pytest.mark.parametrize(("status", "runs"), [("MATCHING", 1), ("NEGOTIATING", 0)])
async def test_a_quote_goes_to_the_match_board(w, status, runs):
    w.deal = _deal(status)
    evaluate = AsyncMock()
    w.mp.setattr("shared.orchestration.matchmaking.enabled", lambda: True)
    w.mp.setattr("shared.orchestration.matchmaking.evaluate", evaluate)
    await c.on_quote_received(_ev(supplier_id="SUP-1"))
    assert evaluate.await_count == runs and w.gate.await_count == 0


@pytest.fixture
def quote(w):
    w.deal = _deal("MATCHING")
    w.mp.setattr("shared.orchestration.matchmaking.enabled", lambda: False)
    w.mp.setattr("shared.orchestration.refusals.fresh", AsyncMock())
    w.refused = []
    w.mp.setattr("shared.orchestration.refusals.supplier_refusals", lambda name: w.refused)
    w.mp.setattr("services.sourcing.service.get_quote", AsyncMock(side_effect=DOWN))
    w.payload = dict(supplier_id="SUP-1", quote_id="Q-1", company_name="Mill", unit_price_usd=900.0, gst_checked=True,
                     iec_checked=True, gst_verified=True, iec_active=True, re_scored_decision="REVIEW")
    return w


@pytest.mark.parametrize(("change", "flag"), [({"iec_active": False}, "iec_inactive"), ({"gst_verified": False}, "gst_not_verified"),
                                              ("refused", "supplier_import_refusal")])
async def test_a_supplier_with_a_bad_mark_needs_a_person(quote, change, flag):
    if change == "refused":
        quote.refused = [{"country": "US"}]
        change = {}
    await c.on_quote_received(_ev(**{**quote.payload, **change}))
    req, = _gates(quote)
    assert req.action == "CONFIRM_SUPPLIER_SELECTION" and req.autonomy_level == "L0" and flag in req.risk_flags


async def test_a_quote_without_a_supplier_or_an_approval_store(quote):
    await c.on_quote_received(_ev(**{**quote.payload, "supplier_id": None}))
    quote.gate.assert_not_awaited()
    quote.gate.side_effect = DOWN
    await c.on_quote_received(_ev(**quote.payload))
    assert _stages(quote) == ["QUOTE_RECEIVED→CONFIRM_SUPPLIER_SELECTION"]


# ── the negotiation ─────────────────────────────────────────────────────────

@pytest.mark.parametrize(("owned", "opened"), [(True, 0), (False, 1)])
async def test_a_negotiation_opens_unless_the_test_flow_owns_the_deal(w, owned, opened):
    w.deal = _deal("NEGOTIATING", opportunity_id="OPP-1", match_results=[NS(supplier_id="SUP-1", match_id="M1", fob_price_usd=1000.0)])
    w.mp.setattr("shared.orchestration.auto_flow.enabled", lambda: owned)
    w.mp.setattr("agents.negotiation_agent.repository.get_repository", _down)  # an unreadable session never stops the start
    start = AsyncMock(return_value=NS(negotiation_id="NEG-1", status="ROUND"))
    w.mp.setattr("agents.negotiation_agent.service.start_negotiation", start)
    await c.on_negotiation_started(_ev())
    assert start.await_count == opened and w.events == []
    if opened:
        req = start.await_args.args[0]
        assert (req.trade_match_id, req.seller_id, req.supplier_quote_price, req.buyer_target_price) == ("M1", "SUP-1", 1000.0, 1200.0)


def test_an_unreadable_test_flow_does_not_own_the_deal(monkeypatch):
    monkeypatch.setattr("shared.orchestration.auto_flow.enabled", _down)
    assert c._auto_flow_owns(_deal(opportunity_id="OPP-1")) is False


async def test_a_rematch_that_cannot_be_offered_is_reported(w):
    w.deal = _deal("NEGOTIATION_FAILED", match_results=[
        NS(supplier_id="SUP-2", company_name="Mill 2", decision="SOURCE", composite_score=80.0, fob_price_usd=900.0, match_id="M2")])
    w.gate.side_effect = DOWN
    await c.on_negotiation_failed(_ev(reason="no answer"))
    assert _stages(w) == ["NEGOTIATION_FAILED", "NEGOTIATION_FAILED→REMATCH"]


@pytest.fixture
def agreed(w):
    w.deal = _deal("NEGOTIATION_AGREED", parties=[NS(role="buyer", legal_name="Acme", sanctions_status="clear", sanctions_reason=None,
                                                    sanctions_checked_at=NOW)])
    w.issue = AsyncMock(return_value=NS(pi_id="PI-1"))
    w.mp.setattr(c, "pi_after_compliance", w.issue)
    w.mp.setattr("shared.pricebook.record", AsyncMock())
    return w


async def test_the_invoice_goes_out_when_price_book_and_screening_are_down(agreed):
    agreed.mp.setattr("shared.pricebook.record", AsyncMock(side_effect=DOWN))
    agreed.mp.setattr("shared.orchestration.enrichment.enrich_deal_parties", AsyncMock(side_effect=DOWN))
    agreed.deal.parties[0].sanctions_checked_at = NOW - timedelta(days=60)
    await c.on_negotiation_agreed(_ev(agreed_price=1200.0))
    assert agreed.issue.await_args.kwargs["agreed_price"] == 1200.0 and agreed.events == []


@pytest.mark.parametrize(("verdict", "stage"), [("clear", "NEGOTIATION_AGREED→PI_SENT"), ("review", "NEGOTIATION_AGREED→RISK_GATE")])
async def test_an_agreement_that_cannot_go_on_is_reported(agreed, verdict, stage):
    agreed.deal.parties[0].sanctions_status = verdict
    agreed.issue.side_effect = agreed.gate.side_effect = DOWN
    await c.on_negotiation_agreed(_ev(agreed_price=1200.0))
    assert _stages(agreed) == [stage]


@pytest.mark.parametrize(("mails", "cands", "port"), [
    (["The price is fine.", "Port of discharge: Hamburg"], [], "Hamburg"),
    (["The price is fine."], [("no_reply", "Rotterdam"), ("selected", "Antwerp")], "Antwerp"),
    ([], [("interested", "Rotterdam")], None)])
async def test_the_port_is_the_one_the_buyer_named(w, mails, cands, port):
    from agents.negotiation_agent.email_history import EmailDirection
    rows = [NS(direction=EmailDirection.INBOUND, party="buyer", body=b, created_at=NOW - timedelta(hours=i)) for i, b in enumerate(mails)]
    w.mp.setattr("agents.negotiation_agent.email_history.get_email_repository", lambda: NS(list_by_deal=AsyncMock(return_value=rows)))
    w.deal.buyer_candidates = [NS(status=s, requirement=NS(destination_port=p)) for s, p in cands]
    found = await c._buyer_destination_port(D)
    assert (port in found) if port else found is None


@pytest.fixture
def invoice(w):
    w.issue = AsyncMock(return_value=NS(pi_id="PI-1"))
    w.mp.setattr("services.dealmaker.service.issue_pi", w.issue)
    w.mp.setattr("shared.orchestration.supplier_commitment.ready_for_pi", AsyncMock(return_value=True))
    w.mp.setattr(c, "_buyer_destination_port", AsyncMock(return_value=None))
    w.over = []
    w.mp.setattr("shared.orchestration.exposure.check", AsyncMock(side_effect=lambda *_a: w.over))
    return w


async def test_the_invoice_takes_the_agreed_quantity_and_the_usual_escrow(invoice):
    invoice.mp.setattr("services.escrow_guard.service.resolve_provider", AsyncMock(side_effect=DOWN))
    assert (await c.issue_pi_for_deal(D, agreed_price=1200.0, quantity_mt=None, market="DE")).pi_id == "PI-1"
    assert invoice.issue.await_args.args[0].quantity_mt == 25.0


async def test_above_an_exposure_limit_no_invoice_goes_out(invoice):
    invoice.over = [{"limit": "buyer", "would_be_usd": 90000.0, "cap_usd": 50000.0}]
    assert await c.issue_pi_for_deal(D, agreed_price=1200.0, quantity_mt=25.0, market="DE") is None
    invoice.issue.assert_not_awaited()
    assert _stages(invoice) == ["EXPOSURE:buyer"] and "90,000 USD (limit 50,000)" in invoice.events[0].payload["error"]


# ── the escrow ──────────────────────────────────────────────────────────────

@pytest.mark.parametrize("case", ["no invoice", "provider down", "session unreadable"])
async def test_opening_the_escrow(w, case):
    w.deal = _deal("PI_ACCEPTED")
    w.pi = None if case == "no invoice" else NS(pi_id="PI-1", total_value=30000.0, currency="USD", quantity_mt=25.0)
    opened = AsyncMock(return_value=NS(escrow_id="ESC-1"), side_effect=DOWN if case == "provider down" else None)
    w.mp.setattr("services.escrow_guard.service.create_escrow", opened)
    told = AsyncMock()
    w.mp.setattr("shared.orchestration.notifications.notify_escrow_opened", told)
    w.mp.setattr("shared.orchestration.notifications.notify_order_confirmed", AsyncMock())
    if case == "session unreadable":
        w.mp.setattr("agents.negotiation_agent.repository.get_repository", _down)
    await c.on_pi_accepted(_ev())
    good = case == "session unreadable"
    assert told.await_count == int(good) and _stages(w) == ([] if good else ["PI_ACCEPTED→ESCROW_PENDING"])
    if good:
        assert opened.await_args.args[0].qc_provider is None


def test_the_payment_terms_are_printed_without_the_escrow_module(monkeypatch):
    import sys
    monkeypatch.setitem(sys.modules, "services.escrow_guard.config", None)
    monkeypatch.setitem(sys.modules, "services.escrow_guard.service", None)
    assert c.payment_terms_for() == c._DEFAULT_PAYMENT_TERMS


@pytest.mark.parametrize(("trigger", "asked"), [("QC_PASSED", 1), ("PO_ISSUED", 0), ("CLEARED", 0)])
async def test_only_a_stage_still_to_be_paid_is_asked(w, trigger, asked):
    w.hold = _hold(("PO_ISSUED", "RELEASED"), ("QC_PASSED", "PENDING"))
    await c._tranche_gate(w.deal, trigger, ["ref"], "TEST")
    assert w.gate.await_count == asked
    if asked:
        assert _gates(w)[0].callback_payload["tranche_id"] == "T2" and _gates(w)[0].financial_impact_usd == 300.0


async def test_who_paid_and_how_much_too_much(w):
    w.hold = NS(provider_payload={"funded_event": {"payer_name": "Acme", "payer_country": "DE"}}, overpaid=12.5)
    assert (await c._payer_facts(D, {"x": 1})) == {"x": 1, "payer_name": "Acme", "payer_country": "DE"}
    assert await c._overpaid(D, {"funded_amount": 1100, "amount": 1000}) == 100.0 and await c._overpaid(D, {}) == 12.5
    w.mp.setattr("services.escrow_guard.repository.get_repository", _down)
    assert await c._payer_facts(D, {"x": 1}) == {"x": 1} and await c._overpaid(D, {}) == 0.0


@pytest.mark.parametrize("case", ["one supplier", "two suppliers", "no price"])
async def test_the_purchase_order_is_asked_when_the_money_is_there(w, case):
    w.deal = _deal("ESCROW_FUNDED", supplier_legs=[_leg(1), _leg(2, 15.0, 990.0)] if case == "two suppliers" else [])
    if case == "no price":
        w.session = None
    await c.on_escrow_funded(_ev())
    if case == "no price":
        assert _stages(w) == ["ESCROW_FUNDED→ISSUE_PO_GATE"] and w.gate.await_count == 0
        return
    req, = _gates(w)
    assert req.action == "ISSUE_PO"
    assert ("one PO per supplier leg: Mill 1 10 MT at 1,000.00; Mill 2 15 MT at 990.00" in req.summary) is (case == "two suppliers")


# ── the purchase order and the inspection ───────────────────────────────────

@pytest.fixture
def qc(w):
    w.deal = _deal("PO_ISSUED")
    w.book = AsyncMock(return_value=NS(tpo_id="TPO-1", provider="qima"))
    w.mp.setattr("services.shield_link.service.book_qc", w.book)
    w.plan, w.ready = ["PSI"], None
    w.mp.setattr("shared.orchestration.inspection_plan.plan_for", AsyncMock(side_effect=lambda _id: w.plan))
    w.mp.setattr("shared.orchestration.supplier_commitment.get", AsyncMock(side_effect=lambda _id: NS(qc_ready_date=w.ready)))
    w.mp.setattr("shared.orchestration.supplier_commitment.round_key", AsyncMock(return_value=""))
    return w


@pytest.mark.parametrize(("days", "types"), [(60, ["DUPRO", "PSI"]), (1, ["PSI"])])
async def test_the_visit_during_production_needs_time_before_the_goods_are_ready(qc, days, types):
    qc.plan, qc.ready = ["DUPRO", "PSI"], (NOW + timedelta(days=days)).date().isoformat()
    assert (await c.book_qc_for_deal(D)).tpo_id == "TPO-1"
    assert [getattr(x.args[0], "inspection_type", None) or "PSI" for x in qc.book.await_args_list] == types


async def test_no_inspection_is_booked_once_the_deal_moved_on(qc):
    qc.deal = _deal("QC_PASSED")
    assert await c.book_qc_for_deal(D) is None
    qc.book.assert_not_awaited()


async def test_a_booking_that_fails_is_reported_and_the_supplier_still_gets_its_order(qc):
    qc.book.side_effect = DOWN
    qc.po = NS(po_id="PO-1")
    await c.on_po_issued(_ev(po_id="PO-1"))
    assert _stages(qc) == ["PO_ISSUED→QC_BOOKED"] and ("supplier", "po_issued") in _notices(qc)


async def test_each_of_several_suppliers_gets_its_order_and_inspection(qc):
    qc.deal.supplier_legs = [_leg(1), _leg(2)]
    qc.hold = _hold(("PO_ISSUED", "PENDING"))
    told, booked = AsyncMock(), AsyncMock()
    qc.mp.setattr("shared.orchestration.supplier_legs.notify_pos", told)
    qc.mp.setattr("shared.orchestration.supplier_legs.book_qc_when_ready", booked)
    await c.on_po_issued(_ev(po_id="PO-1"))
    told.assert_awaited_once_with(D)
    booked.assert_awaited_once_with(D)
    qc.book.assert_not_awaited()
    req, = _gates(qc)
    assert req.action == "RELEASE_ESCROW_TRANCHE" and req.callback_payload["proof_refs"] == ["PO-1"]
    assert ("supplier", "po_issued") not in _notices(qc)


async def test_a_booked_inspection_is_told_to_the_supplier(qc, caplog):
    told = AsyncMock(side_effect=DOWN)
    qc.mp.setattr("shared.orchestration.notifications.notify_qc_booked", told)
    await c.on_qc_booked(_ev(None))
    told.assert_not_awaited()
    qc.document.assert_not_awaited()
    await c.on_qc_booked(_ev(tpo_id="TPO-1"))
    assert told.await_count == 1 and qc.events == [] and "QC_BOOKED→NOTIFY_SUPPLIER" in caplog.text
    assert qc.document.await_args.args[1] == "INSPECTION_ORDER"


def _order(**kw):
    base = dict(order_type="QC", qc_result="PASS", superseded=False, updated_at=NOW, crf_hash="h1", qc_report_url="u1", ext_ref="Q1",
                inspection_type="PSI", status="COMPLETED", leg_id=None)
    return NS(**{**base, **kw})


async def test_the_newest_passed_report_is_the_proof(w):
    w.mp.setattr("services.escrow_guard.failed_goods.taken_as_inspected", AsyncMock(return_value="CHOICE-1"))
    w.orders = [_order(updated_at=NOW - timedelta(days=3)), _order(crf_hash="h2", ext_ref="Q2"), _order(superseded=True, crf_hash="h3"),
                _order(qc_result="FAIL", crf_hash="h4")]
    assert await c._qc_proof(D) == {"crf_hash": "h2", "report_url": "u1", "ext_ref": "Q2"}
    w.mp.setattr("services.shield_link.repository.get_repository", _down)
    assert await c._qc_proof(D) == {"ext_ref": "CHOICE-1"}


# ── the ship and the customs ────────────────────────────────────────────────

async def test_the_route_is_known_without_any_freight_quote(w):
    w.mp.setattr(c, "_pi_destination_port", AsyncMock(return_value="Hamburg, DE"))
    w.mp.setattr("services.shield_link.freight_compare.compare", AsyncMock(side_effect=DOWN))
    w.mp.setattr("shared.orchestration.freight_procurement.for_gate", AsyncMock(return_value={}))
    w.session.cost_sheet = NS(supplier_route=NS(port="Mundra"))
    assert await c.freight_offer(_deal()) == {"origin_port": "Mundra, IN", "destination_port": "Hamburg, DE"}
    w.mp.setattr("agents.negotiation_agent.repository.get_repository", _down)
    assert (await c.freight_offer(_deal()))["origin_port"] == "Chennai, IN"


async def test_freight_that_cannot_be_asked_is_reported(w):
    w.mp.setattr("services.shield_link.space.for_loaded_goods", AsyncMock(side_effect=DOWN))
    await c._qc_tranche_and_freight(_deal("QC_PASSED"), {})
    assert _stages(w) == ["QC_PASSED→BOOK_FREIGHT_GATE"]


async def test_a_loading_record_that_cannot_be_checked_is_reported(w):
    w.deal = _deal("QC_PASSED")
    w.mp.setattr(c, "_after_loading_check", AsyncMock(side_effect=DOWN))
    await c.on_loading_recorded(_ev())
    assert _stages(w) == ["LOADING_RECORDED→FREIGHT_GATE"]


async def test_a_failed_inspection_that_cannot_open_the_dispute_is_reported(w):
    w.deal = _deal("QC_FAILED")
    w.mp.setattr("services.deals.service.update_status", AsyncMock(side_effect=DOWN))
    await c.on_qc_failed(_ev(ext_ref="Q1", notes="wet"))
    assert _stages(w) == ["QC_FAILED→DISPUTE"] and w.notify.await_count == 0


@pytest.fixture
def shipped(w):
    w.deal = _deal("IN_TRANSIT")
    w.mp.setattr(c, "_issue_freight_documents", AsyncMock())
    w.mp.setattr("shared.orchestration.cost_overrun.check", AsyncMock())
    w.docs = AsyncMock(return_value=NS(documents=[NS(doc_id="D1", status="RENDERED", replaced_by=None), NS(doc_id="D0", status="RENDERED",
                                                  replaced_by="D1"), NS(doc_id="D2", status="FAILED", replaced_by=None)]))
    w.mp.setattr("services.docugen.service.list_deal_documents", w.docs)
    w.render = AsyncMock(return_value=["D9"])
    w.mp.setattr(c, "_generate_documents", w.render)
    w.plan = ["PSI"]
    w.mp.setattr("shared.orchestration.inspection_plan.plan_for", AsyncMock(side_effect=lambda _id: w.plan))
    return w


@pytest.mark.parametrize(("fails", "attached"), [(False, ["D1"]), (True, ["D9"])])
async def test_the_customs_papers_are_listed_or_made_again(shipped, fails, attached):
    shipped.docs.side_effect = DOWN if fails else None
    await c.on_freight_booked(_ev(ext_ref="B1"))
    req, = _gates(shipped)
    assert req.action == "FILE_CUSTOMS" and req.callback_payload["documents"] == attached
    assert ("buyer", "freight_booked") in _notices(shipped)


async def test_customs_wait_for_the_visit_before_shipment_but_the_buyer_is_told(shipped):
    shipped.plan = ["PSI", "PEO"]
    book = AsyncMock()
    shipped.mp.setattr("services.shield_link.service.book_qc", book)
    await c.on_freight_booked(_ev(ext_ref="B1"))
    shipped.gate.assert_not_awaited()
    assert book.await_args.args[0].inspection_type == "PEO" and ("buyer", "freight_booked") in _notices(shipped)
    shipped.orders = [_order(inspection_type="PEO", qc_result=None, status="BOOKED")]
    assert await c._peo_cleared(D, shipped.deal) is False and book.await_count == 1
    shipped.orders = [_order(inspection_type="PEO")]
    assert await c._peo_cleared(D, shipped.deal) is True


async def test_a_customs_approval_that_fails_is_reported_and_the_buyer_is_told(shipped):
    shipped.gate.side_effect = DOWN
    await c.on_freight_booked(_ev(ext_ref="B1"))
    assert _stages(shipped) == ["FREIGHT_BOOKED→FILE_CUSTOMS_GATE"] and ("buyer", "freight_booked") in _notices(shipped)


async def test_replaced_and_failed_papers_never_go_to_customs(shipped):
    await c._customs_gate(shipped.deal, reason="Inspection passed")
    req, = _gates(shipped)
    assert req.callback_payload["documents"] == ["D1"] and "(1 document(s))" in req.summary


@pytest.mark.parametrize(("payload", "notices"), [({"moved": True, "vessel": "Blue Star", "eta": "2027-03-10"}, [("buyer", "shipment_moved")]),
                                                  ({"vessel": "Blue Star"}, [])])
async def test_the_buyer_hears_when_the_ship_changes(w, payload, notices):
    await c.on_freight_booking_updated(_ev(**payload))
    assert _notices(w) == notices


@pytest.mark.parametrize(("handler", "payload"), [
    (c.on_freight_booking_updated, {"moved": True}), (c.on_transport_document_issued, {"number": "BL-1"}),
    (c.on_qc_phase_result, {"inspection_type": "PEO", "result": "PASS"}), (c.on_escrow_tranche_released, {"amount": 1}),
    (c.on_escrow_settled, {})])
async def test_a_deal_that_cannot_be_read_gets_no_notice_and_no_approval(w, handler, payload):
    w.mp.setattr("services.deals.service.get_deal", AsyncMock(side_effect=DOWN))
    await handler(_ev(**payload))
    assert w.notify.await_count == w.gate.await_count == 0 and w.events == []


async def test_a_visit_before_shipment_passed_early_does_not_file_customs_yet(w):
    w.deal = _deal("QC_PASSED")
    w.mp.setattr("shared.orchestration.qc_status.sync", AsyncMock())
    customs = AsyncMock()
    w.mp.setattr(c, "_customs_gate", customs)
    await c.on_qc_phase_result(_ev(inspection_type="PEO", result="PASS"))
    customs.assert_not_awaited()
    assert w.events == []


# ── paying the suppliers ────────────────────────────────────────────────────

async def test_each_supplier_is_paid_its_share_of_the_released_money(w):
    w.deal.supplier_legs = [_leg(1, 10.0, 1000.0), _leg(2, 30.0, 1000.0), _leg(3, 10.0, 1000.0)]
    w.payouts = [NS(payee_id="SUPPLIER-SUP-3", amount=4000.0, status="COMPLETED")]
    _ledger(w, available_for_payout=25000.0, released_total=29000.0, retained_until_acceptance=5000.0)
    assert await c._supplier_payout_gate(w.deal, "TEST", first=True) is True
    rows = {r.callback_payload["leg_id"]: r for r in _gates(w)}
    assert {k: r.financial_impact_usd for k, r in rows.items()} == {"L1": 5000.0, "L2": 15000.0, "L3": 5000.0}
    assert rows["L2"].callback_payload["payee_id"] == "SUPPLIER-SUP-2" and rows["L2"].callback_payload["total_owed"] == 50000.0
    assert [rows[k].callback_payload["kind"] for k in ("L1", "L3")] == ["supplier_payout", "supplier_balance"]
    assert "of $10,000.00 still owed" in rows["L1"].summary and "partial_payout_capped_by_escrow" in rows["L1"].risk_flags
    assert len({r.idempotency_key for r in rows.values()}) == 3


@pytest.mark.parametrize("approvals_down", [False, True])
async def test_a_supplier_already_waiting_or_paid_is_not_asked_again(w, approvals_down):
    w.deal.supplier_legs = [_leg(1), _leg(2)]
    w.payouts = [NS(payee_id="SUPPLIER-SUP-2", amount=10000.0, status="COMPLETED")]
    w.pending = [NS(action="RELEASE_SUPPLIER_PAYOUT", callback_payload={"leg_id": "L1"}), NS(action="ISSUE_PO", callback_payload={})]
    if approvals_down:
        w.mp.setattr("services.hitl_approval.service.list_approvals", AsyncMock(side_effect=DOWN))
    _ledger(w, available_for_payout=20000.0, released_total=30000.0)
    assert await c._supplier_payout_gate(w.deal, "TEST") is approvals_down
    assert [r.callback_payload["leg_id"] for r in _gates(w)] == (["L1"] if approvals_down else [])


async def test_cleared_goods_without_a_supplier_price_are_reported(w):
    w.session = None
    await c.on_customs_cleared(_ev(milestone="ARRIVED"))
    assert _stages(w) == ["CLEARED→PAYOUT_GATE"] and ("buyer", "cargo_cleared") in _notices(w)


@pytest.mark.parametrize(("paid", "asked"), [(25000.0, False), (20000.0, True)])
async def test_a_supplier_paid_in_full_gets_nothing_more(w, paid, asked):
    _ledger(w, payouts_total=paid, available_for_payout=9000.0, released_total=30000.0, supplier_owed=25000.0)
    w.mp.setattr("services.hitl_approval.service.list_approvals", AsyncMock(side_effect=DOWN))
    assert await c._supplier_payout_gate(w.deal, "TEST") is asked
    assert [r.financial_impact_usd for r in _gates(w)] == ([5000.0] if asked else [])


@pytest.mark.parametrize(("verified", "flagged"), [(True, False), (False, True), (None, True)])
async def test_the_first_payment_waits_for_a_person_until_the_bank_account_is_checked(w, verified, flagged):
    w.mp.setattr("services.trade_min.supplier_onboarding.verification_required", lambda: True)
    w.mp.setattr("services.trade_min.supplier_onboarding.bank_verified_for_deal", AsyncMock(return_value=verified))
    w.mp.setenv("AUTONOMY_MONEY_AUTO_APPROVE_BELOW_USD", "1000000")
    _ledger(w, available_for_payout=25000.0, released_total=30000.0, supplier_owed=25000.0)
    await c._supplier_payout_gate(w.deal, "TEST", first=True)
    req, = _gates(w)
    assert ("bank_not_verified" in req.risk_flags) is flagged and (req.autonomy_level == "L0") is flagged


async def test_a_part_payment_without_a_number_still_opens_the_balance(w, caplog):
    balance = AsyncMock()
    w.mp.setattr(c, "_supplier_payout_gate", balance)
    await c.on_payout_completed(_ev(amount=100.0, fully_paid=False))
    w.document.assert_not_awaited()  # no payout number: no remittance advice
    assert ("supplier", "payout_sent") in _notices(w) and balance.await_count == 1
    w.mp.setattr("services.deals.service.get_deal", AsyncMock(side_effect=DOWN))
    await c.on_payout_completed(_ev(fully_paid=False))
    assert balance.await_count == 1 and "balance gate failed" in caplog.text


# ── the acceptance window and the end ───────────────────────────────────────

@pytest.mark.parametrize("handler", [c.on_escrow_tranche_released, c.on_escrow_inspection_opened, c.on_escrow_settled])
async def test_an_escrow_event_without_a_deal_does_nothing(w, handler):
    await handler(_ev(None, amount=100.0, trigger="ACCEPTED", inspection_window_opened=True))
    assert w.notify.await_count == w.gate.await_count == w.document.await_count == 0 and w.events == []


@pytest.mark.parametrize("has_escrow", [True, False])
async def test_the_window_is_announced_only_with_an_escrow(w, has_escrow):
    w.deal = _deal("IN_TRANSIT")
    w.hold = _hold(("CLEARED", "RELEASED"), ("ACCEPTED", "PENDING")) if has_escrow else None
    await c.on_escrow_tranche_released(_ev(inspection_window_opened=True, inspection_deadline="2027-03-10"))
    await c.on_escrow_inspection_opened(_ev(final_amount=300.0, deadline="2027-03-10"))
    assert _notices(w) == [("buyer", "inspection_window_open")] * (2 if has_escrow else 0)
    assert all(x.args[3]["final_amount"] == 300.0 for x in w.notify.await_args_list)


@pytest.mark.parametrize("finding", [None, NS(code="seal_mismatch", message="other seal on the bill", model_dump=lambda: {})])
async def test_a_seal_on_the_bill_is_compared(w, finding):
    w.mp.setattr(compliance, "check_seal", AsyncMock(return_value=finding))
    await c.on_freight_milestone(_ev(milestone="LOADED", seal_numbers=["S1"]))
    assert _stages(w) == (["FREIGHT_MILESTONE→SEAL_MISMATCH"] if finding else [])


@pytest.mark.parametrize("case", ["switched off", "store down"])
async def test_the_start_sweep_opens_nothing_it_should_not(w, case):
    started = AsyncMock()
    w.mp.setattr(c, "on_negotiation_started", started)
    listing = AsyncMock(return_value=[_deal("NEGOTIATING")], side_effect=DOWN if case == "store down" else None)
    w.mp.setattr("services.deals.repository.get_repository", lambda: NS(list_active=listing))
    if case == "switched off":
        w.mp.setenv("EVENT_CONTINUATION_ENABLED", "false")
    await c.resume_parked_negotiations()
    started.assert_not_awaited()
    assert listing.await_count == (0 if case == "switched off" else 1)


async def test_one_of_several_suppliers_with_an_unchecked_account_waits_for_a_person(w):
    w.mp.setattr("services.trade_min.supplier_onboarding.verification_required", lambda: True)
    w.mp.setattr("services.trade_min.supplier_onboarding.bank_verified_for", AsyncMock(side_effect=lambda leg: leg.leg_id == "L1"))
    w.mp.setenv("AUTONOMY_MONEY_AUTO_APPROVE_BELOW_USD", "1000000")
    w.deal.supplier_legs = [_leg(1), _leg(2)]
    _ledger(w, available_for_payout=20000.0, released_total=30000.0)
    await c._supplier_payout_gate(w.deal, "TEST", first=True)
    rows = {r.callback_payload["leg_id"]: r for r in _gates(w)}
    assert "bank_not_verified" not in rows["L1"].risk_flags and rows["L1"].autonomy_level == "L2"
    assert "bank_not_verified" in rows["L2"].risk_flags and rows["L2"].autonomy_level == "L0"


async def test_a_bank_check_that_cannot_be_read_counts_as_not_made(w):
    w.mp.setattr("services.trade_min.supplier_onboarding.verification_required", lambda: True)
    w.mp.setattr("services.trade_min.supplier_onboarding.bank_verified_for_deal", AsyncMock(side_effect=DOWN))
    w.mp.setenv("AUTONOMY_MONEY_AUTO_APPROVE_BELOW_USD", "1000000")
    _ledger(w, available_for_payout=25000.0, released_total=30000.0, supplier_owed=25000.0)
    await c._supplier_payout_gate(w.deal, "TEST", first=True)
    req, = _gates(w)
    assert "bank_not_verified" in req.risk_flags and req.autonomy_level == "L0"


async def test_the_bank_check_finds_one_of_several_suppliers_by_its_company_name(monkeypatch):
    from services.trade_min import supplier_onboarding
    find = AsyncMock(return_value=NS(bank_verified_at="2027-01-01"))
    monkeypatch.setattr("services.trade_min.product_facts.find_record", find)
    assert await supplier_onboarding.bank_verified_for(_leg(1)) is True and find.await_args.kwargs["name"] == "Mill 1"
