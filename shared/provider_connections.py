"""Connections: what each outside provider still needs, and a safe live check that it answers us.

``GET /health/connections`` lists every provider with its settings (set or missing, never the value),
the webhook address to give it, and when it last called us. ``POST /health/connections/{id}/test``
signs in with the configured keys and reads something harmless: nothing is booked, sent or paid.

The check says only that the keys work. The first real booking can still be refused for a reason of
the provider's own (contract, product category, limits). So a partner counts as working only once a
real order went through (``note_use``); our simulators and the providers' test systems never count.
``with_proof`` applies the same rule to the readiness report: a key alone is not green.
"""
from __future__ import annotations

import logging
import os
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any

from shared import public_url
from shared.integration_mode import configured, sandbox

logger = logging.getLogger(__name__)

_COLLECTION = "provider_connections"
_memory: dict[str, dict[str, Any]] = {}
_WAIT = 25.0


@dataclass(frozen=True)
class Provider:
    id: str
    name: str
    gives: str
    """What arrives by itself once it is connected."""
    needs: tuple[tuple[str, str], ...]
    """(setting, where to find it)"""
    test: Callable[[], Awaitable[str]]
    also: tuple[tuple[str, str], ...] = ()
    """Settings needed later than the sign-in, e.g. to book."""
    webhook: str | None = None
    webhook_secret: str | None = None
    webhook_token: bool = False
    """The address itself carries the secret (the provider does not sign)."""
    webhook_note: str | None = None
    calls: tuple[str, ...] = field(default_factory=tuple)
    sign_in_is_enough: bool = False
    """A mailbox that opens works; an order can still be refused after a good sign-in."""
    optional: bool = False
    """A trade can run without it."""


# -- checks: sign in, read, nothing else --------------------------------------

async def _qima() -> str:
    from shared.connectors import qc_providers as qc
    c = qc.QimaConnector()
    async with c._client() as client:  # noqa: SLF001
        await c._login(client)  # noqa: SLF001
    return "QIMA accepted the sign-in"


async def _maersk() -> str:
    from shared.connectors import maersk
    c = maersk.MaerskConnector()
    maersk._TOKENS.clear()  # noqa: SLF001 - a remembered token would hide a changed key
    async with c._client() as client:  # noqa: SLF001
        await c._token(client)  # noqa: SLF001
    return "Maersk accepted the keys"


async def _payoneer() -> str:
    from shared.connectors.payments import PayoneerConnector
    await PayoneerConnector()._get_token()  # noqa: SLF001
    return "Payoneer accepted the keys"


async def _read(client: Any, path: str, name: str) -> str:
    from shared.connectors.payments import ConnectorError
    async with client:
        resp = await client.get(path)
    if resp.status_code in (401, 403):
        raise ConnectorError(f"{name} refused the keys (HTTP {resp.status_code})")
    if resp.status_code != 200:
        raise ConnectorError(f"{name} answered HTTP {resp.status_code}")
    return f"{name} accepted the keys"


async def _tazapay() -> str:
    from shared.connectors.escrow import TazapayEscrowConnector
    return await _read(TazapayEscrowConnector()._client(), "/v3/balance", "Tazapay")  # noqa: SLF001


async def _escrow_com() -> str:
    from shared.connectors.escrow import EscrowComConnector
    c = EscrowComConnector()
    # the version is part of the base address, so the path stays relative to it
    return await _read(c._client(), "customer/me", "Escrow.com")  # noqa: SLF001


async def _mail_in() -> str:
    import aioimaplib  # type: ignore[import]

    from services.email_gateway.config import settings  # type: ignore[import]
    from shared.connectors.payments import ConnectorError
    imap = aioimaplib.IMAP4_SSL(host=settings.imap_host, port=settings.imap_port, timeout=_WAIT)
    await imap.wait_hello_from_server()
    answer = await imap.login(settings.imap_user, settings.imap_password)
    if answer.result != "OK":
        raise ConnectorError(f"{settings.imap_host} refused the sign-in (Gmail needs an app password, not the "
                             "account password)")
    await imap.logout()
    return "The mailbox accepted the sign-in"


async def _mail_out() -> str:
    import aiosmtplib  # type: ignore[import]

    from services.email_gateway.config import settings  # type: ignore[import]
    from shared.connectors.payments import ConnectorError
    smtp = aiosmtplib.SMTP(hostname=settings.smtp_host, port=settings.smtp_port, start_tls=True, timeout=_WAIT)
    async with smtp:
        try:
            await smtp.login(settings.gmail_sender_address, settings.gmail_app_password)
        except aiosmtplib.SMTPAuthenticationError as exc:
            raise ConnectorError(f"{settings.smtp_host} refused the sign-in (Gmail needs an app password)") from exc
    return "The mail server accepted the sign-in; no e-mail was sent"


async def _whatsapp() -> str:
    from shared.connectors import whatsapp
    return await whatsapp.check()


async def _redkik() -> str:
    from shared.connectors.redkik import RedkikConnector
    await RedkikConnector().sign_in()
    return "Redkik accepted the keys"


_APP_PASSWORD = "Google account > Security > App passwords"

PROVIDERS: tuple[Provider, ...] = (
    Provider(
        "mail_in", "Mailbox (incoming)", "Buyers' and suppliers' replies are read and answered.",
        (("IMAP_USER", "the mailbox address"), ("IMAP_PASSWORD", _APP_PASSWORD)), _mail_in,
        sign_in_is_enough=True),
    Provider(
        "mail_out", "Mailbox (sending)", "Introductions, offers and order e-mails go out.",
        (("GMAIL_SENDER_ADDRESS", "the mailbox address"), ("GMAIL_APP_PASSWORD", _APP_PASSWORD)), _mail_out,
        sign_in_is_enough=True),
    Provider(
        "tazapay", "Tazapay (escrow)", "The buyer's payment and each release are seen without a click.",
        (("TAZAPAY_API_KEY", "Tazapay dashboard, API keys"), ("TAZAPAY_API_SECRET", "Tazapay dashboard, API keys")),
        _tazapay, also=(("ESCROW_PROOF_LINK_SECRET", "any long random text; signs the proof links"),),
        webhook="/escrow-guard/webhooks/tazapay", webhook_secret="TAZAPAY_WEBHOOK_SECRET",
        webhook_note="Tazapay dashboard, Settings > Integration > Webhooks. Copy the secret it shows into the setting.",
        calls=("tazapay",)),
    Provider(
        "escrow_com", "Escrow.com (escrow)", "The buyer's payment and each milestone are seen without a click.",
        (("ESCROW_COM_EMAIL", "the account's e-mail"), ("ESCROW_COM_API_KEY", "Escrow.com, Integrations > API keys")),
        _escrow_com, webhook="/escrow-guard/webhooks/escrow-com", webhook_secret="ESCROW_COM_WEBHOOK_SECRET",
        webhook_token=True, webhook_note="Choose any long random text as the secret.", calls=("escrow_com",),
        optional=True),
    Provider(
        "qima", "QIMA (inspection)", "Inspections are booked, and results and reports arrive by themselves.",
        (("QIMA_API_ACCESS_TOKEN", "given by QIMA when API access is agreed"), ("QIMA_ACCOUNT", "your QIMA sign-in"),
         ("QIMA_PASSWORD", "your QIMA password (or QIMA_PASSWORD_MD5)")), _qima,
        also=(("QIMA_PRODUCT_CATEGORY_ID", "QIMA's product tree"), ("QIMA_PRODUCT_FAMILY_ID", "QIMA's product tree"),
              ("QIMA_PRODUCT_TYPE_ID", "QIMA's product tree")),
        webhook_note="QIMA has no webhook: PortLess asks it for news every hour, more often on inspection day."),
    Provider(
        "maersk", "Maersk (shipping)", "Containers are booked, and departure, arrival and delivery arrive by themselves.",
        (("MAERSK_CONSUMER_KEY", "developer.maersk.com, your app"),
         ("MAERSK_CLIENT_SECRET", "developer.maersk.com, your app")), _maersk,
        also=(("MAERSK_CUSTOMER_CODE", "your Maersk customer code"),
              ("MAERSK_CARRIER_SERVICE_CODE", "from your Maersk contract"),
              ("MAERSK_SERVICE_CONTRACT", "your contract number")),
        webhook="/shield-link/carrier/maersk/webhook", webhook_secret="MAERSK_WEBHOOK_SECRET", webhook_token=True,
        webhook_note="Choose any long random text as the secret.", calls=("maersk",)),
    Provider(
        "payoneer", "Payoneer (paying suppliers)", "Supplier payments go out and are confirmed by themselves.",
        (("PAYONEER_CLIENT_ID", "Payoneer API account"), ("PAYONEER_CLIENT_SECRET", "Payoneer API account")), _payoneer,
        webhook="/escrow-guard/webhooks/payout", webhook_secret="PAYONEER_WEBHOOK_SECRET", calls=("payoneer",)),
    Provider(
        "whatsapp", "WhatsApp (messages)", "Buyers and suppliers who agreed get a message with their private page when there is news.",
        (("WHATSAPP_ACCESS_TOKEN", "Meta Business, System users: a permanent token"),
         ("WHATSAPP_PHONE_NUMBER_ID", "developers.facebook.com, your app > WhatsApp > API Setup"),
         ("WHATSAPP_APP_SECRET", "your app > Settings > Basic")), _whatsapp,
        webhook="/whatsapp/webhook", webhook_secret="WHATSAPP_VERIFY_TOKEN",
        webhook_note="Your app > WhatsApp > Configuration: enter this address and, as verify token, any long random text "
                     "you also put in WHATSAPP_VERIFY_TOKEN; then subscribe to \"messages\". Meta must approve the "
                     "message template order_update first (text in docs/operations/OPERATOR_GUIDE.md).",
        calls=("whatsapp",), optional=True),
    Provider(
        "redkik", "Redkik (cargo insurance)", "Each shipment is insured through the insurer's system and the certificate number arrives by itself.",
        (("REDKIK_CLIENT_ID", "given by Redkik with the contract"), ("REDKIK_CLIENT_SECRET", "given by Redkik with the contract")), _redkik,
        also=(("REDKIK_POLICY_CHECKED", "true, once Redkik confirmed in writing that an insurer licensed in India stands behind the policy"),),
        webhook_note="Only with INSURANCE_PROVIDER=redkik. Without it shipments are declared by e-mail to your own insurer.",
        optional=True),
)
_BY_ID = {p.id: p for p in PROVIDERS}
_CALLERS = {name for p in PROVIDERS for name in p.calls}
_TEST_HOSTS = ("sandbox", "ppapi", "test", "uat", "stage", "staging")


# -- store: the last check and the last call from the provider -----------------

def _collection() -> Any | None:
    from shared.config import settings
    if not settings.mongo_uri:
        return None
    from shared.mongo import get_client
    client: Any = get_client(settings.mongo_uri)
    return client[settings.mongo_db_name][_COLLECTION]


async def _note(pid: str, fields: dict[str, Any]) -> None:
    try:
        col = _collection()
        if col is None:
            _memory.setdefault(pid, {}).update(fields)
        else:
            await col.update_one({"_id": pid}, {"$set": fields}, upsert=True)
    except Exception as exc:  # noqa: BLE001 - a missing note never fails a webhook or a check
        logger.warning("Connections: note on %s not kept (%s)", pid, type(exc).__name__)


async def note_call(name: str, accepted: bool) -> None:
    """A provider's webhook reached us (shared/webhooks.py)."""
    if name in _CALLERS:
        await _note(name, {"called_at" if accepted else "refused_at": datetime.now(timezone.utc).isoformat()})


def on_test_system(pid: str) -> bool:
    """The keys point at the provider's own test system: nothing there is a real order."""
    name = pid.upper()
    base = os.getenv(f"{name}_BASE_URL", "").strip().lower()
    if os.getenv(f"{name}_ENV", "").strip().lower() == "sandbox" or (pid == "qima" and not base):
        return True  # QIMA documents only its pre-production address; the real one comes with the contract
    host = base.split("://")[-1].split("/")[0]
    return any(part in _TEST_HOSTS for part in host.replace("-", ".").split("."))


async def note_use(name: str) -> None:
    """A real order, payment or message went through at this provider. Never raises."""
    if not sandbox():
        await _note(name, {"tried_at" if on_test_system(name) else "used_at": datetime.now(timezone.utc).isoformat()})


async def note_refusal(name: str, detail: str) -> None:
    """The provider refused our sign-in while working."""
    if not sandbox():
        await _note(name, {"refusal": {"detail": _without_secrets(detail)[:300], "at": datetime.now(timezone.utc).isoformat()}})


async def _notes() -> dict[str, dict[str, Any]]:
    try:
        col = _collection()
        notes = {k: dict(v) for k, v in _memory.items()} if col is None else {d["_id"]: d async for d in col.find({})}
    except Exception as exc:  # noqa: BLE001
        logger.warning("Connections: notes not read (%s)", type(exc).__name__)
        notes = {}
    return await _with_mail_watcher(notes)


async def _with_mail_watcher(notes: dict[str, dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """The mailbox is read every few minutes: that tells more than a check pressed once."""
    from shared import heartbeat
    row = next((w for w in (await heartbeat.status())["watchers"] if w["name"] == "inbound_mail"), None)
    if row is None or sandbox():
        return notes
    mail = notes.setdefault("mail_in", {})
    checked = str((mail.get("test") or {}).get("at") or "")
    now = datetime.now(timezone.utc)
    if row["problem"] and checked < (now - timedelta(minutes=15)).isoformat():  # a check just pressed is newer
        mail["refusal"] = {"detail": row["problem"], "at": now.isoformat()}
    elif row["last_beat_at"] and not row["problem"]:
        mail["used_at"] = row["last_beat_at"]
    return notes


def _state(p: Provider, note: dict[str, Any], can_test: bool) -> str:
    """missing → untested → connected (the sign-in works) → proven (a real order went through); or refused."""
    test, refusal = note.get("test") or {}, note.get("refusal") or {}
    bad = max(str(test.get("at") or "") if test.get("ok") is False else "", str(refusal.get("at") or ""))
    good = max(str(test.get("at") or "") if test.get("ok") else "", str(note.get("used_at") or ""), str(note.get("tried_at") or ""))
    if not can_test:
        return "missing"
    if bad and bad >= good:
        return "refused"
    if note.get("used_at") and not on_test_system(p.id):
        return "proven"
    return "connected" if good else "untested"


# -- what the console shows ----------------------------------------------------

def _is_set(name: str) -> bool:
    return configured(name) or (name == "QIMA_PASSWORD" and configured("QIMA_PASSWORD_MD5")) or (
        name == "QIMA_API_ACCESS_TOKEN" and configured("QIMA_API_KEY"))


def _row(p: Provider, note: dict[str, Any]) -> dict[str, Any]:
    needs = [{"name": n, "where": w, "set": _is_set(n), "for": "connect"} for n, w in p.needs]
    needs += [{"name": n, "where": w, "set": _is_set(n), "for": "use"} for n, w in p.also]
    hook = None
    if p.webhook:
        base = public_url.base()
        address = f"{base}{p.webhook}" if public_url.is_public_https(base) else None
        if address and p.webhook_token:
            address += f"?token=<{p.webhook_secret}>"
        hook = {"address": address, "secret_name": p.webhook_secret, "secret_set": _is_set(p.webhook_secret or ""),
                "called_at": note.get("called_at"), "refused_at": note.get("refused_at")}
    can_test = all(_is_set(n) for n, _ in p.needs)
    state = _state(p, note, can_test)
    return {"id": p.id, "name": p.name, "gives": p.gives, "settings": needs, "webhook": hook, "note": p.webhook_note,
            "can_test": can_test, "last_test": note.get("test"),
            "state": state, "working": state == "proven" or (state == "connected" and p.sign_in_is_enough),
            "optional": p.optional, "test_system": can_test and on_test_system(p.id), "used_at": note.get("used_at"),
            "problem": (note.get("refusal") or {}).get("detail") if state == "refused" else None}


async def overview() -> dict[str, Any]:
    notes = await _notes()
    return {"public_address": public_url.base() or None, "sandbox": sandbox(),
            "providers": [_row(p, notes.get(p.id, {})) for p in PROVIDERS]}


_WHY = {"untested": "the keys are set, but nobody has checked the sign-in yet",
        "connected": "the sign-in works, but no real order has gone through yet",
        "missing": "no real order has gone through yet"}


async def with_proof(report: dict[str, Any]) -> dict[str, Any]:
    """The readiness report for the console: a check that is green only because keys are filled in turns
    to a warning until the partner has done real work, and to a failure when it refuses our sign-in.
    The start-up check (shared/readiness.py) stays as it is: the first real order must be possible."""
    from shared.connectors.escrow import enabled_providers
    from shared.connectors.qc_providers import enabled_qc_providers
    notes = await _notes()
    freight = (os.getenv("FREIGHT_PROVIDER", "") or "maersk").strip().lower()
    partners = {"escrow_provider": tuple(enabled_providers()), "payout_rail": ("payoneer",), "freight_provider": (freight,),
                "qc_provider": tuple(enabled_qc_providers()), "customs": ("icegate",),
                "carrier_tracking": ("carrier_tracking",), "smtp": ("mail_out",), "imap": ("mail_in",)}
    only_simulator_off = {"qc_sandbox", "escrow_sandbox", "carrier_sandbox", "insurance_sandbox"}
    if os.getenv("INSURANCE_PROVIDER", "").strip().lower() == "redkik":
        partners["cargo_insurance"] = ("redkik",)
    checks = []
    for c in report.get("checks") or []:
        if c["status"] == "ok" and c["id"] in only_simulator_off:
            continue  # "the simulator is off" says nothing about a partner; the line below says it once
        if c["status"] == "ok" and c["id"] in partners and not sandbox():
            states = {}
            for name in partners[c["id"]]:
                p, note = _BY_ID.get(name), notes.get(name, {})
                row = _row(p, note) if p else None
                if not (row["working"] if row else note.get("used_at")):
                    states[row["name"] if row else c["label"]] = row or {"state": "missing"}
            # one working partner is enough to trade, unless another one the buyer may choose refuses us
            refused = {n: r for n, r in states.items() if r["state"] == "refused"}
            if refused:
                c = {**c, "status": "fail", "detail": "; ".join(f"{n}: {r.get('problem') or (r.get('last_test') or {}).get('detail') or 'refused'}"
                                                                for n, r in refused.items())}
            elif len(states) == len(partners[c["id"]]):
                c = {**c, "status": "warn", "detail": "; ".join(
                    f"{n}: {_WHY[r['state']]}" + (" (the keys are for the partner's test system)" if r.get("test_system") else "")
                    for n, r in states.items())}
        checks.append(c)
    fails, warns = (sum(c["status"] == s for c in checks) for s in ("fail", "warn"))
    return {**report, "checks": checks, "fail_count": fails, "warn_count": warns,
            "ready": bool(report.get("ready")) and not fails}


def _without_secrets(text: str) -> str:
    """A provider's answer is shown to staff; no configured value may come back in it."""
    for p in PROVIDERS:
        for name, _ in (*p.needs, *p.also, *(((p.webhook_secret, ""),) if p.webhook_secret else ())):
            value = os.getenv(name, "").strip()
            if len(value) > 5:
                text = text.replace(value, "***")
    return text


async def check(pid: str, *, by: str) -> dict[str, Any]:
    p = _BY_ID[pid]
    missing = [n for n, _ in p.needs if not _is_set(n)]
    if missing:
        raise ValueError(f"set {', '.join(missing)} first")
    if sandbox():
        raise ValueError("this server runs in sandbox mode and never calls a real provider")
    import asyncio
    started = time.monotonic()
    try:
        ok, detail = True, await asyncio.wait_for(p.test(), _WAIT)
    except (asyncio.TimeoutError, TimeoutError):
        ok, detail = False, f"no answer within {_WAIT:.0f} seconds"
    except Exception as exc:  # noqa: BLE001 - every failure is the answer to the question
        logger.info("Connections: %s failed: %s", pid, type(exc).__name__)
        ok, detail = False, _without_secrets(str(exc) or type(exc).__name__)[:300]
    test = {"ok": ok, "detail": detail, "at": datetime.now(timezone.utc).isoformat(), "by": by,
            "seconds": round(time.monotonic() - started, 1)}
    await _note(pid, {"test": test})
    return _row(p, {**(await _notes()).get(pid, {}), "test": test})


def reset_for_tests() -> None:
    _memory.clear()
