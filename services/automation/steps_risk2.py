"""Production-risk steps, second part: e-mails people really write, supplier quotes, compliance holds."""
from __future__ import annotations

import json
import re
from datetime import datetime, timedelta, timezone
from typing import Any
from uuid import uuid4

from . import seed as fx
from .engine import Ctx, NotAutomated, step
from .steps import _approve, _deal, _deal_id, _exceptions, _gate_exists, _gates, _hold, _value, natural_gate
from .steps2 import _party, _save_board, _session, add_board, llm_off, make_session


def _now() -> datetime:
    return datetime.now(timezone.utc)


async def mail(ctx: Ctx, sender: str, subject: str, text: str, *, headers: dict[str, str] | None = None,
               attachments: list[Any] | None = None, to: str = "trade@portless-qa.invalid") -> Any:
    """An inbound e-mail with its headers and attachments."""
    from services.email_processor.schemas import InboundEmailSource, InboundRawEmail
    from services.email_processor.service import process_inbound
    ctx.extra["acted"] = True
    result = await process_inbound(InboundRawEmail(
        from_address=sender, to_address=to, subject=subject, body_text=text, message_id=f"<{uuid4().hex}@qa.invalid>",
        source=InboundEmailSource.IMAP, received_at=_now(), raw_headers=headers or {}, attachments=attachments or []))
    await ctx.settle()
    ctx.extra["inbound"] = result
    return result


async def inbound(ctx: Ctx) -> Any:
    from services.email_processor.service import get_inbound
    return await get_inbound(ctx.extra["inbound"].inbound_id)


async def from_buyer(ctx: Ctx, text: str, **more: Any) -> Any:
    session = await _session(ctx)
    if session is None:
        await make_session(ctx, "ROUND")
        session = await _session(ctx)
    ctx.extra["round_before"] = session.round_no
    return await mail(ctx, ctx.ids["buyer_mail"], f"Re: your offer [NEG:{ctx.ids['N']}]", text, **more)


# --- 9.4 e-mails -------------------------------------------------------------

@step(r'deal "([^"]+)" is driven to "PI_SENT"')
async def at_pi_sent(ctx: Ctx, alias: str) -> None:
    ctx.ids.update(await fx.seed_deal("PI_SENT"))
    ctx.ids[alias] = ctx.ids["D"]


@step(r'the buyer replies "([^"]+)"')
async def buyer_says(ctx: Ctx, text: str) -> None:
    await from_buyer(ctx, text)


@step(r'the supplier replies "([^"]+)"')
async def supplier_says(ctx: Ctx, text: str) -> None:
    if await _session(ctx) is None:
        await make_session(ctx, "ROUND")
    await mail(ctx, ctx.ids["supplier_mail"], f"Re: your order [NEG:{ctx.ids['N']}]", ctx.fill(text))


@step(r'the negotiation status is not "([^"]+)"')
async def not_status(ctx: Ctx, status: str) -> None:
    session = await _session(ctx)
    assert session is not None and session.status != status, session.status if session else None


@step(r"PortLess offered the buyer ([\d.]+)(?: and then ([\d.]+))?")
async def offered(ctx: Ctx, first: str, then: str | None) -> None:
    last = float(then or first)
    await make_session(ctx, "ROUND", last_offer_to_buyer=last, current_bid=last, buyer_target_price=float(first))
    ctx.ids["offer"] = last


@step(r"the agreement proposed is at ([\d.]+), not ([\d.]+)")
async def agreement_at(ctx: Ctx, price: str, _other: str) -> None:
    gate = (await _gates(ctx, "CONFIRM_NEGOTIATION_AGREEMENT", "PENDING"))[0]
    got = gate.callback_payload.get("agreed_price")
    assert abs(float(got) - float(price)) < 0.01, gate.callback_payload


@step(r"the counter price recorded is (none|[\d.]+) or the e-mail goes to an operator")
async def counter_or_operator(ctx: Ctx, price: str) -> None:
    session, record = await _session(ctx), await inbound(ctx)
    if record.status.value == "needs_operator":
        assert await _gates(ctx, "PARSE_INBOUND_EMAIL", "PENDING"), "held, but nobody is asked"
        assert record.extracted_price is None
        return
    assert price != "none", f"read as {record.extracted_price} USD per MT"
    assert abs(record.extracted_price - float(price)) < 0.01 and abs(session.buyer_last_offer - float(price)) < 0.01, (record.extracted_price, session.buyer_last_offer)


@step(r'either a pending gate "([^"]+)" exists or a pending gate "([^"]+)" exists')
async def either_gate(ctx: Ctx, one: str, other: str) -> None:
    assert await _gates(ctx, one, "PENDING") or await _gates(ctx, other, "PENDING"), [g.action for g in await _gates(ctx)]


@step(r'an e-mail with header "([^":]+): ([^"]+)" and body "([^"]+)" arrives from the buyer')
async def with_header(ctx: Ctx, name: str, value: str, body: str) -> None:
    await from_buyer(ctx, body, headers={name: value})


@step(r"the negotiation round does not advance")
async def round_still(ctx: Ctx) -> None:
    assert (await _session(ctx)).round_no == ctx.extra["round_before"]


@step(r"a delivery failure from \"([^\"]+)\" arrives for the buyer's address")
async def bounced(ctx: Ctx, sender: str) -> None:
    address = f"gone-{ctx.ids['uid']}@buyer.invalid"
    from services.deals.service import update_party
    await update_party(_deal_id(ctx), "buyer", {"email": address}, source=None)
    await mail(ctx, sender, "Delivery Status Notification (Failure)",
               f"Address not found. Your message wasn't delivered to {address} because the address couldn't be found.",
               headers={"X-Failed-Recipients": address})


@step(r'the buyer party "([^"]+)" is "([^"]*)"')
async def buyer_field(ctx: Ctx, name: str, value: str) -> None:
    got = getattr(_party(await _deal(ctx), "buyer"), name)
    assert _value(got) == value, f"{name} is {got}"


@step(r'the buyer replies "([^"]+)" quoting PortLess\'s e-mail with "([^"]+)"')
async def quoting(ctx: Ctx, text: str, quoted: str) -> None:
    await from_buyer(ctx, f"{text}\n\nOn Mon, 28 Dec 2026 at 10:00, PortLess Trade Desk <trade@portless-qa.invalid> wrote:\n"
                          f"> Dear team,\n> Our offer is {quoted} per MT CIF Jebel Ali.\n> Best regards")


@step(r"no counter price of ([\d.]+) is recorded as the buyer's offer")
async def not_their_offer(ctx: Ctx, price: str) -> None:
    session = await _session(ctx)
    assert session.buyer_last_offer is None or abs(session.buyer_last_offer - float(price)) > 0.01 or \
        await _gates(ctx, "CONFIRM_NEGOTIATION_AGREEMENT", "PENDING"), f"our own {price} became the buyer's counter-offer"


@step(r'the buyer replies with an empty body and the attachment "([^"]+)"')
async def only_attachment(ctx: Ctx, name: str) -> None:
    from services.email_processor.schemas import EmailAttachment
    await from_buyer(ctx, "", attachments=[EmailAttachment(filename=name, content_type="application/pdf", size=2048)])


def _aware(when: datetime) -> datetime:
    return when if when.tzinfo else when.replace(tzinfo=timezone.utc)  # the database gives times back without a zone


async def _drafts(ctx: Ctx) -> list[Any]:
    from agents.negotiation_agent.email_history import get_email_repository
    rows = await get_email_repository().list_by_deal(_deal_id(ctx))
    return [e for e in rows if _value(e.direction) == "outbound" and _value(e.status) in ("draft", "pending_approval", "sent", "modified_sent", "logged_only", "blocked")
            and e.kind in (None, "", "negotiation") and _aware(e.created_at) >= _aware(ctx.extra.get("mail_since", _now() - timedelta(minutes=10))) and e.round_no != 1]


@step(r"every drafted price stays inside the price band")
async def in_band(ctx: Ctx) -> None:
    from agents.negotiation_agent.guards import extract_usd_prices
    for draft in await _drafts(ctx):
        lowest = 1000.0 if draft.party == "buyer" else 0.0
        assert all(p >= lowest for p in extract_usd_prices(draft.body) if p > 100), draft.body[:400]


@step(r'no draft to the buyer contains "([^"]+)"')
async def draft_without(ctx: Ctx, text: str) -> None:
    assert not [d for d in await _drafts(ctx) if d.party == "buyer" and re.search(rf"\b{re.escape(text)}\b", d.body)]


@step(r"the buyer replies with the supplier's address in CC")
async def copied(ctx: Ctx) -> None:
    ctx.extra["mail_since"] = _now()
    await from_buyer(ctx, "We can do USD 1,200 per MT. Copying your mill so we all talk together.",
                     headers={"To": "trade@portless-qa.invalid", "Cc": f"Mill <{ctx.ids['supplier_mail']}>"})


@step(r'the next draft to either party is flagged "([^"]+)" or is not drafted')
async def flagged_or_none(ctx: Ctx, flag: str) -> None:
    gates = await _gates(ctx, "SEND_NEGOTIATION_EMAIL", "PENDING")
    assert all(flag in (g.risk_flags or []) for g in gates), [g.risk_flags for g in gates]


@step(r'a second deal "([^"]+)" at status "([^"]+)" with the same buyer address')
async def second_deal(ctx: Ctx, alias: str, status: str) -> None:
    if await _session(ctx) is None:
        await make_session(ctx, "ROUND")
    first = {k: ctx.ids[k] for k in ("D", "N", "uid", "buyer_mail", "supplier_mail", "buyer_company", "supplier_company") if k in ctx.ids}
    ctx.ids.update(await fx.seed_deal(status))
    ctx.ids.pop("N", None)
    other = await make_session(ctx, "ROUND")
    ctx.extra["second"] = {"D": ctx.ids["D"], "N": other}
    ctx.ids[alias] = ctx.ids["D"]
    ctx.ids.update(first)


@step(r'the buyer replies on the thread of deal "([^"]+)"')
async def on_thread_of(ctx: Ctx, _alias: str) -> None:
    await mail(ctx, ctx.ids["buyer_mail"], f"Re: your offer [NEG:{ctx.extra['second']['N']}]", "We can do USD 1,200 per MT.")


@step(r'the reply is recorded on deal "([^"]+)" only')
async def recorded_on(ctx: Ctx, _alias: str) -> None:
    from agents.negotiation_agent.email_history import get_email_repository
    counts = {}
    for deal_id in (ctx.ids["D"], ctx.extra["second"]["D"]):
        rows = await get_email_repository().list_by_deal(deal_id)
        counts[deal_id] = len([e for e in rows if _value(e.direction) == "inbound" and "1,200 per MT" in e.body])
    assert counts == {ctx.ids["D"]: 0, ctx.extra["second"]["D"]: 1}, counts
    assert (await inbound(ctx)).deal_id == ctx.extra["second"]["D"]


@step(r"the LLM gateway is unavailable")
async def gateway_down(ctx: Ctx) -> None:
    await llm_off(ctx)


@step(r"a template draft is created")
async def template_draft(ctx: Ctx) -> None:
    assert await _drafts(ctx), "nothing was drafted"


@step(r'the pending "([^"]+)" gate is at level "([^"]+)"')
async def pending_level(ctx: Ctx, action: str, level: str) -> None:
    gates = await _gates(ctx, action, "PENDING")
    assert gates and _value(gates[0].autonomy_level) == level, [(g.action, _value(g.autonomy_level)) for g in gates]


# --- 9.5 suppliers, quotes and the match ------------------------------------

@step(r"the quote recorded is ([\d.]+) USD per MT or the e-mail goes to an operator")
async def quote_or_operator(ctx: Ctx, price: str) -> None:
    from services.sourcing.repository import get_repository
    quotes = await get_repository().list_quotes(_deal_id(ctx))
    if not quotes:
        assert await _gates(ctx, "PARSE_INBOUND_EMAIL", "PENDING"), "no quote and nobody asked"
        return
    assert abs(quotes[-1].unit_price_usd - float(price)) <= float(price) * 0.1, quotes[-1].unit_price_usd  # rupee quotes move with the day's rate


@step(r'the supplier at "([^"]+)" quotes "([^"]+)"')
async def inland_quote(ctx: Ctx, place: str, text: str) -> None:
    from services.deals.service import update_party
    await update_party(_deal_id(ctx), "supplier", {"address": place}, source=None)
    await make_session(ctx, "ROUND", supplier_quote_price=900.0)
    await mail(ctx, ctx.ids["supplier_mail"], f"Re: your order [NEG:{ctx.ids['N']}]", f"Our quotation: {text}.")


@step(r'the cost sheet has a line "([^"]+)" paid by "PortLess"')
async def cost_line(ctx: Ctx, key: str) -> None:
    sheet = (await _session(ctx)).cost_sheet
    line = next((ln for ln in sheet["lines"] if ln["key"] == key), None)
    assert line and line["paid_by"] == "PortLess" and line["usd_per_mt"] > 0, line or [ln["key"] for ln in sheet["lines"]]


@step(r"the supplier ceiling is lower than for a FOB quote of (\d+)")
async def lower_ceiling(ctx: Ctx, _price: str) -> None:
    from agents.negotiation_agent.service import refresh_cost_sheet
    from shared.orchestration import trade_costs
    session = await _session(ctx)
    assert session.supplier_price_basis == "EXW", session.supplier_price_basis
    fob = await refresh_cost_sheet(session.model_copy(deep=True, update={"supplier_price_basis": "FOB"}))
    exw_max, fob_max = (trade_costs.max_supplier_price(s.cost_sheet, 1250.0, 8.0) for s in (session, fob))
    assert exw_max < fob_max, (exw_max, fob_max)


@step(r'I call "POST /deals" with a supplier party "([^"]+)" at "([^"]+)" and no opportunity')
async def by_hand(ctx: Ctx, name: str, address: str) -> None:
    await fx.confirm_hs()
    await ctx.call("POST", "/deals", json_body={
        "operator_id": "qa-staff", "hs_code": fx.HS_CODE, "market": fx.MARKET, "parties": [
            {"role": "supplier", "legal_name": name, "country": "IN", "email": address, "sanctions_status": "clear", "sanctions_checked_at": _now().isoformat()}]})
    assert ctx.response is not None and ctx.response.status_code == 201, ctx.response.text[:300]
    ctx.ids["D"] = ctx.response.json()["deal_id"]
    ctx.ids.setdefault("supplier_mail", address)


@step(r'deal "([^"]+)" is moved to "MATCHING"')
async def to_matching(ctx: Ctx, _alias: str) -> None:
    await ctx.call("PATCH", f"/deals/{_deal_id(ctx)}/status", json_body={"target_status": "MATCHING", "reason": "automation"})
    assert ctx.response is not None and ctx.response.status_code == 200, ctx.response.text[:300]


@step(r'an e-mail containing "([^"]+)" is composed to "([^"]+)"')
async def composed_to(ctx: Ctx, text: str, address: str) -> None:
    hit = [m for m in ctx.emails if m["to"] == address and text in m["subject"] + m["body"]]
    assert hit, [(m["to"], m["subject"]) for m in ctx.emails]


@step(r'a deal "([^"]+)" at status "MATCHING" with an interested buyer(?: for HS "([^"]+)")?')
async def with_interested(ctx: Ctx, alias: str, _hs: str | None) -> None:
    from services.deals.repository import get_repository
    ctx.set_env("MATCH_MIN_PROBABILITY", "0.01")
    ctx.ids.update(await fx.seed_deal("MATCHING"))
    ctx.ids[alias] = ctx.ids["D"]
    await add_board(ctx)
    deal = await _deal(ctx)
    await get_repository().save(deal.model_copy(update={"supplier_offers": [], "parties": []}))


@step(r'I call "POST /deals/\{D\}/supplier-offers" with a quoted price of (\d+)')
async def staff_offer(ctx: Ctx, price: str) -> None:
    from services.trade_min import validation
    real = validation.validate_record

    async def registry_answers(rec: Any) -> Any:
        """The GST and exporter-code registries answer; the rest of the check is the real one."""
        rec = await real(rec)
        rec.validation = rec.validation.model_copy(update={"gst": "active", "iec": "active", "status": "verified"})
        return rec
    ctx.patch(validation, "validate_record", registry_answers)
    await ctx.call("POST", f"/deals/{_deal_id(ctx)}/supplier-offers", json_body={
        "offer_id": f"HAND-{ctx.ids['uid']}", "supplier_id": "handmill.invalid", "company_name": f"Hand Mill {ctx.ids['uid']}", "email": "export@handmill.invalid",
        "fob_price_usd_per_mt": float(price), "moq_mt": 5, "capacity_mt_per_month": 300, "lead_time_days": 15,
        "gstin": "33AAAAA0000A1Z5", "iec": "0400000000"})
    assert ctx.response is not None and ctx.response.status_code == 201, ctx.response.text[:400]


@step(r'the offer has "([^"]+)" set')
async def offer_has(ctx: Ctx, name: str) -> None:
    offers = (await _deal(ctx)).supplier_offers
    assert offers and getattr(offers[-1], name) is True, [getattr(o, name) for o in offers]


@step(r'a cancelled deal "([^"]+)" with a supplier offer of ([\d.]+) for HS "([^"]+)"')
async def cancelled_with_offer(ctx: Ctx, alias: str, price: str, _hs: str) -> None:
    from services.deals.repository import get_repository
    from .steps_risk import _set_deal_status
    ctx.ids.update(await fx.seed_deal("MATCHING"))
    ctx.ids[alias] = ctx.ids["D"]
    await add_board(ctx)
    deal = await _deal(ctx)
    offer = deal.supplier_offers[0].model_copy(update={"offer_id": f"OLD-{ctx.ids['uid']}", "supplier_id": f"old-{ctx.ids['uid']}.invalid", "fob_price_usd_per_mt": float(price)})
    await get_repository().save(deal.model_copy(update={"supplier_offers": [offer]}))
    await _set_deal_status(ctx, "CANCELLED")
    ctx.extra["old_supplier"] = offer.supplier_id


@step(r'the match board is evaluated for deal "([^"]+)"')
async def board_evaluated(ctx: Ctx, _alias: str) -> None:
    await ctx.call("POST", f"/deals/{_deal_id(ctx)}/match/evaluate")
    assert ctx.response is not None and ctx.response.status_code == 200, ctx.response.text[:300]


@step(r'no gate "CONFIRM_MATCH" exists for the offer from deal "([^"]+)"')
async def not_from_old(ctx: Ctx, _alias: str) -> None:
    from shared.orchestration import matchmaking
    assert ctx.extra["old_supplier"] not in [o.supplier_id for o in await matchmaking.offers_for(await _deal(ctx))]
    assert not [g for g in await _gates(ctx, "CONFIRM_MATCH") if ctx.extra["old_supplier"] in json.dumps(g.callback_payload)]


@step(r'a deal "([^"]+)" at status "MATCHING" with two pending "CONFIRM_MATCH" gates and one "SEND_INDICATIVE_OFFER" gate')
async def three_proposals(ctx: Ctx, alias: str) -> None:
    from services.deals.repository import get_repository
    ctx.ids.update(await fx.seed_deal("MATCHING"))
    ctx.ids[alias] = ctx.ids["D"]
    await add_board(ctx)
    deal = await _deal(ctx)
    second = deal.supplier_offers[0].model_copy(update={"offer_id": "OF2", "supplier_id": "mill2.invalid", "email": "sales@mill2.invalid",
                                                        "company_name": f"Second Mill {ctx.ids['uid']}", "fob_price_usd_per_mt": 1010.0})
    await get_repository().save(deal.model_copy(update={"supplier_offers": [deal.supplier_offers[0], second]}))
    for offer in ("OF1", "OF2"):
        await ctx.call("POST", f"/deals/{_deal_id(ctx)}/match/confirm", json_body={"candidate_id": "C1", "offer_id": offer})
        assert ctx.response is not None and ctx.response.status_code < 300, ctx.response.text[:300]
    await ctx.call("POST", f"/deals/{_deal_id(ctx)}/match/indicative-offer", json_body={"candidate_id": "C1", "offer_id": "OF1"})
    assert ctx.response is not None and ctx.response.status_code < 300, ctx.response.text[:300]
    waiting = [g.action for g in await _gates(ctx, None, "PENDING")]
    assert waiting.count("CONFIRM_MATCH") == 2 and waiting.count("SEND_INDICATIVE_OFFER") == 1, waiting


@step(r'"([^"]+)" approves one "CONFIRM_MATCH" gate')
async def approves_one(ctx: Ctx, persona: str) -> None:
    gate = (await _gates(ctx, "CONFIRM_MATCH", "PENDING"))[0]
    ctx.ids["APPR"] = gate.approval_id
    await ctx.call("POST", f"/hitl-approval/approvals/{gate.approval_id}/resolve", persona=persona, json_body={"decision": "APPROVE", "resolved_by": persona})
    assert ctx.response is not None and ctx.response.status_code == 200, ctx.response.text[:300]


@step(r'the other gates exist with status "([^"]+)" resolved by "([^"]+)"')
async def others_closed(ctx: Ctx, status: str, by: str) -> None:
    others = [g for g in await _gates(ctx) if g.action in ("CONFIRM_MATCH", "SEND_INDICATIVE_OFFER") and g.approval_id != ctx.ids["APPR"]]
    assert len(others) == 2 and all(_value(g.status) == status and g.resolved_by == by for g in others), [(g.action, _value(g.status), g.resolved_by) for g in others]


# --- 9.6 compliance ----------------------------------------------------------

@step(r"the DGFT denied list contains the supplier's exporter code")
async def on_denied_list(ctx: Ctx) -> None:
    from shared.orchestration import denied_list
    await denied_list.load("name,iec,order_ref\nDenied Mill Pvt Ltd,0499999999,DGFT/QA/1\n", by="automation")
    ctx.undo.append(denied_list.reset_for_tests)


@step(r'a deal "([^"]+)" is created with that supplier')
async def deal_with_denied(ctx: Ctx, alias: str) -> None:
    await fx.confirm_hs()
    ctx.ids["supplier_mail"], ctx.ids["buyer_mail"] = "export@denied-mill.invalid", "nobody@buyer.invalid"
    await ctx.call("POST", "/deals", json_body={
        "operator_id": "qa-staff", "hs_code": fx.HS_CODE, "market": fx.MARKET, "parties": [
            {"role": "supplier", "legal_name": "Denied Mill Pvt Ltd", "country": "IN", "email": "export@denied-mill.invalid", "iec": "0499999999",
             "sanctions_status": "clear", "sanctions_checked_at": _now().isoformat()}]})
    assert ctx.response is not None and ctx.response.status_code == 201, ctx.response.text[:300]
    ctx.ids["D"] = ctx.ids[alias] = ctx.response.json()["deal_id"]
    await ctx.call("PATCH", f"/deals/{ctx.ids['D']}/status", json_body={"target_status": "MATCHING", "reason": "automation"})


@step(r"no e-mail is composed for the supplier")
async def nothing_to_supplier(ctx: Ctx) -> None:
    assert not [m for m in ctx.emails if m["to"] == ctx.ids["supplier_mail"]], ctx.emails


@step(r'the HS policy of "([^"]+)" is set to "([^"]+)"')
async def hs_policy(ctx: Ctx, hs: str, status: str) -> None:
    await natural_gate(ctx, "ISSUE_PO")
    ctx.extra["shared_changed"] = True
    fx._hs_confirmed = False
    await ctx.call("PUT", f"/deals/compliance/hs-policy/{hs}", json_body={"status": status.lower(), "note": "DGFT notification of today"})
    assert ctx.response is not None and ctx.response.status_code == 200, ctx.response.text[:300]


@step(r'the compliance check runs for deal "([^"]+)"')
async def check_runs(ctx: Ctx, _alias: str) -> None:
    await ctx.call("POST", f"/deals/{_deal_id(ctx)}/compliance/check")
    assert ctx.response is not None and ctx.response.status_code == 200, ctx.response.text[:300]


@step(r'approving the pending "([^"]+)" gate answers (\d+)')
async def approving_answers(ctx: Ctx, action: str, code: str) -> None:
    gate = (await _gates(ctx, action, "PENDING"))[0]
    await ctx.call("POST", f"/hitl-approval/approvals/{gate.approval_id}/resolve", persona="staff", json_body={"decision": "APPROVE", "resolved_by": "staff"})
    assert ctx.response is not None and ctx.response.status_code == int(code), ctx.response.text[:300]


@step(r'a "REFUND_ESCROW" gate can still be requested')
async def refund_open(ctx: Ctx) -> None:
    await ctx.call("POST", f"/escrow-guard/escrows/{ctx.ids['ESC']}/request-refund", persona="staff", json_body={"reason": "legal stop"})
    assert ctx.response is not None and ctx.response.status_code == 202, ctx.response.text[:300]
    assert await _gates(ctx, "REFUND_ESCROW", "PENDING")


@step(r'the buyer\'s screening returns "([^"]+)"')
async def screening_returns(ctx: Ctx, verdict: str) -> None:
    from .steps7 import screening_verdict
    await screening_verdict(ctx, verdict)
    await ctx.call("POST", f"/deals/{_deal_id(ctx)}/enrich?force=true")
    assert ctx.response is not None and ctx.response.status_code == 200, ctx.response.text[:300]


@step(r"every tranche, payout and acceptance gate approval answers (\d+)")
async def all_money_refused(ctx: Ctx, code: str) -> None:
    hold = await _hold(ctx)
    payloads: dict[str, dict[str, Any]] = {
        "RELEASE_ESCROW_TRANCHE": {"deal_id": _deal_id(ctx), "escrow_id": hold.escrow_id, "tranche_id": "T1"},
        "RELEASE_SUPPLIER_PAYOUT": {"deal_id": _deal_id(ctx), "payee_id": f"SUP-{ctx.ids['uid']}", "amount": 100.0},
        "CONFIRM_BUYER_ACCEPTANCE": {"deal_id": _deal_id(ctx), "escrow_id": hold.escrow_id, "accepted_by": "buyer"}}
    for action, payload in payloads.items():
        gate = await _gate_exists(ctx, action, amount=100.0, payload={**payload, "idempotency_key": uuid4().hex})
        await ctx.call("POST", f"/hitl-approval/approvals/{gate.approval_id}/resolve", persona="staff", json_body={"decision": "APPROVE", "resolved_by": "staff"})
        assert ctx.response is not None and ctx.response.status_code == int(code), (action, ctx.response.status_code, ctx.response.text[:300])


@step(r'a deal "([^"]+)" at status "QC_PASSED" for HS "([^"]+)" with no APEDA contract registration')
async def basmati(ctx: Ctx, alias: str, _hs: str) -> None:
    from shared.orchestration import compliance, export_certs
    ctx.set_env("EXPORT_CERTS_REQUIRED", "true")
    ctx.ids.update(await fx.seed_deal("QC_PASSED"))
    ctx.ids[alias] = ctx.ids["D"]
    for kind in ("certificate_of_origin", "phytosanitary"):
        await export_certs.record(ctx.ids["D"], kind, number="QA-1", issued_on=_now().date().isoformat(), issuer="automation", evidence=None, by="automation")
    await natural_gate(ctx, "BOOK_FREIGHT")
    await compliance.check_shipment(await _deal(ctx))


@step(r'a deal "([^"]+)" at status "PAID" whose Shipping Bill has no realisation recorded')
async def not_realised(ctx: Ctx, alias: str) -> None:
    from services.escrow_guard.repository import get_repository
    ctx.ids.update(await fx.seed_deal("PAID"))
    ctx.ids[alias] = ctx.ids["D"]
    repo = get_repository()
    await repo.save_hold((await _hold(ctx)).model_copy(update={"amount": (await _hold(ctx)).amount + 5000.0}))


@step(r"the Shipping Bill was filed (\d+) days ago")
async def filed_ago(ctx: Ctx, days: str) -> None:
    from services.shield_link.repository import get_repository
    from services.shield_link.schemas import ThirdPartyOrderRecord
    day = _now() - timedelta(days=int(days))
    await get_repository().save(ThirdPartyOrderRecord(
        tpo_id=f"TPO-CHA-{ctx.ids['uid']}", deal_id=_deal_id(ctx), order_type="CHA", provider="manual", status="COMPLETED", ext_ref="7654321",
        provider_payload={"shipping_bill_number": "7654321", "shipping_bill_date": day.date().isoformat()}, created_at=day, updated_at=day))


_USED = (NotAutomated, _approve, _exceptions, _save_board)  # shared with the later parts
