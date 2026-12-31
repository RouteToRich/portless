"""Connections: what is missing, a harmless sign-in check, and when a provider last called."""
from __future__ import annotations

import json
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
