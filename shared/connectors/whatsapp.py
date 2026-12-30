"""WhatsApp Business Cloud API (Meta): send a message, check a webhook.

``POST https://graph.facebook.com/{version}/{phone number id}/messages`` with a bearer token. A
business may write first only with a template Meta has approved; free text is allowed for 24 hours
after the other side wrote. Webhooks are signed: ``X-Hub-Signature-256`` = HMAC-SHA256 of the raw
body with the app secret; the address is proved once with ``hub.verify_token``.
Docs: developers.facebook.com/documentation/business-messaging/whatsapp
"""
from __future__ import annotations

import hashlib
import hmac
import logging
import os
from typing import Any

import httpx

from shared.integration_mode import configured, sandbox

from .payments import ConnectorError

logger = logging.getLogger(__name__)

NEEDS = ("WHATSAPP_ACCESS_TOKEN", "WHATSAPP_PHONE_NUMBER_ID", "WHATSAPP_APP_SECRET")


def _env(name: str, default: str = "") -> str:
    return os.getenv(name, "").strip() or default


def ready() -> bool:
    """Messages can be sent, and an answer (a STOP too) can be received and trusted."""
    return not sandbox() and configured(*NEEDS)


def template() -> str:
    return _env("WHATSAPP_TEMPLATE", "order_update")


def template_languages() -> list[str]:
    """The languages Meta has approved the template in (WHATSAPP_TEMPLATE_LANGUAGES), the usual one first."""
    more = _env("WHATSAPP_TEMPLATE_LANGUAGES").split(",")
    return list(dict.fromkeys([_env("WHATSAPP_TEMPLATE_LANGUAGE", "en"), *[x.strip() for x in more if x.strip()]]))


def _client() -> httpx.AsyncClient:
    return httpx.AsyncClient(base_url=f"https://graph.facebook.com/{_env('WHATSAPP_API_VERSION', 'v27.0')}",
                             headers={"Authorization": f"Bearer {_env('WHATSAPP_ACCESS_TOKEN')}"}, timeout=15.0)


def _error(resp: httpx.Response) -> str:
    try:
        err = resp.json().get("error") or {}
        return f"WhatsApp refused (HTTP {resp.status_code}): {str(err.get('message') or '')[:200]}"
    except Exception:  # noqa: BLE001
        return f"WhatsApp answered HTTP {resp.status_code}"


async def _send(to: str, body: dict[str, Any]) -> str:
    async with _client() as client:
        try:
            resp = await client.post(f"/{_env('WHATSAPP_PHONE_NUMBER_ID')}/messages", json={
                "messaging_product": "whatsapp", "recipient_type": "individual", "to": to.lstrip("+"), **body})
        except httpx.HTTPError as exc:
            raise ConnectorError(f"WhatsApp did not answer ({type(exc).__name__})") from exc
    if resp.status_code != 200:
        raise ConnectorError(_error(resp))
    return str((resp.json().get("messages") or [{}])[0].get("id") or "")


async def send_template(to: str, values: list[str], language: str | None = None) -> str:
    """The approved template with its variables {{1}}, {{2}}… A value may hold no line break."""
    return await _send(to, {"type": "template", "template": {
        "name": template(), "language": {"code": language or template_languages()[0]},
        "components": [{"type": "body", "parameters": [{"type": "text", "text": " ".join(v.split())} for v in values]}]}})


async def send_text(to: str, text: str) -> str:
    """Only within 24 hours of the other side's message."""
    return await _send(to, {"type": "text", "text": {"preview_url": False, "body": text[:4000]}})


async def check() -> str:
    """Reads the sender's own number: proves the token and the number id, sends nothing."""
    async with _client() as client:
        resp = await client.get(f"/{_env('WHATSAPP_PHONE_NUMBER_ID')}", params={"fields": "display_phone_number,verified_name"})
    if resp.status_code != 200:
        raise ConnectorError(_error(resp))
    row = resp.json()
    return f"WhatsApp accepted the keys: {row.get('verified_name') or 'your number'} {row.get('display_phone_number') or ''}".strip()


def signature_valid(header: str | None, body: bytes) -> bool:
    if not configured("WHATSAPP_APP_SECRET"):
        return False
    good = "sha256=" + hmac.new(_env("WHATSAPP_APP_SECRET").encode(), body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(good.encode(), (header or "").encode())


def verify_token_valid(token: str | None) -> bool:
    return configured("WHATSAPP_VERIFY_TOKEN") and hmac.compare_digest(_env("WHATSAPP_VERIFY_TOKEN").encode(), (token or "").encode())
