"""Negotiation rounds: costs when a source is down, what a buyer's reply chooses, warnings on drafts, the stale sweep."""
from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from agents.negotiation_agent import service as svc
from agents.negotiation_agent.email_history import EmailHistoryRecord, InMemoryEmailHistoryRepository
from agents.negotiation_agent.repository import InMemoryNegotiationRepository
from agents.negotiation_agent.schemas import CostEnvelope, NegotiationPolicy, NegotiationSession, RoundRequest, StartNegotiationRequest
from shared.connectors.qc_providers import QC_PROVIDER_CATALOG
from tests.factories import NOW, make


@pytest.fixture
def repo(monkeypatch):
    store = InMemoryNegotiationRepository()
    monkeypatch.setattr(svc, "get_repository", lambda: store)
    return store


@pytest.fixture
def emails(monkeypatch):
    store = InMemoryEmailHistoryRepository()
    monkeypatch.setattr(svc, "get_email_repository", lambda: store)
    return store


def _session(**kw) -> NegotiationSession:
    return make(NegotiationSession, **{
        "negotiation_id": "N1", "deal_id": "D1", "status": "ROUND", "buyer_target_price": 900.0, "supplier_quote_price": 700.0,
        "current_bid": 850.0, "current_ask": 750.0, "policy": NegotiationPolicy(), "product_code": "100630", "quantity_mt": 20.0,
        "buyer_country_code": "AE", **kw})


def _start(**kw) -> StartNegotiationRequest:
    return make(StartNegotiationRequest, **{"deal_id": "D1", "buyer_target_price": 900.0, "supplier_quote_price": 700.0,
                                            "policy": NegotiationPolicy(), "product_code": "100630", "quantity_mt": 20.0,
                                            "cost_envelope": None, "logistics_cost_usd": None, "qc_provider": "qima", **kw})


DOWN = AsyncMock(side_effect=RuntimeError("down"))


# ---------------------------------------------------------------------------
# Costs in the price
# ---------------------------------------------------------------------------

async def test_the_inspection_fee_comes_from_our_list_when_no_quote_comes(monkeypatch):
    monkeypatch.setattr("services.shield_link.service.quote_qc", DOWN)
    fee = float(QC_PROVIDER_CATALOG["qima"]["indicative_fee_usd"])
    assert await svc._quote_qc_cost_per_unit("qima", 20.0) == ("qima", round(fee / 20, 4))
    opted, envelope = await svc._seed_qc_costing(_start())
    assert opted == "qima" and float(envelope.qc_cost) == round(fee / 20, 4)
    monkeypatch.setattr("shared.connectors.qc_providers.QC_PROVIDER_CATALOG", {})
    monkeypatch.setattr("shared.connectors.qc_providers.bookable_qc_provider", lambda p: p)
    assert await svc._quote_qc_cost_per_unit("qima", 20.0) is None


async def test_without_any_fee_the_choice_is_kept_and_the_costs_stay(monkeypatch):
    monkeypatch.setattr(svc, "_quote_qc_cost_per_unit", AsyncMock(return_value=None))
    envelope = CostEnvelope(travel_cost=5)
    assert await svc._seed_qc_costing(_start(cost_envelope=envelope)) == ("qima", envelope)
    session = _session(cost_envelope=CostEnvelope(qc_cost=Decimal("7")))
    await svc._apply_buyer_qc_choice(session, "sgs")
    assert session.qc_provider == "sgs" and session.cost_envelope.qc_cost == 7


@pytest.mark.parametrize("quote, per_mt", [
    (SimpleNamespace(logistics_cost_per_unit_usd=62.5, rate_usd_per_container=1, total_freight_usd=9), 62.5),
    (SimpleNamespace(logistics_cost_per_unit_usd=None, rate_usd_per_container=1500.0, total_freight_usd=1500.0), 60.0),
    (SimpleNamespace(logistics_cost_per_unit_usd=None, rate_usd_per_container=None, total_freight_usd=0), None),
])
async def test_ocean_freight_per_tonne(monkeypatch, quote, per_mt):
    monkeypatch.setattr("services.shield_link.service.quote_freight", AsyncMock(return_value=quote))
    assert await svc._seed_logistics_cost(_start()) == per_mt


async def test_packing_named_in_the_first_reply_is_kept(monkeypatch):
    cand = SimpleNamespace(email=None, status="selected", requirement=SimpleNamespace(packaging="25 kg PP bags"))
    monkeypatch.setattr("agents.negotiation_agent.briefing._load_deal", AsyncMock(return_value=SimpleNamespace(buyer_candidates=[cand])))
    session = await svc._seed_packing_from_outreach(_session(packing=None))
    assert session.packing["source"] == "buyer's reply to our introduction"
    monkeypatch.setattr("agents.negotiation_agent.briefing._load_deal", DOWN)
    assert (await svc._seed_packing_from_outreach(_session(packing=None))).packing is None


async def test_export_incentives_count_only_when_confirmed(monkeypatch):
    entry = SimpleNamespace(eligible_confirmed=True, rodtep_pct=1.0, rosctl_pct=0.5, drawback_pct=0.2)
    lookup = AsyncMock(return_value=entry)
    monkeypatch.setattr("services.trade_min.incentives.entry_for", lookup)
    assert await svc._incentive_pct("100630") == pytest.approx(1.7)
    entry.eligible_confirmed = False
    assert await svc._incentive_pct("100630") == 0.0
    lookup.side_effect = RuntimeError("down")
    assert await svc._incentive_pct("100630") == 0.0


async def test_the_cost_sheet_stands_when_its_helpers_are_down(monkeypatch):
    session = _session(logistics_cost_usd=60.0, cost_envelope=CostEnvelope(qc_cost=Decimal("4")))
    for target in ("services.escrow_guard.service._provider_fee_pct", "services.trade_min.freight_lanes.refresh_all",
                   "shared.orchestration.container_choice.choose", "services.deals.service.get_deal"):
        monkeypatch.setattr(target, DOWN)
    monkeypatch.setattr(svc, "get_usd_inr_rate", DOWN)
    sheet = (await svc.refresh_cost_sheet(session)).cost_sheet
    costs = {line["key"]: line["usd_per_mt"] for line in sheet["lines"]}
    assert costs["ocean_freight"] == 60.0 and "container_choice" not in sheet
    monkeypatch.setattr("shared.orchestration.trade_costs.build", MagicMock(side_effect=RuntimeError("down")))
    assert (await svc.refresh_cost_sheet(session)).cost_sheet == sheet  # the last good sheet stays


async def test_no_news_and_no_mail_log_never_stop_a_round(monkeypatch):
    monkeypatch.setattr("shared.orchestration.market_check.for_deal", DOWN)
    assert await svc._market_check_for(_session()) is None
    monkeypatch.setattr("shared.orchestration.market_check.for_deal", AsyncMock(return_value=None))
    assert await svc._market_check_for(_session()) is None
    monkeypatch.setattr(svc, "get_email_repository", lambda: SimpleNamespace(list_by_negotiation=DOWN))
    assert await svc._awaiting_reply_from("N1", "buyer") is False


# ---------------------------------------------------------------------------
# A warning on the approval for every problem of a draft
# ---------------------------------------------------------------------------

@pytest.fixture
def approvals(monkeypatch):
    asked = []

    async def create(request):
        asked.append(request)
        return SimpleNamespace(approval_id="A1")
    monkeypatch.setattr("services.hitl_approval.service.create_approval", create)
    monkeypatch.setattr(svc, "_load_deal_quiet", AsyncMock(return_value=None))
    return asked


@pytest.mark.parametrize("flag, note, session, body", [
    ("ddp_requested", "PortLess does not sell DDP", {}, "We can also deliver DDP to you"),
    ("unresolved_placeholders", "unresolved [placeholders]", {}, "Dear [Buyer Name], hello"),
    ("price_out_of_band", "outside the allowed range", {}, "Hello"),
    ("false_target_claim", "does not, so that sentence was removed", {}, "Hello"),
    ("market_check_avoid", "market check says AVOID", {}, "Hello"),
    ("internal_terms", "internal pricing words", {}, "Hello"),
    ("unverified_market_claim", "no verified figure", {}, "Hello"),
    ("stage_order_wrong", "wrong order", {}, "Hello"),
])
async def test_the_approval_says_what_is_wrong_with_the_draft(emails, approvals, flag, note, session, body):
    extra = [] if flag in ("ddp_requested", "unresolved_placeholders") else [flag]
    email_id = await svc._create_and_gate_email(_session(**session), "buyer", "anna@handel.invalid", "Rice", body, extra_flags=extra)
    request = approvals[0]
    assert flag in request.risk_flags and note in request.summary and request.summary.endswith(body)
    saved = await emails.get(email_id)
    assert (saved.status, saved.approval_id) == ("pending_approval", "A1")


async def test_a_draft_without_an_approval_is_not_lost(emails, approvals, monkeypatch):
    monkeypatch.setattr("services.hitl_approval.service.create_approval", DOWN)
    email_id = await svc._create_and_gate_email(_session(), "buyer", "anna@handel.invalid", "Rice", "Hello")
    assert (await emails.get(email_id)).status == "draft"


async def test_one_draft_that_fails_does_not_stop_the_other(monkeypatch):
    gate = AsyncMock(side_effect=[RuntimeError("store down"), "E2"])
    agreed = AsyncMock()
    monkeypatch.setattr(svc, "_create_and_gate_email", gate)
    monkeypatch.setattr(svc, "_create_agreement_gate", agreed)
    state = {"buyer_outbound_message": "Hi", "supplier_outbound_message": "Ho", "routing": "NEGOTIATION_AGREED"}
    await svc._post_graph_notify(_session(agreed_price=850.0, buyer_email=None), state, InMemoryNegotiationRepository())
    assert [(c.args[1], c.args[2]) for c in gate.await_args_list][0] == ("buyer", f"{_session().buyer_id}@portless.placeholder")
    assert gate.await_count == 2
    agreed.assert_awaited_once()


# ---------------------------------------------------------------------------
# What a buyer's reply chooses
# ---------------------------------------------------------------------------

@pytest.fixture
def round_env(repo, emails, monkeypatch):
    graph = MagicMock(ainvoke=AsyncMock(return_value={
        "routing": "CALL_BUYER_AGENT", "current_bid": 860.0, "current_ask": 740.0, "buyer_outbound_message": "Hello",
        "supplier_outbound_message": "", "hitl_required": False, "current_margin": 12.0}))
    monkeypatch.setattr(svc, "build_negotiation_graph", lambda: graph)
    monkeypatch.setattr(svc, "fetch_both", AsyncMock(return_value={"buyer": "", "supplier": ""}))
    monkeypatch.setattr(svc, "get_usd_inr_rate", AsyncMock(return_value=84.0))
    monkeypatch.setattr(svc, "_post_graph_notify", AsyncMock())
    monkeypatch.setattr(svc, "refresh_cost_sheet", AsyncMock(side_effect=lambda s: s))
    seed = AsyncMock(side_effect=lambda s: s)
    monkeypatch.setattr(svc, "_seed_packing_from_outreach", seed)
    plan, choice = AsyncMock(), AsyncMock()
    monkeypatch.setattr("shared.orchestration.inspection_plan.set_plan", plan)
    monkeypatch.setattr("shared.orchestration.escrow_status.set_choice", choice)
    return SimpleNamespace(plan=plan, choice=choice, seed=seed)


REPLY = "We want a DUPRO and a pre-shipment inspection, and we will pay through Escrow.com."


@pytest.mark.parametrize("deal_store_down", [False, True])
async def test_inspections_and_escrow_named_by_the_buyer_are_kept(repo, round_env, deal_store_down):
    if deal_store_down:
        round_env.plan.side_effect = round_env.choice.side_effect = RuntimeError("down")
    await repo.save_session(_session(packing={"standard_ok": True}))
    answer = await svc.run_round("N1", RoundRequest(counter_price=840.0, party="buyer", inbound_message=REPLY))
    assert answer.current_bid == 860.0
    saved = await repo.get_session("N1")
    assert saved.escrow_provider == "escrow_com" and saved.buyer_last_offer == 840.0
    deal_id, phases, who = round_env.plan.await_args.args
    assert (deal_id, who) == ("D1", "buyer") and {"DUPRO", "PSI"} <= {str(getattr(p, "value", p)) for p in phases}
    round_env.choice.assert_awaited_once_with("D1", "escrow_com", "buyer")
    round_env.seed.assert_not_awaited()  # its packing is known already


async def test_a_reply_that_chooses_nothing_changes_no_choice(repo, round_env):
    await repo.save_session(_session(packing=None, escrow_provider="tazapay"))
    await svc.run_round("N1", RoundRequest(counter_price=840.0, party="buyer", inbound_message="Can you do 840?"))
    round_env.plan.assert_not_awaited()
    round_env.choice.assert_not_awaited()
    round_env.seed.assert_awaited_once()
    assert (await repo.get_session("N1")).escrow_provider == "tazapay"


async def test_open_drafts_are_closed_once_the_price_is_agreed(emails, monkeypatch):
    withdraw = AsyncMock()
    monkeypatch.setattr("services.hitl_approval.service.withdraw_pending", withdraw)
    for no, status, kind in (("E1", "draft", "negotiation"), ("E2", "pending_approval", "negotiation"), ("E3", "sent", "negotiation"),
                             ("E4", "draft", "notification")):
        await emails.save(make(EmailHistoryRecord, email_id=no, negotiation_id="N1", deal_id="D1", status=status, kind=kind,
                               notice_kind=None, block_reason=None))
    await svc._drop_open_drafts(_session())
    assert {no: (await emails.get(no)).status.value for no in ("E1", "E2", "E3", "E4")} == {
        "E1": "rejected", "E2": "rejected", "E3": "sent", "E4": "draft"}
    assert (await emails.get("E1")).block_reason == "the price was agreed before this draft was sent"
    assert withdraw.await_args.args[:2] == ("D1", {"SEND_NEGOTIATION_EMAIL"})
    withdraw.side_effect = RuntimeError("down")
    await svc._drop_open_drafts(_session())  # the agreement goes on


# ---------------------------------------------------------------------------
# The sweep over quiet negotiations
# ---------------------------------------------------------------------------

def test_a_time_without_a_zone_is_utc():
    naive = datetime(2026, 1, 2, 3, 4)
    mail = SimpleNamespace(sent_at=None, updated_at=naive, created_at=NOW)
    assert svc._record_ts(mail) == naive.replace(tzinfo=timezone.utc)


async def test_one_broken_negotiation_does_not_stop_the_sweep(repo, monkeypatch):
    for no in ("N1", "N2", "N3"):
        await repo.save_session(_session(negotiation_id=no, deal_id=f"D-{no}", status="HITL_PENDING", round_no=1))
    monkeypatch.setattr(svc, "_session_idle_seconds", lambda *_a: svc._RETRY_BACKOFF_SECONDS)
    monkeypatch.setattr(svc, "_is_gateway_failure_deadend", AsyncMock(return_value=True))

    async def retry(session):
        if session.negotiation_id == "N1":
            raise RuntimeError("broken")
        return session.negotiation_id == "N3"
    monkeypatch.setattr(svc, "_retry_gateway_failed_round", retry)
    counts = await svc.sweep_stale_negotiations()
    assert (counts["scanned"], counts["retried"], counts["failed"], counts["followups"]) == (3, 1, 0, 0)


async def test_only_one_copy_of_the_app_sweeps_and_reports(monkeypatch):
    monkeypatch.setattr(svc.settings, "stale_watcher_enabled", True)
    monkeypatch.setattr(svc.settings, "stale_watcher_interval_seconds", 5.0)
    monkeypatch.setattr(svc.asyncio, "sleep", AsyncMock(side_effect=[None, None, None, asyncio.CancelledError()]))
    lock = AsyncMock(side_effect=[False, True, True])
    sweep = AsyncMock(side_effect=[{}, RuntimeError("store down")])
    beat = AsyncMock()
    monkeypatch.setattr("shared.leader_lock.acquire", lock)
    monkeypatch.setattr("shared.heartbeat.beat", beat)
    monkeypatch.setattr(svc, "sweep_stale_negotiations", sweep)
    await svc.run_stale_watcher()
    assert (lock.await_count, sweep.await_count) == (3, 2)
    beat.assert_awaited_once_with("negotiation_stale_watcher", 5.0)  # a failed sweep gives no sign of life
