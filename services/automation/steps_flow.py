"""Whole-trade steps (catalogue chapter 6) and the last older cases: a deal played from the match to PAID through its real gates."""
from __future__ import annotations

import asyncio
import copy
import logging
from datetime import datetime, timedelta, timezone
from typing import Any
from uuid import uuid4

from . import seed as fx
from .engine import Ctx, step
from .steps import _all_mail, _deal, _deal_id, _exceptions, _gates, _hold, _ledger, _value
from .steps2 import _save_board, add_board, make_session
from .steps_risk import approve_all, drive, finish_payouts, order_of, simulated, tazapay_event


def _now() -> datetime:
    return datetime.now(timezone.utc)


async def _ok(ctx: Ctx, method: str, path: str, body: Any = None) -> Any:
    await ctx.call(method, path, json_body=body, persona="staff")
    assert ctx.response is not None and ctx.response.status_code < 300, f"{path}: {ctx.response.status_code} {ctx.response.text[:300]}"
    return ctx.response.json() if ctx.response.content else None


# --- TC-E2E-001: the healthy trade, step by step ------------------------------

@step(r'a prospect at "MATCHING" with buyer "C1" at (\d+) and supplier offer "OF1" at (\d+)')
async def prospect(ctx: Ctx, sell: str, buy: str) -> None:
    ctx.set_env("MATCH_MIN_PROBABILITY", "0.01")
    ctx.ids.update(await fx.seed_deal("MATCHING", buyer_price=float(sell), supplier_price=float(buy)))
    await add_board(ctx)
    await _save_board(ctx, offer={"fob_price_usd_per_mt": ctx.ids["supplier_price"]})


@step(r"the match is proposed and approved by staff")
async def matched(ctx: Ctx) -> None:
    await _ok(ctx, "POST", f"/deals/{_deal_id(ctx)}/match/confirm", {"candidate_id": "C1", "offer_id": "OF1"})
    await approve_all(ctx, "CONFIRM_MATCH")
    deal = await _deal(ctx)
    assert _value(deal.status) == "NEGOTIATING", deal.status
    for party in deal.parties:  # the companies of the pair, not the fixture's
        role = _value(party.role).lower()
        ctx.ids[f"{role}_mail"], ctx.ids[f"{role}_company"] = party.email, party.legal_name
    await _ok(ctx, "PATCH", f"/deals/{_deal_id(ctx)}/parties/supplier", {"address": "Plot 14, SIPCOT Industrial Estate, Thanjavur 613005"})


@step(r'the negotiation is agreed at "([\d.]+)" and approved by staff')
async def agreed(ctx: Ctx, price: str) -> None:
    from agents.negotiation_agent.repository import get_repository
    from .steps_risk2 import mail
    session = await get_repository().get_session_by_deal(_deal_id(ctx))
    if session is None:
        await make_session(ctx, "ROUND")
        session = await get_repository().get_session_by_deal(_deal_id(ctx))
    ctx.ids["N"] = session.negotiation_id
    last = float(price)
    await get_repository().save_session(session.model_copy(update={
        "status": "ROUND", "round_no": 2, "last_offer_to_buyer": last, "current_bid": last, "supplier_last_quote": ctx.ids["supplier_price"],
        "current_ask": ctx.ids["supplier_price"], "supplier_quote_price": ctx.ids["supplier_price"], "qc_provider": "sgs", "quantity_mt": ctx.ids["qty"]}))
    for party in ("buyer", "supplier"):
        await fx.sent_mail(session.negotiation_id, _deal_id(ctx), party, ctx.ids[f"{party}_mail"], _now())
    await mail(ctx, ctx.ids["buyer_mail"], f"Re: offer [NEG:{session.negotiation_id}]", f"We accept your price of USD {last:.2f} per MT and wish to proceed.")
    await approve_all(ctx, "CONFIRM_NEGOTIATION_AGREEMENT")


@step(r"the compliance review is approved by staff")
async def review_ok(ctx: Ctx) -> None:
    """The product was never confirmed: the first deal asks for it once."""
    await approve_all(ctx, "CONFIRM_TRADE_COMPLIANCE", required=False)
    await approve_all(ctx, "CONFIRM_COUNTERPARTY_RISK", required=False)


@step(r"the buyer accepts the PI and funds ([\d.]+) as the payer")
async def pays(ctx: Ctx, amount: str) -> None:
    from services.dealmaker.repository import get_repository
    from services.escrow_sandbox.main import buyer_pays
    pi = await get_repository().get_pi_by_deal(_deal_id(ctx))
    ctx.ids["PI"] = pi.pi_id
    await _ok(ctx, "POST", f"/dealmaker/pi/{pi.pi_id}/accept", {"accepted_by": "buyer"})
    hold = await _hold(ctx)
    assert hold is not None and abs(hold.amount - float(amount)) < 0.01, hold
    ctx.ids["ESC"], ctx.ids["ESC_REF"] = hold.escrow_id, hold.ext_ref
    await buyer_pays("tazapay", hold.ext_ref)
    await tazapay_event(ctx)
    assert (await _hold(ctx)).status == "FUNDED" and simulated(ctx)["payment_status"] == "paid"


@step(r"the PO gate and T1 gate are approved by staff")
async def po_t1(ctx: Ctx) -> None:
    await approve_all(ctx, "ISSUE_PO")
    await approve_all(ctx, "RELEASE_ESCROW_TRANCHE")


@step(r"the T2, freight, customs, weight and bill of lading gates are approved by staff")
async def t2_freight(ctx: Ctx) -> None:
    await approve_all(ctx, "RELEASE_ESCROW_TRANCHE")
    await approve_all(ctx, "BOOK_FREIGHT")
    await approve_all(ctx, "FILE_CUSTOMS")
    order = await order_of(ctx, "FREIGHT")
    ctx.ids["FRT"] = order.tpo_id
    await _ok(ctx, "POST", f"/shield-link/deals/{_deal_id(ctx)}/track")
    await approve_all(ctx, "SUBMIT_VGM")
    await approve_all(ctx, "APPROVE_TRANSPORT_DOCUMENT")


@step(r"the T3 gate and every payout gate are approved and completed")
async def t3_paid(ctx: Ctx) -> None:
    await finish_payouts(ctx)
    await approve_all(ctx, "RELEASE_ESCROW_TRANCHE")
    await finish_payouts(ctx)


@step(r"the Money & Margin page shows the settled deal")
async def money_page(ctx: Ctx) -> None:
    out = await _ok(ctx, "GET", "/escrow-guard/ledgers")
    rows = out if isinstance(out, list) else out.get("ledgers") or out.get("items") or []
    mine = [r for r in rows if r["deal_id"] == _deal_id(ctx)]
    assert mine and mine[0]["settled"] and abs(mine[0]["realized_margin"] - (await _ledger(ctx)).realized_margin) < 0.01, mine


@step(r"the evidence pack downloads with a content hash")
async def pack(ctx: Ctx) -> None:
    out = await _ok(ctx, "GET", f"/deals/{_deal_id(ctx)}/evidence-pack")
    assert len(str(out.get("content_hash") or out.get("sha256") or "")) == 64, list(out)


@step(r"no gate is left pending")
async def none_pending(ctx: Ctx) -> None:
    left = await _gates(ctx, None, "PENDING")
    assert not left, [(g.action, g.summary[:80]) for g in left]


@step(r"the re-inspection playbook is approved by staff")
async def rework(ctx: Ctx) -> None:
    await approve_all(ctx, "RESOLVE_EXCEPTION")
    ctx.extra["rebooked"] = True


@step(r"the undisbursed balance is sent for refund by staff")
async def ask_refund(ctx: Ctx) -> None:
    await _ok(ctx, "POST", f"/escrow-guard/escrows/{ctx.ids['ESC']}/request-refund", {"reason": "failed inspection, order ended"})


@step(r"the buyer's dispute is recorded by staff")
async def dispute(ctx: Ctx) -> None:
    await _ok(ctx, "POST", f"/escrow-guard/escrows/{ctx.ids['ESC']}/dispute", {"reason": "the buyer reports torn bags", "raised_by": "buyer"})


@step(r"the cancellation playbook is approved by staff")
async def cancel(ctx: Ctx) -> None:
    await approve_all(ctx, "RESOLVE_EXCEPTION")


@step(r"the hold is cleared with a written reason")
async def cleared(ctx: Ctx) -> None:
    await _ok(ctx, "POST", f"/deals/{_deal_id(ctx)}/compliance/holds/seal_mismatch/clear", {"reason": "the carrier typed the seal wrongly, photo checked"})


@step(r"the T3 gate is approved by staff")
async def t3(ctx: Ctx) -> None:
    from shared.orchestration import continuations
    if not await _gates(ctx, "RELEASE_ESCROW_TRANCHE", "PENDING"):  # a deal seeded at CLEARED has its gate
        await continuations._tranche_gate(await _deal(ctx), "CLEARED", ["proof-qa"], "automation")
    await approve_all(ctx, "RELEASE_ESCROW_TRANCHE")


# --- TC-E2E-010: five deals at once --------------------------------------------

@step(r'(\d+) deals at status "ESCROW_PENDING" from fixture "([^"]+)"')
async def many(ctx: Ctx, n: str, fixture: str) -> None:
    from services.deals.repository import get_repository
    from agents.negotiation_agent.repository import get_repository as neg
    ctx.extra["deals"] = []
    for _ in range(int(n)):
        ids = await fx.seed_deal("ESCROW_PENDING", fixture)
        ids.update(buyer_mail=f"buyer@b-{ids['uid']}.invalid", supplier_mail=f"sales@s-{ids['uid']}.invalid")
        deal = await _deal(ctx, ids["D"])
        for party in deal.parties:
            party.email = ids[f"{_value(party.role).lower()}_mail"]
        await get_repository().save(deal)
        session = await neg().get_session(ids["N"])
        await neg().save_session(session.model_copy(update={"buyer_email": ids["buyer_mail"], "seller_email": ids["supplier_mail"]}))
        ctx.extra["deals"].append(ids)


@step(r'all (\d+) are driven to "PAID" at the same time')
async def together(ctx: Ctx, n: str) -> None:
    contexts = []
    for ids in ctx.extra["deals"]:
        one = copy.copy(ctx)
        one.ids, one.extra, one.response = dict(ids), {}, None

        async def short(timeout: float = 1.5, _one: Ctx = one) -> None:
            await asyncio.sleep(0.25)  # the other deals never stand still, so "nothing is running" never comes
        one.settle = short  # type: ignore[method-assign]
        contexts.append(one)
    assert len(contexts) == int(n)
    for stage in ("funded", "po", "qc", "freight", "arrived", "paid1", "t3", "delivered", "accepted", "settled"):
        await asyncio.gather(*(drive(one, stage) for one in contexts))
        await ctx.settle()
    for one in contexts:  # the last approvals of a deal may come while the others are still moving
        for _ in range(50):
            if _value((await _deal(one)).status) == "PAID":
                break
            await finish_payouts(one)
            await asyncio.sleep(0.1)
    ctx.extra["contexts"] = contexts


@step(r"each ledger reconciles on its own")
async def each_ledger(ctx: Ctx) -> None:
    for one in ctx.extra["contexts"]:
        ledger = await _ledger(one)
        assert ledger.reconciled and abs(ledger.payouts_total - 20000.0) < 0.01 and abs(ledger.released_total - 25000.0) < 0.01, (_deal_id(one), ledger.issues, ledger.payouts_total)
        assert _value((await _deal(one)).status) == "PAID", (await _deal(one)).status


@step(r"every e-mail went to its own deal's parties")
async def own_mail(ctx: Ctx) -> None:
    owners = {ids[k]: ids["D"] for ids in ctx.extra["deals"] for k in ("buyer_mail", "supplier_mail")}
    tokens = {ids["N"]: ids["D"] for ids in ctx.extra["deals"]}
    assert ctx.emails, "no e-mail at all"
    for m in ctx.emails:
        assert m["to"] in owners, m["to"]
        named = [d for token, d in tokens.items() if token in m["subject"] + m["body"]] + [i["D"] for i in ctx.extra["deals"] if i["D"] in m["subject"] + m["body"]]
        assert all(d == owners[m["to"]] for d in named), (m["to"], m["subject"])


# --- older cases -------------------------------------------------------------------

@step(r'an opportunity "([^"]+)" with a scored supplier and buyer candidates')
async def opportunity(ctx: Ctx, alias: str) -> None:
    from .steps_ui import opportunity_exists
    await opportunity_exists(ctx)
    ctx.ids[alias] = ctx.ids["OPP"]


@step(r'the opportunity "([^"]+)" is marked converted')
async def is_converted(ctx: Ctx, alias: str) -> None:
    from services.trade_min.repository import get_repository
    opp = await (await get_repository()).get(ctx.ids[alias])
    assert _value(opp.status).upper() == "CONVERTED", opp.status


@step(r'a negotiation "([^"]+)" that fails after the maximum rounds')
async def no_agreement(ctx: Ctx, _alias: str) -> None:
    from agents.negotiation_agent.schemas import NegotiationPolicy
    from .steps5 import standby
    await standby(ctx, "S2", "980", "80", None)
    policy = NegotiationPolicy()
    await make_session(ctx, "ROUND", round_no=policy.max_rounds)
    await _ok(ctx, "POST", f"/negotiation-agent/negotiations/{ctx.ids['N']}/round", {"counter_price": 700.0, "party": "buyer", "inbound_message": "Our last price is USD 700 per MT."})


@step(r"the exception is analysed")
async def analysed(ctx: Ctx) -> None:
    from shared.orchestration import deal_watcher
    ctx.set_env("DEAL_WATCHER_ENABLED", "true")
    await deal_watcher.sweep_stalled_deals(_now())
    await ctx.settle()
    assert await _exceptions(ctx), "the unfunded escrow raised nothing"


@step(r"an e-mail is composed for both parties")
async def both_told(ctx: Ctx) -> None:
    told = {m["to"] for m in await _all_mail(ctx) if "cancel" in (m["subject"] + m["body"]).lower()}
    assert {ctx.ids["buyer_mail"], ctx.ids["supplier_mail"]} <= told, told


class _Lines(logging.Handler):
    def __init__(self) -> None:
        super().__init__(logging.WARNING)
        self.lines: list[str] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.lines.append(record.getMessage())


@step(r"a warning about local storage is logged")
async def warned(ctx: Ctx) -> None:
    """Rendered once more with the log open: the fallback says so every time."""
    lines = _Lines()
    root = logging.getLogger()
    root.addHandler(lines)
    try:
        await _ok(ctx, "POST", "/docugen/documents", {"deal_id": _deal_id(ctx), "doc_type": "PL"})
    finally:
        root.removeHandler(lines)
    assert any(("local" in line.lower() or "database instead" in line.lower()) and "drive" in line.lower() for line in lines.lines), lines.lines[:5]


@step(r"no simulated opportunity is returned")
async def nothing_made_up(ctx: Ctx) -> None:
    assert ctx.response is not None
    body = ctx.response.json()
    rows = body if isinstance(body, list) else body.get("opportunities") or []
    assert not [o for o in rows if "simul" in str(o.get("source", "")).lower() or "mock" in str(o.get("source", "")).lower()], rows[:1]
    assert not rows, f"{len(rows)} opportunities without any price source"


@step(r"the backend starts without the escrow credentials")
async def starts_without(ctx: Ctx) -> None:
    from .steps_risk3 import app_starts
    for name in ("TAZAPAY_API_KEY", "TAZAPAY_API_SECRET", "ESCROW_COM_API_KEY", "ESCROW_COM_EMAIL"):
        ctx.set_env(name, "")
    await app_starts(ctx)


@step(r"the startup is refused")
async def startup_refused(ctx: Ctx) -> None:
    assert ctx.extra["refused"] and ctx.extra["checks"].get("escrow_provider") == "fail", ctx.extra["checks"]


_USED = (timedelta, uuid4)
