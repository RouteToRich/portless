"""One list of everything that waits for a person, the most money first, each with a suggested answer.

It collects what the console shows on many pages: approvals, actions that failed after an approval,
problems without an approval, prospects where the move is ours, files that do not match the order,
requests from buyers, standing orders and yearly agreements that could not go on, and registrations
that lapse. The suggestion is made by fixed rules from the record itself and decides nothing: a
person still presses the button, and every rule of the approval still holds.

``GET /hitl-approval/daily-list``, the console's Today page, the top of the daily Telegram message,
and the word ``today`` sent to the bot by a linked member of staff.
"""
from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable
from datetime import datetime, timedelta, timezone
from typing import Any, Literal

from pydantic import BaseModel

logger = logging.getLogger(__name__)

Answer = Literal["approve", "look", "reply", "retry", "do"]


class Item(BaseModel):
    id: str
    kind: str
    """approval | failed_action | problem | prospect | file | buyer_request | standing_order | agreement | paper | registration |
    shared_booking"""
    title: str
    why: str = ""
    deal_id: str | None = None
    money_usd: float | None = None
    """Money that waits on it: the approval's own amount, else what the deal is worth to the buyer."""
    answer: Answer
    suggestion: str
    path: str
    """Console page that settles it."""
    since: datetime | None = None
    until: datetime | None = None
    """When it answers itself or lapses."""


_INFO = frozenset({"templated_notification", "templated_outreach", "followup", "supplier_price_leverage", "checklist_equals_papers"})
_WORDS = {
    "email_quote_cheaper": "a forwarder's quote is cheaper: choose it on the deal page instead",
    "checklist_differs": "the checklist does not match our papers",
    "escrow_overpaid": "the buyer paid too much",
    "outside_deal_limits": "it is outside the limits you set for this deal",
    "sender_not_verified": "the sender is not a known address of this company",
    "price_out_of_band": "the draft had a price outside the allowed range",
    "counterparty_leak": "the draft names the other side",
    "buyer_sanctions_review": "the sanctions check of the buyer needs a decision",
    "registry_unchecked": "a registry gave no answer about this supplier",
    "platform_paused": "it was made while the system was paused",
    "four_eyes_required": "two people have to approve it",
}


def _aware(dt: datetime | None) -> datetime | None:
    return dt if dt is None or dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def _status(x: Any) -> str:
    return str(getattr(x, "value", x) or "")


def _say(flag: str) -> str:
    return _WORDS.get(flag) or flag.replace("compliance:", "compliance: ").replace("_", " ")


def suggest(a: Any) -> tuple[Answer, str]:
    """Pure: what to answer on an approval, from its own record. Approve only when nothing on it is a warning."""
    from shared.auth import roles
    from shared.orchestration.deal_limits import _HARMLESS
    flags = [str(f) for f in a.risk_flags]
    warnings = [f for f in flags if f not in _HARMLESS and f not in _INFO and not f.startswith(("probability_", "playbook:"))]
    if a.action == "PARSE_INBOUND_EMAIL":
        return "reply", "Read the message and answer it" + (f": {_say('sender_not_verified')}." if "sender_not_verified" in flags else ".")
    if a.action == "RESOLVE_EXCEPTION":
        plan = (a.callback_payload or {}).get("playbook")
        return "look", f"Read the plan; approving runs it ({str(plan).replace('_', ' ')})." if plan else "Read the plan first."
    if a.action in roles.COMPLIANCE_ACTIONS:
        return "look", "A compliance question: read the findings before you decide."
    if a.action == "APPROVE_TRANSPORT_DOCUMENT":
        return "look", "Read the draft bill of lading: names, containers, seals and weight."
    if a.action == "APPROVE_SB_CHECKLIST" and "checklist_equals_papers" not in flags and not warnings:
        return "look", "Read the checklist and compare it with the invoice."
    if warnings == ["outside_deal_limits"] and a.limits_note:
        return "look", f"Outside the limits you set for this deal: {a.limits_note}"
    if warnings:
        return "look", "Look first: " + "; ".join(_say(w) for w in warnings[:3]) + "."
    if a.action == "APPROVE_SB_CHECKLIST":
        return "approve", "The HS code, the FOB value and the incentives match our papers."
    if a.approvals:
        return "approve", f"{a.approvals[0].approved_by} approved it; it needs a second person."
    return "approve", "There is no warning on it."


class _Book:
    """Deals by id with what each is worth, read once per list."""

    def __init__(self) -> None:
        self.deals: dict[str, Any] = {}
        self._worth: dict[str, float | None] = {}

    async def load(self) -> None:
        from services.deals.repository import get_repository  # type: ignore[import]
        self.deals = {d.deal_id: d for d in await get_repository().list_active(limit=5000)}

    async def worth(self, deal_id: str | None) -> float | None:
        if not deal_id or deal_id not in self.deals:
            return None
        if deal_id not in self._worth:
            from services.dealmaker.repository import get_repository  # type: ignore[import]
            deal = self.deals[deal_id]
            pi = await get_repository().get_pi_by_deal(deal_id)
            price, quantity = deal.buyer_target_price_usd, deal.quantity_mt
            self._worth[deal_id] = float(pi.total_value) if pi else round(price * quantity, 2) if price and quantity else None
        return self._worth[deal_id]

    async def weigh(self, deal_ids: Any) -> None:
        """Read what these are worth side by side, before a list goes through them one by one."""
        from shared.reading import side_by_side
        await side_by_side(self.worth, sorted({d for d in deal_ids if d}))


async def _approvals(book: _Book, now: datetime) -> list[Item]:
    from services.hitl_approval.repository import get_repository  # type: ignore[import]
    from shared.orchestration.autonomy_policy import _BY_ACTION
    out = []
    waiting = await get_repository().list_by_status("PENDING")
    await book.weigh(a.deal_id for a in waiting if not a.financial_impact_usd)
    for a in waiting:
        answer, why = suggest(a)
        cls = _BY_ACTION.get(a.action)
        out.append(Item(
            id=a.approval_id, kind="approval", deal_id=a.deal_id, title=cls.label if cls else a.action.replace("_", " ").capitalize(),
            why=(a.summary or "")[:300], money_usd=a.financial_impact_usd or await book.worth(a.deal_id), answer=answer, suggestion=why,
            path=f"/approvals/{a.approval_id}", since=a.created_at, until=a.expires_at))
    return out


async def _failed(book: _Book, now: datetime) -> list[Item]:
    from services.hitl_approval.repository import get_repository  # type: ignore[import]
    out = []
    for state in ("FAILED", "LOST"):
        for a in await get_repository().list_callbacks(state):
            if (_aware(a.callback_at) or now) < now - timedelta(days=30):
                continue
            money = "Check at the provider whether it was paid, then run it again." if a.action.startswith("RELEASE_") else \
                "Read the error, correct it and run it again."
            out.append(Item(
                id=a.approval_id, kind="failed_action", deal_id=a.deal_id,
                title=f"Approved, but not done: {a.action.replace('_', ' ').lower()}", why=(a.callback_error or "the server stopped")[:300],
                money_usd=a.financial_impact_usd or await book.worth(a.deal_id), answer="retry", suggestion=money,
                path=f"/approvals/{a.approval_id}", since=a.callback_at))
    return out


async def _problems(book: _Book, now: datetime) -> list[Item]:
    from services.exception_resolver.repository import get_repository  # type: ignore[import]
    from services.exception_resolver.schemas import ExceptionStatus  # type: ignore[import]
    from services.hitl_approval.repository import get_repository as approvals  # type: ignore[import]
    pending = {a.approval_id for a in await approvals().list_by_status("PENDING")}
    out = []
    for state in ("UNRESOLVABLE", "ESCALATED", "OPEN"):
        found = await get_repository().list_by_status(ExceptionStatus(state))
        await book.weigh(r.deal_id for r in found)
        for r in found:
            fresh = state == "OPEN" and now - (_aware(r.raised_at) or now) < timedelta(hours=1)  # being worked on
            if r.approval_id in pending or fresh or r.approval_id and state == "ESCALATED":
                continue  # its approval is on the list, or was answered
            steps = r.analysis.remediation_steps if r.analysis else []
            out.append(Item(
                id=r.exception_id, kind="problem", deal_id=r.deal_id,
                title="Problem: " + (r.category.value.replace("_", " ").lower() if r.category else "not sorted yet"),
                why=(r.analysis.summary if r.analysis else r.raw_detail)[:300], money_usd=await book.worth(r.deal_id), answer="look",
                suggestion=steps[0][:200] if steps else "Read it and decide on the deal page.", path="/exceptions", since=r.raised_at))
    return out


async def _prospects(book: _Book, now: datetime) -> list[Item]:
    from shared.orchestration import prospect_desk
    out = []
    rows = await prospect_desk.desk(list(book.deals.values()))
    await book.weigh(r.deal_id for r in rows if not r.parked and r.waiting_on == "us")
    for r in rows:
        if r.parked or r.waiting_on != "us" or not r.actions or r.actions[0].owner != "us" or r.actions[0].kind in ("wait", "confirm", "send_offer"):
            continue  # confirm and send_offer have their own approval
        out.append(Item(id=r.deal_id, kind="prospect", deal_id=r.deal_id, title=f"Prospect HS {r.hs_code} to {r.market or '?'}",
                        why=r.waiting_detail, money_usd=await book.worth(r.deal_id) or r.expected_value_usd, answer="do",
                        suggestion=r.actions[0].text, path="/prospects", since=r.last_activity_at))
    return out


async def _files(book: _Book, now: datetime) -> list[Item]:
    from services.portal import files, links, reader  # type: ignore[import]
    out = []
    for deal_id in sorted(await links.with_files() & set(book.deals)):
        for s in await links.states(deal_id):
            for f in reader.open_points(s.get("files", [])):
                r = f["reading"]
                diffs = [files.sentence(d) for d in r.get("differences") or []]
                asked = " We asked for a correction." if f.get("asked_at") else ""
                out.append(Item(
                    id=f"{deal_id}:{s['role']}:{f['id']}", kind="file", deal_id=deal_id,
                    title=f"{'Does not match the order' if diffs else 'Could not be read'}: {f['name']}",
                    why=" ".join(diffs) or files.WHY.get(r.get("why", ""), ""), money_usd=await book.worth(deal_id), answer="look",
                    suggestion=(f"Ask the {files.WHO[links.side_of(s['role'])]} to correct it, or mark it as fine." if diffs else
                                "Open the file and mark it as fine, or write to the sender.") + asked,
                    path=f"/deals/{deal_id}", since=datetime.fromisoformat(f["at"])))
    return out


async def _requests(book: _Book, now: datetime) -> list[Item]:
    from services.portal import buyer_requests  # type: ignore[import]
    return [Item(
        id=r["request_id"], kind="buyer_request", title=f"{r['company']} ({r['country']}) asks for {r['quantity_mt']:g} MT of {r['product']}",
        why="; ".join(r["reasons"]) or ("the link to confirm the mailbox could not be sent" if r["status"] == "new" else "the checks were cut off"),
        money_usd=round(r["quantity_mt"] * r["target_price"], 2) if r["target_price"] else None, answer="look",
        suggestion="Check the company, then start the prospect or refuse it.", path="/prospects",
        since=datetime.fromisoformat(r["created_at"])) for r in await buyer_requests.waiting(now)]


async def _repeating(book: _Book, now: datetime) -> list[Item]:
    from shared.orchestration import contracts, standing_orders
    out = [Item(id=c["contract_id"], kind="agreement", deal_id=c["deal_id"], title=f"Yearly agreement with {c['buyer']}", why=c["why"],
                money_usd=c["money_usd"], answer="do", suggestion="Correct this on the agreement, or the next delivery is not offered.",
                path=f"/deals/{c['deal_id']}") for c in await contracts.problems(now.date())]
    for o in await standing_orders.list_all("active"):
        last = o.runs[-1] if o.runs else None
        if last and last.problem:
            out.append(Item(id=o.order_id, kind="standing_order", deal_id=o.source_deal_id, title=f"Standing order of {o.buyer}", why=last.problem,
                            money_usd=round(o.quantity_mt * o.buyer_price_usd, 2) if o.buyer_price_usd else None, answer="do",
                            suggestion="Agree a new price or open the order now.", path="/prospects", since=last.at))
    return out


async def _papers(book: _Book, now: datetime) -> list[Item]:
    """Papers of ships at sea: the insurer told before it leaves, the bill of lading with the buyer before it arrives."""
    from shared.orchestration import bill_of_lading
    out = []
    from shared.reading import side_by_side
    sailing = [d for d in book.deals.values() if _status(d.status) in ("IN_TRANSIT", "CLEARED")]
    for deal, papers in zip(sailing, await side_by_side(lambda d: bill_of_lading.open_papers(d, now), sailing), strict=True):
        for n in papers:
            out.append(Item(id=f"{deal.deal_id}:{n['paper']}", kind="paper", deal_id=deal.deal_id, title=n["title"], why=n["why"],
                            money_usd=await book.worth(deal.deal_id), answer="do" if n["ready"] else "look", suggestion=n["do"],
                            path=f"/deals/{deal.deal_id}"))
    return out


async def _shared_bookings(book: _Book, now: datetime) -> list[Item]:
    """Orders that can share one booking and cost less together, and one that fell out of a booking already taken."""
    from shared.orchestration import shared_booking
    out = []
    for g in await shared_booking.view(now):
        names = ", ".join(o["deal_id"] for o in g["orders"])
        if g["fell_out"]:
            out.append(Item(
                id=g["group_id"], kind="shared_booking", title=f"{', '.join(g['fell_out'])} does not travel with the shared booking to {g['pod']}",
                why=f"{g['chosen']['forwarder']} gave one price for {names}.", money_usd=g["chosen"]["total_usd"], answer="do",
                suggestion="Ask the forwarder to take out its containers and whether the price of the others stays.", path="/partners"))
            continue
        top = next((o for o in g["offers"] if o["valid"]), None)
        if g["status"] != "asked" or top is None or (top["saving_usd"] is not None and top["saving_usd"] <= 0):
            continue
        saving = f"It saves USD {top['saving_usd']:,.0f}." if top["saving_usd"] else "Not every order has a price of its own to compare with."
        out.append(Item(
            id=g["group_id"], kind="shared_booking", title=f"{len(g['orders'])} orders can go to {g['pod']} in one booking", why=f"{names}. {saving}",
            money_usd=top["total_usd"], answer="do", suggestion=f"Take the offer of {top['forwarder']}: USD {top['total_usd']:,.0f} for all.",
            path="/partners"))
    return out


async def _registrations(book: _Book, now: datetime) -> list[Item]:
    from shared import registrations
    out = []
    for r in await registrations.expiring():
        left = r.get("days_left")
        out.append(Item(id=str(r["kind"]), kind="registration", title=f"Registration {r['kind']}",
                        why="It has lapsed." if r["status"] == "expired" else f"It lapses in {left} days.", answer="do",
                        suggestion="Renew it and enter the new date.", path="/health"))
    from shared.orchestration import cha
    for a in await cha.agents():
        licence = cha.licence_state(a, now.date())
        if licence["state"] != "ok":
            why = {"lapsed": "Its licence has lapsed: no order goes to it.", "no_date": "Its licence has no end date: no order goes to it.",
                   "stopped": f"Customs says its licence is {(a.get('notice') or {}).get('status')}: no order goes to it."}
            out.append(Item(id=a["agent_id"], kind="registration", title=f"Customs agent {a['firm']}",
                            why=why.get(licence["state"], f"Its licence ends in {licence['days_left']} days."), answer="do",
                            suggestion=("Add another agent at this port." if licence["state"] == "stopped"
                                        else "Ask for the renewed licence and enter its new date."), path="/partners"))
    return out


_SOURCES: tuple[Callable[[_Book, datetime], Awaitable[list[Item]]], ...] = (
    _approvals, _failed, _problems, _files, _requests, _papers, _shared_bookings, _repeating, _prospects, _registrations)


async def build(now: datetime | None = None) -> dict[str, Any]:
    """Every source on its own: one that cannot be read is named, never silently left out."""
    now = now or datetime.now(timezone.utc)
    book, items, unread = _Book(), [], []
    try:
        await book.load()
    except Exception as exc:  # noqa: BLE001
        logger.warning("Daily list: deals not read: %s", exc)
        unread.append("deals")
    for source in _SOURCES:
        try:
            items += await source(book, now)
        except Exception as exc:  # noqa: BLE001
            logger.warning("Daily list: %s not read: %s", source.__name__, exc)
            unread.append(source.__name__.strip("_"))
    items.sort(key=lambda i: (-(i.money_usd or 0), _aware(i.since) or now))
    return {"generated_at": now.isoformat(), "total": len(items), "to_approve": sum(1 for i in items if i.answer == "approve"),
            "items": [i.model_dump(mode="json") for i in items[:200]], "not_read": unread}


def render(d: dict[str, Any], most: int = 8) -> str:
    """The list as a message."""
    if not d["items"]:
        text = "Nothing waits for you."
    else:
        text = f"{d['total']} waiting for you, the most money first:"
        for n, i in enumerate(d["items"][:most], 1):
            money = f", USD {i['money_usd']:,.0f}" if i["money_usd"] else ""
            deal = f" ({i['deal_id']}{money})" if i["deal_id"] else f" ({money[2:]})" if money else ""
            word = "Suggestion: approve. " if i["answer"] == "approve" else ""
            text += f"\n{n}. {i['title']}{deal}\n   {word}{i['suggestion']}"
        if d["total"] > most:
            text += f"\nand {d['total'] - most} more on the Today page."
    if d["not_read"]:
        text += f"\nCould not be read: {', '.join(d['not_read'])}."
    return text
