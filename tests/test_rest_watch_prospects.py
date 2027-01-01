"""Prospects: what past matches teach, the desk's next moves, the trading book and the buyer funnel
when data is missing, a store fails or a rule says no (outcomes.py, prospect_desk.py,
relationships.py, outreach.py)."""
from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from mongomock_motor import AsyncMongoMockClient

from services.deals.repository import InMemoryFallbackRepository
from services.deals.schemas import BuyerCandidate, DealRecord, DealStatus, Party, SupplierOffer
from services.trade_min import directory as dr
from services.trade_min import relationships as rl
from services.trade_min.schemas import CounterpartyRecord
from shared.orchestration import outcomes as oc
from shared.orchestration import outreach as ou
from shared.orchestration import prospect_desk as pd

NOW = datetime.now(UTC)
ORCH = "shared.orchestration."


def _down(*_a, **_k):
    raise RuntimeError("store down")


def _cand(cid="gulf.invalid", status="contacted", **kw):
    base = dict(candidate_id=cid, legal_name=f"Buyer {cid}", country="AE", email=f"buy@{cid}", status=status)
    return BuyerCandidate(**{**base, **kw})


def _offer(sid="mill.invalid", fob=650.0, **kw):
    base = dict(offer_id=f"OFR-{sid}", supplier_id=sid, company_name=f"Supplier {sid}", email=f"sales@{sid}",
                fob_price_usd_per_mt=fob, received_at=NOW)
    return SupplierOffer(**{**base, **kw})


def _deal(cands=(), offers=(), **kw):
    base = dict(deal_id="D1", operator_id="op", org_id="o", hs_code="090422", market="AE", status=DealStatus.MATCHING,
                created_at=NOW, updated_at=NOW, quantity_mt=25.0, buyer_candidates=list(cands), supplier_offers=list(offers))
    return DealRecord(**{**base, **kw})


@pytest.fixture
def deals(monkeypatch):
    repo = InMemoryFallbackRepository()
    monkeypatch.setattr("services.deals.repository._repository", repo)
    return repo


# ── outcomes ─────────────────────────────────────────────────────────────────

@pytest.fixture
def past(monkeypatch):
    monkeypatch.setenv("OUTCOMES_MONGO", "false")
    monkeypatch.delenv("MATCH_CALIBRATION_MIN", raising=False)
    oc.reset_for_tests()
    yield
    oc.reset_for_tests()


def _out(**kw):
    return oc.Outcome(**{"deal_id": "D1", "candidate_id": "gulf.invalid", "offer_id": "OFR-1", **kw})


async def test_outcomes_are_kept_in_the_app_database(past, monkeypatch):
    client = AsyncMongoMockClient()
    monkeypatch.setenv("OUTCOMES_MONGO", "true")
    monkeypatch.setattr("shared.config.settings.mongo_uri", "mongodb://db.invalid")
    monkeypatch.setattr("shared.mongo.get_client", lambda uri, **_k: client)
    await oc._save(_out(outcome_id="O1"))
    await oc._save(_out(outcome_id="O2", deal_id="D2"))
    await oc._save(_out(outcome_id="O3", kind="indicative_offer"))
    assert oc._memory == {}
    assert [o.outcome_id for o in await oc.all_outcomes(kind="match", deal_id="D1")] == ["O1"]
    assert {o.outcome_id for o in await oc.all_outcomes()} == {"O1", "O2", "O3"}


@pytest.mark.parametrize("broken", ["client", "collection"])
async def test_an_outcome_is_not_lost_when_the_database_is_away(past, monkeypatch, broken):
    monkeypatch.setenv("OUTCOMES_MONGO", "true")
    monkeypatch.setattr("shared.config.settings.mongo_uri", "mongodb://db.invalid")
    monkeypatch.setattr("shared.mongo.get_client", _down)
    if broken == "collection":
        monkeypatch.setattr(oc, "_mongo", lambda: SimpleNamespace(replace_one=_down, find=_down))
    await oc._save(_out(outcome_id="O1"))
    assert [o.outcome_id for o in await oc.all_outcomes()] == ["O1"]


@pytest.mark.parametrize(("decision", "result"), [("rejected", "not_pursued"), ("superseded", "not_pursued"), ("approved", "open")])
async def test_a_decision_closes_only_its_own_pair(past, decision, result):
    await oc._save(_out(outcome_id="mine"))
    await oc._save(_out(outcome_id="other", offer_id="OFR-2"))
    await oc.mark_decision("D1", "gulf.invalid", "OFR-1", decision)
    rows = {o.outcome_id: o for o in await oc.all_outcomes()}
    assert (rows["mine"].decision, rows["mine"].result) == (decision, result)
    assert (rows["mine"].resolved_at is None) == (result == "open")
    assert rows["other"].decision == "pending"


async def test_the_buyers_answer_to_a_price_range_is_recorded_once(past):
    await oc.record_offer_sent(_deal(), "gulf.invalid", "OFR-1", 900.0, 950.0, 900.0)
    await oc.record_offer_response("D1", "someone-else.invalid", "accepted")
    assert (await oc.all_outcomes())[0].response is None
    await oc.record_offer_response("D1", "gulf.invalid", "countered")
    await oc.record_offer_response("D1", "gulf.invalid", "accepted")  # already answered
    (o,) = await oc.all_outcomes()
    assert (o.response, o.result, o.offer_vs_estimate) == ("countered", "failed", 1.0)
    await oc.record_offer_sent(_deal(), "nord.invalid", "OFR-1", 900.0, 950.0, None)
    await oc.record_offer_response("D1", "nord.invalid", "accepted")
    assert {x.candidate_id: x.result for x in await oc.all_outcomes()}["nord.invalid"] == "signed"


async def test_the_deal_status_reaches_only_confirmed_pairs(past):
    await oc._save(_out(outcome_id="yes", decision="approved"))
    await oc._save(_out(outcome_id="waiting", offer_id="OFR-2"))
    await oc.on_status(_deal(), "PO_ISSUED")  # says nothing about the outcome
    assert {o.result for o in await oc.all_outcomes()} == {"open"}
    await oc.on_status(_deal(), "NEGOTIATION_FAILED", "price")
    rows = {o.outcome_id: o for o in await oc.all_outcomes()}
    assert (rows["yes"].result, rows["yes"].result_reason, rows["waiting"].result) == ("failed", "price", "open")


async def test_a_broken_record_never_stops_the_deal(past, monkeypatch):
    monkeypatch.setattr(oc, "all_outcomes", _down)
    monkeypatch.setattr(oc, "_save", _down)
    combo = SimpleNamespace(buyer=None)
    assert await oc.record_proposal(_deal(), SimpleNamespace(), "A1") is None
    assert await oc.record_composition(_deal(), combo, "A1") is None
    await oc.mark_decision("D1", "c", "o", "approved")
    await oc.record_offer_sent(_deal(), "c", "o", 1.0, 2.0, None)
    await oc.record_offer_response("D1", "c", "accepted")
    await oc.on_status(_deal(), "PAID")
    assert oc._memory == {}


def test_settings_that_are_not_numbers_use_the_defaults(past, monkeypatch):
    monkeypatch.setenv("MATCH_CALIBRATION_MIN", "many")
    monkeypatch.setenv("CORRIDOR_MARGIN_STEP_PTS", "some")
    assert oc.calibration_min() == 20
    offers = [_out(kind="indicative_offer", market="AE", response="accepted") for _ in range(5)]
    assert oc.corridor_margins(offers)["AE"]["adjust_pts"] == 2.0
    assert oc.corridor_margins(offers[:4])["AE"]["adjust_pts"] == 0.0


def test_a_probability_outside_the_bands_counts_in_the_last_one(past):
    table = oc.calibration_table([_out(predicted_probability=1.2, result="signed")])
    assert table["bins"][-1]["n"] == 1


def test_only_confirmed_matches_make_a_track_record(past):
    rows = [_out(supplier_id="s1", decision="approved", result="signed"), _out(supplier_id="s1", decision="rejected"),
            _out(supplier_id="s1", kind="indicative_offer", decision="approved")]
    rec = oc.track_records(rows)["buyer:gulf.invalid"]
    assert (rec["deals"], rec["signed"], rec["failed"]) == (1, 1, 0)


def _history(approved: int, rejected: int, signed: int, p: float):
    rows = [_out(decision="approved", result="signed" if i < signed else "failed", predicted_probability=p) for i in range(approved)]
    return rows + [_out(decision="rejected", result="not_pursued") for _ in range(rejected)]


@pytest.mark.parametrize(("rows", "level", "why"), [
    (_history(60, 1, 48, 0.78), "L2", "≥97 %"),
    (_history(40, 4, 26, 0.62), "L1", "approve on timeout"),
    (_history(30, 20, 20, 0.66), "L0", "not yet reliable enough"),   # people said no too often
    (_history(60, 0, 20, 0.90), "L0", "not yet reliable enough"),    # the prediction was wrong
    (_history(10, 0, 9, 0.90), "L0", "10 of 30 operator decisions"),
])
def test_the_level_suggested_for_match_gates_follows_the_evidence(past, rows, level, why):
    out = oc.autonomy_evidence(rows)["CONFIRM_MATCH"]
    assert out["recommended_level"] == level and why in " ".join(out["why"])


@pytest.mark.parametrize(("useful", "level"), [(10, "L1"), (9, "L0")])
def test_indicative_offers_need_half_of_the_buyers_to_answer(past, useful, level):
    rows = [_out(kind="indicative_offer", response="countered" if i < useful else "declined") for i in range(20)]
    out = oc.autonomy_evidence(rows)["SEND_INDICATIVE_OFFER"]
    assert out["recommended_level"] == level and "of buyers answer" in " ".join(out["why"])


# ── prospect desk ────────────────────────────────────────────────────────────

def _pair(**kw):
    base = dict(feasible=True, firm=False, probability=0.3, buyer_name="Gulf", supplier_name="Mill", supplier_id="mill.invalid",
                candidate_id="gulf.invalid", buyer_status="interested", margin_usd_per_mt=50.0, margin_pct=6.0,
                expected_value_usd=900.0, quantity_mt=20.0, max_supplier_fob_usd_per_mt=640.0, min_buyer_price_usd_per_mt=880.0,
                supplier_cut_needed_usd_per_mt=0.0, quote_expires_in_days=20, next_step="",
                supplier_price=SimpleNamespace(basis="quoted"), landed=SimpleNamespace(min_offer_usd_per_mt=871.0))
    return SimpleNamespace(**{**base, **kw})


def _board(*pairs, **kw):
    return SimpleNamespace(**{"pairs": list(pairs), "min_probability": 0.45, "best_quote_usd_per_mt": 650.0,
                              "quote_spread_pct": 0.0, "expired_offers": [], **kw})


@pytest.fixture(autouse=True)
def _desk_env(monkeypatch):
    for v in ("PROSPECT_STALL_DAYS", "PROSPECT_DROP_DAYS", "PROSPECT_EFFORT_HIGH"):
        monkeypatch.delenv(v, raising=False)


def _texts(row) -> dict[str, str]:
    return {a.kind: a.text for a in row.actions}


@pytest.mark.parametrize(("landed", "text"), [
    (SimpleNamespace(min_offer_usd_per_mt=871.0), "their reaction gives their price (our minimum 871)"),
    (None, "Send Gulf an indicative offer")])
def test_an_interested_buyer_with_a_supplier_quote_gets_a_price_range(landed, text):
    row = pd.summarise(_deal([_cand(status="interested")], [_offer()]),
                       _board(_pair(next_step="Send an indicative offer to Gulf", landed=landed)), now=NOW)
    assert text in _texts(row)["send_offer"] and row.waiting_on == "us"


def test_quotes_about_to_end_and_ended_are_both_asked_again():
    row = pd.summarise(_deal([_cand(status="interested")], [_offer()]),
                       _board(_pair(quote_expires_in_days=2), expired_offers=["OFR-9"]), now=NOW)
    asks = [a.text for a in row.actions if a.kind == "reconfirm_quote"]
    assert len(asks) == 2 and "1 quote(s) expire within 3 days" in asks[0] and "1 quote(s) expired" in asks[1]


@pytest.mark.parametrize(("age", "margin", "dropped"), [(6, 0.0, True), (6, 10.0, False), (2, -5.0, False)])
def test_firm_prices_without_a_margin_are_dropped_after_the_stall_period(age, margin, dropped):
    row = pd.summarise(_deal([_cand(status="interested")], [_offer()], created_at=NOW - timedelta(days=age)),
                       _board(_pair(firm=True, margin_usd_per_mt=margin)), now=NOW)
    assert ("Firm prices leave no margin" in _texts(row).get("drop", "")) is dropped


def test_an_undelivered_introduction_beside_a_delivered_one_keeps_waiting_for_the_buyer():
    unsent = _cand("b.invalid", status="pending", send_error="not delivered")
    row = pd.summarise(_deal([_cand(), unsent]), None, now=NOW)
    assert row.undelivered == 1 and row.actions[0].kind == "fix_mailbox" and row.waiting_on == "buyers"
    row = pd.summarise(_deal([unsent]), None, now=NOW)
    assert row.waiting_on == "us" and "contact_buyers" not in _texts(row)


def test_supply_gap_counts_only_suppliers_that_said_what_they_can_deliver():
    def gap(*offers):
        return pd.supply_gap(_deal(quantity_mt=100.0), [], list(offers))
    first = _offer("a.invalid", 600.0, capacity_mt_per_month=40)
    silent, small, big = _offer("b.invalid", 610.0), _offer("c.invalid", 620.0, capacity_mt_per_month=20), _offer("d.invalid", 630.0, capacity_mt_per_month=90)
    out = gap(first, silent, small, big)
    assert out["gap_mt"] == 60.0 and len(out["covered_by"]) == 2 and not any("b.invalid" in c for c in out["covered_by"])
    out = gap(first, small)  # not enough together: what there is is still named
    assert len(out["covered_by"]) == 1 and "up to 20 MT" in out["note"]
    unpriced = SimpleNamespace(supplier_id="x", fob_price_usd_per_mt=None)
    assert gap(unpriced) is None


def test_desk_settings_that_are_not_numbers_use_the_defaults(monkeypatch):
    for v in ("PROSPECT_STALL_DAYS", "PROSPECT_DROP_DAYS", "PROSPECT_EFFORT_HIGH"):
        monkeypatch.setenv(v, "soon")
    assert (pd.stall_days(), pd.drop_days(), pd.effort_high()) == (5, 21, 12)
    assert pd._aware(None) is None


async def test_effort_counts_mails_both_ways_and_the_scan_cost(monkeypatch):
    mails = [SimpleNamespace(direction=d) for d in ("outbound", "outbound", "inbound", "note")]
    monkeypatch.setattr("agents.negotiation_agent.email_history.get_email_repository",
                        lambda: SimpleNamespace(list_by_deal=AsyncMock(return_value=mails)))
    monkeypatch.setattr("services.hitl_approval.service.list_approvals", AsyncMock(return_value=[]))
    opp = SimpleNamespace(scan_cost={"usd": 1.239})
    trade = AsyncMock(return_value=SimpleNamespace(get=AsyncMock(return_value=opp)))
    monkeypatch.setattr("services.trade_min.repository.get_repository", trade)
    deal = _deal(opportunity_id="OPP-1")
    assert await pd._effort(deal) == {"emails_sent": 2, "replies": 1, "operator_touches": 0, "apify_cost_usd": 1.24}
    monkeypatch.setattr("agents.negotiation_agent.email_history.get_email_repository", _down)
    monkeypatch.setattr("services.trade_min.repository.get_repository", _down)
    assert await pd._effort(deal) == {"emails_sent": 0, "replies": 0, "operator_touches": 0, "apify_cost_usd": None}


async def test_an_old_prospect_gets_its_radar_estimate_once(deals, monkeypatch):
    block = SimpleNamespace(model_dump=lambda mode: {"expected_profit_usd": 4000.0})
    opps = {"ready": SimpleNamespace(profit=block), "older": SimpleNamespace(profit=None), "empty": SimpleNamespace(profit=None)}

    async def attach(opp):
        if opp is opps["older"]:
            opp.profit = block
    monkeypatch.setattr("services.trade_min.profit.attach", attach)
    monkeypatch.setattr("services.trade_min.repository.get_repository",
                        AsyncMock(return_value=SimpleNamespace(get=AsyncMock(side_effect=opps.get))))
    rows = [_deal(deal_id=f"D-{k}", opportunity_id=k) for k in ("ready", "older", "empty", "gone")]
    rows += [_deal(deal_id="D-hand"), _deal(deal_id="D-has", opportunity_id="ready", radar_estimate={"expected_profit_usd": 1.0})]
    for d in rows:
        await deals.save(d)
    assert await pd.backfill_radar_estimates(rows) == {"checked": 4, "backfilled": 2, "no_opportunity_data": 2}
    for deal_id in ("D-ready", "D-older"):
        stored = (await deals.get(deal_id)).radar_estimate
        assert stored["expected_profit_usd"] == 4000.0 and stored["backfilled_at"]
    assert (await deals.get("D-has")).radar_estimate == {"expected_profit_usd": 1.0}
    monkeypatch.setattr("services.trade_min.repository.get_repository", _down)
    assert await pd._opportunity_profit("ready") is None and await pd._opportunity_profit(None) is None


async def test_the_desk_keeps_the_estimate_a_deal_already_has(deals, monkeypatch):
    monkeypatch.setattr(ORCH + "matchmaking.build_board", AsyncMock(return_value=None))
    look = AsyncMock()
    monkeypatch.setattr(pd, "_store_radar_estimate", look)
    (row,) = await pd.desk([_deal(opportunity_id="OPP-1", radar_estimate={"expected_profit_usd": 900.0})])
    assert row.radar_expected_profit_usd == 900.0
    look.assert_not_awaited()


# ── the trading book ─────────────────────────────────────────────────────────

def _rec(role="buyer", site="gulf.invalid", name="Gulf Foods", **kw):
    base = dict(id=dr.record_key(role, name, f"https://{site}"), role=role, name=name, website=f"https://{site}", country="AE",
                email=f"buy@{site}", source="apify_company_search", hs_codes=["090422"], markets=["AE"], first_seen_at=NOW, last_seen_at=NOW)
    return CounterpartyRecord(**{**base, **kw})


@pytest.fixture
def book(deals, monkeypatch):
    monkeypatch.setenv("VIEW_CACHE_SECONDS", "0")
    dr.reset_directory()
    yield
    dr.reset_directory()


def test_a_running_order_and_a_plain_reply_have_their_own_stage():
    party = Party(role="supplier", legal_name="Mill", country="IN", email="sales@mill.invalid")
    other = SimpleNamespace(role="inspector", email="qc@lab.invalid", legal_name="Lab")
    nameless = SimpleNamespace(role="buyer", email=None, legal_name=None)
    deal = SimpleNamespace(deal_id="D1", status="PO_ISSUED", parties=[party, other, nameless],
                           buyer_candidates=[_cand(replied_at=NOW), SimpleNamespace(email=None, legal_name="", candidate_id="1")],
                           supplier_offers=[SimpleNamespace(email=None, supplier_id="2", company_name=None)])
    index = rl.build_index([deal])
    assert index["supplier|d:mill.invalid"]["stage"] == "in_deal" and index["buyer|d:gulf.invalid"]["stage"] == "replied"
    assert not any("lab.invalid" in k for k in index)
    assert {id(v) for v in index.values()} == {id(index["supplier|d:mill.invalid"]), id(index["buyer|d:gulf.invalid"])}


def test_an_older_or_unpriced_quote_never_replaces_the_latest():
    newest = _offer("mill.invalid", 700.0)
    older = _offer("mill.invalid", 500.0, received_at=NOW - timedelta(days=9))
    unpriced = SimpleNamespace(email="sales@mill.invalid", supplier_id="mill.invalid", company_name="Mill", received_at=NOW,
                               fob_price_usd_per_mt=None)
    deal = SimpleNamespace(deal_id="D1", status="CANCELLED", supplier_offers=[newest, older, unpriced], buyer_candidates=[],
                           parties=[Party(role="supplier", legal_name="Mill", country="IN", email="sales@mill.invalid")])
    e = rl.build_index([deal])["supplier|d:mill.invalid"]
    assert (e["last_quote_usd_per_mt"], e["quotes"], e["stage"]) == (700.0, 3, "quoted")
    assert not e["deals_active"]  # a cancelled order is not running


def test_a_decline_costs_points_and_an_open_record_changes_nothing():
    plain, _ = rl.score_of(_rec(), {"stage": "contacted"}, None)
    declined, basis = rl.score_of(_rec(), {"stage": "declined"}, None)
    assert plain - declined == 10 and "declined before (−10)" in basis
    assert rl.score_of(_rec(), {"stage": "contacted"}, {"signed": 0, "failed": 0})[0] == plain
    assert rl.score_of(_rec(), {"stage": "contacted"}, {"signed": 1, "failed": 0})[0] == plain + 10


async def test_a_suppliers_performance_is_shown_on_its_own_record(book, monkeypatch):
    perf = AsyncMock(return_value={"d:mill.invalid": {"qc_pass_rate": 0.5}})
    monkeypatch.setattr(ORCH + "supplier_performance.cached", perf)
    mill, other, buyer = await rl.annotate([_rec("supplier", "mill.invalid", "Mill"), _rec("supplier", "new.invalid", "New"), _rec()])
    assert mill.relationship["performance"] == {"qc_pass_rate": 0.5}
    assert "performance" not in other.relationship and "performance" not in buyer.relationship
    perf.side_effect = RuntimeError("down")
    assert "performance" not in (await rl.annotate([_rec("supplier", "mill.invalid", "Mill")]))[0].relationship


async def test_the_book_is_shown_without_scores_when_they_cannot_be_read(book, monkeypatch):
    rows = [_rec()]
    monkeypatch.setattr(ORCH + "outcomes.all_outcomes", _down)
    assert (await rl.annotate(rows))[0].score is not None  # no track record, still scored
    monkeypatch.setattr("shared.view_cache.get_or_compute", _down)
    assert await rl.annotate(rows) == rows


async def test_who_must_not_be_written_to(book, monkeypatch):
    store = await dr.get_directory()
    for rec in (
            _rec(site="never.invalid", name="Never", do_not_contact=True, email="ceo@gmail.com"),
            _rec(site="nomail.invalid", name="No Mail", do_not_contact=True, email=None),
            _rec(site="fine.invalid", name="Fine"),
            _rec(site="exporter.invalid", name="Exporter", flags=["role_suspect"]),
            _rec(site="silent.invalid", name="Silent", flags=["role_suspect"], email=None)):
        await store.upsert(rec)
    assert await rl.blocked_contacts() == {"never.invalid", "ceo@gmail.com", "nomail.invalid"}
    assert await rl.suspect_contacts() == {"exporter.invalid", "buy@exporter.invalid", "silent.invalid"}


async def test_declines_still_count_when_the_directory_is_away(book, deals, monkeypatch):
    await deals.save(_deal([_cand(status="declined", reply_preview="not interested, thank you")]))
    monkeypatch.setattr(dr, "get_directory", _down)
    assert await rl.blocked_contacts() == {"buy@gulf.invalid"} and await rl.suspect_contacts() == set()


# ── the buyer funnel ─────────────────────────────────────────────────────────

@pytest.fixture
def funnel(book, deals, monkeypatch):
    for v in ("OUTREACH_ENABLED", "OUTREACH_PARALLEL", "OUTREACH_VERIFIED_ONLY", "COMPOSITION_MAX_BUYERS", "OUTREACH_FOLLOWUP_DAYS"):
        monkeypatch.delenv(v, raising=False)
    gate = AsyncMock(return_value="A1")
    monkeypatch.setattr(ou, "_gate", gate)
    return SimpleNamespace(deals=deals, gate=gate)


def _written_to(funnel) -> list[str]:
    return [c.args[1].candidate_id for c in funnel.gate.await_args_list]


async def _status_of(deals, cid, deal_id="D1"):
    return next(c for c in (await deals.get(deal_id)).buyer_candidates if c.candidate_id == cid)


async def test_nobody_is_written_to_when_outreach_is_off(funnel, monkeypatch):
    deal = _deal([_cand(status="pending"), _cand("b.invalid", contacted_at=NOW - timedelta(days=30))])
    await funnel.deals.save(deal)
    monkeypatch.setenv("OUTREACH_ENABLED", "false")
    assert await ou.start_outreach(deal) == 0
    assert await ou.sweep_followups(NOW) == {"followups": 0, "no_reply": 0, "advanced": 0}
    funnel.gate.assert_not_awaited()


async def test_enough_interested_buyers_end_the_introductions(funnel, monkeypatch):
    monkeypatch.setenv("MATCHMAKING_ENABLED", "true")
    monkeypatch.setenv("COMPOSITION_MAX_BUYERS", "2")
    monkeypatch.setenv("OUTREACH_PARALLEL", "two")  # not a number: 2
    cands = [_cand("a.invalid", "interested"), _cand("b.invalid", "interested"), _cand("c.invalid", "pending")]
    assert await ou.start_outreach(_deal(cands)) == 0
    deal = _deal(cands[1:] + [_cand("d.invalid", "pending"), _cand("e.invalid", "pending")])
    assert await ou.start_outreach(deal) == 2 and len(_written_to(funnel)) == 2


async def test_a_buyer_whose_country_is_not_ready_waits_and_the_next_one_is_written_to(funnel, monkeypatch):
    monkeypatch.setattr(ou, "country_refusal", lambda d, c: ("wait", "no postal address") if c.candidate_id == "us.invalid" else (None, None))
    deal = _deal([_cand("us.invalid", "pending"), _cand("ae.invalid", "pending")])
    await funnel.deals.save(deal)
    assert await ou.start_outreach(deal) == 1 and _written_to(funnel) == ["ae.invalid"]
    assert (await _status_of(funnel.deals, "us.invalid")).status == "pending"  # not skipped for good


async def test_one_failed_gate_never_stops_the_next_buyer(funnel):
    funnel.gate.side_effect = [RuntimeError("store down"), "A2"]
    assert await ou.start_outreach(_deal([_cand("a.invalid", "pending"), _cand("b.invalid", "pending")])) == 1
    assert len(_written_to(funnel)) == 2


async def test_buyers_without_an_address_are_reported(funnel, caplog):
    with caplog.at_level("WARNING", logger=ou.__name__):
        assert await ou.start_outreach(_deal([_cand(status="pending", email=None)])) == 0
    assert "1 candidate(s) without an address" in caplog.text


async def test_everyone_verified_means_nobody_waits_for_a_check(funnel, monkeypatch, caplog):
    monkeypatch.setenv("OUTREACH_VERIFIED_ONLY", "true")
    with caplog.at_level("INFO", logger=ou.__name__):
        assert await ou.start_outreach(_deal([_cand(status="pending", validation_status="verified")])) == 1
    assert "wait for their check" not in caplog.text


async def test_lists_that_cannot_be_read_never_stop_the_outreach(funnel, monkeypatch):
    monkeypatch.setattr(rl, "blocked_contacts", _down)
    monkeypatch.setattr(rl, "suspect_contacts", _down)
    monkeypatch.setattr(dr, "get_directory", _down)
    assert await ou.start_outreach(_deal([_cand(status="pending")])) == 1
    await ou._mark_do_not_contact(_cand(), "D1", "no thanks")  # the decline itself is kept by the caller


def test_a_blocked_address_is_blocked_even_on_a_free_mailbox():
    assert ou._is_blocked(_cand("x", email="Buyer@gmail.com"), {"buyer@gmail.com"})
    assert ou._is_blocked(_cand(), {"gulf.invalid"}) and not ou._is_blocked(_cand("x", email="other@gmail.com"), {"buyer@gmail.com"})


async def test_a_decline_marks_only_that_company(book):
    store = await dr.get_directory()
    for rec in (_rec(), _rec(site="other.invalid", name="Other")):
        await store.upsert(rec)
    await ou._mark_do_not_contact(_cand(), "D1", "please remove us")
    marked = {r.name: r for r in await store.list("buyer")}
    assert marked["Gulf Foods"].do_not_contact and "please remove us" in marked["Gulf Foods"].dnc_reason
    assert not marked["Other"].do_not_contact


def test_a_buyer_set_by_staff_closes_the_funnel_question(monkeypatch):
    monkeypatch.delenv("OUTREACH_ENABLED", raising=False)
    supplier = Party(role="supplier", legal_name="Mill", country="IN", email="s@mill.invalid", contact_source="operator")
    buyer = Party(role="buyer", legal_name="Gulf", country="AE", email="b@gulf.invalid", contact_source="operator")
    assert ou.waiting_for_buyer(_deal([_cand()], parties=[supplier])) is True
    assert ou.waiting_for_buyer(_deal([_cand()], parties=[supplier, buyer])) is False


async def test_helpers_answer_plainly_when_their_source_is_broken(monkeypatch):
    monkeypatch.setattr("agents.negotiation_agent.guards._new_reply_text", _down)
    assert ou.classify_reply("We are not interested, please remove us") == "declined"
    monkeypatch.setattr("services.dealmaker.config.settings", None)
    assert ou._entity() == "PortLess"
    monkeypatch.setattr("shared.catalogue.line_for", _down)
    assert ou.spec_questions("090422") == []
    monkeypatch.setattr("services.trade_min.repository.get_repository", _down)
    assert await ou.market_fact(SimpleNamespace(opportunity_id="OPP-1")) is None
    monkeypatch.setattr("services.trade_min.repository.get_repository",
                        AsyncMock(return_value=SimpleNamespace(get=AsyncMock(return_value=None))))
    assert await ou.market_fact(SimpleNamespace(opportunity_id="OPP-1")) is None


@pytest.fixture
def mailbox(deals, monkeypatch):
    send = AsyncMock(return_value=SimpleNamespace(outcome="sent"))
    monkeypatch.setattr("services.email_gateway.sender.send_email", send)
    monkeypatch.setattr("agents.negotiation_agent.email_history.record_deal_email", AsyncMock())
    return send


async def test_a_sent_follow_up_starts_its_own_clock(deals, mailbox, monkeypatch):
    first = NOW - timedelta(days=4)
    await deals.save(_deal([_cand(contacted_at=first)]))
    monkeypatch.setattr("services.trade_min.product_facts.note_person", _down)  # a note is never a reason to fail
    out = await ou.send_outreach("D1", "gulf.invalid", "buy@gulf.invalid", "Re: spices", "Hello", kind="followup")
    c = await _status_of(deals, "gulf.invalid")
    assert out["delivered"] is True and c.status == "followed_up" and c.followed_up_at and c.contacted_at == first


async def test_the_transport_error_is_raised_even_when_it_cannot_be_recorded(deals, mailbox):
    mailbox.side_effect = ConnectionError("connection lost")
    with pytest.raises(ConnectionError, match="connection lost"):  # no such deal: nowhere to note it
        await ou.send_outreach("D-none", "gulf.invalid", "buy@gulf.invalid", "s", "b")


async def test_a_buyer_that_answered_gets_no_retry(funnel):
    failed = dict(send_error="send failed: timeout", send_attempts=1, send_failed_at=NOW - timedelta(days=1))
    deal = _deal([_cand("a.invalid", "interested", **failed), _cand("b.invalid", "declined", **failed), _cand("c.invalid", "contacted", **failed)])
    assert await ou.retry_failed_sends(deal, now=NOW) == {"retried": 1, "gave_up": 0}
    assert _written_to(funnel) == ["c.invalid"] and funnel.gate.await_args.kwargs == {"followup": True}


async def test_a_dead_bus_never_breaks_the_funnel(funnel, monkeypatch):
    monkeypatch.setattr("shared.bus.get_publisher", _down)
    deal = _deal([_cand(status="declined"), _cand("b.invalid", "no_reply")])
    await funnel.deals.save(deal)
    assert await ou.advance("D1") == {"advanced": 0, "exhausted": True}
    given_up = _cand("c.invalid", "pending", send_error="send failed: x", send_attempts=9)
    await funnel.deals.save(_deal([given_up]))
    assert (await ou.retry_failed_sends(_deal([given_up]), now=NOW))["gave_up"] == 1
    assert (await _status_of(funnel.deals, "c.invalid")).send_gave_up_at is not None


async def test_a_running_negotiation_with_its_own_address_is_left_alone(monkeypatch):
    opened = AsyncMock()
    monkeypatch.setattr(ORCH + "continuations.on_negotiation_started", opened)
    session = SimpleNamespace(buyer_email="known@gulf.invalid", negotiation_id="NEG-1")
    repo = SimpleNamespace(get_session_by_deal=AsyncMock(return_value=session), save_session=AsyncMock())
    monkeypatch.setattr("agents.negotiation_agent.repository.get_repository", lambda: repo)
    deal = _deal(status=DealStatus.NEGOTIATING)
    await ou._buyer_confirmed(deal, "new@gulf.invalid")
    assert session.buyer_email == "known@gulf.invalid"
    repo.save_session.assert_not_awaited()
    opened.assert_not_awaited()
    monkeypatch.setattr("agents.negotiation_agent.repository.get_repository", _down)
    opened.side_effect = RuntimeError("gateway down")
    await ou._buyer_confirmed(deal, "new@gulf.invalid")  # session unreadable: the negotiation is opened instead
    assert opened.await_args.args[0].deal_id == "D1"


async def test_follow_ups_survive_a_failure(funnel, deals, monkeypatch):
    old = NOW - timedelta(days=30)
    await deals.save(_deal([_cand("a.invalid", contacted_at=old), _cand("b.invalid", contacted_at=old)]))
    funnel.gate.side_effect = [RuntimeError("store down"), "A2"]
    assert (await ou.sweep_followups(NOW))["followups"] == 1 and len(_written_to(funnel)) == 2
    monkeypatch.setattr(deals, "list_active", _down)
    assert await ou.sweep_followups(NOW) == {"followups": 0, "no_reply": 0, "advanced": 0}


async def test_a_retry_keeps_the_wording_the_buyer_already_got(deals, monkeypatch):
    await deals.save(_deal([_cand(status="pending", outreach_variant="A")]))
    variant = AsyncMock(return_value="A")
    monkeypatch.setattr(ORCH + "outreach_ab.variant_for", variant)
    monkeypatch.setattr("services.hitl_approval.service.create_approval", AsyncMock(return_value=SimpleNamespace(approval_id="A1")))
    store = AsyncMock()
    monkeypatch.setattr("services.deals.service.update_buyer_candidate", store)
    deal = await deals.get("D1")
    assert await ou._gate(deal, deal.buyer_candidates[0], followup=False) == "A1"
    store.assert_not_awaited()
    variant.return_value = "B"
    await ou._gate(deal, deal.buyer_candidates[0], followup=False)
    store.assert_awaited_once_with("D1", "gulf.invalid", {"outreach_variant": "B"})
