"""Approve and reject from Telegram.

Every approval pushed to the operator chat carries buttons. A press reaches us through the bot's
webhook (``POST /hitl-approval/webhooks/telegram``) and is decided by the same
``service.resolve_approval`` as the console, so every rule holds: money approvers, compliance
officers, two different people on large payments, the Kill Switch, compliance blocks.

Who pressed: a staff member signed in to the console asks for a one-time link, opens it in
Telegram and presses Start; from then on that Telegram account acts as that person. The staff list
is checked again at every press, so removing someone from it stops their buttons too.

The caller is Telegram: the webhook is registered with a secret made from the bot token, which
Telegram repeats in a header on every call. Nothing extra to configure or leak.

Some decisions need the page, not a phone notification (``console_only``): anything with an open
compliance question, documents to be read, a draft that must be edited, and money when approvals
are limited to certain networks or devices. Those can still be rejected from Telegram.
"""
from __future__ import annotations

import hashlib
import hmac
import logging
import secrets
from datetime import datetime, timedelta, timezone
from typing import Any

from shared import public_url, telegram

logger = logging.getLogger(__name__)

SECRET_HEADER = "x-telegram-bot-api-secret-token"
WEBHOOK_PATH = "/hitl-approval/webhooks/telegram"
LINK_MINUTES = 10
_COLLECTION = "telegram_approvals"
_memory: dict[str, dict[str, Any]] = {}

_READ_IN_CONSOLE = {
    "APPROVE_TRANSPORT_DOCUMENT": "the draft bill of lading has to be read",
    "APPROVE_SB_CHECKLIST": "the customs checklist has to be read",
    "PARSE_INBOUND_EMAIL": "the e-mail has to be read and entered",
}


class TelegramSetupError(RuntimeError):
    """Something is missing or Telegram refused; the text says what."""


# -- store -------------------------------------------------------------------

def _collection() -> Any | None:
    from shared.config import settings
    if not settings.mongo_uri:
        return None
    from shared.mongo import get_client
    client: Any = get_client(settings.mongo_uri)
    return client[settings.mongo_db_name][_COLLECTION]


async def _put(key: str, row: dict[str, Any]) -> None:
    col = _collection()
    if col is None:
        _memory[key] = dict(row)
    else:
        await col.replace_one({"_id": key}, {"_id": key, **row}, upsert=True)


async def _get(key: str) -> dict[str, Any] | None:
    col = _collection()
    return _memory.get(key) if col is None else await col.find_one({"_id": key})


async def _take(key: str) -> dict[str, Any] | None:
    """Read and delete in one step: a one-time code works once."""
    col = _collection()
    return _memory.pop(key, None) if col is None else await col.find_one_and_delete({"_id": key})


async def people() -> list[dict[str, Any]]:
    col = _collection()
    if col is None:
        rows = [{"_id": k, **v} for k, v in _memory.items()]
    else:
        rows = [d async for d in col.find({"_id": {"$regex": "^user:"}})]
    return [{"email": r["email"], "telegram_name": r.get("telegram_name"), "linked_at": r.get("linked_at")}
            for r in rows if str(r["_id"]).startswith("user:")]


def _now() -> datetime:
    return datetime.now(timezone.utc)


# -- setup -------------------------------------------------------------------

def webhook_secret() -> str:
    return hmac.new(telegram.token().encode(), b"portless-approvals-webhook", hashlib.sha256).hexdigest()


def secret_valid(given: str | None) -> bool:
    return bool(telegram.token()) and hmac.compare_digest((given or "").encode(), webhook_secret().encode())


def _bot_mark() -> str:
    return hashlib.sha256(telegram.token().encode()).hexdigest()[:12]


async def buttons_on() -> bool:
    """The webhook is registered for the bot in use, so a press will reach us."""
    row = await _get("webhook")
    return bool(telegram.configured() and row and row.get("bot") == _bot_mark())


async def connect(by: str) -> dict[str, Any]:
    if not telegram.configured():
        raise TelegramSetupError("set HITL_TELEGRAM_BOT_TOKEN and HITL_TELEGRAM_CHAT_ID first")
    base = public_url.base()
    if not public_url.is_public_https(base):
        raise TelegramSetupError("PORTLESS_PUBLIC_BASE_URL must be the public https address of the backend")
    me = await telegram.call("getMe")
    if not me.get("ok"):
        raise TelegramSetupError(f"Telegram refused the bot token: {me.get('description')}")
    res = await telegram.call("setWebhook", {
        "url": base + WEBHOOK_PATH, "secret_token": webhook_secret(),
        "allowed_updates": ["message", "callback_query"],
    })
    if not res.get("ok"):
        raise TelegramSetupError(f"Telegram refused the webhook address: {res.get('description')}")
    await _put("webhook", {"bot": _bot_mark(), "bot_username": me["result"].get("username"),
                           "url": base + WEBHOOK_PATH, "by": by, "at": _now().isoformat()})
    return await status(by)


async def status(email: str | None) -> dict[str, Any]:
    row = await _get("webhook") or {}
    on = await buttons_on()
    linked = await people()
    out: dict[str, Any] = {
        "bot_token_set": bool(telegram.token()), "chat_id_set": bool(telegram.chat_id()),
        "public_address_ok": public_url.is_public_https(public_url.base()),
        "buttons_on": on, "bot_username": row.get("bot_username") if on else None,
        "people": linked, "me_linked": any(p["email"] == (email or "").lower() for p in linked),
        "last_error": None, "waiting_updates": 0,
    }
    if on:
        info = await telegram.call("getWebhookInfo")
        res = info.get("result") or {}
        if info.get("ok") and res.get("url") != row.get("url"):
            out["last_error"] = "another program uses this bot's webhook: connect again"
        elif res.get("last_error_message"):
            out["last_error"] = str(res["last_error_message"])[:200]
        out["waiting_updates"] = int(res.get("pending_update_count") or 0)
    return out


async def link_url(email: str) -> dict[str, Any]:
    """A one-time ``t.me`` link: whoever presses Start on it within ten minutes acts as ``email``."""
    if not await buttons_on():
        raise TelegramSetupError("connect the bot first")
    row = await _get("webhook") or {}
    code = secrets.token_urlsafe(24)
    expires = _now() + timedelta(minutes=LINK_MINUTES)
    await _put(f"code:{code}", {"email": email.lower(), "expires_at": expires.isoformat()})
    return {"url": f"https://t.me/{row['bot_username']}?start={code}", "expires_at": expires.isoformat()}


async def unlink(email: str) -> int:
    col = _collection()
    if col is None:
        gone = [k for k, v in _memory.items() if k.startswith("user:") and v["email"] == email.lower()]
        for k in gone:
            del _memory[k]
        return len(gone)
    res = await col.delete_many({"_id": {"$regex": "^user:"}, "email": email.lower()})
    return res.deleted_count


# -- the message -------------------------------------------------------------

def console_only(a: dict[str, Any]) -> str | None:
    """Why this approval has to be given in the console, or None."""
    from agents.negotiation_agent.service import _FORCE_L0_FLAGS
    from shared.auth import money_network, roles

    from .service import is_money_action
    action, flags = str(a.get("action")), [str(f) for f in a.get("risk_flags") or []]
    if action in roles.COMPLIANCE_ACTIONS or any(f.startswith("compliance:") for f in flags):
        return "there is an open compliance question"
    if action in _READ_IN_CONSOLE:
        return _READ_IN_CONSOLE[action]
    if action == "SEND_NEGOTIATION_EMAIL" and any(f in _FORCE_L0_FLAGS for f in flags):
        return "the draft needs a correction"
    if is_money_action(action) and money_network.restricted():
        return "money is approved only from the registered networks or devices"
    return None


async def _draft_text(a: dict[str, Any]) -> str | None:
    """The words that would go out, so nobody approves an e-mail unread."""
    payload = a.get("callback_payload") or {}
    body = payload.get("body")
    if not body and payload.get("email_id"):
        from agents.negotiation_agent.email_history import get_email_repository
        rec = await get_email_repository().get(payload["email_id"])
        body = getattr(rec, "body", None)
    return str(body) if body else None


def _keyboard(a: dict[str, Any], *, console: str | None) -> dict[str, Any]:
    aid = a["approval_id"]
    row = [] if console else [{"text": "Approve", "callback_data": f"ap:{aid}"}]
    rows = [row + [{"text": "Reject", "callback_data": f"rj:{aid}"}]]
    if public_url.is_public_https(str(a.get("deep_link") or "")):
        rows.append([{"text": "Open in PortLess", "url": a["deep_link"]}])
    return {"inline_keyboard": rows}


async def push(text: str, a: dict[str, Any]) -> bool:
    """Send one approval to the operator chat, with buttons when presses can reach us."""
    try:
        if not await buttons_on():
            return await telegram.send_message(text)
        console = console_only(a)
        draft = await _draft_text(a)
        if draft:
            if len(draft) > 2600 and not console:
                console = "the e-mail is too long to show here"
            text += "\n\n" + draft[:2600]
        if console:
            text += f"\n\nApprove this one in the console: {console}."
        if await telegram.send_message(text, reply_markup=_keyboard(a, console=console)):
            return True
    except Exception as exc:  # noqa: BLE001 - the plain message still goes out
        logger.warning("Telegram: buttons not added (%s)", type(exc).__name__)
    return await telegram.send_message(text)


# -- a press -----------------------------------------------------------------

async def handle_update(update: dict[str, Any]) -> str:
    """One Telegram update; returns what was done. The caller has checked the secret."""
    if isinstance(update.get("callback_query"), dict):
        return await _pressed(update["callback_query"])
    message = update.get("message")
    if isinstance(message, dict) and str(message.get("text") or "").startswith("/start"):
        return await _start(message)
    if isinstance(message, dict) and str(message.get("text") or "").split("@")[0].strip().lower() in ("today", "/today"):
        return await _today(message)
    return "ignored"


async def _today(message: dict[str, Any]) -> str:
    """The daily list, for linked staff, in their own chat with the bot or in the operator chat."""
    from shared.orchestration import daily_list
    chat = message.get("chat") or {}
    who = await _get(f"user:{(message.get('from') or {}).get('id')}")
    if who is None or not _is_staff(who["email"]) or (chat.get("type") != "private" and str(chat.get("id")) != telegram.chat_id()):
        return "ignored"
    await telegram.send_message(daily_list.render(await daily_list.build(), most=12), to=chat["id"])
    return "today"


async def _start(message: dict[str, Any]) -> str:
    chat, sender = message.get("chat") or {}, message.get("from") or {}
    if chat.get("type") != "private" or not sender.get("id") or sender.get("is_bot"):
        return "ignored"
    parts = str(message["text"]).split(maxsplit=1)
    row = await _take(f"code:{parts[1].strip()}") if len(parts) == 2 else None
    if row is None or datetime.fromisoformat(row["expires_at"]) < _now() or not _is_staff(row["email"]):
        await telegram.send_message("This link is not valid any more. In PortLess open System Health, "
                                    "Telegram approvals, and make a new one.", to=chat["id"])
        return "link_refused"
    await unlink(row["email"])  # one Telegram account per person
    await _put(f"user:{sender['id']}", {"email": row["email"], "linked_at": _now().isoformat(),
                                        "telegram_name": sender.get("username") or sender.get("first_name")})
    from shared import audit_log
    await audit_log.record("telegram.linked", row["email"], str(sender["id"]), {})
    await telegram.send_message("Linked. You can now approve and reject from the PortLess chat.", to=chat["id"])
    return "linked"


def _is_staff(email: str) -> bool:
    from services.auth.organization import is_portless_user
    return is_portless_user(email)


async def _pressed(q: dict[str, Any]) -> str:
    message = q.get("message") or {}
    chat = str((message.get("chat") or {}).get("id") or "")
    verb, _, approval_id = str(q.get("data") or "").partition(":")
    if chat != telegram.chat_id() or verb not in ("ap", "rj", "AP", "RJ", "bk", "ty", "TY", "tn") or not approval_id:
        await _answer(q, "This button does not work here.")
        return "ignored"
    who = await _get(f"user:{(q.get('from') or {}).get('id')}")
    if who is None or not _is_staff(who["email"]):
        await _answer(q, "Your Telegram is not linked to a PortLess staff account. "
                         "Link it in the console: System Health, Telegram approvals.", alert=True)
        return "not_linked"

    if verb in ("ty", "TY", "tn"):
        return await _trust(q, message, verb, approval_id, who["email"])

    from .service import ApprovalNotFoundError, get_approval
    try:
        a = (await get_approval(approval_id)).model_dump(mode="json")
    except ApprovalNotFoundError:
        await _answer(q, "This approval no longer exists.", alert=True)
        return "gone"
    if a["status"] != "PENDING":
        await _close(q, message, f"Already decided: {_word(a['status'])} by {a.get('resolved_by') or '?'}")
        return "already_decided"

    console = console_only(a)
    if verb == "bk":
        await _answer(q)
        await _set_keyboard(message, _keyboard(a, console=console))
        return "back"
    if verb in ("ap", "AP") and console:
        await _answer(q, f"Approve this one in the console: {console}.", alert=True)
        return "console_only"
    if verb in ("ap", "rj"):
        money = a.get("financial_impact_usd")
        yes = ("Yes, approve" if verb == "ap" else "Yes, reject") + (f" {float(money):,.2f} USD" if money else "")
        await _answer(q)
        await _set_keyboard(message, {"inline_keyboard": [[
            {"text": yes, "callback_data": f"{verb.upper()}:{approval_id}"},
            {"text": "Back", "callback_data": f"bk:{approval_id}"}]]})
        return "asked_again"
    return await _decide(q, message, a, "APPROVE" if verb == "AP" else "REJECT", who["email"])


async def _trust(q: dict[str, Any], message: dict[str, Any], verb: str, action: str, email: str) -> str:
    """The answer to "should PortLess do this by itself from now on?" (shared/orchestration/trust.py)."""
    from shared.orchestration import trust
    if action not in trust.ELIGIBLE:
        await _answer(q, "This button does not work here.")
        return "ignored"
    if verb == "ty":
        await _answer(q)
        await _set_keyboard(message, trust.keyboard(action, sure=True))
        return "asked_again"
    try:
        await trust.answer(action, verb == "TY", email)
    except ValueError as exc:
        await _close(q, message, f"Not changed: {exc}")
        return "refused"
    await _close(q, message, f"From now on PortLess does this by itself (set by {email}). You can change it on Autonomy Settings."
                 if verb == "TY" else f"PortLess keeps asking (answered by {email}).")
    return "trusted" if verb == "TY" else "keeps_asking"


async def _decide(q: dict[str, Any], message: dict[str, Any], a: dict[str, Any], decision: str, email: str) -> str:
    from .schemas import ResolveApprovalRequest
    from .service import audit_decision, resolve_approval
    req = ResolveApprovalRequest(decision=decision, resolved_by=email, note="decided in Telegram")  # type: ignore[arg-type]
    try:
        done = await resolve_approval(a["approval_id"], req)
    except Exception as exc:  # noqa: BLE001 - every refusal is told to the person who pressed
        logger.info("Telegram: %s of %s refused: %s", decision, a["approval_id"], exc)
        await _answer(q, f"Not done: {getattr(exc, 'detail', None) or exc}"[:195], alert=True)
        return "refused"
    await audit_decision(req, done, channel="telegram", telegram_user=str((q.get("from") or {}).get("id")))
    if done.status == "PENDING":
        await _close(q, message, f"First approval by {email}. A second person has to approve it too.")
        return "countersign"
    await _close(q, message, f"{_word(done.status)} by {email}")
    return done.status.lower()


def _word(status: str) -> str:
    return {"APPROVED": "Approved", "REJECTED": "Rejected", "AUTO_APPROVED": "Approved automatically",
            "TIMED_OUT": "Closed, no answer in time"}.get(status, status)


async def _answer(q: dict[str, Any], text: str = "", *, alert: bool = False) -> None:
    await telegram.call("answerCallbackQuery", {"callback_query_id": q.get("id"), "text": text[:200], "show_alert": alert})


async def _set_keyboard(message: dict[str, Any], markup: dict[str, Any]) -> None:
    await telegram.call("editMessageReplyMarkup", {
        "chat_id": (message.get("chat") or {}).get("id"), "message_id": message.get("message_id"), "reply_markup": markup})


async def _close(q: dict[str, Any], message: dict[str, Any], outcome: str) -> None:
    """Say the outcome and take the buttons away."""
    await _answer(q, outcome)
    await telegram.call("editMessageText", {
        "chat_id": (message.get("chat") or {}).get("id"), "message_id": message.get("message_id"),
        "text": f"{str(message.get('text') or '')[:3700]}\n\n{outcome}", "disable_web_page_preview": True})


def reset_for_tests() -> None:
    _memory.clear()
