"""Production-risk steps for money: crashes, duplicates, two people at once, providers doing the unexpected."""
from __future__ import annotations

import asyncio
import json
import os
import re
from datetime import datetime, timedelta, timezone
from typing import Any
from uuid import uuid4

import httpx

from . import seed as fx
from .engine import PERSONAS, Ctx, NotAutomated, step
from .steps import _approve, _deal, _deal_id, _exceptions, _gate_exists, _gates, _hold, _ledger, _signed, _value, natural_gate


def _now() -> datetime:
    return datetime.now(timezone.utc)


async def _publish(ctx: Ctx, topic: str, payload: dict[str, Any]) -> None:
    from shared.bus import get_publisher
    from shared.domain.events import DomainEvent, EventTopic
    await get_publisher().publish(DomainEvent(topic=EventTopic(topic), deal_id=_deal_id(ctx), payload=payload))
    await ctx.settle()


def like_a_database(ctx: Ctx) -> None:
    """The in-memory store answers at once; a database takes a moment, and that moment is where two
    requests meet. Every read of the money and approval stores waits a little here."""
    from services.escrow_guard.repository import get_repository as escrow
    from services.hitl_approval.repository import get_repository as approvals
    for repo in (escrow(), approvals()):
        for name in dir(repo):
            if name.startswith(("get", "list")) and callable(getattr(repo, name)):
                real = getattr(repo, name)

                async def slow(*args: Any, _real: Any = real, **kwargs: Any) -> Any:
                    await asyncio.sleep(0.003)
                    return await _real(*args, **kwargs)

                setattr(repo, name, slow)
                ctx.undo.append(lambda repo=repo, name=name: repo.__dict__.pop(name, None))


async def _set_deal_status(ctx: Ctx, status: str) -> None:
    from services.deals.repository import get_repository
    from shared.domain.enums import DealStatus
    await get_repository().set_fields(_deal_id(ctx), {"status": DealStatus(status).value})
    if _value((await _deal(ctx)).status) != status:
        await get_repository().save((await _deal(ctx)).model_copy(update={"status": DealStatus(status)}))
    assert _value((await _deal(ctx)).status) == status


async def nothing_released(ctx: Ctx) -> None:
    """A seeded later stage has T1 released; these cases start before that."""
    tranches = [t.model_copy(update={"status": "PENDING", "released_at": None, "claim": None}) for t in (await _hold(ctx)).tranches]
    from services.escrow_guard.repository import get_repository
    repo = get_repository()
    hold = (await _hold(ctx)).model_copy(update={"tranches": tranches, "released_total": 0.0, "fees_total": 0.0})
    if isinstance(repo._holds, dict):
        from shared.record_merge import remember
        repo._holds[hold.escrow_id] = remember(hold)
    else:
        await repo._holds.replace_one({"escrow_id": hold.escrow_id}, hold.model_dump(mode="json"))
    assert (await _hold(ctx)).released_total == 0


def simulated(ctx: Ctx) -> dict[str, Any]:
    """The deal's escrow on the provider simulator."""
    from services.escrow_sandbox import tazapay
    return tazapay.STATE.escrows[ctx.ids["ESC_REF"]]


def sent_documents(ctx: Ctx, tranche: str) -> list[dict[str, Any]]:
    out = []
    for doc in simulated(ctx)["transaction_documents"]:
        meta = doc.get("metadata") or {}
        meta = json.loads(meta) if isinstance(meta, str) else meta
        if meta.get("tranche_id") == tranche:
            out.append(doc)
    return out


async def tazapay_event(ctx: Ctx, kind: str = "escrow.funded", data: dict[str, Any] | None = None, *, age_hours: float = 0.0) -> httpx.Response:
    """A signed webhook as Tazapay sends it."""
    created = (_now() - timedelta(hours=age_hours)).strftime("%Y-%m-%dT%H:%M:%SZ")
    raw = json.dumps({"id": f"evt_{uuid4().hex[:16]}", "object": "event", "type": kind, "created_at": created,
                      "data": data if data is not None else dict(simulated(ctx))}).encode()
    return await ctx.call("POST", "/escrow-guard/webhooks/tazapay", content=raw, persona="anonymous",
                          headers={"content-type": "application/json", **_signed("tazapay", raw, "valid")})


async def provider_received(ctx: Ctx, amount: float, currency: str = "USD") -> None:
    esc = simulated(ctx)
    esc.update(amount_paid=round(amount * 100), payment_status="paid" if amount * 100 >= esc["amount"] else "partially_paid")
    if currency != "USD":
        esc.update(invoice_currency=currency, holding_currency=currency)
    await tazapay_event(ctx)


# --- 9.1 money that must never be lost or doubled ---------------------------

@step(r'the provider pays out tranche "(T\d)" and the process stops before the ledger is written')
async def crash_after_payout(ctx: Ctx, tranche: str) -> None:
    from services.escrow_guard import service
    from services.escrow_guard.schemas import ReleaseTrancheRequest
    await nothing_released(ctx)
    real = service._mark_submitted

    async def stopped(*_args: Any, **_kwargs: Any) -> None:
        raise asyncio.CancelledError("automation: the process stopped")
    service._mark_submitted = stopped
    try:
        await service.release_tranche(ctx.ids["ESC"], ReleaseTrancheRequest(tranche_id=tranche, proof_refs=["qa"]))
    except asyncio.CancelledError:
        pass
    finally:
        service._mark_submitted = real
    assert sent_documents(ctx, tranche), "the provider was never asked"
    assert next(t for t in (await _hold(ctx)).tranches if t.tranche_id == tranche).status == "PENDING"


async def _journal(ctx: Ctx) -> Any:
    from services.escrow_guard.journal import build_journal
    return await build_journal(_deal_id(ctx))


@step(r'the journal has exactly (\d+) entry for tranche "(T\d)"')
async def journal_tranche(ctx: Ctx, n: str, tranche: str) -> None:
    rows = [e for e in (await _journal(ctx)).entries if e.event == f"tranche_released:{tranche}"]
    assert len(rows) == int(n), f"{len(rows)} journal entries for {tranche}"


@step(r'the provider "payoneer" sends the payout COMPLETED webhook (\d+) times concurrently')
async def webhook_storm(ctx: Ctx, n: str) -> None:
    like_a_database(ctx)
    raw = json.dumps({"ext_ref": ctx.ids["PAY_REF"], "status": "COMPLETED", "event_id": f"p-{ctx.ids['uid']}"}).encode()
    headers = {"content-type": "application/json", **_signed("payoneer", raw, "valid")}
    ctx.extra["acted"] = True
    answers = await asyncio.gather(*(ctx.client.post("/escrow-guard/webhooks/payout", content=raw, headers=headers) for _ in range(int(n))))
    assert all(a.status_code == 200 for a in answers), [a.text[:200] for a in answers]
    await ctx.settle()


@step(r'exactly (\d+) payout is "([^"]+)"')
async def payouts_at(ctx: Ctx, n: str, status: str) -> None:
    from services.escrow_guard.repository import get_repository
    rows = [p for p in await get_repository().list_payouts_by_deal(_deal_id(ctx)) if p.status == status]
    assert len(rows) == int(n), f"{len(rows)} payouts at {status}"


@step(r'exactly (\d+) e-mails? containing "([^"]+)" (?:is|are) composed for the "([^"]+)"')
async def exactly_mails(ctx: Ctx, n: str, text: str, party: str) -> None:
    to = ctx.ids["buyer_mail" if party == "buyer" else "supplier_mail"]
    hit = [m for m in ctx.emails if m["to"] == to and text.lower() in m["subject"].lower()]
    if not hit:
        hit = [m for m in ctx.emails if m["to"] == to and text.lower() in m["body"].lower()]
    assert len(hit) == int(n), f"{len(hit)} e-mails with {text!r} to the {party}: {[m['subject'] for m in ctx.emails]}"


async def decide_together(ctx: Ctx, who: list[tuple[str, str]]) -> list[int]:
    """(persona, approval id) pairs, all pressed at the same moment."""
    like_a_database(ctx)
    ctx.extra["acted"] = True
    answers = await asyncio.gather(*(ctx.client.post(
        f"/hitl-approval/approvals/{gate}/resolve", json={"decision": "APPROVE", "resolved_by": persona},
        headers=PERSONAS[persona]) for persona, gate in who))
    await ctx.settle()
    ctx.extra["answers"] = [a.status_code for a in answers]
    ctx.response = answers[-1]
    return ctx.extra["answers"]


@step(r'"([^"]+)" and "([^"]+)" approve the gate at the same moment')
async def both_approve(ctx: Ctx, one: str, two: str) -> None:
    gate = (await _gates(ctx, None, "PENDING"))
    wanted = [g for g in gate if g.approval_id == ctx.ids.get("APPR")] or gate
    await decide_together(ctx, [(one, wanted[0].approval_id), (two, wanted[0].approval_id)])


@step(r"exactly one call answers (\d+)")
async def one_answers(ctx: Ctx, code: str) -> None:
    assert ctx.extra["answers"].count(int(code)) == 1, ctx.extra["answers"]


@step(r"the other call answers (\d+)")
async def other_answers(ctx: Ctx, code: str) -> None:
    assert sorted(ctx.extra["answers"]) == sorted([200, int(code)]), ctx.extra["answers"]


@step(r"the second call answers (\d+)")
async def second_answers(ctx: Ctx, code: str) -> None:
    assert ctx.response is not None and ctx.response.status_code == int(code), ctx.response.text[:200] if ctx.response else None


@step(r'the provider receives exactly (\d+) release request for tranche "(T\d)"')
@step(r'(?:the provider has|there is) exactly (\d+) release request for tranche "(T\d)"')
async def release_requests(ctx: Ctx, n: str, tranche: str) -> None:
    assert len(sent_documents(ctx, tranche)) == int(n), f"{len(sent_documents(ctx, tranche))} submissions of {tranche}"


@step(r'tranche "(T\d)" is submitted exactly once')
async def submitted_once(ctx: Ctx, tranche: str) -> None:
    await release_requests(ctx, "1", tranche)
    assert next(t for t in (await _hold(ctx)).tranches if t.tranche_id == tranche).status in ("SUBMITTED", "RELEASED")


@step(r"the buyer's payment is reported by the webhook and by the poll at the same moment")
async def paid_twice(ctx: Ctx) -> None:
    from services.escrow_guard.service import poll_provider
    from services.escrow_sandbox.main import buyer_pays
    await buyer_pays("tazapay", ctx.ids["ESC_REF"])
    like_a_database(ctx)
    await asyncio.gather(tazapay_event(ctx), poll_provider(ctx.ids["ESC"]), poll_provider(ctx.ids["ESC"]))
    await ctx.settle()


@step(r'a "REFUND_ESCROW" gate and a "RELEASE_SUPPLIER_PAYOUT" gate are approved at the same moment')
async def refund_and_payout(ctx: Ctx) -> None:
    refund = await _gate_exists(ctx, "REFUND_ESCROW", amount=7500.0, payload={
        "deal_id": _deal_id(ctx), "escrow_id": ctx.ids["ESC"], "reason": "automation"})
    payout = await _gate_exists(ctx, "RELEASE_SUPPLIER_PAYOUT", amount=17325.0, payload={
        "deal_id": _deal_id(ctx), "payee_id": f"SUP-{ctx.ids['uid']}", "amount": 17325.0, "idempotency_key": f"race-{ctx.ids['uid']}"})
    ctx.extra["race"] = [refund.approval_id, payout.approval_id]
    await decide_together(ctx, [("staff", refund.approval_id), ("staff2", payout.approval_id)])


async def _money_out(ctx: Ctx) -> float:
    ledger = await _ledger(ctx)
    return round(ledger.refunded_total + ledger.payouts_total + ledger.payouts_pending, 2)


@step(r"the money that leaves the escrow and PortLess is at most ([\d.]+)")
async def money_out_at_most(ctx: Ctx, limit: str) -> None:
    assert await _money_out(ctx) <= float(limit) + 0.01, f"{await _money_out(ctx)} left"


@step(r"exactly one of the two callbacks completes")
async def one_callback(ctx: Ctx) -> None:
    from services.hitl_approval.repository import get_repository
    states = [(await get_repository().get(a)).callback_state for a in ctx.extra["race"]]
    assert states.count("DONE") == 1, states


# --- the whole flow, played through the real gates --------------------------

_STEPS_TO = ["funded", "po", "qc", "freight", "arrived", "paid1", "t3", "delivered", "accepted", "settled"]


async def approve_all(ctx: Ctx, action: str, *, required: bool = True) -> None:
    waiting = await _gates(ctx, action, "PENDING")
    for _ in range(100 if required else 0):  # with several deals moving at once "nothing is running" never comes
        if waiting:
            break
        await asyncio.sleep(0.1)
        waiting = await _gates(ctx, action, "PENDING")
    if required:
        assert waiting, f"no pending {action}; {[(g.action, g.status) for g in await _gates(ctx)]}"
    for gate in waiting:
        await ctx.call("POST", f"/hitl-approval/approvals/{gate.approval_id}/resolve", persona="staff",
                       json_body={"decision": "APPROVE", "resolved_by": "staff"})
        assert ctx.response is not None and ctx.response.status_code == 200, ctx.response.text[:300]


async def finish_payouts(ctx: Ctx) -> None:
    from .steps4 import _complete_payouts
    for _ in range(6):
        await _complete_payouts(ctx)
        if not await _gates(ctx, "RELEASE_SUPPLIER_PAYOUT", "PENDING"):
            return
        await approve_all(ctx, "RELEASE_SUPPLIER_PAYOUT")


async def order_of(ctx: Ctx, kind: str) -> Any:
    from services.shield_link.repository import get_repository
    rows = [o for o in await get_repository().list_by_deal(_deal_id(ctx)) if o.order_type == kind and o.status not in ("FAILED", "CANCELLED")]
    assert rows, f"no {kind} order"
    return sorted(rows, key=lambda o: o.created_at)[-1]


async def milestone(ctx: Ctx, name: str) -> None:
    order = await order_of(ctx, "FREIGHT")
    ctx.ids["FRT"], ctx.ids["FRT_REF"] = order.tpo_id, order.ext_ref
    await ctx.call("POST", f"/shield-link/freight/{order.ext_ref}/milestone", persona="staff",
                   json_body={"milestone": name, "note": "automation"})
    assert ctx.response is not None and ctx.response.status_code == 200, ctx.response.text[:300]


async def inspector_passes(ctx: Ctx, mt: float | None = None) -> None:
    order = await order_of(ctx, "QC")
    ctx.ids["QC"], ctx.ids["QC_REF"] = order.tpo_id, order.ext_ref
    await inspector_says(ctx, "PASS", container_numbers=["CONT-1"], seal_numbers=["SEAL-1"], loaded_quantity_mt=mt or ctx.ids["qty"],
                         loaded_hs_code=fx.HS_CODE, photos=["https://photos.invalid/1.jpg"])


async def inspector_says(ctx: Ctx, result: str, **extra: Any) -> None:
    """The result as staff enter it from the inspector's portal; works for every provider."""
    await ctx.call("POST", f"/shield-link/qc/{ctx.ids['QC_REF']}/status", persona="staff", json_body={
        "status": "REPORT_ISSUED", "result": result, "crf_hash": "crf-qa", "report_url": "https://reports.invalid/qc.pdf", **extra})
    assert ctx.response is not None and ctx.response.status_code < 300, ctx.response.text[:300]


async def drive(ctx: Ctx, to: str) -> None:
    """From an unpaid escrow to ``to`` with the real gates, providers on their simulators."""
    from services.escrow_sandbox.main import buyer_pays
    from .steps import _reply  # noqa: F401 — the thread exists, no reply is needed here
    done = ctx.extra.setdefault("driven", [])
    for name in _STEPS_TO[:_STEPS_TO.index(to) + 1]:
        if name in done:
            continue
        if name == "funded":
            await buyer_pays("tazapay", ctx.ids["ESC_REF"])
            await tazapay_event(ctx)
        elif name == "po":
            await approve_all(ctx, "ISSUE_PO")
            await approve_all(ctx, "RELEASE_ESCROW_TRANCHE")
        elif name == "qc":
            await inspector_passes(ctx)
            await approve_all(ctx, "RELEASE_ESCROW_TRANCHE")
        elif name == "freight":
            await approve_all(ctx, "BOOK_FREIGHT")
            await approve_all(ctx, "FILE_CUSTOMS")
        elif name == "arrived":
            await milestone(ctx, "ARRIVED")
        elif name == "paid1":
            await finish_payouts(ctx)
        elif name == "t3":
            await approve_all(ctx, "RELEASE_ESCROW_TRANCHE")
            await finish_payouts(ctx)
        elif name == "delivered":
            await milestone(ctx, "DELIVERED")
        elif name == "accepted":
            from services.escrow_guard.schemas import AcceptEscrowRequest
            from services.escrow_guard.service import accept_escrow
            await accept_escrow(ctx.ids["ESC"], AcceptEscrowRequest(accepted_by="qa-buyer"))
            await ctx.settle()
        elif name == "settled":
            await finish_payouts(ctx)
        done.append(name)
        await ctx.settle()


_DRIVEN = {"escrow funded": "funded", "T1 released": "po", "T2 released": "qc", "first payout completed": "paid1", "T3 released": "t3",
           "buyer accepted": "accepted", "settled and paid": "settled"}


@step(r'a deal "([^"]+)" driven to "([^"]+)" from fixture "([^"]+)"')
async def driven_to(ctx: Ctx, alias: str, target: str, fixture: str) -> None:
    ctx.ids.update(await fx.seed_deal("ESCROW_PENDING", fixture))
    ctx.ids[alias] = ctx.ids["D"]
    if target in _DRIVEN:
        await drive(ctx, _DRIVEN[target])
        return
    assert target == "refunded after a QC failure", target
    await drive(ctx, "po")
    order = await order_of(ctx, "QC")
    ctx.ids["QC_REF"] = order.ext_ref
    await inspector_says(ctx, "FAIL")
    await ctx.call("POST", f"/escrow-guard/escrows/{ctx.ids['ESC']}/request-refund", persona="staff", json_body={"reason": "failed inspection"})
    await approve_all(ctx, "REFUND_ESCROW")
    assert (await _hold(ctx)).status == "REFUNDED"


@step(r"the sum of released tranches is at most the principal")
async def released_at_most(ctx: Ctx) -> None:
    hold = await _hold(ctx)
    total = sum(t.amount or 0 for t in hold.tranches if t.status == "RELEASED")
    assert total <= hold.amount + 0.01 and abs(total - hold.released_total) < 0.01, (total, hold.released_total)
    assert total > 0 or "po" not in ctx.extra.get("driven", []), "nothing was released"


@step(r"the payouts are at most the net funds received")
async def payouts_at_most(ctx: Ctx) -> None:
    ledger = await _ledger(ctx)
    assert ledger.payouts_total + ledger.payouts_pending <= ledger.net_to_portless + 0.01, (ledger.payouts_total, ledger.net_to_portless)
    assert ledger.reconciled, ledger.issues


@step(r"the journal trial balance is zero")
async def trial_balance(ctx: Ctx) -> None:
    journal = await _journal(ctx)
    assert journal.entries and journal.balanced and abs(journal.debits_total - journal.credits_total) < 0.01, journal.issues
    assert abs(sum(journal.balances.values())) < 0.01, journal.balances


@step(r"the escrow trust account equals the funds still held")
async def trust_account(ctx: Ctx) -> None:
    journal, ledger = await _journal(ctx), await _ledger(ctx)
    held = round(ledger.principal - ledger.released_total - ledger.refunded_total, 2)
    assert abs(journal.balances["escrow_trust"] - held) < 0.01, (journal.balances, held)


@step(r"the provider's statement shows a ([\d.]+)% fee on tranche \"(T\d)\" instead of ([\d.]+)%")
async def higher_fee(ctx: Ctx, actual: str, tranche: str, _assumed: str) -> None:
    await natural_gate(ctx, "RELEASE_ESCROW_TRANCHE")
    await _approve(ctx, "staff", "RELEASE_ESCROW_TRANCHE")
    amount = next(t.amount for t in (await _hold(ctx)).tranches if t.tranche_id == tranche)
    ctx.extra["fee"] = round(amount * float(actual) / 100, 2)
    await ctx.call("POST", f"/escrow-guard/deals/{_deal_id(ctx)}/fees", persona="staff",
                   json_body={"kind": "escrow", "amount_usd": ctx.extra["fee"], "ref": "statement-qa"})
    assert ctx.response is not None and ctx.response.status_code < 300, ctx.response.text[:300]


@step(r"the ledger books the provider's actual fee")
async def fee_booked(ctx: Ctx) -> None:
    ledger = await _ledger(ctx)
    assert abs(ledger.fees_total + ledger.portless_costs.get("escrow_fee_extra", 0) - ctx.extra["fee"]) < 0.01 or \
        abs(sum(v for k, v in ledger.portless_costs.items() if "fee" in k) + ledger.fees_total - ctx.extra["fee"]) < 0.01, (ledger.fees_total, ledger.portless_costs)


@step(r"the payout provider's statement does not contain that payout")
async def payout_unknown(ctx: Ctx) -> None:
    from shared.connectors.payments import PayoneerConnector

    async def status(_self: Any, ext_ref: str) -> dict[str, Any]:
        return {"ext_ref": ext_ref, "status": "NOT_FOUND"} if ext_ref == ctx.ids["PAY_REF"] else {"ext_ref": ext_ref, "status": "COMPLETED"}
    ctx.patch(PayoneerConnector, "status", status)


@step(r"the daily reconciliation runs")
async def recon(ctx: Ctx) -> None:
    from shared.orchestration import provider_reconciliation
    ctx.undo.append(provider_reconciliation.reset_for_tests)
    ctx.extra["recon"] = await provider_reconciliation.run()
    await ctx.settle()


@step(r'the digest lists the deal under "([^"]+)"')
async def digest_lists(ctx: Ctx, heading: str) -> None:
    from shared.orchestration import digest
    data = await digest.build_digest()
    if heading == "reconciliation breaks":  # other cases leave breaks too, and the text names the first eight
        assert _deal_id(ctx) in data["reconciliation_breaks"], data["reconciliation_breaks"]
        data["reconciliation_breaks"] = [_deal_id(ctx)]
    text = digest.render_digest_text(data).lower()
    lines = [line for line in text.splitlines() if heading.lower() in line]
    assert lines and any(_deal_id(ctx).lower() in line for line in lines), f"digest lines: {lines}"


@step(r"no PI is issued")
async def no_pi(ctx: Ctx) -> None:
    from services.dealmaker.repository import get_repository
    assert await get_repository().get_pi_by_deal(_deal_id(ctx)) is None


@step(r"the realised margin estimate drops below the margin floor")
async def margin_drops(ctx: Ctx) -> None:
    assert ctx.response is not None
    margin = ctx.response.json()["margin"]
    assert margin and margin["margin_estimate_pct"] < margin["margin_floor_pct"], ctx.response.json()


# --- 9.2 providers doing the unexpected -------------------------------------

@step(r"the provider (?:reports|reported) ([\d.]+) received for the escrow")
async def reports_received(ctx: Ctx, amount: str) -> None:
    await provider_received(ctx, float(amount))


@step(r'the provider reports ([\d.]+) received in "([^"]+)"')
async def reports_currency(ctx: Ctx, amount: str, currency: str) -> None:
    await provider_received(ctx, float(amount), currency)


@step(r'a pending gate "([^"]+)" exists for ([\d.]+)')
async def gate_for_amount(ctx: Ctx, action: str, amount: str) -> None:
    found = [g.financial_impact_usd for g in await _gates(ctx, action, "PENDING")]
    assert any(abs(float(f or 0) - float(amount)) < 0.01 for f in found), f"{action} gates for {found}"


@step(r"the provider reports the escrow expired")
async def reports_expired(ctx: Ctx) -> None:
    simulated(ctx)["status"] = "expired"
    await tazapay_event(ctx, "escrow.expired")


@step(r'deal "([^"]+)" is driven to "PO_ISSUED"')
async def driven_po(ctx: Ctx, _alias: str) -> None:
    await drive(ctx, "funded")
    await approve_all(ctx, "ISSUE_PO")
    ctx.extra["driven"].append("po")
    assert await _gates(ctx, "RELEASE_ESCROW_TRANCHE", "PENDING"), "no T1 gate after the PO"


@step(r'tranche "(T\d)" is submitted to the provider')
async def submitted(ctx: Ctx, tranche: str) -> None:
    from services.escrow_sandbox import tazapay
    ctx.patch(tazapay.STATE, "auto_verify", False)
    await _approve(ctx, "staff", "RELEASE_ESCROW_TRANCHE")
    assert next(t for t in (await _hold(ctx)).tranches if t.tranche_id == tranche).status == "SUBMITTED"


@step(r'the provider marks the document for tranche "(T\d)" refused')
async def refused(ctx: Ctx, tranche: str) -> None:
    for doc in sent_documents(ctx, tranche):
        doc["status"] = "failed"
    await tazapay_event(ctx, "document.failed")


@step(r'the provider reports tranche "(T\d)" paid out')
async def paid_unasked(ctx: Ctx, tranche: str) -> None:
    simulated(ctx)["transaction_documents"].append({"id": f"doc_{uuid4().hex[:12]}", "object": "document", "status": "verified",
                                                    "metadata": {"tranche_id": tranche}})
    await tazapay_event(ctx, "document.verified")


@step(r'tranche "(T\d)" does not have status "([^"]+)"')
async def tranche_not(ctx: Ctx, tranche: str, status: str) -> None:
    found = next(t for t in (await _hold(ctx)).tranches if t.tranche_id == tranche)
    assert found.status != status, f"{tranche} is {found.status}"


@step(r'deal "([^"]+)" was cancelled with reason "([^"]+)"')
async def was_cancelled(ctx: Ctx, _alias: str, _reason: str) -> None:
    await _set_deal_status(ctx, "CANCELLED")


@step(r'the connector "tazapay" recovers and the gate is retried with its approval')
async def recovers(ctx: Ctx) -> None:
    while ctx.undo and "acted" in ctx.extra and getattr(ctx.undo[-1], "__closure__", None):
        ctx.undo.pop()()  # put the working connector back
    await _retry(ctx)


async def _retry(ctx: Ctx) -> None:
    await ctx.call("POST", f"/hitl-approval/approvals/{ctx.ids['APPR']}/retry", persona="staff")
    assert ctx.response is not None and ctx.response.status_code == 200, ctx.response.text[:300]


@step(r"a delayed webhook reports ([\d.]+) received")
async def delayed_webhook(ctx: Ctx, amount: str) -> None:
    old = {**simulated(ctx), "amount_paid": round(float(amount) * 100), "payment_status": "partially_paid", "partially_paid": True}
    await tazapay_event(ctx, "escrow.partially_funded", old)


# --- 9.3 gates under pressure ------------------------------------------------

@step(r'deal "([^"]+)" was moved to "([^"]+)"')
async def was_moved(ctx: Ctx, _alias: str, status: str) -> None:
    from services.escrow_sandbox import tazapay
    if status == "NEGOTIATION_FAILED":
        from .steps2 import make_session
        await make_session(ctx, "FAILED")
    await _set_deal_status(ctx, status)
    ctx.extra["asked"] = len(tazapay.STATE.requests)


@step(r"no money is requested from any provider")
async def no_money(ctx: Ctx) -> None:
    from services.escrow_guard.repository import get_repository
    from services.escrow_sandbox import tazapay
    since = [r["path"] for r in tazapay.STATE.requests[ctx.extra.get("asked", 0):]]
    assert not since, since
    assert not await get_repository().list_payouts_by_deal(_deal_id(ctx)), "a payout was made"


@step(r'the pending "([^"]+)" gate expired (\d+) hours? ago')
async def gate_expired(ctx: Ctx, action: str, hours: str) -> None:
    from services.hitl_approval.repository import get_repository
    await natural_gate(ctx, action)
    gate = (await _gates(ctx, action, "PENDING"))[0]
    ctx.ids["APPR"] = gate.approval_id
    record = await get_repository().get(gate.approval_id)
    assert record.autonomy_level == "L1", record.autonomy_level
    await get_repository().save(record.model_copy(update={"expires_at": _now() - timedelta(hours=int(hours))}))


@step(r'the Kill Switch is turned on while the "([^"]+)" callback is running')
async def paused_mid_callback(ctx: Ctx, action: str) -> None:
    from services.hitl_approval import service
    from shared.orchestration import kill_switch
    await natural_gate(ctx, action)
    real = service.execute_callback

    async def paused_first(*args: Any, **kwargs: Any) -> Any:
        await kill_switch.pause("staff2", "automation: stop")
        return await real(*args, **kwargs)
    service.execute_callback = paused_first
    try:
        await _approve(ctx, "staff", action)
        await ctx.settle()
    finally:
        service.execute_callback = real
    assert ctx.response is not None and ctx.response.status_code == 200, ctx.response.text[:300]


@step(r"the Kill Switch is turned off and the gate is retried with its approval")
async def resumed(ctx: Ctx) -> None:
    from shared.orchestration import kill_switch
    await kill_switch.resume("staff2", "automation: go on")
    await _retry(ctx)


@step(r"the Kill Switch is on")
async def switch_on(ctx: Ctx) -> None:
    from shared.orchestration import kill_switch
    await kill_switch.pause("staff2", "automation: stop")


@step(r'"([^"]+)" approves the pending "([^"]+)" gate from (?:one|a second) session')
async def from_session(ctx: Ctx, persona: str, action: str) -> None:
    await _approve(ctx, persona, action)


@step(r'the gate "([^"]+)" still needs (\d+) approval')
async def still_needs(ctx: Ctx, action: str, n: str) -> None:
    gate = (await _gates(ctx, action, "PENDING"))[0]
    assert gate.required_approvals - len(gate.approvals) == int(n), (gate.required_approvals, gate.approvals)


@step(r"a payout of ([\d.]+) was made after the gate was created")
async def paid_since(ctx: Ctx, amount: str) -> None:
    await fx.add_payout(ctx.ids, float(amount), "COMPLETED")


@step(r"the payout is refused because only ([\d.]+) is available")
async def payout_refused(ctx: Ctx, amount: str) -> None:
    rows = await _exceptions(ctx)
    said = [str((r.context or {}).get("error") or "") for r in rows]
    assert any(f"available {amount}" in s for s in said), said
    from services.escrow_guard.repository import get_repository
    assert len(await get_repository().list_payouts_by_deal(_deal_id(ctx))) == 1


@step(r"a new payout gate for the available amount is created")
async def new_payout_gate(ctx: Ctx) -> None:
    ledger = await _ledger(ctx)
    gates = await _gates(ctx, "RELEASE_SUPPLIER_PAYOUT", "PENDING")
    assert gates and abs(gates[0].financial_impact_usd - ledger.available_for_payout) < 0.01, ([g.financial_impact_usd for g in gates], ledger.available_for_payout)


@step(r'"([^"]+)" is removed from AUTH_PORTLESS_EMAILS')
async def removed_from_staff(ctx: Ctx, persona: str) -> None:
    await natural_gate(ctx, "RELEASE_ESCROW_TRANCHE")
    gone = PERSONAS[persona]["X-User-Email"]  # type: ignore[index]
    left = ",".join(e for e in os.environ["AUTH_PORTLESS_EMAILS"].split(",") if e != gone)
    ctx.set_env("AUTH_PORTLESS_EMAILS", left)
    from services.auth.config import settings
    ctx.patch(settings, "portless_emails_raw", left)


# --- the older money cases ----------------------------------------------------

@step(r"the deal is driven to settlement")
async def to_settlement(ctx: Ctx) -> None:
    ctx.extra["driven"] = ["funded", "po", "qc", "freight", "arrived"]
    await finish_payouts(ctx)
    ctx.extra["driven"].append("paid1")
    if not await _gates(ctx, "RELEASE_ESCROW_TRANCHE", "PENDING"):
        from shared.orchestration import continuations
        await continuations._tranche_gate(await _deal(ctx), "CLEARED", ["proof-qa"], "automation")
    await drive(ctx, "settled")


@step(r'the payout gate amounts in order are "([^"]+)"')
async def payout_amounts(ctx: Ctx, wanted: str) -> None:
    gates = sorted(await _gates(ctx, "RELEASE_SUPPLIER_PAYOUT"), key=lambda g: g.created_at)
    assert [round(g.financial_impact_usd, 2) for g in gates] == [float(x) for x in wanted.split(",")], [g.financial_impact_usd for g in gates]


@step(r"the deal's escrow has (released more than the principal|a tranche sum that differs|payouts above net funds received)")
async def corrupted(ctx: Ctx, what: str) -> None:
    from services.escrow_guard.repository import get_repository
    if what.startswith("payouts"):
        await fx.add_payout(ctx.ids, 19000.0, "COMPLETED")
        return
    hold = await _hold(ctx)
    total = 26000.0 if what.startswith("released") else hold.released_total + 100
    await get_repository().save_hold(hold.model_copy(update={"released_total": total}))


@step(r'no e-mail to the (buyer|supplier) contains "([^"]+)", "([^"]+)" or "([^"]+)"')
async def never_names(ctx: Ctx, party: str, _name: str, one: str, two: str) -> None:
    from .steps import _all_mail
    other = ctx.ids["supplier_company" if party == "buyer" else "buyer_company"]
    mails = [m for m in await _all_mail(ctx) if m["to"] == ctx.ids[f"{party}_mail"]]
    assert mails, f"no e-mail to the {party}"
    for m in mails:
        text = m["subject"] + m["body"]
        assert not any(w in text for w in (other, one, two)), f"{m['subject']} names the other side"


@step(r'a gate for tranche "(T\d)" is pending')
async def gate_for_tranche(ctx: Ctx, tranche: str) -> None:
    from services.hitl_approval.repository import get_repository
    rows = [await get_repository().get(g.approval_id) for g in await _gates(ctx, "RELEASE_ESCROW_TRANCHE", "PENDING")]
    assert any(r.callback_payload.get("tranche_id") == tranche for r in rows), [r.callback_payload for r in rows]


@step(r'a pending gate "CONFIRM_BUYER_ACCEPTANCE" exists on a deal with the window open')
async def acceptance_waiting(ctx: Ctx) -> None:
    from services.escrow_guard.schemas import AcceptEscrowRequest
    from services.escrow_guard.service import request_buyer_acceptance
    ctx.ids.update(await fx.seed_deal("CLEARED", "FX-STD", window_open=True, released=["T1", "T2", "T3"]))
    await request_buyer_acceptance(ctx.ids["ESC"], AcceptEscrowRequest(accepted_by="qa-buyer"))
    await ctx.settle()


@step(r"I call the payout directly for ([\d.]+)")
async def direct_payout(ctx: Ctx, amount: str) -> None:
    from services.escrow_guard.schemas import PayoutRequest
    from services.escrow_guard.service import InvalidDealState, request_payout
    await _refusal(ctx, request_payout(PayoutRequest(deal_id=_deal_id(ctx), payee_id="S", amount=float(amount), idempotency_key=uuid4().hex)), InvalidDealState)


@step(r"I call the buyer acceptance directly")
async def direct_acceptance(ctx: Ctx) -> None:
    from services.escrow_guard.schemas import AcceptEscrowRequest
    from services.escrow_guard.service import InvalidDealState, accept_escrow
    await _refusal(ctx, accept_escrow(ctx.ids["ESC"], AcceptEscrowRequest(accepted_by="qa")), InvalidDealState)


async def _refusal(ctx: Ctx, call: Any, refused_with: type[Exception]) -> None:
    try:
        await call
        ctx.response = httpx.Response(200, json={})
    except refused_with as exc:
        ctx.response = httpx.Response(422, json={"detail": str(exc)})


@step(r"a tranche gate of ([\d.]+) is created with (proof|no proof) and a (reconciled|broken) ledger")
async def tranche_gate(ctx: Ctx, _amount: str, proof: str, ledger: str) -> None:
    from shared.orchestration import continuations
    if ledger == "broken":
        await corrupted(ctx, "a tranche sum that differs")
    await continuations._tranche_gate(await _deal(ctx), "PO_ISSUED", ["proof-qa"] if proof == "proof" else [], "automation")
    await ctx.settle()


@step(r'the gate result is "([^"]+)"')
async def gate_result(ctx: Ctx, status: str) -> None:
    gates = await _gates(ctx, "RELEASE_ESCROW_TRANCHE")
    assert len(gates) == 1 and gates[0].status == status, [(g.status, g.risk_flags) for g in gates]


# --- the live stream -----------------------------------------------------------

class _Stream:
    """One open browser connection to the event stream, on the real application."""

    def __init__(self) -> None:
        self.events: list[dict[str, Any]] = []
        self.gone = asyncio.Event()
        self.task: asyncio.Task[None] | None = None

    async def open(self, ctx: Ctx, path: str) -> None:
        import app as portless_app
        headers = [(k.lower().encode(), v.encode()) for k, v in PERSONAS["staff"].items()]  # type: ignore[union-attr]
        scope = {"type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1", "method": "GET", "scheme": "http", "path": path,
                 "raw_path": path.encode(), "query_string": b"", "headers": [(b"host", b"automation"), *headers],
                 "client": ("127.0.0.1", 1), "server": ("automation", 80), "root_path": ""}
        first = True

        async def receive() -> dict[str, Any]:
            nonlocal first
            if first:
                first = False
                return {"type": "http.request", "body": b"", "more_body": False}
            await self.gone.wait()
            return {"type": "http.disconnect"}

        async def send(message: dict[str, Any]) -> None:
            for line in message.get("body", b"").decode().splitlines():
                if line.startswith("data: {"):
                    self.events.append(json.loads(line[6:]))
        self.task = asyncio.create_task(portless_app.app(scope, receive, send))
        ctx.background.add(self.task)

        def close() -> Any:
            self.gone.set()
            assert self.task is not None
            self.task.cancel()
            return asyncio.gather(self.task, return_exceptions=True)
        ctx.undo.append(close)
        await asyncio.sleep(0.3)


@step(r'I (?:am connected|connect) to "GET (/hitl-approval/stream)"')
async def connected(ctx: Ctx, path: str) -> None:
    ctx.extra["stream"] = _Stream()
    await ctx.extra["stream"].open(ctx, path)


@step(r"a gate is created")
async def gate_created(ctx: Ctx) -> None:
    await _gate_exists(ctx, "ISSUE_PO")


@step(r'an "([^"]+)" event arrives on the stream')
async def event_arrives(ctx: Ctx, kind: str) -> None:
    seen = [e for e in ctx.extra["stream"].events if e["event_type"] == kind and e["approval"]["approval_id"] == ctx.ids["APPR"]]
    assert seen, [e["event_type"] for e in ctx.extra["stream"].events]


@step(r"(\d+) gates were created while I was disconnected")
async def missed_gates(ctx: Ctx, n: str) -> None:
    ctx.extra["missed"] = [(await _gate_exists(ctx, "ISSUE_PO")).approval_id for _ in range(int(n))]


@step(r"I receive the (\d+) buffered events")
async def buffered(ctx: Ctx, n: str) -> None:
    got = [e["approval"]["approval_id"] for e in ctx.extra["stream"].events if e["event_type"] == "approval_created"]
    assert [g for g in got if g in ctx.extra["missed"]] == ctx.extra["missed"] and len(ctx.extra["missed"]) == int(n), got


__all__ = ["drive", "approve_all", "finish_payouts", "re", "NotAutomated"]
