"""Connections: what is missing, a harmless sign-in check, and when a provider last called."""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import httpx
import pytest
from fastapi.testclient import TestClient

from shared import provider_connections as pc

ALL = [n for p in pc.PROVIDERS for n, _ in (*p.needs, *p.also)] + [p.webhook_secret for p in pc.PROVIDERS if p.webhook_secret]


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    pc.reset_for_tests()
    for n in (*ALL, "QIMA_PASSWORD_MD5", "QIMA_API_KEY", "PORTLESS_PUBLIC_BASE_URL", "VERCEL_PROJECT_PRODUCTION_URL",
              "TAZAPAY_BASE_URL", "ESCROW_COM_BASE_URL", "MAERSK_BASE_URL", "MAERSK_TOKEN_URL", "QIMA_BASE_URL"):
        monkeypatch.delenv(n, raising=False)
    yield
    pc.reset_for_tests()


@pytest.fixture
def live(monkeypatch):
    """Live mode against a stand-in for the providers' servers; keeps every request."""
    monkeypatch.setenv("INTEGRATION_MODE", "live")
    seen: list[httpx.Request] = []
    state = SimpleNamespace(seen=seen, reply=lambda r: httpx.Response(200, json={}))

    def handler(request):
        seen.append(request)
        return state.reply(request)
    real = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: real(**{**kw, "transport": httpx.MockTransport(handler)}))
    return state


def _set(monkeypatch, *names):
    for n in names:
        monkeypatch.setenv(n, f"real-{n.lower()}")


async def _row(pid):
    return next(p for p in (await pc.overview())["providers"] if p["id"] == pid)


async def test_missing_and_placeholder_settings_are_named_never_shown(monkeypatch):
    monkeypatch.setenv("TAZAPAY_API_KEY", "your_tazapay_api_key_here")
    monkeypatch.setenv("TAZAPAY_API_SECRET", "s3cret-value")
    row = await _row("tazapay")
    assert {s["name"]: s["set"] for s in row["settings"]} == {
        "TAZAPAY_API_KEY": False, "TAZAPAY_API_SECRET": True, "ESCROW_PROOF_LINK_SECRET": False}
    assert row["state"] == "missing" and not row["can_test"] and row["webhook"]["address"] is None
    assert "s3cret-value" not in json.dumps(await pc.overview())
    with pytest.raises(ValueError, match="TAZAPAY_API_KEY"):
        await pc.check("tazapay", by="ops")


async def test_webhook_addresses(monkeypatch):
    monkeypatch.setenv("VERCEL_PROJECT_PRODUCTION_URL", "portless.vercel.test")
    assert (await _row("tazapay"))["webhook"]["address"] == "https://portless.vercel.test/escrow-guard/webhooks/tazapay"
    _set(monkeypatch, "MAERSK_WEBHOOK_SECRET")
    monkeypatch.setenv("PORTLESS_PUBLIC_BASE_URL", "https://api.portless.test/")
    hook = (await _row("maersk"))["webhook"]
    assert hook["address"] == "https://api.portless.test/shield-link/carrier/maersk/webhook?token=<MAERSK_WEBHOOK_SECRET>"
    assert hook["secret_set"]


def test_every_webhook_address_exists():
    from app import app
    paths = app.openapi()["paths"]
    assert all(p.webhook in paths for p in pc.PROVIDERS if p.webhook)


@pytest.mark.parametrize("pid, method, url", [
    ("tazapay", "GET", "https://service.tazapay.com/v3/balance"),
    ("escrow_com", "GET", "https://api.escrow.com/2017-09-01/customer/me"),
    ("qima", "POST", "https://ppapi.qima.com/auth/v2/token"),
    ("maersk", "POST", "https://api.maersk.com/customer-identity/oauth/v2/access_token"),
    ("payoneer", "POST", "https://api.payoneer.com/v4/oauth2/token"),
])
async def test_the_check_only_signs_in(live, monkeypatch, pid, method, url):
    _set(monkeypatch, *[n for n, _ in pc._BY_ID[pid].needs])
    live.reply = lambda r: httpx.Response(200, json={
        "access_token": "t", "content": {"token": {"token": "t", "userId": "u"}}})
    row = await pc.check(pid, by="ops@portless.test")
    assert [(r.method, str(r.url)) for r in live.seen] == [(method, url)]
    assert row["state"] == "connected" and row["last_test"]["by"] == "ops@portless.test"
    assert (await _row(pid))["state"] == "connected"
    live.reply = lambda r: httpx.Response(401, text="no")  # a key that stopped working is seen, not remembered as good
    assert (await pc.check(pid, by="ops"))["state"] == "refused"


async def test_a_refusal_never_repeats_a_key(live, monkeypatch):
    _set(monkeypatch, "QIMA_API_ACCESS_TOKEN", "QIMA_ACCOUNT", "QIMA_PASSWORD")
    live.reply = lambda r: httpx.Response(403, text="bad token real-qima_api_access_token")
    detail = (await pc.check("qima", by="ops"))["last_test"]["detail"]
    assert "403" in detail and "***" in detail and "real-qima" not in detail


async def test_other_answers_and_silence(live, monkeypatch):
    _set(monkeypatch, "TAZAPAY_API_KEY", "TAZAPAY_API_SECRET")
    live.reply = lambda r: httpx.Response(503)
    assert "503" in (await pc.check("tazapay", by="ops"))["last_test"]["detail"]

    async def never():
        import asyncio
        await asyncio.sleep(5)
    monkeypatch.setattr(pc, "_WAIT", 0.02)
    monkeypatch.setitem(pc._BY_ID, "tazapay", pc.Provider("tazapay", "T", "", pc._BY_ID["tazapay"].needs, never))
    assert "no answer" in (await pc.check("tazapay", by="ops"))["last_test"]["detail"]


async def test_sandbox_never_calls_out(monkeypatch):
    _set(monkeypatch, "TAZAPAY_API_KEY", "TAZAPAY_API_SECRET")
    with pytest.raises(ValueError, match="sandbox"):
        await pc.check("tazapay", by="ops")


async def test_mailbox(monkeypatch, live):
    import aioimaplib
    import aiosmtplib
    _set(monkeypatch, "IMAP_USER", "IMAP_PASSWORD", "GMAIL_SENDER_ADDRESS", "GMAIL_APP_PASSWORD")
    result = {"r": "OK"}

    class Imap:
        def __init__(self, **kw): ...
        async def wait_hello_from_server(self): ...
        async def login(self, *a): return SimpleNamespace(result=result["r"])
        async def logout(self): ...

    class Smtp:
        def __init__(self, **kw): ...
        async def __aenter__(self): return self
        async def __aexit__(self, *a): ...
        async def login(self, *a):
            if result["r"] != "OK":
                raise aiosmtplib.SMTPAuthenticationError(535, "no")
    monkeypatch.setattr(aioimaplib, "IMAP4_SSL", Imap)
    monkeypatch.setattr(aiosmtplib, "SMTP", Smtp)
    assert (await pc.check("mail_in", by="o"))["state"] == (await pc.check("mail_out", by="o"))["state"] == "connected"
    result["r"] = "NO"
    for pid in ("mail_in", "mail_out"):
        assert "app password" in (await pc.check(pid, by="o"))["last_test"]["detail"]


async def test_a_providers_call_is_noted(monkeypatch):
    from shared.webhooks import signature_valid

    class Hook:
        name, ok, _webhook_secret = "tazapay", True, "x"
        async def webhook_verify(self, headers, body): return self.ok
    await signature_valid(Hook(), {}, b"")
    hook = (await _row("tazapay"))["webhook"]
    assert hook["called_at"] and hook["refused_at"] is None
    Hook.ok = False
    await signature_valid(Hook(), {}, b"")
    assert (await _row("tazapay"))["webhook"]["refused_at"]
    await pc.note_call("someone-else", True)
    assert "someone-else" not in pc._memory


async def test_kept_in_mongo_and_an_unreadable_store_hides_nothing(monkeypatch):
    from mongomock_motor import AsyncMongoMockClient
    col = AsyncMongoMockClient()["t"]["c"]
    monkeypatch.setattr(pc, "_collection", lambda: col)
    await pc.note_call("maersk", True)
    assert (await _row("maersk"))["webhook"]["called_at"]

    def down():
        raise RuntimeError("no store")
    monkeypatch.setattr(pc, "_collection", down)
    await pc.note_call("maersk", True)
    assert len((await pc.overview())["providers"]) == len(pc.PROVIDERS)


def test_over_http(monkeypatch):
    from app import app
    from shared.auth.dependencies import require_portless
    client = TestClient(app)
    assert client.get("/health/connections").status_code == 401
    monkeypatch.setattr("shared.auth.middleware._is_public", lambda method, path: True)
    monkeypatch.setitem(app.dependency_overrides, require_portless,
                        lambda: SimpleNamespace(user_id="u", email="ops@portless.test"))
    assert client.get("/health/connections").json()["sandbox"] is True
    assert client.post("/health/connections/nobody/test").status_code == 404
    assert client.post("/health/connections/qima/test").status_code == 409


# ── green needs proof: a key that is filled in says nothing about the partner ───────────────

@pytest.fixture
def real(monkeypatch):
    """Live mode, every key filled in, nothing ever checked or used."""
    from shared import heartbeat
    monkeypatch.setattr(heartbeat, "_memory", {})
    monkeypatch.setenv("INTEGRATION_MODE", "live")
    _set(monkeypatch, *[n for p in pc.PROVIDERS for n, _ in p.needs])
    monkeypatch.setenv("QC_PROVIDERS_ENABLED", "qima")
    for n in ("TAZAPAY_ENV", "ESCROW_COM_ENV", "FREIGHT_PROVIDER", "PAYONEER_BASE_URL"):
        monkeypatch.delenv(n, raising=False)
    monkeypatch.setenv("QIMA_BASE_URL", "https://api.qima.example")


IDS = ("escrow_provider", "payout_rail", "qc_provider", "freight_provider", "customs", "carrier_tracking", "smtp", "imap")


def _green(**more):
    checks = [{"id": i, "category": "x", "label": i, "status": "ok", "detail": "keys set"} for i in
              (*IDS, "mongo", "integration_mode", "qc_sandbox", "escrow_sandbox", "carrier_sandbox")]
    return {"ready": True, "fail_count": 0, "warn_count": 0, "checks": checks, **more}


async def _checks():
    report = await pc.with_proof(_green())
    return report, {c["id"]: c for c in report["checks"]}


async def test_keys_alone_are_never_green(real):
    report, by = await _checks()
    assert {i: by[i]["status"] for i in IDS} == dict.fromkeys(IDS, "warn")
    assert by["mongo"]["status"] == by["integration_mode"]["status"] == "ok"
    assert not {"qc_sandbox", "escrow_sandbox", "carrier_sandbox"} & set(by)  # "simulator off" is not a partner
    assert report["warn_count"] == len(IDS) and report["fail_count"] == 0 and report["ready"]
    assert "nobody has checked the sign-in" in by["escrow_provider"]["detail"] and "Tazapay" in by["escrow_provider"]["detail"]
    assert not any(p["working"] for p in (await pc.overview())["providers"])


async def test_a_sign_in_is_enough_for_mail_but_not_for_a_partner(real):
    now = datetime.now(timezone.utc).isoformat()
    for p in pc.PROVIDERS:
        pc._memory[p.id] = {"test": {"ok": True, "detail": "fine", "at": now}}
    _, by = await _checks()
    assert by["smtp"]["status"] == by["imap"]["status"] == "ok"
    assert by["payout_rail"]["status"] == "warn" and "no real order has gone through" in by["payout_rail"]["detail"]
    row = await _row("payoneer")
    assert row["state"] == "connected" and not row["working"]
    assert (await _row("mail_out"))["working"]


async def test_a_real_order_makes_it_green(real):
    for name in ("tazapay", "payoneer", "qima", "maersk", "icegate", "carrier_tracking", "mail_out", "mail_in"):
        await pc.note_use(name)
    report, by = await _checks()
    assert {i: by[i]["status"] for i in IDS} == dict.fromkeys(IDS, "ok")  # one escrow firm that works is enough
    row = await _row("tazapay")
    assert row["state"] == "proven" and row["working"] and row["used_at"] and not row["test_system"]


async def test_the_providers_test_system_and_our_simulator_never_count(real, monkeypatch):
    monkeypatch.setenv("TAZAPAY_ENV", "sandbox")
    monkeypatch.setenv("ESCROW_COM_BASE_URL", "https://api.escrow-sandbox.com/2017-09-01")
    monkeypatch.delenv("QIMA_BASE_URL")
    for name in ("tazapay", "escrow_com", "qima"):
        await pc.note_use(name)
        row = await _row(name)
        assert row["state"] == "connected" and row["test_system"] and not row["working"], name
    _, by = await _checks()
    assert by["escrow_provider"]["status"] == "warn" and "test system" in by["escrow_provider"]["detail"]
    monkeypatch.setenv("INTEGRATION_MODE", "sandbox")
    await pc.note_use("maersk")
    await pc.note_refusal("maersk", "x")
    assert "maersk" not in pc._memory
    assert not pc.on_test_system("maersk") and not pc.on_test_system("payoneer")


async def test_a_refused_mailbox_is_red(real):
    from shared import heartbeat
    await heartbeat.fail("inbound_mail", 600, "the mailbox refused the sign-in")
    await pc.note_refusal("mail_out", "refused real-gmail_app_password")
    report, by = await _checks()
    assert by["imap"]["status"] == by["smtp"]["status"] == "fail" and not report["ready"] and report["fail_count"] == 2
    assert "refused the sign-in" in by["imap"]["detail"] and "***" in by["smtp"]["detail"]
    assert (await _row("mail_in"))["problem"]
    # a check pressed after the new password is newer than the watcher's last try
    pc._memory["mail_in"] = {"test": {"ok": True, "detail": "fine", "at": datetime.now(timezone.utc).isoformat()}}
    assert (await _row("mail_in"))["working"]
    pc._memory["mail_in"]["test"]["at"] = (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat()
    assert (await _row("mail_in"))["state"] == "refused"
    await heartbeat.beat("inbound_mail", 600)
    assert (await _row("mail_in"))["state"] == "proven"
    await pc.note_use("mail_out")
    assert (await _row("mail_out"))["state"] == "proven"


async def test_another_freight_firm_and_a_report_without_checks(real, monkeypatch):
    monkeypatch.setenv("FREIGHT_PROVIDER", "cogoport")
    _, by = await _checks()
    assert by["freight_provider"]["status"] == "warn" and "no real order" in by["freight_provider"]["detail"]
    await pc.note_use("cogoport")
    assert (await _checks())[1]["freight_provider"]["status"] == "ok"
    assert await pc.with_proof({"ready": False}) == {"ready": False, "checks": [], "fail_count": 0, "warn_count": 0}


async def test_mail_sent_or_refused_is_noted(real, monkeypatch):
    import aiosmtplib

    from services.email_gateway import sender
    from services.email_gateway.schemas import SendEmailRequest
    monkeypatch.setattr(sender.settings, "gmail_sender_address", "desk@portless.invalid")
    monkeypatch.setattr(sender.settings, "gmail_app_password", "pw")
    outcome = {}

    async def send(*a, **k):
        if outcome:
            raise outcome["error"]
    monkeypatch.setattr(aiosmtplib, "send", send)
    from tests.factories import make
    mail = make(SendEmailRequest, to_address="buyer@x.invalid", subject="s", body="b")
    await sender.send_email(mail)
    assert (await _row("mail_out"))["state"] == "proven"
    outcome["error"] = aiosmtplib.SMTPRecipientsRefused([])
    with pytest.raises(sender.EmailSendError):
        await sender.send_email(mail)
    assert (await _row("mail_out"))["state"] == "proven"  # a bad address is not a refused sign-in
    outcome["error"] = aiosmtplib.SMTPAuthenticationError(535, "no")
    with pytest.raises(sender.EmailSendError):
        await sender.send_email(mail)
    assert (await _row("mail_out"))["state"] == "refused"


def test_a_sample_key_is_not_a_live_data_source(monkeypatch):
    from services.trade_min.service import describe_sources
    monkeypatch.setenv("CENSUS_API_KEY", "your_census_api_key_here")
    assert {s["name"]: s["mode"] for s in describe_sources()["sources"]}["census"] == "stub"
    monkeypatch.setenv("CENSUS_API_KEY", "abc123")
    assert {s["name"]: s["mode"] for s in describe_sources()["sources"]}["census"] == "live"
