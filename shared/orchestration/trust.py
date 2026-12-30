"""Automation that grows with trust: after many unchanged approvals of one kind of step, PortLess
asks once whether it may do that step by itself from now on.

It only asks. A person answers on Telegram or on Autonomy Settings, and the answer is a normal
autonomy setting (L2) that can be changed there at any time. What it never offers: payments, orders
that commit money, compliance, customs and carrier declarations, choosing a partner or agreeing a
price. A draft with a warning still waits for a person, whatever was answered.

Evidence is the approvals themselves: the latest decisions people made on that step, newest first,
until one was rejected, changed before sending, or failed when it was carried out. A step that runs
by itself goes back to asking as soon as a person rejects one or one fails.
"""
from __future__ import annotations

import logging
import os
from datetime import datetime, timezone
from typing import Any

logger = logging.getLogger(__name__)

ELIGIBLE = {
    "SEND_NEGOTIATION_EMAIL": "Send negotiation e-mails",
    "SEND_INDICATIVE_OFFER": "Send a price range to an interested buyer",
    "SEND_BEST_AND_FINAL": "Ask the other suppliers for their best price",
    "CONFIRM_SUPPLIER_ORDER": "Take a supplier's e-mailed yes to a firm order",
    "CONFIRM_PI_ACCEPTANCE": "Take a buyer's e-mailed yes to an invoice",
}
_COLLECTION = "trust_answers"
_memory: dict[str, dict[str, Any]] = {}


def _number(name: str, default: int) -> int:
    try:
        return max(1, int(os.getenv(name, str(default))))
    except ValueError:
        return default


def needed() -> int:
    return _number("TRUST_APPROVALS_NEEDED", 20)


def deals_needed() -> int:
    return _number("TRUST_DEALS_NEEDED", 3)


def _collection() -> Any | None:
    from shared.mongo import collection
    return collection(_COLLECTION)


async def _row(action: str) -> dict[str, Any]:
    col = _collection()
    return dict((_memory.get(action) if col is None else await col.find_one({"_id": action})) or {})


async def _keep(action: str, fields: dict[str, Any]) -> None:
    col = _collection()
    if col is None:
        _memory.setdefault(action, {}).update(fields)
    else:
        await col.update_one({"_id": action}, {"$set": fields}, upsert=True)


def _utc(value: Any) -> datetime:
    d = value if isinstance(value, datetime) else datetime.fromisoformat(str(value))
    return d if d.tzinfo else d.replace(tzinfo=timezone.utc)


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _by_person(a: Any) -> bool:
    return a.status in ("APPROVED", "REJECTED") and bool(a.resolved_by) and not str(a.resolved_by).startswith("system")


def has_warning(flags: list[str]) -> bool:
    from shared.orchestration.deal_limits import _HARMLESS
    return bool(set(flags) - _HARMLESS - {"supplier_price_leverage"})  # the last is on every such request


async def must_ask(action: str, flags: list[str]) -> bool:
    """This step runs by itself because of trust, but this one carries a warning."""
    return action in ELIGIBLE and has_warning(flags) and (await _row(action)).get("answer") == "yes"


def streak(decisions: list[Any], since: datetime | None) -> dict[str, int]:
    """Approvals in a row without a change, newest first, given after ``since``."""
    count, deals = 0, set()
    rows = [a for a in decisions if _by_person(a) and a.resolved_at]
    for a in sorted(rows, key=lambda a: _utc(a.resolved_at), reverse=True):
        if since is not None and _utc(a.resolved_at) <= since:
            break
        if a.status == "REJECTED" or a.modified_body or a.callback_state in ("FAILED", "LOST"):
            break
        if has_warning(a.risk_flags):
            continue  # it had a warning: a person would be asked in any case, so it proves nothing
        count += 1
        deals.add(a.deal_id)
    return {"approvals": count, "deals": len(deals)}


async def _all() -> list[Any]:
    from services.hitl_approval.repository import get_repository  # type: ignore[import]
    return await get_repository().list_by_status(None)


async def _look(action: str, approvals: list[Any] | None = None) -> dict[str, Any]:
    from shared.orchestration.autonomy_policy import resolve_level
    row = await _row(action)
    rows = [a for a in (await _all() if approvals is None else approvals) if a.action == action]
    seen = streak(rows, _utc(row["answered_at"]) if row.get("answered_at") else None)
    alone = resolve_level(action) in ("L2", "L3")
    return {"action": action, "label": ELIGIBLE[action], "by_itself": alone, **seen,
            "needed": needed(), "deals_needed": deals_needed(),
            "ready": not alone and seen["approvals"] >= needed() and seen["deals"] >= deals_needed(),
            "answer": row.get("answer"), "answered_by": row.get("answered_by"), "answered_at": row.get("answered_at"),
            "note": row.get("note"), "asked_at": row.get("asked_at")}


async def overview() -> list[dict[str, Any]]:
    approvals = await _all()
    return [await _look(a, approvals) for a in ELIGIBLE]


async def after_decision(a: Any) -> None:
    """A person has just decided a gate: maybe ask, maybe go back to asking. Never raises."""
    if a.action not in ELIGIBLE:
        return
    try:
        if a.status == "REJECTED":
            await take_back(a.action, f"one was rejected by {a.resolved_by}")
        elif a.status == "APPROVED":
            now = await _look(a.action)
            if now["ready"] and not now["asked_at"]:
                await _keep(a.action, {"asked_at": _now().isoformat()})
                await _ask(now)
    except Exception as exc:  # noqa: BLE001 - never in the way of a decision
        logger.warning("Trust: %s not looked at: %s", a.action, exc)


async def _ask(t: dict[str, Any]) -> None:
    from shared import telegram
    await telegram.send_message(
        f"{t['label']}: you approved the last {t['approvals']}, on {t['deals']} deals, without a change.\n\n"
        "Should PortLess do this by itself from now on? Anything with a warning still comes to you, payments always do, "
        "and it goes back to asking as soon as one is rejected or fails.",
        reply_markup=keyboard(t["action"]))


def keyboard(action: str, *, sure: bool = False) -> dict[str, Any]:
    first = {"text": "Yes, from now on", "callback_data": f"TY:{action}"} if sure else {"text": "Do it by itself", "callback_data": f"ty:{action}"}
    return {"inline_keyboard": [[first, {"text": "Keep asking me", "callback_data": f"tn:{action}"}]]}


async def answer(action: str, yes: bool, by: str) -> dict[str, Any]:
    """A person's answer. A no counts the approvals from here again before the next question."""
    from shared import audit_log
    from shared.orchestration.autonomy_policy import set_policy
    if action not in ELIGIBLE:
        raise KeyError(action)
    now = await _look(action)
    if yes:
        if now["by_itself"]:
            return now
        if not now["ready"]:
            raise ValueError(f"only {now['approvals']} approvals in a row on {now['deals']} deals so far; "
                             f"{now['needed']} on {now['deals_needed']} are needed")
        await set_policy({action: "L2"}, updated_by=by)
    await _keep(action, {"answer": "yes" if yes else "no", "answered_by": by, "answered_at": _now().isoformat(),
                         "asked_at": None, "note": None})
    await audit_log.record("trust.granted" if yes else "trust.declined", by, action,
                           {"approvals": now["approvals"], "deals": now["deals"]})
    return await _look(action)


async def take_back(action: str, why: str, by: str = "system:trust") -> bool:
    """Ask a person again. Only a step that got here by trust; a level somebody set by hand stays."""
    from shared import audit_log, telegram
    from shared.orchestration.autonomy_policy import current_overrides, set_policy
    if action not in ELIGIBLE or (await _row(action)).get("answer") != "yes":
        return False
    if (current_overrides().get(action) or {}).get("level") == "L2":
        await set_policy({action: None}, updated_by=by)
    await _keep(action, {"answer": "taken_back", "answered_by": by, "answered_at": _now().isoformat(),
                         "asked_at": None, "note": why[:200]})
    await audit_log.record("trust.taken_back", by, action, {"why": why})
    if by.startswith("system") and telegram.configured():
        await telegram.send_message(f"{ELIGIBLE[action]}: PortLess asks you again from now on, because {why}.")
    return True


def reset_for_tests() -> None:
    _memory.clear()
