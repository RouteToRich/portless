"""Telegram push for the operator (HITL gates, countersign requests, the daily
digest). Configured with ``HITL_TELEGRAM_BOT_TOKEN`` + ``HITL_TELEGRAM_CHAT_ID``
(a bot created with @BotFather, the chat id of the operator or an ops group).
Never raises — a push failure must not block a gate."""
from __future__ import annotations

import logging
import os
from typing import Any

import httpx

logger = logging.getLogger(__name__)

_API = "https://api.telegram.org"


def token() -> str:
    return os.getenv("HITL_TELEGRAM_BOT_TOKEN", "").strip()


def chat_id() -> str:
    return os.getenv("HITL_TELEGRAM_CHAT_ID", "").strip()


def configured() -> bool:
    return bool(token() and chat_id())


async def call(method: str, body: dict[str, Any] | None = None) -> dict[str, Any]:
    """Any Bot API method; ``{"ok": False, "description": …}`` when it did not work. The token is
    part of the address, so no error text that could carry the address is passed on."""
    try:
        async with httpx.AsyncClient(timeout=10.0) as client:
            resp = await client.post(f"{_API}/bot{token()}/{method}", json=body or {})
        out = resp.json()
    except Exception as exc:  # noqa: BLE001
        out = {"ok": False, "description": f"Telegram did not answer ({type(exc).__name__})"}
    if not isinstance(out, dict):
        out = {"ok": False, "description": "unreadable answer"}
    if not out.get("ok"):
        logger.warning("Telegram: %s failed: %s", method, str(out.get("description"))[:200])
    return out


async def send_message(text: str, *, disable_preview: bool = True, to: Any = None,
                       reply_markup: dict[str, Any] | None = None) -> bool:
    """POST sendMessage; True when Telegram accepted it. Text is sent as plain
    text (no parse mode) so operator-supplied strings cannot break markup.
    ``to``: another chat than the operator's."""
    if not (token() and (to or chat_id())):
        return False
    body = {"chat_id": to or chat_id(), "text": text[:4000], "disable_web_page_preview": disable_preview}
    if reply_markup:
        body["reply_markup"] = reply_markup
    try:
        async with httpx.AsyncClient(timeout=10.0) as client:
            resp = await client.post(f"{_API}/bot{token()}/sendMessage", json=body)
        if resp.status_code != 200:
            logger.warning("Telegram: sendMessage HTTP %s — %s", resp.status_code, resp.text[:200])
            return False
        return True
    except Exception as exc:  # noqa: BLE001
        logger.warning("Telegram: sendMessage failed: %s", exc)
        return False
