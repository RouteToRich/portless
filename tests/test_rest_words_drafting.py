"""What a negotiation e-mail may say, what the writer is told first, and who it may go to."""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from agents.negotiation_agent import briefing, email_safety, graph
from agents.negotiation_agent.pricing import buyer_band
from agents.negotiation_agent.schemas import CostEnvelope, NegotiationPolicy, NegotiationSession
from shared.orchestration import trade_costs

NOW = datetime(2026, 11, 7, tzinfo=timezone.utc)


def _session(**kw) -> NegotiationSession:
    return NegotiationSession(**{
        "negotiation_id": "N", "deal_id": "D", "trade_match_id": "TM", "buyer_id": "B", "seller_id": "S1", "product_code": "100630",
        "buyer_country_code": "DE", "buyer_target_price": 980.0, "supplier_quote_price": 760.0, "policy": NegotiationPolicy(),
        "cost_envelope": CostEnvelope(travel_cost=12, qc_cost=4, doc_cost=3), "quantity_mt": 20.0, "logistics_cost_usd": 70.0,
        "round_no": 0, "current_bid": 980.0, "current_ask": 760.0, "created_at": NOW, "updated_at": NOW,
        "buyer_email": "anna@handel.invalid", "seller_email": "ravi@mill.invalid", **kw})


def _state(session, **kw) -> dict:
    return {"session": session, "logistics_cost": session.logistics_cost_usd or 0.0, "party": "init", "inbound_message": None,
            "buyer_history": "", "supplier_history": "", "usd_inr_rate": 88.0, "current_bid": session.current_bid,
            "current_ask": session.current_ask, **kw}


@pytest.fixture
def model(monkeypatch):
    """The model answers from a list (the last answer repeats); what it was asked is kept."""
    asked: list[dict] = []
    answers: list = []

    async def chat(_system, payload, caller):
        asked.append({"caller": caller, **payload})
        answer = answers.pop(0) if len(answers) > 1 else answers[0]
        if isinstance(answer, Exception):
            raise answer
        return answer if isinstance(answer, str) else json.dumps(answer)
    monkeypatch.setattr(graph, "_chat", chat)
    monkeypatch.setattr(briefing, "_load_deal", AsyncMock(return_value=None))
    monkeypatch.setattr(graph, "_knowledge_context", AsyncMock(return_value=""))

    def set_answers(*given):
        answers[:] = given
        return asked
    return set_answers


# ---------------------------------------------------------------------------
# Small rules of the writer
# ---------------------------------------------------------------------------

def test_an_empty_draft_stays_empty():
    assert graph.clean_outbound(None) == graph.clean_outbound("") == ""


@pytest.mark.parametrize("said, price, flags", [
    ("about a thousand", "recommended", []), (None, "recommended", []), (5000, "recommended", ["price_out_of_band"]),
])
def test_a_price_the_model_did_not_give_right_becomes_ours(said, price, flags):
    band = buyer_band(buyer_offer=850.0, supplier_price=760.0, costs=89.0, floor_pct=8.0, target_pct=12.0,
                      last_offer_to_buyer=None, round_no=0, max_rounds=5)
    assert graph._settle_price({"counter_price_usd": said}, band, "buyer") == (getattr(band, price), flags)


@pytest.mark.parametrize("raw, expected", [
    ("no answer", {"f": 1}), ('{"a": 1, "b": }', {"f": 1}), ('ok: {"body": "line 1\nline 2\tx"} done', {"body": "line 1\nline 2\tx"}),
])
def test_an_answer_that_is_not_clean_json(raw, expected):
    assert graph._parse_llm_json(raw, {"f": 1}) == expected


def test_before_any_offer_the_target_and_the_quote_count():
    state = _state(_session(), current_bid=None, current_ask=None)
    assert (graph._current_bid(state), graph._current_ask(state)) == (980.0, 760.0)


async def test_the_model_is_asked_through_the_gateway(monkeypatch):
    client = SimpleNamespace(chat=AsyncMock(return_value=SimpleNamespace(content="hello")))
    monkeypatch.setattr(graph, "get_llm_client", lambda: client)
    assert await graph._chat("rules", {"when": NOW}, "me") == "hello"
    said = client.chat.await_args.kwargs
    assert said["caller"] == "me" and [m["role"] for m in said["messages"]] == ["system", "user"]
    assert "2026-11-07" in said["messages"][1]["content"]


async def test_two_unreadable_answers_give_the_template_and_say_so(model):
    asked = model("blah")
    got = await graph._chat_json("s", {}, "c", {"text": "template", "reasoning": "fallback"})
    assert got == {"text": "template", "reasoning": "fallback", "_degraded": True} and len(asked) == 2
    model(RuntimeError("quota"))
    assert (await graph._chat_json("s", {}, "c", {"text": "t"}))["reasoning"] == "LLM gateway error: quota"


@pytest.mark.parametrize("answer, intent, price, agencies", [
    ({"intent": "accept", "mentioned_price_usd": "abc", "mentioned_qc_providers": ["SGS", "sgs", "Nobody Labs"]}, "ACCEPT", None, ["sgs"]),
    ({"intent": "maybe", "mentioned_price_usd": "910.5", "mentioned_qc_provider": "qima"}, "OTHER", 910.5, ["qima"]),
    ({"intent": "REJECT"}, "REJECT", None, []),
])
async def test_what_a_reply_means(model, answer, intent, price, agencies):
    model(answer)
    got = await graph.classify_inbound_intent("buyer", "text", 980.0)
    assert (got["intent"], got["mentioned_price_usd"], got["mentioned_qc_providers"]) == (intent, price, agencies)


async def test_memory_is_asked_only_about_this_company(monkeypatch):
    context = AsyncMock(return_value="they pay on time")
    monkeypatch.setattr("shared.orchestration.memory.context_for", context)
    deal = SimpleNamespace(market="DE", parties=[SimpleNamespace(role="buyer", legal_name="Handel GmbH", email="anna@handel.invalid")])
    monkeypatch.setattr("services.deals.service.get_deal", AsyncMock(return_value=deal))
    assert await graph._knowledge_context(_session(), "buyer") == "they pay on time"
    asked = context.await_args.kwargs
    assert asked["market"] == "DE" and asked["counterparties"] == ["Handel GmbH", "B"]
    mail = {"metadata": {"kind": "email", "party": "buyer", "counterparty_address": "other@firm.invalid"}}
    assert asked["accept"](mail) is False

    monkeypatch.setattr("services.deals.service.get_deal", AsyncMock(side_effect=RuntimeError("gone")))
    await graph._knowledge_context(_session(), "buyer")
    assert context.await_args.kwargs["market"] is None and context.await_args.kwargs["counterparties"] == [None, "B"]
    context.side_effect = RuntimeError("memory down")
    assert await graph._knowledge_context(_session(), "buyer") == ""


def test_the_chosen_escrow_company_is_named():
    assert graph._escrow_display("escrow_com") == "Escrow.com"
    assert graph._escrow_display(None).startswith("NOT_YET_SELECTED (default ")


# ---------------------------------------------------------------------------
# The steps of one round
# ---------------------------------------------------------------------------

async def test_the_first_mail_always_waits_for_a_person(model, monkeypatch):
    monkeypatch.setattr(graph.settings, "hitl_on_first_outbound", True)
    monkeypatch.setattr(graph.settings, "hitl_margin_warning_pct", 0.0)
    session = _session(supplier_quote_price=600.0, current_ask=600.0)
    model({"action_routing": "HITL_APPROVAL", "current_estimated_margin_pct": 20, "margin_at_current": 20, "hitl_required": False,
           "reasoning": "go", "trade_match_id": "TM"})
    out = await graph.orchestrator_node(_state(session, is_first_round=True))
    assert out["hitl_required"] is True and out["reasoning"] == "First outbound — draft gated for HITL. go"
    assert out["routing"] == "CALL_BUYER_AGENT"  # somebody is always written to
    out = await graph.orchestrator_node(_state(session, is_first_round=False))
    assert out["hitl_required"] is False and out["reasoning"] == "go"


def _sheet(**kw) -> dict:
    return trade_costs.build(quantity_mt=20.0, market="DE", freight_usd_per_mt=70.0, qc_usd_per_mt=4.0,
                             freight_is_quote=False, qc_is_quote=False, supplier_address="Thanjavur 613001", **kw).model_dump(mode="json")


INVENTED = ("Hello,\n\nOur price is USD 1,000 per MT. This price meets your target. It meets the current market. "
            "It sits above our floor price.\n\nPlease name your port.")


async def test_what_the_model_made_up_is_taken_out_of_the_buyers_mail(model):
    session = _session(buyer_target_price=850.0, current_bid=850.0, cost_sheet=_sheet())
    asked = model({"counter_price_usd": None, "outbound_message": INVENTED, "reasoning": "r"})
    out = await graph.buyer_agent_node(_state(session, routing="CALL_BOTH_AGENTS", reasoning="asked the mill",
                                              market_check={"verdict": "avoid"}))
    assert {"market_check_avoid", "price_without_basis", "false_target_claim", "unverified_market_claim",
            "internal_terms"} <= set(out["buyer_draft_flags"])
    mail = out["buyer_outbound_message"]
    assert "USD 1,000" in mail and "Please name your port." in mail
    assert not [w for w in ("your target", "market", "floor") if w in mail.split("port.")[0]]
    assert out["reasoning"].startswith("[supplier] asked the mill | [buyer] [price:")
    fixed, pct = trade_costs._nums(session.cost_sheet)  # the floor carries every cost of the sheet
    assert asked[0]["floor_price"] == pytest.approx((760.0 + fixed) / (1 - (session.policy.margin_floor_pct + pct) / 100), abs=0.01)


async def test_a_removed_sentence_does_not_explain_the_price(model):
    model({"counter_price_usd": None, "outbound_message": "Our price is USD 1,000 per MT. It reflects the current market.", "reasoning": "r"})
    out = await graph.buyer_agent_node(_state(_session(buyer_target_price=850.0, current_bid=850.0), routing="CALL_BUYER_AGENT"))
    assert {"unverified_market_claim", "price_without_basis"} <= set(out["buyer_draft_flags"])


async def test_a_buyer_mail_with_nothing_wrong_has_no_warning(model):
    model({"counter_price_usd": None, "outbound_message": "Our price includes freight: USD 1,000 per MT.", "reasoning": "r"})
    out = await graph.buyer_agent_node(_state(_session(buyer_target_price=850.0, current_bid=850.0), routing="CALL_BUYER_AGENT"))
    assert "price_without_basis" not in out["buyer_draft_flags"] and "market_check_avoid" not in out["buyer_draft_flags"]
    assert out["reasoning"].startswith("[price:")


async def test_a_first_price_without_room_is_one_figure(model, monkeypatch):
    monkeypatch.setattr(graph, "indicative_range", lambda band, floor: (900.0, 900.0))
    asked = model({"outbound_message": "Hello", "counter_price_usd": None})
    await graph.buyer_agent_node(_state(_session(buyer_target_price=850.0, current_bid=850.0)))
    assert asked[0]["pricing"]["indicative_range"] is None


async def test_what_the_model_made_up_is_taken_out_of_the_suppliers_mail(model):
    session = _session(cost_sheet=_sheet())
    asked = model({"counter_price_usd": None, "reasoning": "r",
                   "outbound_message": "Hello,\n\nWe pay USD 730 per MT. It is in line with the market. It keeps our margin.\n\nPlease confirm."})
    out = await graph.supplier_agent_node(_state(session, market_check={"verdict": "avoid"}))
    assert {"market_check_avoid", "price_without_basis", "unverified_market_claim", "internal_terms"} <= set(out["supplier_draft_flags"])
    text = out["supplier_outbound_message"]
    assert "USD 730" in text and "Please confirm." in text and "in line with" not in text and "our margin" not in text
    assert asked[0]["implied_max_supplier_price_usd"] == pytest.approx(
        trade_costs.max_supplier_price(session.cost_sheet, 980.0, session.policy.margin_floor_pct), abs=0.001)


# ---------------------------------------------------------------------------
# The briefing
# ---------------------------------------------------------------------------

def _candidate(**kw) -> SimpleNamespace:
    return SimpleNamespace(**{"candidate_id": "C1", "legal_name": "Handel GmbH", "country": "DE", "email": "anna@handel.invalid",
                              "reply_address": None, "status": "contacted", "requirement": None, "contacted_at": None,
                              "indicative_offer": None, "reply_preview": None, **kw})


def _requirement(**kw) -> SimpleNamespace:
    return SimpleNamespace(**{**dict.fromkeys((
        "grade", "packaging", "quantity_mt", "delivery_window", "incoterm", "destination_port", "target_price_usd_per_mt",
        "certifications", "payment_terms", "notes", "quantity_confirm", "spec")), "quantity_confirmed": False, **kw})


def test_which_buyer_and_which_quote_the_mail_is_about():
    a, b, c = (_candidate(candidate_id=i, email=f"{i}@x{i}.invalid", status=s) for i, s in (("a", "contacted"), ("b", "interested"), ("c", "selected")))
    deal = SimpleNamespace(buyer_candidates=[a, b, c])
    assert briefing._selected_candidate(deal, "A@xa.invalid") is a
    assert briefing._selected_candidate(deal, "new@y.invalid") is c and briefing._selected_candidate(deal, None) is c
    assert briefing._selected_candidate(SimpleNamespace(buyer_candidates=[a, b]), None) is b
    assert briefing._selected_candidate(SimpleNamespace(buyer_candidates=[a]), None) is None
    offers = SimpleNamespace(supplier_offers=[SimpleNamespace(supplier_id="S1", email="x@one.invalid"),
                                              SimpleNamespace(supplier_id="S2", email="Y@two.invalid")])
    assert briefing._supplier_offer(offers, "S1", None).supplier_id == "S1"
    assert briefing._supplier_offer(offers, "S9", "y@two.invalid").supplier_id == "S2"
    assert briefing._supplier_offer(offers, "S9", "z@z.invalid") is None
    assert briefing._date(None) == "" and briefing._date(NOW) == "2026-11-07"


async def test_the_writer_knows_what_the_buyer_said_and_what_is_missing(monkeypatch):
    cand = _candidate(status="selected", contacted_at=NOW, reply_preview="  two   containers ",
                      requirement=_requirement(grade="A", quantity_mt=50.0, quantity_confirm="2 containers = 50 MT", destination_port="Hamburg"),
                      indicative_offer=SimpleNamespace(sent_at=NOW, price_low_usd_per_mt=900.0, price_high_usd_per_mt=950.0,
                                                       incoterm="CIF", response="countered"))
    deal = SimpleNamespace(hs_code="100630", market="DE", parties=[], buyer_candidates=[cand])
    monkeypatch.setattr("services.deals.service.get_deal", AsyncMock(return_value=deal))
    monkeypatch.setattr("shared.orchestration.outreach.spec_questions", lambda hs, spec: ["broken grains in %"])
    monkeypatch.setattr("shared.orchestration.compliance.check_buyer_permits", lambda _d: [
        SimpleNamespace(code="other", data={}), SimpleNamespace(code="buyer_import_permit_missing", data={"missing": ["import licence"]})])
    session = _session(packing={"bag_type": "PP", "bag_kg": 25})
    brief = await briefing.buyer_brief(session)
    assert brief["stage"] == briefing.AFTER_INTRO and brief["company_name"] == "Handel GmbH"
    told = brief["what_they_told_us"]
    assert told["permits_needed"] == ["import licence"] and told["quantity_to_confirm"] == "2 containers = 50 MT" and told["packing"]
    assert brief["missing_information"][:2] == ["confirm the quantity as we read it: 2 containers = 50 MT", "broken grains in %"]
    assert "USD 900–950 per MT CIF (their response: countered)" in brief["our_earlier_messages"][1]
    assert brief["their_reply_to_our_introduction"] == "two containers"
    missing = briefing.buyer_missing({"grade": "A", "destination_port": "H", "delivery_window": "May", "certifications_required": ["x"],
                                      "permits_needed": ["import licence"]}, qc_selected=True, quantity_known=True)
    assert missing == ["your import licence: its number and validity (needed before the proforma invoice)"]


async def test_without_a_deal_nothing_is_claimed(monkeypatch):
    lookup = AsyncMock(side_effect=RuntimeError("x"))
    monkeypatch.setattr("services.deals.service.get_deal", lookup)
    assert await briefing._load_deal("") is None
    lookup.assert_not_awaited()
    brief = await briefing.buyer_brief(_session())
    assert brief["stage"] == briefing.COLD and brief["our_earlier_messages"] == [] and brief["company_name"] is None


def test_the_payment_stages_in_words_are_the_real_ones(monkeypatch):
    said = briefing.escrow_schedule_text()
    assert said.startswith("30% when the purchase order is placed") and "10% when the buyer accepts" in said
    monkeypatch.delattr("services.escrow_guard.service.DEFAULT_TRANCHES")
    assert briefing.escrow_schedule_text() == said


# ---------------------------------------------------------------------------
# The right mail to the right company
# ---------------------------------------------------------------------------

ADDRS = {"buyer": {"anna@handel.invalid"}, "supplier": {"ravi@mill.invalid"}}


@pytest.mark.parametrize("sender, party, verdict", [
    ("boss@mill.invalid", "buyer", "other_party"), ("boss@handel.invalid", "buyer", "verified"),
    ("", "buyer", "unknown"), ("who@else.invalid", "supplier", "unknown"),
])
def test_who_wrote(sender, party, verdict):
    assert email_safety.classify_sender(sender, party, ADDRS) == verdict


def test_only_real_contacts_count_as_addresses():
    deal = SimpleNamespace(
        parties=[SimpleNamespace(role="inspector", email="q@qc.invalid"), SimpleNamespace(role="supplier", email="not an address")],
        buyer_candidates=[_candidate(status="selected", reply_address="new@handel.invalid", email=None), _candidate(status="contacted", email="c@c.invalid")])
    assert email_safety.party_addresses(_session(), deal) == {"buyer": {"anna@handel.invalid", "new@handel.invalid"}, "supplier": {"ravi@mill.invalid"}}


def test_a_leak_needs_a_known_side_and_a_text():
    assert email_safety.leak_findings("ravi@mill.invalid", "inspector", _session()) == []
    assert email_safety.leak_findings("", "buyer", _session()) == []
    assert "supplier e-mail address ravi@mill.invalid" in email_safety.leak_findings("write to ravi@mill.invalid", "buyer", _session())


def test_two_offices_of_one_supplier_are_not_a_leak_to_each_other():
    def offer(no, name, mail):
        return SimpleNamespace(supplier_id=no, company_name=name, email=mail)
    deal = SimpleNamespace(buyer_candidates=[], firm_offers=[], supplier_legs=[], parties=[
        SimpleNamespace(role="buyer", party_id="B", legal_name="Delta Trading", email="sales@mill.invalid")],
        supplier_offers=[offer("S1", "Cauvery Rice", "ravi@mill.invalid"), offer("S2", "Ganga Rice", "x@ganga.invalid")])
    assert email_safety.prospect_leak_findings("reach sales@mill.invalid", "ravi@mill.invalid", "supplier", deal) == []
    assert email_safety.prospect_leak_findings("better than x@ganga.invalid", "ravi@mill.invalid", "supplier", deal) == [
        "another supplier: domain ganga.invalid", "another supplier: e-mail address x@ganga.invalid"]


def test_an_unreadable_switch_means_one_buyer_and_one_supplier(monkeypatch):
    deal = SimpleNamespace(supplier_legs=[])
    monkeypatch.setattr("shared.orchestration.outreach.composition_enabled", lambda: True)
    assert email_safety._many_parties(deal) is True

    def fails():
        raise RuntimeError("x")
    monkeypatch.setattr("shared.orchestration.outreach.composition_enabled", fails)
    assert email_safety._many_parties(deal) is False


def _mail(**kw) -> SimpleNamespace:
    return SimpleNamespace(**{"email_id": "E1", "party": "buyer", "to_address": "anna@handel.invalid", "deal_id": "D", "body": "Hello",
                              "kind": "negotiation", "direction": "outbound", "status": "approved", "created_at": NOW, **kw})


@pytest.mark.parametrize("mail, session, thread, reason", [
    (_mail(party="bank"), _session(), [], "unknown recipient party 'bank'"),
    (_mail(to_address="B@portless.placeholder"), _session(), [], "no real address for the buyer (B@portless.placeholder)"),
    (_mail(), None, [], "negotiation session not found"),
    (_mail(deal_id="D-OLD"), _session(), [], "draft belongs to deal D-OLD, session to D"),
    (_mail(), _session(status="FAILED"), [], "negotiation is FAILED"),
    (_mail(), _session(), [_mail(email_id="E2", status="sent", created_at=NOW + timedelta(hours=1))], "a newer e-mail to the buyer was already sent"),
    (_mail(), _session(), [_mail(email_id="E2", direction="inbound", status="received", created_at=NOW + timedelta(hours=1))],
     "the buyer replied after this draft was written — it no longer answers them"),
])
def test_a_mail_that_must_not_go_out(mail, session, thread, reason):
    assert reason in email_safety.preflight(mail, session, None, thread)


def test_older_or_unsent_mails_do_not_stop_a_mail():
    thread = [_mail(), _mail(email_id="E0", status="sent", created_at=NOW - timedelta(days=1)),
              _mail(email_id="E3", status="rejected", created_at=NOW + timedelta(hours=1)),
              _mail(email_id="E4", party="supplier", status="sent", created_at=NOW + timedelta(hours=1)),
              _mail(email_id="E5", kind="notification", status="sent", created_at=NOW + timedelta(hours=1))]
    assert email_safety.preflight(_mail(), _session(), None, thread) == []


@pytest.mark.parametrize("meta, accepted", [
    ({"kind": "product"}, True), ({"kind": "deal"}, False),
    ({"kind": "note", "subject_type": "buyer", "subject_address": "boss@handel.invalid"}, True),
    ({"kind": "note", "subject_type": "buyer", "subject_address": "x@else.invalid"}, False),
    ({"kind": "note", "subject_type": "buyer", "subject_address": "c@rival.invalid"}, False),
    ({"kind": "note", "subject_type": "supplier"}, False),
    ({"kind": "email", "party": "supplier", "counterparty_domain": "handel.invalid"}, False),
    ({"kind": "email", "party": "buyer", "counterparty_domain": "HANDEL.invalid"}, True),
    ({"kind": "email", "party": "buyer", "counterparty_domain": "gmail.com"}, False),
    ({"kind": "email", "party": "buyer"}, False),
])
def test_only_memory_about_this_buyer_reaches_its_mail(meta, accepted):
    accept = email_safety.knowledge_filter("buyer", {"anna@handel.invalid"}, {"anna@handel.invalid", "c@rival.invalid"})
    assert accept({"metadata": meta}) is accepted
