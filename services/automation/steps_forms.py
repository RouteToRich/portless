"""Steps of the ``@ui`` cases that fill in forms, decide in the inbox and change settings.

The console's field labels are mostly plain text next to the field (not tied to it), so ``_field`` looks
where a person looks: the label's own box. After every action the stored record is read, not only the toast.
"""
from __future__ import annotations

import asyncio
import re
from datetime import datetime, timedelta, timezone
from typing import Any

from .engine import PERSONAS, Ctx, NotAutomated, step
from .steps import _deal, _deal_id, _gate_exists, _gates, _value, deal_at_status, natural_gate
from .steps_ui import _TIMEOUT, _console, _path, _toasts, _visible, ui

MODIFIED = "Dear team, please find our revised offer. Best regards, PortLess Trade Operations"


def _title(action: str) -> str:
    return action.replace("_", " ").title()


async def _field(scope: Any, label: str) -> Any:
    """The input that stands under this label."""
    text = scope.locator("label, p").filter(has_text=re.compile(rf"^\s*{re.escape(label)}\s*$"))
    assert await _visible(text), f"no field labelled {label!r}"
    return text.first.locator("xpath=..").locator("input, textarea").first


async def _enter(scope: Any, label: str, value: str) -> None:
    await (await _field(scope, label)).fill(value, timeout=_TIMEOUT)


async def _open_dialog(page: Any, button: str) -> Any:
    await page.get_by_role("button", name=button, exact=True).first.click(timeout=_TIMEOUT)
    dialog = page.get_by_role("dialog")
    await dialog.first.wait_for(state="visible", timeout=_TIMEOUT)
    return dialog.first


async def _press(scope: Any, name: str) -> None:
    await scope.get_by_role("button", name=name, exact=True).first.click(timeout=_TIMEOUT)


async def _get(ctx: Ctx, path: str) -> Any:
    """Read the backend as the signed-in person, without counting as an action of the scenario."""
    r = await ctx.client.get(ctx.fill(path), headers=PERSONAS[ctx.persona.replace("-", "_")] or {})
    assert r.status_code == 200, f"{path} -> {r.status_code} {r.text[:200]}"
    return r.json()


async def fixture(ctx: Ctx, kind: str) -> None:
    """Additions to a seeded deal (see steps3.apply_after)."""
    from .steps2 import _draft_record, add_board, make_session
    if kind == "firm_pair":
        await add_board(ctx)
        ctx.set_env("MATCH_MIN_PROBABILITY", "0.01")
        return
    await make_session(ctx, "ROUND")
    if kind == "draft":
        from agents.negotiation_agent.email_history import get_email_repository
        draft = await _draft_record(ctx, to=ctx.ids["buyer_mail"])
        gate = await _gate_exists(ctx, "SEND_NEGOTIATION_EMAIL", payload={
            "deal_id": _deal_id(ctx), "email_id": draft.email_id, "negotiation_id": ctx.ids["N"], "party": "buyer"})
        await get_email_repository().save(draft.model_copy(update={"approval_id": gate.approval_id}))


# ── what was sent, what was not ─────────────────────────────────────────────

@step(r'nothing was sent to "([A-Z]+) ([^"]+)"')
async def nothing_sent(ctx: Ctx, method: str, path: str) -> None:
    want = ctx.fill(path)
    sent = [f"{m} {p}" for m, p, _ in _console(ctx).bodies if m == method and p.split("?")[0] == want]
    assert not sent, f"sent anyway: {sent}"


# ── two tabs ────────────────────────────────────────────────────────────────

_COUNT_LOCKS = """(() => { const ask = navigator.locks.request.bind(navigator.locks); window.__asked = 0;
  navigator.locks.request = (...a) => { window.__asked += 1; return ask(...a); }; })()"""


@step(r'two tabs signed in as "([^"]+)" with an expiring token')
async def two_tabs(ctx: Ctx, persona: str) -> None:
    from . import browser
    console = _console(ctx)
    ctx.persona = persona
    real = browser.fake_jwt
    browser.fake_jwt = lambda subject, hours=0.05: real(subject, hours)  # three minutes left
    try:
        await console.sign_in(persona)
    finally:
        browser.fake_jwt = real

    async def open_both() -> None:
        await console.context.clock.install()
        await console.context.add_init_script(_COUNT_LOCKS)
        tabs = [console.page, await console.context.new_page()]
        for tab in tabs:
            await tab.goto("/deals", wait_until="networkidle")
        console.tabs, console.old_token = tabs, await tabs[0].evaluate("localStorage.getItem('portless_token')")
    await console.run(open_both())


@ui(r"both tabs refresh the token at once")
async def refresh_together(ctx: Ctx, console: Any) -> None:
    console.auth.update(delay=1.5, rotate=True)  # the second tab asks while the first one's answer is still on its way
    console.calls.clear()
    await console.context.clock.fast_forward(70_000)
    for _ in range(80):
        if await console.tabs[0].evaluate("localStorage.getItem('portless_token')") != console.old_token:
            break
        await asyncio.sleep(0.1)
    await asyncio.sleep(2.0)


@ui(r"exactly one refresh call is made")
async def one_refresh(ctx: Ctx, console: Any) -> None:
    asked = [await tab.evaluate("window.__asked") for tab in console.tabs]
    assert all(n >= 1 for n in asked), f"both tabs must have wanted a refresh: {asked}"
    calls = [c for c in console.calls if c.startswith("AUTH") and "refresh" in c]
    assert len(calls) == 1, f"{len(calls)} refresh calls: {calls}"


@ui(r"both tabs stay signed in")
async def both_signed_in(ctx: Ctx, console: Any) -> None:
    for tab in console.tabs:
        token = await tab.evaluate("localStorage.getItem('portless_token')")
        assert token and token != console.old_token, "the new token is not stored"
        before = len([c for c in console.calls if c.startswith("GET /exceptions") or "exception" in c])
        await tab.get_by_role("link", name=re.compile("Exceptions")).first.click(timeout=_TIMEOUT)
        assert await _visible(tab.get_by_role("heading", name="Exceptions")), f"signed out: on {_path(tab)}"
        assert len([c for c in console.calls if "exception" in c]) > before or tab is not console.tabs[0], "the page asked nothing"


# ── prospect: buyers, offers, match board ───────────────────────────────────

@ui(r'I add a buyer named "([^"]+)" in "([^"]+)"')
async def add_buyer(ctx: Ctx, console: Any, name: str, country: str) -> None:
    dialog = await _open_dialog(console.page, "Add buyer")
    await _enter(dialog, "Company *", name)
    await _enter(dialog, "Country (ISO-2) *", country)
    await _press(dialog, "Add buyer")


@ui(r"I add a buyer with no name")
async def add_nameless(ctx: Ctx, console: Any) -> None:
    dialog = await _open_dialog(console.page, "Add buyer")
    await _enter(dialog, "Country (ISO-2) *", "AE")
    await _press(dialog, "Add buyer")


@step(r'the funnel of the deal lists "([^"]+)" in "([^"]+)"')
async def funnel_lists(ctx: Ctx, name: str, country: str) -> None:
    rows = [(c.legal_name, c.country) for c in (await _deal(ctx)).buyer_candidates]
    assert (name, country) in rows, f"candidates: {rows}"


@ui(r'I add a supplier offer from "([^"]+)" at "([^"]+)"')
async def add_offer(ctx: Ctx, console: Any, supplier: str, price: str) -> None:
    dialog = await _open_dialog(console.page, "Add offer")
    await _enter(dialog, "Supplier id", supplier)
    await _enter(dialog, "FOB price USD/MT", price)
    await _press(dialog, "Add offer")


@ui(r"I add a supplier offer with no price")
async def add_offer_no_price(ctx: Ctx, console: Any) -> None:
    dialog = await _open_dialog(console.page, "Add offer")
    await _enter(dialog, "Supplier id", "mill.invalid")
    await _press(dialog, "Add offer")


@step(r'the deal has a supplier offer from "([^"]+)" at "([\d.]+)"')
async def has_offer(ctx: Ctx, supplier: str, price: str) -> None:
    rows = [(o.supplier_id, o.fob_price_usd_per_mt) for o in (await _deal(ctx)).supplier_offers]
    assert (supplier, float(price)) in rows, f"offers: {rows}"


@step(r'I save a requirement for "([^"]+)" with grade "([^"]+)"')
async def save_requirement(ctx: Ctx, cid: str, grade: str) -> None:
    buyer = next(c.legal_name for c in (await _deal(ctx)).buyer_candidates if c.candidate_id == cid)
    console = _console(ctx)

    async def act() -> None:
        page = console.page
        name = page.get_by_text(buyer, exact=True)
        assert await _visible(name), f"{buyer} is not on the board"
        await page.get_by_title("Edit requirement").first.click(timeout=_TIMEOUT)
        dialog = page.get_by_role("dialog").first
        assert await _visible(dialog.get_by_text(f"What {buyer} wants")), "another buyer's form opened"
        await _enter(dialog, "Grade / spec", grade)
        await _press(dialog, "Save")
    await console.run(act())


@step(r'the stored requirement of "([^"]+)" has grade "([^"]+)" and its price')
async def requirement_saved(ctx: Ctx, cid: str, grade: str) -> None:
    need = next(c.requirement for c in (await _deal(ctx)).buyer_candidates if c.candidate_id == cid)
    assert need and need.grade == grade, f"requirement: {need}"
    assert need.target_price_usd_per_mt == 1250.0 and need.quantity_mt == 20.0, f"the rest of the requirement changed: {need}"


async def _pair_row(ctx: Ctx, console: Any, cid: str, oid: str) -> Any:
    deal = await _deal(ctx)
    buyer = next(c.legal_name for c in deal.buyer_candidates if c.candidate_id == cid)
    supplier = next(o.company_name for o in deal.supplier_offers if o.offer_id == oid)
    return console.page.get_by_role("row").filter(has_text=buyer).filter(has_text=supplier).first


@step(r'I propose the match for "([^"]+)" × "([^"]+)"')
async def propose_match(ctx: Ctx, cid: str, oid: str) -> None:
    console = _console(ctx)
    row = await _pair_row(ctx, console, cid, oid)
    await console.run(_press(row, "Match"))


@step(r'"Match" is offered for "([^"]+)" × "([^"]+)"')
async def match_offered(ctx: Ctx, cid: str, oid: str) -> None:
    """The page has read the board: a change made before that would already be in what it shows."""
    console = _console(ctx)
    row = await _pair_row(ctx, console, cid, oid)

    async def check() -> None:
        assert await _visible(row.get_by_role("button", name="Match", exact=True)), "Match is not offered"
    await console.run(check())


@step(r'"Match" is not offered for "([^"]+)" × "([^"]+)"')
async def match_not_offered(ctx: Ctx, cid: str, oid: str) -> None:
    console = _console(ctx)
    row = await _pair_row(ctx, console, cid, oid)

    async def check() -> None:
        assert await _visible(row), "the pair is not listed"
        assert not await row.get_by_role("button", name="Match", exact=True).count(), "Match is offered"
    await console.run(check())


@step(r"the toast gives the pair's blocker as the reason")
async def toast_blocker(ctx: Ctx) -> None:
    board = await _get(ctx, "/deals/{D}/match-board")
    reasons = [p["blockers"][0] for p in board["pairs"] if p["blockers"]]
    assert reasons, "the board has no blocked pair"
    console = _console(ctx)

    async def read() -> str:
        await _visible(_toasts(console.page))
        return " ".join(await _toasts(console.page).all_inner_texts())
    said = await console.run(read())
    assert any(r.lower() in said.lower() for r in reasons), f"toasts {said!r}, blocker {reasons}"


# ── deal page: contacts, screening, rounds, drafts ──────────────────────────

@ui(r'I change the (buyer|supplier)\'s e-mail to "([^"]+)"')
async def change_mail(ctx: Ctx, console: Any, role: str, mail: str) -> None:
    page = console.page
    heading = page.get_by_role("heading", name=role, exact=True)
    if not await heading.count():
        heading = page.get_by_text(re.compile(rf"^{role}$", re.I))
    card = heading.first.locator("xpath=ancestor::div[.//button[contains(., 'Edit contact')]][1]")
    await card.get_by_role("button", name="Edit contact").click(timeout=_TIMEOUT)
    form = page.get_by_role("button", name="Save", exact=True).first.locator("xpath=ancestor::div[.//label][1]")
    await _enter(form, "E-mail", mail)
    await _press(form, "Save")


@step(r'the (buyer|supplier)\'s stored e-mail is "([^"]+)" and the other party is as before')
async def stored_mail(ctx: Ctx, role: str, mail: str) -> None:
    mails = {_value(p.role).lower(): p.email for p in (await _deal(ctx)).parties}
    other = "supplier" if role == "buyer" else "buyer"
    assert mails.get(role) == mail and mails.get(other) == ctx.ids[f"{other}_mail"], str(mails)


@step(r"enrichment answers with a blocked party")
async def enrichment_blocked(ctx: Ctx) -> None:
    deal = await _get(ctx, "/deals/{D}")
    _console(ctx).mocks.append({"method": "POST", "path": re.escape(f"/deals/{_deal_id(ctx)}/enrich"), "status": 200, "body": {
        "deal_id": _deal_id(ctx), "buyer": {"sanctions_status": "block"}, "supplier": None, "actors_used": ["counterparty-check-ai"],
        "warnings": [], "blocked": True, "deal": deal}})


@ui(r'I submit a round with price "([^"]+)"')
async def submit_round(ctx: Ctx, console: Any, price: str) -> None:
    page = console.page
    await page.get_by_role("button", name=re.compile("Submit Inbound Reply")).first.click(timeout=_TIMEOUT)
    form = page.get_by_role("button", name="Submit Round", exact=True).locator("xpath=ancestor::div[.//label][1]")
    await (await _field(form, "Counter Price (USD/unit) *")).press_sequentially(price)
    await _press(form, "Submit Round")


@step(r'the buyer\'s last offer in the negotiation is "([\d.]+)"')
async def last_offer(ctx: Ctx, price: str) -> None:
    from agents.negotiation_agent.repository import get_repository
    session = await get_repository().get_session(ctx.ids["N"])
    assert session.buyer_last_offer == float(price) and session.round_no > 2, f"{session.buyer_last_offer}, round {session.round_no}"


@ui(r"I (approve|reject|modify and send) the draft")
async def decide_draft(ctx: Ctx, console: Any, action: str) -> None:
    approve = console.page.get_by_role("button", name="Approve & Send", exact=True)
    assert await _visible(approve), "no draft waits in the thread"
    row = approve.first.locator("xpath=..")
    if action == "approve":
        await approve.first.click(timeout=_TIMEOUT)
    elif action == "reject":
        await _press(row, "Reject")
    else:
        await _press(row, "Modify")
        box = console.page.get_by_role("button", name="Send Modified", exact=True).first.locator("xpath=ancestor::div[.//textarea][1]")
        await box.locator("textarea").fill(MODIFIED, timeout=_TIMEOUT)
        await _press(box, "Send Modified")


@step(r'the draft was (sent as written|not sent|sent as modified)')
async def draft_outcome(ctx: Ctx, outcome: str) -> None:
    from agents.negotiation_agent.email_history import get_email_repository
    mail = next(m for m in await get_email_repository().list_by_deal(_deal_id(ctx)) if m.email_id == ctx.extra["email"])
    status, left = _value(mail.status), [e for e in ctx.emails if e.get("to") == ctx.ids["buyer_mail"]]
    if outcome == "not sent":
        assert status == "rejected" and not left, f"{status}, e-mails {left}"
        return
    assert status in ("sent", "modified_sent", "logged_only"), f"{status}: {mail.block_reason or mail.error}"
    want = MODIFIED if outcome == "sent as modified" else "here is our offer"
    assert want in (left[-1].get("body", "") if left else ""), f"what left: {left}"


# ── deal page: loading, milestones, documents ───────────────────────────────

@ui(r'I record loading with container "([^"]+)" and seal "([^"]+)"')
async def record_loading(ctx: Ctx, console: Any, container: str, seal: str) -> None:
    dialog = await _open_dialog(console.page, "Record loading + seal")
    await _enter(dialog, "Container number(s)", container)
    await _enter(dialog, "Seal number(s)", seal)
    await _press(dialog, "Record loading")


@ui(r"I record loading with no seal")
async def record_no_seal(ctx: Ctx, console: Any) -> None:
    dialog = await _open_dialog(console.page, "Record loading + seal")
    await _enter(dialog, "Container number(s)", "C1")
    await _press(dialog, "Record loading")


@step(r'the loading record holds container "([^"]+)" and seal "([^"]+)"')
async def loading_stored(ctx: Ctx, container: str, seal: str) -> None:
    loading = (await _get(ctx, "/deals/{D}/compliance"))["loading"]
    assert loading and loading["container_numbers"] == [container] and loading["seal_numbers"] == [seal], str(loading)


@ui(r'I record the milestone "([^"]+)"')
async def record_milestone(ctx: Ctx, console: Any, milestone: str) -> None:
    dialog = await _open_dialog(console.page, "Record milestone")
    await dialog.get_by_role("button", name=re.compile(rf"^{milestone.replace('_', ' ')}", re.I)).first.click(timeout=_TIMEOUT)
    await _press(dialog, f"Record {milestone}")


@step(r'the shipment\'s last milestone is "([^"]+)"')
async def last_milestone(ctx: Ctx, milestone: str) -> None:
    from services.shield_link.repository import get_repository
    order = await get_repository().get(ctx.ids["FRT"])
    assert order.last_milestone == milestone, f"last milestone {order.last_milestone}"


@ui(r"I open the generated commercial invoice")
async def open_document(ctx: Ctx, console: Any) -> None:
    label = console.page.get_by_text(re.compile(r"commercial invoice", re.I))
    assert await _visible(label), "the commercial invoice is not listed"
    await label.first.locator("xpath=ancestor::div[.//button[contains(., 'View')]][1]").get_by_role(
        "button", name="View", exact=True).first.click(timeout=_TIMEOUT)


# ── approvals inbox ─────────────────────────────────────────────────────────

def _rows(ctx: Ctx, console: Any, action: str | None = None) -> Any:
    """This deal's gates in the list on the left."""
    rows = console.page.get_by_role("button").filter(has_text=_deal_id(ctx))
    return rows.filter(has_text=_title(action)) if action else rows


async def _open_gate(ctx: Ctx, console: Any, action: str) -> None:
    row = _rows(ctx, console, action)
    assert await _visible(row), f"no {_title(action)} gate of {_deal_id(ctx)} is listed"
    await row.first.click(timeout=_TIMEOUT)
    await console.page.get_by_test_id("gate-approve").wait_for(state="visible", timeout=_TIMEOUT)


@step(r"a pending gate is listed")
async def a_pending_gate(ctx: Ctx) -> None:
    await deal_at_status(ctx, "D", "ESCROW_FUNDED", "FX-STD", "")
    await _need(ctx, "ISSUE_PO")


async def _need(ctx: Ctx, action: str) -> Any:
    await natural_gate(ctx, action)
    gates = await _gates(ctx, action, "PENDING")
    assert gates, f"no pending {action} gate; {[(g.action, g.status) for g in await _gates(ctx)]}"
    ctx.ids["APPR"], ctx.extra["action"] = gates[0].approval_id, action
    return gates[0]


async def _call(ctx: Ctx, method: str, path: str, body: dict[str, Any]) -> None:
    r = await ctx.call(method, path, json_body=body)
    assert r.status_code < 300, f"{path} -> {r.status_code} {r.text[:300]}"
    ctx.extra.pop("acted", None)


@step(r'a pending gate "([A-Z_]+)" is listed')
async def pending_gate(ctx: Ctx, action: str) -> None:
    """Each gate the way the application itself opens it."""
    from . import steps2
    if action in ("RELEASE_ESCROW_TRANCHE", "RELEASE_SUPPLIER_PAYOUT"):
        await deal_at_status(ctx, "D", "CLEARED", "FX-STD", "")
    elif action == "CONFIRM_BUYER_ACCEPTANCE":
        await deal_at_status(ctx, "D", "CLEARED", "FX-STD", " with the window open")
        await _call(ctx, "POST", "/escrow-guard/escrows/{ESC}/request-acceptance", {"accepted_by": "staff"})
    elif action == "CONFIRM_COUNTERPARTY_RISK":
        await _screening_review(ctx)
    elif action in ("CONFIRM_MATCH", "SEND_INDICATIVE_OFFER"):
        await deal_at_status(ctx, "D", "MATCHING", "FX-STD", " with buyer \"C1\" and supplier offer \"OF1\"")
        if action == "CONFIRM_MATCH":
            await steps2.pending_match(ctx)
        else:
            await steps2.buyer_no_price(ctx)
            await _call(ctx, "POST", "/deals/{D}/match/indicative-offer", {"candidate_id": "C1", "offer_id": "OF1"})
    elif action == "SEND_BUYER_OUTREACH":
        from shared.orchestration import outreach
        ctx.set_env("AUTONOMY_SEND_BUYER_OUTREACH", "L0")
        await deal_at_status(ctx, "D", "MATCHING", "FX-STD", " with 1 buyer candidate")
        await outreach.start_outreach(await _deal(ctx))
        await ctx.settle()
    else:
        raise NotAutomated(f"Gate not automated: {action}")
    await _need(ctx, action)


async def _screening_review(ctx: Ctx) -> None:
    from services.deals.repository import get_repository
    from shared.domain.events import DomainEvent, EventTopic
    from shared.orchestration import continuations
    await deal_at_status(ctx, "D", "NEGOTIATION_AGREED", "FX-STD", "")
    deal = await _deal(ctx)
    for party in deal.parties:
        if _value(party.role).lower() == "buyer":
            party.sanctions_status, party.sanctions_reason = "review", "name close to a listed company"
            party.sanctions_checked_at = datetime.now(timezone.utc)
    await get_repository().save(deal)
    await continuations.on_negotiation_agreed(DomainEvent(topic=EventTopic.NEGOTIATION_AGREED, deal_id=_deal_id(ctx), payload={
        "agreed_price": ctx.ids["buyer_price"], "negotiation_id": ctx.ids.get("N", "")}))
    await ctx.settle()


@step(r'a pending gate "RESOLVE_EXCEPTION" with playbook "([^"]+)" is listed')
async def playbook_gate(ctx: Ctx, playbook: str) -> None:
    """Opened by the resolver itself, from a failed inspection or an escrow nobody paid."""
    from .steps7 import exception_variant
    status, category, variant = {"reinspect": ("QC_FAILED", "QC_FAILED", "first failure"),
                                 "cancel_unfunded": ("ESCROW_PENDING", "PAYMENT_FAILED", "unfunded past grace")}[playbook]
    await deal_at_status(ctx, "D", status, "FX-STD", "")
    await exception_variant(ctx, category, variant)
    gate = await _need(ctx, "RESOLVE_EXCEPTION")
    assert gate.callback_payload.get("playbook") == playbook, str(gate.callback_payload)


@step(r"a pending payout gate limited by the supplier holdback is listed")
async def holdback_gate(ctx: Ctx) -> None:
    await deal_at_status(ctx, "D", "CLEARED", "FX-STD", " with T1, T2 and T3 released")
    gate = await _need(ctx, "RELEASE_SUPPLIER_PAYOUT")
    assert gate.callback_payload.get("limited_by") == "holdback", str(gate.callback_payload)


@step(r"an L1 gate expiring in 5 minutes is listed")
async def expiring_gate(ctx: Ctx) -> None:
    from services.hitl_approval.repository import get_repository
    await deal_at_status(ctx, "D", "ESCROW_FUNDED", "FX-STD", "")
    gate = await _gate_exists(ctx, "ISSUE_PO", amount=20000.0, payload={"deal_id": _deal_id(ctx)}, level="L1")
    record = await get_repository().get(gate.approval_id)
    await get_repository().save(record.model_copy(update={"expires_at": datetime.now(timezone.utc) + timedelta(minutes=5)}))


@ui(r'I open the pending gate "([A-Z_]+)"')
async def open_pending(ctx: Ctx, console: Any, action: str) -> None:
    await _open_gate(ctx, console, action)


@ui(r'the gate\'s detail "([^"]+)" is filled in')
async def detail_filled(ctx: Ctx, console: Any, label: str) -> None:
    value = (await _detail(console, label)).strip()
    assert value not in ("", "—", "none attached", "—/MT"), f"{label}: {value!r}"


async def _detail(console: Any, label: str) -> str:
    term = console.page.get_by_role("term").filter(has_text=re.compile(rf"^{re.escape(label)}$"))
    assert await _visible(term), f"no detail {label!r}"
    return await term.first.locator("xpath=following-sibling::dd").inner_text()


@ui(r'the gate\'s detail "([^"]+)" says "([^"]+)"')
async def detail_says(ctx: Ctx, console: Any, label: str, text: str) -> None:
    value = await _detail(console, label)
    assert text in value, f"{label}: {value!r}"


@ui(r'the gate\'s detail "([^"]+)" does not say "([^"]+)"')
async def detail_does_not_say(ctx: Ctx, console: Any, label: str, text: str) -> None:
    value = await _detail(console, label)
    assert text not in value, f"{label}: {value!r}"


@ui(r"the gate's row in the list counts down the minutes")
async def row_counts_down(ctx: Ctx, console: Any) -> None:
    text = await _rows(ctx, console, "ISSUE_PO").first.inner_text()
    assert re.search(r"\b[1-5]m\b", text), text


@ui(r'I approve the "([^"]+)" gate')
async def approve_named(ctx: Ctx, console: Any, title: str) -> None:
    action = title.upper().replace(" ", "_")
    ctx.extra["action"] = action
    await _open_gate(ctx, console, action)
    await console.page.get_by_test_id("gate-approve").click(timeout=_TIMEOUT)


@step(r"the gate is still listed as pending")
async def still_pending(ctx: Ctx) -> None:
    await _listed_as(ctx, "PENDING", "Pending")


@step(r"the gate is listed as approved")
async def listed_approved(ctx: Ctx) -> None:
    await _listed_as(ctx, "APPROVED", "Approved")


async def _listed_as(ctx: Ctx, status: str, badge: str) -> None:
    action = ctx.extra.get("action") or (await _gates(ctx))[0].action
    stored = await _gates(ctx, action)
    assert stored and stored[0].status == status, f"stored: {[(g.action, g.status) for g in stored]}"
    console = _console(ctx)

    async def check() -> None:
        row = _rows(ctx, console, action)
        assert await _visible(row), "the gate is not in the list"
        assert badge in await row.first.inner_text(), await row.first.inner_text()
    await console.run(check())


@step(r"(another operator|the same operator) approves the gate in another tab")
async def approves_elsewhere(ctx: Ctx, who: str) -> None:
    gate = next(g for g in await _gates(ctx) if g.status == "PENDING")
    ctx.extra["action"] = gate.action
    persona = "staff2" if who == "another operator" else "staff"
    r = await ctx.call("POST", f"/hitl-approval/approvals/{gate.approval_id}/resolve", persona=persona,
                       json_body={"decision": "APPROVE", "resolved_by": persona})
    assert r.status_code == 200, r.text[:300]


@step(r"a new gate is created")
async def new_gate(ctx: Ctx) -> None:
    console = _console(ctx)
    await console.run(console.page.evaluate("window.__same_page = true"))
    await a_pending_gate(ctx)


@ui(r"the gate appears in the list without a reload")
async def gate_appears(ctx: Ctx, console: Any) -> None:
    await _rows(ctx, console).first.wait_for(state="visible", timeout=20_000)  # the list is read every ten seconds
    assert await console.page.evaluate("window.__same_page === true"), "the page was loaded again"


async def _plain_gates(ctx: Ctx, n: int) -> list[Any]:
    """Gates whose approval starts nothing else, so the counts change only by the decision itself."""
    await deal_at_status(ctx, "D", "NEGOTIATING", "FX-STD", "")
    return [await _gate_exists(ctx, "PARSE_INBOUND_EMAIL", payload={"deal_id": _deal_id(ctx)}) for _ in range(n)]


@step(r"1 pending and 1 resolved gate exist")
async def one_and_one(ctx: Ctx) -> None:
    gates = await _plain_gates(ctx, 2)
    await _call(ctx, "POST", f"/hitl-approval/approvals/{gates[0].approval_id}/resolve", {"decision": "APPROVE", "resolved_by": "staff"})


@step(r"2 pending gates exist")
async def two_pending(ctx: Ctx) -> None:
    await _plain_gates(ctx, 2)


@ui(r'I choose the filter "(ALL|PENDING|RESOLVED)"')
async def choose_filter(ctx: Ctx, console: Any, name: str) -> None:
    await console.page.get_by_role("button", name=re.compile(rf"^{name}(\s*\(\d+\))?$")).first.click(timeout=_TIMEOUT)


@ui(r"I see (\d+) gates?(?: of the deal, all (Pending|Approved|Pending or Approved))")
async def see_gates(ctx: Ctx, console: Any, n: str, badge: str) -> None:
    texts = await _rows(ctx, console).all_inner_texts()
    assert len(texts) == int(n), f"{len(texts)} gates listed"
    assert all(any(b in t for b in badge.split(" or ")) for t in texts), texts


async def _badge(console: Any) -> int:
    text = await console.page.get_by_role("heading", name="Approvals Inbox").locator("xpath=..").inner_text()
    found = re.search(r"\d+", text)
    return int(found.group()) if found else 0


@ui(r"I note the pending count")
async def note_count(ctx: Ctx, console: Any) -> None:
    await console.page.get_by_role("heading", name="Approvals Inbox").wait_for(timeout=_TIMEOUT)
    await _rows(ctx, console).first.wait_for(timeout=_TIMEOUT)
    ctx.extra["pending"] = await _badge(console)


@step(r"the pending count goes down by 1 and equals the gates that wait")
async def count_down(ctx: Ctx) -> None:
    waiting = len(await _get(ctx, "/hitl-approval/approvals?status=PENDING"))
    console = _console(ctx)
    shown = await console.run(_badge(console))
    assert shown == waiting == ctx.extra["pending"] - 1, f"shown {shown}, waiting {waiting}, before {ctx.extra['pending']}"
    link = await console.run(console.page.get_by_role("link", name=re.compile("Approvals")).first.inner_text())
    assert (str(waiting) if waiting <= 99 else "99+") in link, f"menu: {link!r}, waiting {waiting}"


# ── money, exceptions ───────────────────────────────────────────────────────

@step(r'the page totals equal the sum of "GET (/escrow-guard/ledgers)"')
async def totals_match(ctx: Ctx, path: str) -> None:
    rows = await _get(ctx, path)
    want = {"money-held-principal": "principal", "money-released-to-portless-net": "net_to_portless",
            "money-supplier-payouts": "payouts_total", "money-realized-margin-so-far": "realized_margin"}
    assert rows, "no ledger"
    console = _console(ctx)
    for tile, field in want.items():
        text = await console.run(console.page.get_by_test_id(tile).inner_text(timeout=_TIMEOUT))
        shown = re.search(r"-?\$[\d,]+\.\d\d", text)
        assert shown, f"{tile}: {text!r}"
        total = sum(float(r.get(field) or 0) for r in rows)
        assert abs(float(re.sub(r"[$,]", "", shown.group())) - total) < 0.011, f"{tile} shows {shown.group()}, ledgers {total:.2f}"
    assert any(float(r.get("payouts_total") or 0) > 0 for r in rows), "no payout in any ledger: the sums prove little"


@ui(r"I download the journal as CSV")
async def download_journal(ctx: Ctx, console: Any) -> None:
    await console.page.get_by_role("button", name="Download CSV", exact=True).first.click(timeout=_TIMEOUT)


@step(r"the file holds the deal's journal entries")
async def journal_file(ctx: Ctx) -> None:
    from pathlib import Path
    journal = await _get(ctx, "/escrow-guard/deals/{D}/journal")
    console = _console(ctx)
    text = Path(await console.run(console.downloads[-1].path())).read_text(encoding="utf-8-sig")
    lines = text.strip().splitlines()
    assert journal["entries"], "the deal has no journal"
    missing = [e for e in journal["entries"] if not any(e["debit"] in row and e["credit"] in row for row in lines)]
    assert len(lines) > len(journal["entries"]) and not missing, f"{missing[:2]} not in {text[:300]}"


@step(r'an exception "([^"]+)" exists')
async def exception_exists(ctx: Ctx, alias: str) -> None:
    from .steps7 import exception_variant
    await deal_at_status(ctx, "D", "QC_FAILED", "FX-STD", "")
    await exception_variant(ctx, "QC_FAILED", "first failure")
    ctx.ids[alias] = ctx.ids["EXC"]


@ui(r'I see exception "([^"]+)"')
async def see_exception(ctx: Ctx, console: Any, alias: str) -> None:
    assert await _visible(console.page.get_by_text(ctx.ids[alias][:14])), f"{ctx.ids[alias]} is not listed"


@ui(r'I see the detail of "([^"]+)"')
async def see_exception_detail(ctx: Ctx, console: Any, alias: str) -> None:
    page = console.page
    assert await _visible(page.get_by_text(ctx.ids[alias], exact=True)), "the detail of the exception is not open"
    assert await _visible(page.get_by_role("heading", name="QC FAILED")), "its category is not shown"
    assert "Remediation Plan" in await page.locator("body").inner_text() and not await page.get_by_text("No plan generated yet").count()


# ── settings ────────────────────────────────────────────────────────────────

@ui(r'I set "([^"]+)" to "(L[0-3])"')
async def set_level(ctx: Ctx, console: Any, label: str, level: str) -> None:
    ctx.extra["shared_changed"] = True
    name = console.page.get_by_text(label, exact=True)
    assert await _visible(name), f"no action {label!r}"
    await name.last.locator(f"xpath=ancestor::div[.//button[normalize-space()='{level}']][1]").get_by_role(
        "button", name=level, exact=True).click(timeout=_TIMEOUT)


async def _policy(ctx: Ctx, action: str) -> dict[str, Any]:
    return next(a for a in (await _get(ctx, "/hitl-approval/autonomy-policy"))["actions"] if a["action"] == action)


@step(r'the saved level of "([A-Z_]+)" is "(L[0-3]|none)"')
async def saved_level(ctx: Ctx, action: str, level: str) -> None:
    ctx.extra["shared_changed"] = True
    row = await _policy(ctx, action)
    assert (row["override"] or "none") == level, str(row)


@step(r'a saved level "(L[0-3])" for "([A-Z_]+)"')
async def level_saved_before(ctx: Ctx, level: str, action: str) -> None:
    await _call(ctx, "PUT", "/hitl-approval/autonomy-policy", {"levels": {action: level}, "updated_by": "staff"})
    await saved_level(ctx, action, level)


@ui(r'I fill the money threshold with "([^"]+)"')
async def fill_threshold(ctx: Ctx, console: Any, value: str) -> None:
    ctx.extra["shared_changed"] = True
    await console.page.get_by_placeholder(re.compile("every money gate waits")).fill(value, timeout=_TIMEOUT)


@ui(r"I clear the overrides")
async def clear_overrides(ctx: Ctx, console: Any) -> None:
    await _press(console.page, "Reset")


async def _add_line(ctx: Ctx, console: Any, **values: str) -> None:
    page = console.page
    ctx.extra["shared_changed"] = True
    await _press(page, "Add line")
    labels = {"product_id": "Product id", "hs": "HS code *", "name": "Name *"}
    for key, value in values.items():
        text = page.locator("p").filter(has_text=re.compile(rf"^\s*{re.escape(labels[key])}\s*$"))
        await text.last.locator("xpath=..").locator("input").fill(value, timeout=_TIMEOUT)  # the newest line is the last one


@ui(r'I add a product "([^"]+)" with HS "([^"]+)"')
async def add_product(ctx: Ctx, console: Any, name: str, hs: str) -> None:
    await _add_line(ctx, console, name=name, hs=hs)


@ui(r"I add a product with no name")
async def add_product_no_name(ctx: Ctx, console: Any) -> None:
    await _add_line(ctx, console, hs="10063020")


@ui(r'I add a product with HS "([^"]+)"')
async def add_product_hs(ctx: Ctx, console: Any, hs: str) -> None:
    await _add_line(ctx, console, name="Rice", hs=hs)


@ui(r"I add two lines with one id")
async def add_twins(ctx: Ctx, console: Any) -> None:
    await _add_line(ctx, console, product_id="rice", name="Rice", hs="10063020")
    await _add_line(ctx, console, product_id="rice", name="Broken rice", hs="10064000")


@step(r'the stored catalogue has "([^"]+)" with HS "([^"]+)"')
async def catalogue_has(ctx: Ctx, name: str, hs: str) -> None:
    rows = [(p["name"], p["hs_code"]) for p in (await _get(ctx, "/trade-min/catalogue"))["products"]]
    assert (name, hs) in rows, str(rows)


# ── system health, organizations ────────────────────────────────────────────

@step(r"the readiness checks are listed")
async def readiness_listed(ctx: Ctx) -> None:
    report = await _get(ctx, "/health/readiness")
    console = _console(ctx)

    async def read() -> tuple[list[str], str]:
        await console.page.get_by_text("Production readiness").first.wait_for(timeout=_TIMEOUT)
        return await console.page.get_by_role("listitem").all_text_contents(), await console.page.locator("main").first.inner_text()
    items, page = await console.run(read())
    assert len(report["checks"]) > 10, "the backend reports hardly any check"
    missing = [c["id"] for c in report["checks"] if not any(i.startswith(c["label"] + c["status"]) for i in items)]
    assert not missing, f"not listed with their status: {missing}"
    for n, word in ((report["fail_count"], "fail"), (report["warn_count"], "warn")):
        assert f"{n} {word}" in page, f"{n} {word} is not shown"


@ui(r'I create an organization named "([^"]+)"')
async def create_org(ctx: Ctx, console: Any, name: str) -> None:
    await console.page.get_by_label("Organization name").fill(name, timeout=_TIMEOUT)
    await _press(console.page, "Create")


@step(r'the organization "([^"]+)" is stored and listed')
async def org_listed(ctx: Ctx, name: str) -> None:
    orgs = [o for o in await _get(ctx, "/identity/organizations") if o["name"] == name]
    assert orgs, f"{name} is not stored"
    console = _console(ctx)
    assert await console.run(_visible(console.page.get_by_text(orgs[-1]["org_id"], exact=True))), f"{name} is not listed"


@step(r"a person without an organization, and an organization to put them in")
async def person_and_org(ctx: Ctx) -> None:
    who = PERSONAS["org_user"] or {}
    r = await ctx.client.get("/identity/me", headers=who)
    assert r.status_code == 200, r.text[:200]
    r = await ctx.client.post("/identity/organizations", headers=PERSONAS["staff"], json={"name": f"QA Buyer {ctx.ids['uid']}"})
    assert r.status_code < 300, r.text[:200]
    ctx.ids.update(USR=who["X-User-ID"], USR_MAIL=who["X-User-Email"], ORG=r.json()["org_id"])


@ui(r"I assign the person to the organization")
async def assign_person(ctx: Ctx, console: Any) -> None:
    mail = console.page.get_by_text(ctx.ids["USR_MAIL"], exact=True)
    assert await _visible(mail), "the person is not listed"
    row = mail.last.locator("xpath=ancestor::div[.//select][1]")
    await row.locator("select").select_option(ctx.ids["ORG"], timeout=_TIMEOUT)
    await _press(row, "Assign")


@step(r"the person still has no organization")
async def person_unassigned(ctx: Ctx) -> None:
    user = next(u for u in await _get(ctx, "/identity/users") if u["user_id"] == ctx.ids["USR"])
    assert not user["org_id"], str(user)
