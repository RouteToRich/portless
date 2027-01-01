"""The escrow's own sums and refusals at their exact limits, to the cent (see test_money_exact.py)."""
from __future__ import annotations

from datetime import datetime, timezone
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

import pytest

import services.escrow_guard.repository as store
from services.escrow_guard import money_back as mb
from services.escrow_guard import service as svc
from services.escrow_guard.schemas import EscrowHoldRecord, MoneyBack, PayoutRecord, TrancheSpec
from shared.domain.events import EventTopic
from tests.factories import make

NOW = datetime(2027, 1, 10, 12, tzinfo=timezone.utc)


@pytest.fixture(autouse=True)
def _fresh(monkeypatch):
    store._repository = store.InMemoryEscrowGuardRepository()
    svc._margin_alerted.clear()
    monkeypatch.setenv("SUPPLIER_RETENTION_ENABLED", "true")
    yield
    store._repository = None
    svc._margin_alerted.clear()


def _stages(*states):
    parts = (("T1", "PO_ISSUED", 0.3), ("T2", "QC_PASSED", 0.4), ("T3", "CLEARED", 0.2), ("T4", "ACCEPTED", 0.1))
    return [TrancheSpec(tranche_id=t, trigger=g, pct=p, amount=round(10000 * p, 2), status=s) for (t, g, p), s in zip(parts, states)]


def _hold(**kw) -> EscrowHoldRecord:
    return EscrowHoldRecord(**{**dict(escrow_id="E", deal_id="D", provider="tazapay", amount=10000.0, currency="USD", status="FUNDED",
                                      ext_ref="X", created_at=NOW, updated_at=NOW, funded_amount=10000.0, released_total=7000.0, fees_total=70.0,
                                      tranches=_stages("RELEASED", "RELEASED", "PENDING", "PENDING")), **kw})


def _payout(n, amount, status="COMPLETED", **kw):
    return make(PayoutRecord, **{**dict(payout_id=f"P{n}", deal_id="D", amount=amount, status=status, currency="USD", created_at=NOW, total_owed=None), **kw})


# ── sums ────────────────────────────────────────────────────────────────────

def test_what_we_received_and_what_was_paid():
    back = [make(MoneyBack, money_back_id="M1", status="PAID", paid_by="bank", amount=100.0), make(MoneyBack, money_back_id="M2", status="PAID", paid_by="escrow", amount=5.0),
            make(MoneyBack, money_back_id="M3", status="ASKED", paid_by="bank", amount=7.0)]
    assert svc._net_received(_hold()) == 6930.0 and svc._net_received(_hold(money_back=back)) == 6830.0
    assert svc._net_received(_hold(tranches=[], funded_amount=9000.0)) == 9000.0
    assert svc._net_received(_hold(tranches=[], funded_amount=None)) == 10000.0
    assert svc._net_received(_hold(tranches=[], status="PENDING")) == 0.0
    rows = [_payout(1, 10.0), _payout(2, 20.0), _payout(3, 5.0, "PROCESSING"), _payout(4, 3.0, "REQUESTED"), _payout(5, 99.0, "FAILED")]
    assert svc._payout_totals(rows) == (30.0, 8.0)
    assert svc._fee_on(_hold(fee_pct=1.5), 300.0) == 4.5 and svc._fee_on(_hold(fee_pct=None), 300.0) == 0.0


def test_a_cent_is_tolerated_two_are_not():
    def issues(**kw):
        return svc._ledger_issues(_hold(**kw))
    assert issues() == (3000.0, [])
    assert issues(funded_amount=10000.005)[1] == [] and "funded" in issues(funded_amount=10000.02)[1][0] and "funded" in issues(funded_amount=9999.98)[1][0]
    assert issues(funded_amount=10500.0, excess_refunded=500.0)[1] == [] and issues(funded_amount=None)[1] == []
    assert "released tranche sum 7000.0" in issues(released_total=7000.02)[1][0] and issues(released_total=7000.005)[1] == []
    assert issues(fees_total=7000.005)[1] == [] and "fees_total" in issues(fees_total=7000.02)[1][0] and "fees_total" in issues(fees_total=-0.02)[1][0]
    assert issues(fees_total=-0.005)[1] == []
    assert issues(refunded_total=3000.0) == (0.0, []) and issues(refunded_total=3000.005)[1] == []
    left, found = issues(refunded_total=3000.02)
    assert left == -0.02 and [f.split(":")[0] for f in found] == ["over-disbursed", "negative outstanding balance"]


def test_payouts_never_exceed_what_came_in():
    assert svc._payout_issues(_hold(), [_payout(1, 6000.0), _payout(2, 930.0, "PROCESSING")]) == []
    assert "6930.02 exceed" in svc._payout_issues(_hold(), [_payout(1, 6000.0), _payout(2, 930.02, "PROCESSING")])[0]


def test_the_stages_add_up_to_the_cent():
    half = [NS(tranche_id="A", trigger="CLEARED", pct=0.5), NS(tranche_id="B", trigger="ACCEPTED", pct=0.5)]
    assert [t.amount for t in svc._build_tranches(1.25, half)] == [0.62, 0.63]
    assert [t.amount for t in svc._build_tranches(1000.01, None)] == [300.0, 400.0, 200.0, 100.01]
    half[1].pct = 0.6
    assert [t.amount for t in svc._build_tranches(100.0, half)] == [50.0, 60.0]       # a broken list is not repaired
    assert svc._final_amount(_hold()) == 1000.0
    assert svc._final_amount(_hold(tranches=[TrancheSpec(tranche_id="T4", trigger="ACCEPTED", pct=0.15, amount=None)])) == 1500.0
    assert svc._final_amount(_hold(tranches=_stages("PENDING", "PENDING", "PENDING", "RELEASED"))) == 0.0


def test_cents_of_stripe_and_dollars_of_the_others():
    assert svc._normalize_funded_amount("stripe", 12345) == 123.45 and svc._normalize_funded_amount("tazapay", 12345) == 12345.0
    assert svc._normalize_funded_amount("tazapay", None) is None


def test_the_cheapest_provider(monkeypatch):
    monkeypatch.setattr(svc, "provider_fee_pct", lambda p: {"a": 1.0, "b": 0.0, "c": None}[p])
    assert svc.cheapest_provider(["a", "b", "c"]) == "b" and svc.cheapest_provider(["c"]) is None


# ── what may be paid, what may go back ──────────────────────────────────────

async def _room(hold, amount, owed, monkeypatch, *paid, **kw):
    monkeypatch.setattr(svc, "_owed_now", AsyncMock(return_value=owed))
    for p in paid:
        await store._repository.save_payout(p)
    return await svc._assert_payout_room(hold, amount, None, **kw)


@pytest.mark.parametrize("amount,owed,fits", [
    (5930.0, None, "ok"), (5930.005, None, "ok"), (5930.02, None, "exceeds funds released"),
    (3500.0, 5000.0, "ok"), (3500.02, 5000.0, "held back until the buyer accepts"), (4000.02, 5000.0, "more than it is owed")])
async def test_the_limits_of_a_payment(amount, owed, fits, monkeypatch):
    """1,000 are paid or under way; 6,930 came in; a tenth of what is owed waits for the buyer's acceptance."""
    paid = [_payout(1, 600.0), _payout(2, 400.0, "PROCESSING"), _payout(3, 50.0, "REQUESTED")]
    if fits == "ok":
        assert await _room(_hold(), amount, owed, monkeypatch, *paid, exclude="P3") == 5930.0
    else:
        with pytest.raises(svc.InvalidDealState, match=fits):
            await _room(_hold(), amount, owed, monkeypatch, *paid, exclude="P3")


async def test_after_acceptance_everything_owed_may_be_paid(monkeypatch):
    done = _hold(tranches=_stages(*["RELEASED"] * 4), released_total=10000.0, fees_total=100.0)
    assert await _room(done, 5000.0, 5000.0, monkeypatch) == 9900.0
    assert svc._retained_until_acceptance(_hold(), 5000.0) == 500.0 and svc._retained_until_acceptance(_hold(), None) == 0.0
    monkeypatch.setenv("SUPPLIER_RETENTION_ENABLED", "off")
    assert svc._retained_until_acceptance(_hold(), 5000.0) == 0.0


def test_what_can_be_given_back():
    assert svc._undisbursed_or_refuse(_hold()) == 3000.0
    assert svc._undisbursed_or_refuse(_hold(refunded_total=500.0, excess_refunded=100.0)) == 2400.0
    out = _stages("RELEASED", "RELEASED", "SUBMITTED", "PENDING")
    assert svc._undisbursed_or_refuse(_hold(tranches=out)) == 1000.0 and svc._undisbursed_or_refuse(_hold(tranches=out, disputed=True)) == 3000.0
    assert svc._undisbursed_or_refuse(_hold(refunded_total=2999.98)) == 0.02
    for bad in ({"refunded_total": 3000.0}, {"status": "PENDING"}):
        with pytest.raises(svc.InvalidDealState):
            svc._undisbursed_or_refuse(_hold(**bad))
    assert svc._excess_or_refuse(_hold(overpaid=0.02)) == 0.02
    for bad in (None, 0.0, 0.01):
        with pytest.raises(svc.InvalidDealState):
            svc._excess_or_refuse(_hold(overpaid=bad))


async def test_one_of_several_suppliers_gets_its_own_money_only(monkeypatch):
    monkeypatch.setattr("shared.orchestration.supplier_legs.is_multi", lambda _d: True)
    monkeypatch.setattr("shared.orchestration.supplier_legs.active_legs", lambda _d: [NS(leg_id="L1", supplier_id="S1"), NS(leg_id="L2", supplier_id="S2")])
    monkeypatch.setattr("shared.orchestration.supplier_legs.owed_by_leg", AsyncMock(return_value={"L2": 1000.0}))
    monkeypatch.setattr("shared.orchestration.supplier_legs.paid_by_leg", lambda _d, _p: {"L2": (300.0, 200.0)})

    def ask(payee, amount):
        return svc._leg_check(NS(), NS(deal_id="D", payee_id=f"SUPPLIER-{payee}", amount=amount), [])
    await ask("S2", 500.0)
    with pytest.raises(svc.InvalidDealState, match="500.00 paid or pending"):
        await ask("S2", 500.02)
    with pytest.raises(svc.InvalidDealState, match="1.00 would pay leg L1"):
        await ask("S1", 1.0)
    with pytest.raises(svc.InvalidDealState, match="no supplier leg"):
        await ask("S3", 1.0)


@pytest.mark.parametrize("legs,expected", [((None,), 100.0), (("L1",), 100.0), (("L1", "L2"), 350.0)])
async def test_what_the_suppliers_are_owed(legs, expected, monkeypatch):
    pos = [NS(leg_id=x, total_value=v) for x, v in zip(legs, (100.0, 250.0))]
    monkeypatch.setattr("services.dealmaker.repository.get_repository",
                        lambda: NS(list_pos_by_deal=AsyncMock(return_value=pos), get_po_by_deal=AsyncMock(return_value=pos[0])))
    assert await svc._supplier_owed("D") == expected


# ── the ledger ──────────────────────────────────────────────────────────────

async def test_the_ledger_of_an_order(monkeypatch):
    monkeypatch.setattr(svc, "_owed_now", AsyncMock(return_value=5000.0))
    monkeypatch.setattr(svc, "_portless_costs", AsyncMock(return_value=({"ocean_freight": 400.0, "inspection": 100.0}, {})))
    monkeypatch.setattr(svc, "_fx_gain_loss", AsyncMock(return_value=12.0))
    monkeypatch.setattr(svc, "_interest_income", AsyncMock(return_value=3.0))
    led = await svc._ledger_for(_hold(), [_payout(1, 3000.0), _payout(2, 200.0, "PROCESSING")])
    assert (led.outstanding, led.net_to_portless, led.payouts_total, led.payouts_pending) == (3000.0, 6930.0, 3000.0, 200.0)
    assert (led.retained_until_acceptance, led.available_for_payout, led.supplier_balance_due) == (500.0, 1300.0, 2000.0)
    assert (led.portless_costs_total, led.margin_before_costs, led.realized_margin) == (500.0, 3930.0, 3445.0)   # 6,930 - 3,000 - 500 + 12 + 3
    assert led.reconciled and not led.settled
    svc._owed_now.return_value = None
    led = await svc._ledger_for(_hold(released_total=0.0, fees_total=0.0, tranches=_stages(*["PENDING"] * 4)), [])
    assert led.realized_margin is None and led.margin_before_costs is None and led.supplier_balance_due is None and led.available_for_payout == 0.0


def _costs_world(monkeypatch, orders, *, po=True, premium=None, **sheet):
    full = {"quantity_mt": 10.0, "inspection_phases": 2, **sheet}
    lines = {"inspection": 600.0, "ocean_freight": 900.0, "marine_insurance": 50.0, "customs_agent": 150.0, "export_documents": 120.0,
             "inland_transport": 200.0, "contingency": 70.0}
    asked = []

    def cost_usd(_sheet, price, qty):
        asked.append((price, qty))
        return lines
    monkeypatch.setattr("agents.negotiation_agent.repository.get_repository",
                        lambda: NS(get_session_by_deal=AsyncMock(return_value=NS(cost_sheet=full, quantity_mt=None))))
    monkeypatch.setattr("shared.orchestration.trade_costs.cost_usd", cost_usd)
    monkeypatch.setattr("services.shield_link.service.list_deal_orders", AsyncMock(return_value=NS(orders=orders)))
    monkeypatch.setattr("services.dealmaker.repository.get_repository", lambda: NS(get_po_by_deal=AsyncMock(return_value=NS() if po else None)))
    monkeypatch.setattr(svc, "_insurance_premium", AsyncMock(return_value=premium))
    return asked


def _order(kind, status="BOOKED", **payload):
    return NS(order_type=kind, status=status, provider_payload=payload)


async def test_costs_come_from_what_was_really_ordered(monkeypatch):
    asked = _costs_world(monkeypatch, [_order("QC"), _order("FREIGHT", total_freight_usd=0, total_usd=850.0), _order("CHA", "FAILED")], premium=44.0)
    costs, basis = await svc._order_costs("D", 10000.0)
    assert asked == [(1000.0, 10.0)]
    assert costs == {"inspection": 300.0, "ocean_freight": 850.0, "marine_insurance": 44.0, "inland_transport": 200.0}
    assert basis == {"inspection": "estimate", "ocean_freight": "actual", "marine_insurance": "actual", "inland_transport": "estimate"}


async def test_inspections_with_and_without_a_bill_and_a_visit_for_nothing(monkeypatch):
    orders = [_order("QC", fee_usd=280.0), _order("QC", "CANCELLED", wasted_visit=True, fee_usd=90.0), _order("QC"), _order("QC", "CANCELLED", fee_usd=5.0),
              _order("SPACE", "CANCELLED", cancel_fee_usd=100.0), _order("SPACE", "CANCELLED", cancel_fee_usd=50.5)]
    _costs_world(monkeypatch, orders, po=False)
    costs, basis = await svc._order_costs("D", 10000.0)
    assert costs == {"ship_space_cancelled": 150.5, "inspection": 670.0} and basis["inspection"] == "estimate"     # 280 + 90 + 600 / 2
    _costs_world(monkeypatch, [_order("QC", fee_usd=280.0), _order("QC", fee_usd=20.0)], po=False)
    assert (await svc._order_costs("D", 1.0)) == ({"inspection": 300.0}, {"inspection": "actual"})
    _costs_world(monkeypatch, [_order("QC")], quantity_mt=0)
    assert await svc._order_costs("D", 1.0) == ({}, {})


async def test_fees_of_the_statements(monkeypatch):
    rows = [{"kind": "bank", "amount_usd": 0.5}, {"kind": "payout", "amount_usd": 0.75}, {"kind": "escrow", "amount_usd": 40.0}, {"kind": "escrow", "amount_usd": 35.0}]
    monkeypatch.setattr("shared.orchestration.fee_check.recorded", AsyncMock(side_effect=lambda _d: rows))
    costs, basis = {}, {}
    await svc._recorded_fees("D", 70.0, costs, basis)
    assert costs == {"bank_charges": 0.5, "payout_fees": 0.75, "escrow_fee_above_estimate": 5.0} and set(basis.values()) == {"actual"}
    costs = {}
    await svc._recorded_fees("D", 75.0, costs, {})
    assert "escrow_fee_above_estimate" not in costs
    rows.clear()
    costs = {}
    await svc._recorded_fees("D", -5.0, costs, {})
    assert costs == {}


@pytest.mark.parametrize("paid,pct,alarm", [(5000.0, 7.99, True), (4999.995, 7.99, True), (5000.0, 8.0, False), (4999.98, 1.0, False), (5000.0, None, False)])
async def test_a_closed_order_under_its_lowest_margin(paid, pct, alarm, monkeypatch):
    emit = AsyncMock()
    monkeypatch.setattr(svc, "_emit", emit)
    monkeypatch.setattr(svc, "_owed_now", AsyncMock(return_value=5000.0))
    monkeypatch.setattr("services.deals.service.get_deal", AsyncMock(return_value=NS(margin_floor_pct=8.0, est_margin_pct=12.0, est_margin_usd=1200.0)))
    closed = _hold(tranches=_stages(*["RELEASED"] * 4))
    assert await svc._check_closed_margin("D", closed, [_payout(1, paid)], 799.0, pct, {}) is alarm
    assert emit.await_count == int(alarm)
    if alarm:
        assert emit.await_args.args[0] == EventTopic.DEAL_EXCEPTION and "estimated 12.00%" in emit.await_args.args[2]["error"]
        assert await svc._check_closed_margin("D", closed, [_payout(1, paid)], 799.0, pct, {}) is False      # said once
    assert await svc._check_closed_margin("D2", _hold(), [_payout(1, paid)], 1.0, 1.0, {}) is False            # not closed yet


async def test_the_end_of_an_escrow(monkeypatch):
    emit, move = AsyncMock(), AsyncMock()
    monkeypatch.setattr(svc, "_emit", emit)
    monkeypatch.setattr(svc, "_transition_deal", move)
    monkeypatch.setattr(svc, "_patch_deal_realized_margin", AsyncMock())
    monkeypatch.setattr(svc, "_supplier_owed", AsyncMock(return_value=5000.0))
    monkeypatch.setattr(svc, "_net_owed", AsyncMock(return_value=5000.0))
    monkeypatch.setattr(svc, "_deal_status", AsyncMock(return_value="CLEARED"))
    await store._repository.save_payout(_payout(1, 3000.0))
    assert (await svc._settle_if_complete(_hold(), NOW)).settled_at is None and not emit.await_count
    back = [make(MoneyBack, money_back_id="M1", status="PAID", paid_by="escrow", amount=5.0)]
    closed = _hold(tranches=_stages(*["RELEASED"] * 4), money_back=back)
    await store._repository.save_payout(_payout(2, 1000.0, "PROCESSING"))
    assert (await svc._settle_if_complete(closed, NOW)).settled_at == NOW
    assert emit.await_args.args[2]["supplier_balance_due"] == 1000.0 and not move.await_count
    await store._repository.save_payout(_payout(2, 1999.995))
    await svc._settle_if_complete(closed, NOW)
    move.assert_awaited_once()


# ── less loaded than ordered ────────────────────────────────────────────────

@pytest.mark.parametrize("loaded,charge", [(100.0, []), (101.0, []), (99.9, [(None, 77.7)])])
async def test_the_supplier_is_not_owed_what_it_did_not_load(loaded, charge, monkeypatch):
    po = NS(leg_id=None, quantity_mt=100.0, total_value=77700.0, agreed_price=777.0, order_lines=[])
    monkeypatch.setattr("services.dealmaker.repository.get_repository", lambda: NS(get_po_by_deal=AsyncMock(return_value=po)))
    assert await mb._short_of_supplier(NS(deal_id="D", supplier_legs=[]), loaded) == charge


@pytest.mark.parametrize("value,charge", [(1000.0, []), (1000.5, []), (999.5, [(None, 0.5)])])
async def test_the_same_for_a_list_of_products(value, charge, monkeypatch):
    po = NS(leg_id=None, quantity_mt=10.0, total_value=1000.0, agreed_price=100.0, order_lines=[1])
    monkeypatch.setattr("services.dealmaker.repository.get_repository", lambda: NS(get_po_by_deal=AsyncMock(return_value=po)))
    monkeypatch.setattr(mb, "_loading", AsyncMock(return_value=None))
    monkeypatch.setattr(mb, "_loaded_value", lambda _po, _l: value)
    assert await mb._short_of_supplier(NS(deal_id="D", supplier_legs=[]), 9.0) == charge


# ── refunds, releases and what the approval says afterwards ─────────────────

@pytest.mark.parametrize("amount,waits", [(3000.0, False), (3000.005, False), (3000.02, True)])
def test_a_stage_waits_while_the_rest_would_not_cover_the_money_back(amount, waits):
    back = [make(MoneyBack, money_back_id="M1", status="AGREED", kind="partly_bad", amount=amount), make(MoneyBack, money_back_id="M2", status="PAID", amount=9.0)]
    hold = _hold(money_back=back)
    if waits:
        with pytest.raises(svc.MoneyBackWaits):
            svc._refuse_if_money_back_waits(hold, set())
    else:
        svc._refuse_if_money_back_waits(hold, set())
    with pytest.raises(svc.MoneyBackWaits):
        svc._refuse_if_money_back_waits(hold, {"T4"})
    svc._refuse_if_money_back_waits(_hold(), {"T3", "T4"})


@pytest.mark.parametrize("status,moves,told", [("DISPUTE", 1, 1), ("CLEARED", 0, 1), ("CANCELLED", 0, 0)])
async def test_a_refund_ends_a_dispute_only_and_is_told_once(status, moves, told, monkeypatch):
    move, notice, paper = AsyncMock(), AsyncMock(), AsyncMock()
    monkeypatch.setattr(svc, "_transition_deal", move)
    monkeypatch.setattr(svc, "_fetch_deal", AsyncMock(return_value=NS(status=status)))
    monkeypatch.setattr(svc, "_payment_connector", lambda _p: NS(refund=AsyncMock(return_value={})))
    monkeypatch.setattr("shared.orchestration.notifications.notify_escrow_refunded", notice)
    monkeypatch.setattr("shared.orchestration.continuations._issue_document", paper)
    await svc._refund_undisbursed(_hold(refunded_total=500.0), NS(reason="bad goods"))
    stored = await store._repository.get_hold("E")
    assert (stored.status, stored.refunded_total) == ("REFUNDED", 3000.0)
    assert move.await_count == moves and notice.await_count == told and paper.await_args.kwargs["refund_amount"] == 2500.0


async def test_only_the_approval_of_this_payout_is_marked(monkeypatch):
    def gate(n, action="RELEASE_SUPPLIER_PAYOUT", decision="APPROVE", key="K"):
        return NS(approval_id=n, action=action, decision=decision, callback_payload={"idempotency_key": key})
    mark = AsyncMock()
    gates = [gate("A"), gate("B", key="other"), gate("C", decision="REJECT"), gate("D", action="ISSUE_PO")]
    monkeypatch.setattr("services.hitl_approval.repository.get_repository", lambda: NS(list_by_deal=AsyncMock(return_value=gates), set_callback=mark))
    await svc._mark_payout_gate(_payout(1, 5.0, idempotency_key="K"), "FAILED", "bank")
    mark.assert_awaited_once_with("A", "FAILED", "bank", None)


async def test_the_margin_written_on_the_deal(monkeypatch):
    saved = AsyncMock()
    monkeypatch.setattr("services.deals.service.update_financials", saved)
    monkeypatch.setattr(svc, "_portless_costs", AsyncMock(return_value=({"inspection": 130.0}, {})))
    monkeypatch.setattr(svc, "_fx_gain_loss", AsyncMock(return_value=-10.0))
    monkeypatch.setattr(svc, "_interest_income", AsyncMock(return_value=10.0))
    monkeypatch.setattr(svc, "_check_closed_margin", AsyncMock())
    back = [make(MoneyBack, money_back_id="M1", status="PAID", paid_by="bank", amount=2000.0), make(MoneyBack, money_back_id="M2", status="ASKED", amount=9.0)]
    await store._repository.save_hold(_hold(money_back=back))
    await store._repository.save_payout(_payout(1, 4000.0))
    await svc._patch_deal_realized_margin("D")
    sent = saved.await_args.args[1]
    assert (sent.realized_margin_usd, sent.realized_margin_pct) == (800.0, 10.0)        # 4,930 - 4,000 - 130 of the 8,000 that stayed sold


async def test_two_inspections_of_two_planned_cost_the_whole_line(monkeypatch):
    _costs_world(monkeypatch, [_order("QC"), _order("QC"), _order("QC")], po=False)
    assert (await svc._order_costs("D", 1.0))[0] == {"inspection": 900.0}


@pytest.mark.parametrize("old", [{"released_total": 6000.0}, {"funded_amount": None, "released_total": 7000.0, "fees_total": 4000.0}])
async def test_an_error_in_the_sums_is_read_again_before_the_alarm(old, monkeypatch):
    """A record read while it was being changed is no alarm; one that stays wrong is, once."""
    emit, repo = AsyncMock(), store._repository
    monkeypatch.setattr(svc, "_emit", emit)
    await repo.save_hold(_hold())
    await repo.save_payout(_payout(1, 5000.0))
    monkeypatch.setattr(repo, "list_holds", AsyncMock(return_value=[_hold(**old)]))
    assert await svc.check_reconciliation() == 0 and not emit.await_count
    monkeypatch.setattr(repo, "get_hold", AsyncMock(return_value=_hold(**old)))
    assert await svc.check_reconciliation() == 1 and emit.await_args.args[0] == EventTopic.DEAL_EXCEPTION


@pytest.mark.parametrize("hold,why", [(_hold(disputed=True), "escrow disputed"), (None, "no escrow")])
async def test_no_payment_is_recorded_while_the_buyer_disputes(hold, why, monkeypatch):
    monkeypatch.setattr(svc, "_assert_platform_running", AsyncMock())
    monkeypatch.setattr(svc, "_refuse_if_compliance_blocked", AsyncMock())
    if hold is not None:
        await store._repository.save_hold(hold)
    await store._repository.save_payout(_payout(1, 5.0, "PROCESSING"))
    with pytest.raises(svc.InvalidDealState, match=why):
        await svc.record_payout_by_hand("P1", outcome="COMPLETED", reference="UTR1", note="by bank", by="ops")
    assert (await store._repository.get_payout("P1")).status == "PROCESSING"
