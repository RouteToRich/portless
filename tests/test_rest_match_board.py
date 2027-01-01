"""Match board: how a pair is scored, which gate opens next, what a buyer's reply changes."""
from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

import agents.negotiation_agent.repository  # noqa: F401
import services.deals.service  # noqa: F401
import services.hitl_approval.service  # noqa: F401
from services.deals.repository import InMemoryFallbackRepository
from services.deals.schemas import BuyerCandidate, BuyerRequirement, DealRecord, DealStatus, IndicativeOffer, SupplierOffer
from shared import pricebook
from shared.catalogue import ProductLine
from shared.orchestration import matchmaking as mm

NOW = datetime.now(UTC)
ID = "DEAL-R1"


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    monkeypatch.setenv("MATCHMAKING_ENABLED", "true")
    monkeypatch.setenv("DEAL_COMPOSITION_ENABLED", "false")
    monkeypatch.setenv("PRICEBOOK_MONGO", "false")
    monkeypatch.setenv("OUTCOMES_MONGO", "false")
    for name in ("LANDED_FREIGHT_USD_PER_MT", "LANDED_FREIGHT_USD_PER_MT_ES", "MATCH_MIN_PROBABILITY", "MATCH_OFFER_VALIDITY_DAYS",
                 "MATCH_TARGET_MARGIN_PCT", "PRICE_DISCOVERY_ALL_BUYERS", "KEY_BUYER_MIN_SIGNED", "KEY_BUYER_MARGIN_DISCOUNT_PTS"):
        monkeypatch.delenv(name, raising=False)
    from shared.orchestration import outcomes
    pricebook.reset_for_tests()
    outcomes.reset_for_tests()
    monkeypatch.setattr(pricebook, "public_priors", AsyncMock(return_value={"buyer": 900.0, "supplier": 700.0, "source": "comtrade"}))
    monkeypatch.setattr(mm, "_refusal_flag", AsyncMock(return_value=[]))
    yield
    pricebook.reset_for_tests()
    outcomes.reset_for_tests()


@pytest.fixture
def repo(monkeypatch):
    repo = InMemoryFallbackRepository()
    monkeypatch.setattr("services.deals.repository._repository", repo)
    return repo


@pytest.fixture
def gates(monkeypatch):
    created = []

    async def _create(req):
        created.append(req)
        return SimpleNamespace(approval_id=f"APPR-{len(created)}")

    monkeypatch.setattr("services.hitl_approval.service.create_approval", _create)
    return created


def _cand(cid, status="interested", **kw):
    return BuyerCandidate(**(dict(candidate_id=cid, legal_name=f"Buyer {cid}", country="ES", email=f"buy@{cid}.invalid",
                                  status=status) | kw))


def _offer(sid, fob=650.0, **kw):
    base = dict(offer_id=f"OFR-{sid}", supplier_id=sid, company_name=f"Supplier {sid}", email=f"sales@{sid}.invalid",
                fob_price_usd_per_mt=fob, gst_verified=True, iec_active=True, received_at=NOW, origin_deal_id=ID)
    return SupplierOffer(**(base | kw))


def _deal(cands=(), offers=(), **kw):
    base = dict(deal_id=ID, operator_id="op", org_id="portless", hs_code="290543", market="ES", status=DealStatus.MATCHING,
                created_at=NOW, updated_at=NOW, quantity_mt=25.0, buyer_candidates=list(cands), supplier_offers=list(offers))
    return DealRecord(**(base | kw))


def _price(target=950.0, **kw):
    return BuyerRequirement(**(dict(target_price_usd_per_mt=target, target_price_basis="stated", quantity_mt=25) | kw))


def _est(side, median=None, sigma=None):
    return pricebook.PriceEstimate(hs_code="290543", side=side, median=median, sigma=sigma)


def _score(need=None, offer=None, deal=None, *, buyer=900.0, supplier=700.0, cand=None, **kw):
    return mm.score_pair(deal or _deal(), cand or _cand("a", requirement=need), offer or _offer("s1"),
                         buyer_est=_est("buyer", buyer, 60.0), supplier_est=_est("supplier", supplier, 50.0), **kw)


# ------------------------------------------------------------------ settings


@pytest.mark.parametrize("name,call,default", [
    ("MATCH_MIN_PROBABILITY", mm.min_probability, 0.45),
    ("MATCH_OFFER_VALIDITY_DAYS", mm.offer_validity_days, 30),
    ("MATCH_TARGET_MARGIN_PCT", mm.target_margin_pct, 12.0),
    ("KEY_BUYER_MIN_SIGNED", lambda: mm.buyer_tier({"signed": 2}), "key"),
    ("KEY_BUYER_MARGIN_DISCOUNT_PTS", lambda: mm.key_buyer_discount({"signed": 2}), 1.0),
])
def test_a_setting_that_is_no_number_uses_the_default(monkeypatch, name, call, default):
    monkeypatch.setenv(name, "high")
    assert call() == default


def test_the_region_gives_the_transit_time_without_a_country_profile(monkeypatch):
    monkeypatch.setattr("shared.country_profiles.transit_days", lambda market: 1 / 0)
    assert mm._region_transit("ES") == 25 and mm._region_transit("AE") == 10


# ------------------------------------------------------------------ scoring


def test_a_supplier_that_failed_its_check_is_no_match():
    pair = _score(_price(), _offer("s1", verification_failed=True))
    assert not pair.feasible and pair.probability == 0.0 and pair.next_step.startswith("Not a match — supplier failed GST / IEC")


def test_different_grades_that_do_not_conflict_are_to_be_confirmed():
    assert mm.grade_fit("99.7 pure", "bulk drums") == (0.6, None, "confirm the grade matches")
    assert "confirm the grade matches" in _score(_price(grade="99.7 pure"), _offer("s1", grade="bulk drums")).missing


def test_a_matching_specification_raises_the_fit_and_a_conflict_blocks(monkeypatch):
    line = ProductLine(product_id="p1", hs_code="290543", name="glycerine",
                       attributes=[{"key": "variety", "label": "Variety", "values": ["red", "white"], "hard": True}])
    monkeypatch.setattr("shared.catalogue.line_for", lambda hs: line)
    same = _score(_price(spec={"variety": "red"}), _offer("s1", spec={"variety": "red"}))
    other = _score(_price(spec={"variety": "red"}), _offer("s1", spec={"variety": "white"}))
    assert same.spec_fit == 0.9 and same.feasible
    assert not other.feasible and "specification mismatch — Variety" in other.blockers[0]
    monkeypatch.setattr("shared.catalogue.line_for", lambda hs: 1 / 0)
    unknown = _score(_price(spec={"variety": "red"}), _offer("s1", spec={"variety": "white"}))
    assert unknown.feasible and unknown.spec_fit == 0.85  # no template: neither a match nor a conflict


@pytest.mark.parametrize("has,fit,missing", [
    (["iso 22000"], 0.7, "supplier to confirm HALAL"),
    (["ISO 22000", "halal"], 1.0, None),
    ([], 1.0, "supplier certificates (HALAL, ISO 22000)"),
])
def test_certificates_the_buyer_needs(has, fit, missing):
    pair = _score(_price(grade="refined", certifications=["Halal", "ISO 22000"]), _offer("s1", grade="refined", certifications=has))
    assert pair.spec_fit == fit
    assert [m for m in pair.missing if "certif" in m or "confirm" in m] == ([missing] if missing else [])


@pytest.mark.parametrize("lead,fit", [(10, 1.0), (30, 0.5), (90, 0.2)])
def test_lead_time_and_transit_against_the_buyers_window(monkeypatch, lead, fit):
    monkeypatch.setattr(mm, "_region_transit", lambda market: 20)
    pair = _score(_price(delivery_by_days=45), _offer("s1", lead_time_days=lead))
    assert pair.timing_fit == fit and any(m.startswith("timing:") for m in pair.missing) is (fit < 1.0)


def test_an_unknown_lead_time_is_asked():
    assert "supplier lead time" in _score(_price(delivery_by_days=45), _offer("s1")).missing


def test_without_a_quote_the_usual_market_price_gives_an_estimate():
    pair = _score(_price(), _offer("s1", fob=None))
    assert (pair.supplier_price.value, pair.supplier_price.basis) == (700.0, "estimate") and not pair.firm
    assert "supplier price" in pair.missing and pair.next_step == "Waiting for this supplier's quote"


def test_without_any_price_the_pair_waits_for_prices():
    pair = _score(None, _offer("s1", fob=None), buyer=None, supplier=None)
    assert pair.landed is None and pair.p_margin is None and not pair.feasible
    assert pair.next_step == "Waiting for supplier price and buyer target price"


def test_a_letter_of_intent_raises_the_chance():
    plain, letter = _score(_price(840.0)), _score(_price(840.0, commitment="loi"))
    assert 0 < plain.probability < letter.probability == round(min(0.95, plain.probability * 1.15), 4)


@pytest.mark.parametrize("several_suppliers", [True, False])
def test_a_supplier_too_small_for_the_order_is_kept_only_when_others_can_add_the_rest(monkeypatch, several_suppliers):
    monkeypatch.setenv("DEAL_COMPOSITION_ENABLED", str(several_suppliers).lower())
    pair = _score(_price(quantity_mt=100, delivery_by_days=60), _offer("s1", capacity_mt_per_month=30))
    assert pair.feasible is several_suppliers
    assert pair.partial_supply_mt == (60.0 if several_suppliers else None)
    text = " ".join(pair.missing if several_suppliers else pair.blockers)
    assert ("can deliver ~60 of 100 MT" if several_suppliers else "cannot deliver 100 MT in 60 days") in text


def test_track_records_move_the_chance():
    base = _score(_price())
    learned = {"track_records": {"buyer:a": {"factor": 0.5, "signed": 0}, "supplier:s1": {"factor": 0.8}}}
    pair = _score(_price(), learned=learned)
    assert pair.engagement == round(base.engagement * 0.5, 3) and pair.reliability == 0.8
    assert pair.probability < base.probability


# ------------------------------------------------------------------ board inputs


async def test_lane_costs_unavailable_fall_back_to_the_region(monkeypatch):
    monkeypatch.setattr("services.trade_min.freight_lanes.freight_per_mt", AsyncMock(side_effect=OSError("down")))
    assert await mm._costs(_deal()) == (None, None, 0.0)


@pytest.mark.parametrize("confirmed,pct", [(True, 3.5), (False, 0.0)])
async def test_only_a_confirmed_incentive_counts(monkeypatch, confirmed, pct):
    monkeypatch.setattr("services.trade_min.freight_lanes.freight_per_mt", AsyncMock(return_value=(88.0, "staff_quote")))
    monkeypatch.setattr("services.trade_min.incentives.entry_for", AsyncMock(return_value=SimpleNamespace(
        eligible_confirmed=confirmed, rodtep_pct=2.0, rosctl_pct=None, drawback_pct=1.5)))
    assert await mm._costs(_deal()) == (88.0, "staff_quote", pct)


async def test_own_offers_stay_when_other_prospects_cannot_be_read(monkeypatch):
    monkeypatch.setattr(mm, "_live_deals", AsyncMock(side_effect=OSError("down")))
    newer, older = _offer("s1", 640.0), _offer("s1", 600.0, received_at=NOW - timedelta(days=3))
    assert [o.fob_price_usd_per_mt for o in await mm.offers_for(_deal(offers=[newer, older]))] == [640.0]


def test_the_range_starts_at_our_minimum_when_the_buyer_named_its_price():
    pair = _score(_price(2000.0))
    low, high = mm.indicative_range(pair)
    assert low == round(pair.landed.min_offer_usd_per_mt / 5) * 5 and low < high < 1000


# ------------------------------------------------------------------ indicative offer


@pytest.mark.parametrize("case", ["no landed cost", "no address", "not on the deal"])
async def test_no_offer_is_proposed_that_could_not_be_sent(gates, case):
    cand = _cand("a", email=None if case == "no address" else "buy@a.invalid")
    pair = _score(cand=cand)
    if case == "no landed cost":
        pair = pair.model_copy(update={"landed": None})
    deal = _deal([] if case == "not on the deal" else [cand], [_offer("s1")])
    assert await mm.propose_indicative_offer(deal, pair) is None and gates == []


async def test_an_offer_that_was_only_logged_is_not_recorded_as_sent(repo, monkeypatch):
    await repo.save(_deal([_cand("a")], [_offer("s1")]))
    monkeypatch.setattr("services.email_gateway.sender.send_email", AsyncMock(return_value=SimpleNamespace(outcome="logged")))
    history = AsyncMock()
    monkeypatch.setattr("agents.negotiation_agent.email_history.record_deal_email", history)
    out = await mm.send_indicative_offer(ID, {"candidate_id": "a", "offer_id": "OFR-s1", "to_address": "buy@a.invalid", "subject": "S",
                                              "body": "B", "price_low_usd_per_mt": 900, "price_high_usd_per_mt": 930})
    cand = (await repo.get(ID)).buyer_candidates[0]
    assert out == {"delivered": False, "candidate_id": "a"}
    assert cand.indicative_offer is None and cand.send_error and history.await_args.kwargs["delivered"] is False
    assert await pricebook.observations("290543", "buyer") == []


# ------------------------------------------------------------------ confirming a match


@pytest.fixture
def service(monkeypatch):
    names = ("update_party", "set_supplier_party", "record_match_result", "update_financials", "update_status")
    box = SimpleNamespace(**{n: AsyncMock() for n in names})
    for n in names:
        monkeypatch.setattr(f"services.deals.service.{n}", getattr(box, n))
    monkeypatch.setattr("services.hitl_approval.service.list_approvals", AsyncMock(return_value=[]))
    monkeypatch.setattr("services.hitl_approval.service.withdraw_pending", AsyncMock(return_value=[]))
    return box


async def test_a_match_is_refused_when_the_pair_is_gone_or_the_deal_moved_on(repo, service):
    await repo.save(_deal([_cand("a")], [_offer("s1")]))
    with pytest.raises(ValueError, match="no longer on deal"):
        await mm.confirm_match(ID, {"candidate_id": "a", "offer_id": "OFR-gone"})
    with pytest.raises(ValueError, match="no longer on deal"):
        await mm.confirm_match(ID, {"candidate_id": "gone", "offer_id": "OFR-s1"})
    await repo.save(_deal([_cand("a")], [_offer("s1")], status=DealStatus.NEGOTIATING))
    assert "not MATCHING" in (await mm.confirm_match(ID, {"candidate_id": "a", "offer_id": "OFR-s1"}))["skipped"]
    assert service.update_status.await_count == 0


async def test_an_offer_from_another_prospect_moves_onto_the_deal(repo, service):
    await repo.save(_deal(offers=[_offer("s9", 640.0, origin_deal_id="DEAL-OTHER")], deal_id="DEAL-OTHER"))
    await repo.save(_deal([_cand("a", requirement=_price())]))
    assert (await mm.confirm_match(ID, {"candidate_id": "a", "offer_id": "OFR-s9"}))["matched"]
    deal = await repo.get(ID)
    assert [o.supplier_id for o in deal.supplier_offers] == ["s9"] and deal.selected_pair["offer_id"] == "OFR-s9"
    assert service.update_financials.await_args.args[1].buyer_target_price_usd == 950.0


async def test_a_match_without_any_buyer_price_sets_none(repo, service, monkeypatch):
    """The board no longer scores the pair (the buyer was marked silent meanwhile) and no price is known."""
    await repo.save(_deal([_cand("a", status="no_reply")], [_offer("s1")]))
    assert (await mm.confirm_match(ID, {"candidate_id": "a", "offer_id": "OFR-s1"}))["matched"]
    assert service.update_financials.await_count == 0
    assert "score" not in (await repo.get(ID)).selected_pair
    assert service.record_match_result.await_args.kwargs["composite_score"] == 0.0


# ------------------------------------------------------------------ the next gate


async def test_matching_switched_off_does_nothing(monkeypatch):
    monkeypatch.setenv("MATCHMAKING_ENABLED", "off")
    assert await mm.evaluate(ID) == {"enabled": False}


@pytest.mark.parametrize("all_buyers,actions", [("true", ["CONFIRM_MATCH", "SEND_INDICATIVE_OFFER"]), ("false", ["CONFIRM_MATCH"])])
async def test_the_best_pair_is_proposed_with_the_next_buyer_named(repo, gates, monkeypatch, all_buyers, actions):
    monkeypatch.setenv("PRICE_DISCOVERY_ALL_BUYERS", all_buyers)
    await repo.save(_deal([_cand("a", requirement=_price(980.0)), _cand("b", requirement=_price(960.0)), _cand("c")], [_offer("s1")]))
    out = await mm.evaluate(ID)
    assert [g["action"] for g in out["gates"]] == actions == [g.action for g in gates]
    assert out["gates"][0]["candidate_id"] == "a" and out["runner_up"]["candidate_id"] == "b"
    assert out["runner_up"]["expected_value_usd"] > 0


async def test_who_gets_no_indicative_offer(repo, gates):
    sent = IndicativeOffer(offer_id="OFR-s1", price_low_usd_per_mt=900, price_high_usd_per_mt=930, sent_at=NOW)
    await repo.save(_deal([_cand("open", indicative_offer=sent), _cand("cold", status="contacted"), _cand("nomail", email=None)],
                          [_offer("s1"), _offer("s2", 660.0)]))
    out = await mm.evaluate(ID)
    assert out["gates"] == [] and gates == []  # one waits for an answer, one never showed interest, one has no address


# ------------------------------------------------------------------ buyer replies


@pytest.fixture
def reply(repo, monkeypatch):
    """Send a buyer's reply with these extracted facts; the next evaluation is watched."""
    watch = SimpleNamespace(evaluate=AsyncMock(return_value={"gates": []}), capture=AsyncMock(), advance=AsyncMock(return_value={"next": "b"}))
    monkeypatch.setattr(mm, "evaluate", watch.evaluate)
    monkeypatch.setattr("shared.orchestration.firm_offers.capture_from_reply", watch.capture)
    monkeypatch.setattr("shared.orchestration.outreach.advance", watch.advance)

    async def _send(cand, body, verdict, **facts):
        deal = _deal([cand], [_offer("s1")])
        await repo.save(deal)
        monkeypatch.setattr("shared.orchestration.extraction.extract_buyer", AsyncMock(return_value=dict(facts)))
        out = await mm.handle_buyer_reply(deal, cand, "maria@a.invalid", body, verdict)
        return out, (await repo.get(ID)).buyer_candidates[0]

    _send.watch = watch
    return _send


def _open_offer():
    return IndicativeOffer(offer_id="OFR-s1", price_low_usd_per_mt=900, price_high_usd_per_mt=930, incoterm="FOB", sent_at=NOW)


async def test_a_refused_price_range_ends_the_talk_with_this_buyer(reply):
    out, cand = await reply(_cand("a", indicative_offer=_open_offer()), "No thank you.", "declined")
    assert cand.indicative_offer.response == "declined" and cand.status == "declined"
    assert out["next"] == "b" and reply.watch.evaluate.await_count == 0


async def test_a_range_answered_with_a_question_stays_open(reply):
    _, cand = await reply(_cand("a", indicative_offer=_open_offer()), "Which packing do you use?", "unclear")
    assert cand.indicative_offer.response is None and cand.status == "interested" and reply.watch.evaluate.await_count == 1


async def test_a_price_named_first_is_stated_and_becomes_a_firm_offer(reply):
    out, cand = await reply(_cand("a", status="contacted", validation_status="verified"), "We pay USD 940.", "unclear",
                            target_price_usd_per_mt=940.0, quantity_mt=50.0, delivery_by_days=30)
    assert cand.requirement.target_price_basis == "stated" and cand.status == out["status"] == "interested"
    base = reply.watch.capture.await_args.kwargs["base"]
    assert (base["price_usd_per_mt"], base["quantity_mt"], base["verified"], base["incoterm"]) == (940.0, 50.0, True, "CIF")
    assert base["date_by"] > NOW + timedelta(days=29)
    row, = await pricebook.observations("290543", "buyer")
    assert (row.kind, row.price_usd_per_mt) == ("buyer_target", 940.0)


async def test_a_selected_buyer_stays_selected(reply):
    _, cand = await reply(_cand("a", status="selected"), "We need 40 MT.", "interested", quantity_mt=40.0)
    assert cand.status == "selected" and cand.requirement.quantity_mt == 40.0


@pytest.mark.parametrize("body,facts,confirmed", [
    ("Yes, correct.", {}, True),
    ("3 x 20' please", {"quantity_mt": 60.0, "quantity_confirm": "3 x 20' = 60 MT, correct?"}, False),
    ("Thank you, we come back to you.", {}, False),
])
async def test_a_converted_quantity_is_confirmed_by_the_buyer(reply, body, facts, confirmed):
    need = BuyerRequirement(quantity_mt=40.0, quantity_confirm="2 x 20' = 40 MT, correct?")
    _, cand = await reply(_cand("a", requirement=need), body, "interested", **facts)
    assert cand.requirement.quantity_confirmed is confirmed
    assert cand.requirement.quantity_mt == facts.get("quantity_mt", 40.0)


async def test_specifications_named_in_a_reply_are_added_to_the_known_ones(reply, monkeypatch):
    line = ProductLine(product_id="p1", hs_code="290543", name="glycerine", attributes=[{"key": "variety", "values": ["red", "white"]}])
    monkeypatch.setattr("shared.catalogue.line_for", lambda hs: line)
    _, cand = await reply(_cand("a", requirement=BuyerRequirement(spec={"packing": "25 kg"})), "We want the white one.", "interested")
    assert cand.requirement.spec == {"packing": "25 kg", "variety": "white"}


async def test_a_reply_is_kept_when_every_helper_around_it_fails(reply, monkeypatch, caplog):
    def _boom(*args, **kwargs):
        raise RuntimeError("down")

    monkeypatch.setattr("agents.negotiation_agent.guards._new_reply_text", _boom)
    monkeypatch.setattr("shared.catalogue.container_for", _boom)
    monkeypatch.setattr("shared.product_spec.read_attributes", _boom)
    monkeypatch.setattr("services.trade_min.product_facts.record_buyer_requirement", _boom)
    reply.watch.capture.side_effect = RuntimeError("down")
    out, cand = await reply(_cand("a"), "We pay USD 940 for 50 MT.", "interested", target_price_usd_per_mt=940.0, quantity_mt=50.0)
    assert cand.requirement.target_price_usd_per_mt == 940.0 and cand.reply_address == "maria@a.invalid"
    assert out["evaluation"] == {"gates": []} and "firm offer not captured" in caplog.text
