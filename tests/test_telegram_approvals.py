"""Approve and reject from Telegram: setup, linking a person, a press, and everything refused."""
from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from services.hitl_approval import service, telegram_approvals as ta
from services.hitl_approval.repository import InMemoryHitlApprovalRepository
from services.hitl_approval.schemas import CreateApprovalRequest
from shared import telegram
from shared.auth.dependencies import require_portless

STAFF, SECOND = "ops@portless.test", "cfo@portless.test"
CHAT = "-100200"


@pytest.fixture
def tg(monkeypatch):
    """Telegram's API: every call kept, answered as Telegram would."""
    sent: list[tuple[str, dict]] = []
    answers = {"getMe": {"username": "portless_bot"},
               "getWebhookInfo": {"url": "https://api.portless.test" + ta.WEBHOOK_PATH, "pending_update_count": 0}}

    def reply(request: httpx.Request) -> httpx.Response:
        method = request.url.path.rsplit("/", 1)[1]
        sent.append((method, json.loads(request.content or b"{}")))
        answer = answers.get(method, True)
        if isinstance(answer, str):
            return httpx.Response(400, json={"ok": False, "description": answer})
        return httpx.Response(200, json={"ok": True, "result": answer})

    real = httpx.AsyncClient
    monkeypatch.setattr(telegram.httpx, "AsyncClient", lambda **kw: real(transport=httpx.MockTransport(reply), **kw))
    monkeypatch.setenv("HITL_TELEGRAM_BOT_TOKEN", "123:token")
    monkeypatch.setenv("HITL_TELEGRAM_CHAT_ID", CHAT)
    monkeypatch.setenv("PORTLESS_PUBLIC_BASE_URL", "https://api.portless.test")
    return SimpleNamespace(sent=sent, answers=answers, last=lambda m: [b for n, b in sent if n == m][-1])


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    ta.reset_for_tests()
    for v in ("AUTH_MONEY_APPROVER_EMAILS", "AUTH_MONEY_APPROVER_NETWORKS", "AUTH_MONEY_APPROVER_DEVICE_KEYS",
              "FOUR_EYES_THRESHOLD_USD", "VERCEL_PROJECT_PRODUCTION_URL"):
        monkeypatch.delenv(v, raising=False)
    repo = InMemoryHitlApprovalRepository()
    monkeypatch.setattr("services.hitl_approval.repository._repository", repo)
    monkeypatch.setattr(service, "get_repository", lambda: repo)
    monkeypatch.setattr(service, "notify", AsyncMock())
    monkeypatch.setattr(service, "_emit", AsyncMock())
    monkeypatch.setattr(service, "execute_callback", AsyncMock())
    monkeypatch.setattr("services.auth.organization.is_portless_user", lambda e: e in (STAFF, SECOND))
    yield
    ta.reset_for_tests()


@pytest.fixture
def audit(monkeypatch):
    rows = []

    async def record(action, actor, subject, detail=None):
        rows.append((action, actor, subject, detail))
    monkeypatch.setattr("shared.audit_log.record", record)
    return rows


async def _gate(action="ISSUE_PO", **kw):
    return await service.create_approval(CreateApprovalRequest(
        deal_id="D-1", action=action, summary="Issue the PO", **{"financial_impact_usd": 12000.0, **kw}))


async def _linked(uid=7, email=STAFF):
    url = (await ta.link_url(email))["url"]
    return await ta.handle_update({"message": {"text": "/start " + url.split("start=")[1], "from": {"id": uid},
                                               "chat": {"id": uid, "type": "private"}}})


def _press(data, uid=7, chat=CHAT):
    return {"callback_query": {"id": "q1", "data": data, "from": {"id": uid},
                               "message": {"message_id": 5, "text": "Approval needed", "chat": {"id": int(chat)}}}}


async def test_connect_registers_the_webhook_with_a_secret(tg):
    out = await ta.connect(STAFF)
    body = tg.last("setWebhook")
    assert body["url"] == "https://api.portless.test/hitl-approval/webhooks/telegram"
    assert body["secret_token"] == ta.webhook_secret() and "token" not in body["secret_token"]
    assert out["buttons_on"] and out["bot_username"] == "portless_bot" and out["last_error"] is None


async def test_connect_says_what_is_missing(tg, monkeypatch):
    tg.answers["setWebhook"] = "bad webhook: HTTPS url must be provided"
    with pytest.raises(ta.TelegramSetupError, match="HTTPS"):
        await ta.connect(STAFF)
    tg.answers["getMe"] = "Unauthorized"
    with pytest.raises(ta.TelegramSetupError, match="refused the bot token"):
        await ta.connect(STAFF)
    monkeypatch.setenv("PORTLESS_PUBLIC_BASE_URL", "http://localhost:8081")
    with pytest.raises(ta.TelegramSetupError, match="PUBLIC_BASE_URL"):
        await ta.connect(STAFF)
    monkeypatch.setenv("HITL_TELEGRAM_CHAT_ID", "")
    with pytest.raises(ta.TelegramSetupError, match="CHAT_ID"):
        await ta.connect(STAFF)
    assert not await ta.buttons_on()


async def test_another_bot_or_webhook_is_noticed(tg, monkeypatch):
    await ta.connect(STAFF)
    tg.answers["getWebhookInfo"] = {"url": "https://other.test/x"}
    assert "another program" in (await ta.status(STAFF))["last_error"]
    tg.answers["getWebhookInfo"] = {"url": "https://api.portless.test" + ta.WEBHOOK_PATH,
                                    "last_error_message": "Wrong response: 502"}
    assert "502" in (await ta.status(STAFF))["last_error"]
    monkeypatch.setenv("HITL_TELEGRAM_BOT_TOKEN", "999:new")  # a new bot has no webhook of ours yet
    assert not await ta.buttons_on()


async def test_a_link_works_once_for_a_staff_member(tg, audit):
    await ta.connect(STAFF)
    code = (await ta.link_url(STAFF))["url"].split("start=")[1]
    start = {"message": {"text": f"/start {code}", "from": {"id": 7, "username": "ops"},
                         "chat": {"id": 7, "type": "private"}}}
    assert await ta.handle_update(start) == "linked"
    assert await ta.handle_update({"message": {**start["message"], "from": {"id": 8}}}) == "link_refused"
    st = await ta.status(STAFF)
    assert st["me_linked"] and [p["email"] for p in st["people"]] == [STAFF]
    assert audit[0][:2] == ("telegram.linked", STAFF)
    assert await ta.unlink(STAFF) == 1 and not (await ta.status(STAFF))["me_linked"]


async def test_a_link_is_refused_late_in_a_group_or_after_leaving_the_staff(tg, monkeypatch):
    await ta.connect(STAFF)
    code = (await ta.link_url(STAFF))["url"].split("start=")[1]
    group = {"message": {"text": f"/start {code}", "from": {"id": 7}, "chat": {"id": -5, "type": "group"}}}
    assert await ta.handle_update(group) == "ignored"
    ta._memory[f"code:{code}"]["expires_at"] = (datetime.now(UTC) - timedelta(seconds=1)).isoformat()
    group["message"]["chat"] = {"id": 7, "type": "private"}
    assert await ta.handle_update(group) == "link_refused"
    monkeypatch.setattr("services.auth.organization.is_portless_user", lambda e: False)
    assert await _linked() == "link_refused"
    assert await ta.handle_update({"message": {"text": "hello"}}) == "ignored"


async def test_the_message_has_buttons_only_when_connected(tg):
    a = (await _gate()).model_dump(mode="json")
    await ta.push("text", a)
    assert "reply_markup" not in tg.last("sendMessage")
    await ta.connect(STAFF)
    await ta.push("text", {**a, "deep_link": "https://ui.portless.test/approvals/1"})
    rows = tg.last("sendMessage")["reply_markup"]["inline_keyboard"]
    assert [b["text"] for b in rows[0]] == ["Approve", "Reject"] and rows[1][0]["url"].startswith("https://ui")
    assert all(len(b.get("callback_data", "")) <= 64 for r in rows for b in r)


async def test_a_refused_keyboard_still_sends_the_message(tg):
    await ta.connect(STAFF)
    tg.answers["sendMessage"] = "BUTTON_URL_INVALID"
    await ta.push("text", (await _gate()).model_dump(mode="json"))
    assert [("reply_markup" in b) for m, b in tg.sent if m == "sendMessage"] == [True, False]


async def test_the_words_of_an_email_are_shown(tg, monkeypatch):
    await ta.connect(STAFF)
    repo = SimpleNamespace(get=AsyncMock(return_value=SimpleNamespace(body="Dear buyer, USD 910.")))
    monkeypatch.setattr("agents.negotiation_agent.email_history.get_email_repository", lambda: repo)
    a = (await _gate("SEND_NEGOTIATION_EMAIL", financial_impact_usd=None,
                     callback_payload={"email_id": "EMAIL-1"})).model_dump(mode="json")
    await ta.push("text", a)
    assert "Dear buyer, USD 910." in tg.last("sendMessage")["text"]
    await ta.push("text", {**a, "callback_payload": {"body": "x" * 3000}})
    body = tg.last("sendMessage")
    assert "too long to show" in body["text"] and len(body["reply_markup"]["inline_keyboard"][0]) == 1


async def test_approve_asks_once_more_then_decides(tg, audit):
    await ta.connect(STAFF)
    await _linked()
    a = await _gate()
    assert await ta.handle_update(_press(f"ap:{a.approval_id}")) == "asked_again"
    keys = tg.last("editMessageReplyMarkup")["reply_markup"]["inline_keyboard"][0]
    assert keys[0]["text"] == "Yes, approve 12,000.00 USD"
    assert (await service.get_approval(a.approval_id)).status == "PENDING"
    assert await ta.handle_update(_press(f"bk:{a.approval_id}")) == "back"
    assert await ta.handle_update(_press(keys[0]["callback_data"])) == "approved"
    done = await service.get_approval(a.approval_id)
    assert (done.status, done.resolved_by) == ("APPROVED", STAFF)
    assert "Approved by" in tg.last("editMessageText")["text"]
    assert audit[-1][0] == "approval.approve" and audit[-1][3]["channel"] == "telegram"
    # Telegram repeats a call it got no answer to: nothing happens twice
    assert await ta.handle_update(_press(keys[0]["callback_data"])) == "already_decided"
    assert service.execute_callback.call_count == 1


async def test_reject(tg, audit):
    await ta.connect(STAFF)
    await _linked()
    a = await _gate()
    assert await ta.handle_update(_press(f"rj:{a.approval_id}")) == "asked_again"
    assert await ta.handle_update(_press(f"RJ:{a.approval_id}")) == "rejected"


async def test_strangers_and_other_chats_can_do_nothing(tg, monkeypatch):
    await ta.connect(STAFF)
    await _linked()
    a = await _gate()
    assert await ta.handle_update(_press(f"AP:{a.approval_id}", uid=99)) == "not_linked"
    assert await ta.handle_update(_press(f"AP:{a.approval_id}", chat="55")) == "ignored"
    assert await ta.handle_update(_press("zz:1")) == "ignored"
    assert await ta.handle_update(_press("AP:APPR-NONE")) == "gone"
    monkeypatch.setattr("services.auth.organization.is_portless_user", lambda e: False)  # left the company
    assert await ta.handle_update(_press(f"AP:{a.approval_id}")) == "not_linked"
    assert (await service.get_approval(a.approval_id)).status == "PENDING"


async def test_large_payments_need_two_people_here_too(tg, audit, monkeypatch):
    monkeypatch.setenv("FOUR_EYES_THRESHOLD_USD", "10000")
    await ta.connect(STAFF)
    await _linked(7, STAFF)
    await _linked(8, SECOND)
    a = await _gate("RELEASE_SUPPLIER_PAYOUT")
    assert await ta.handle_update(_press(f"AP:{a.approval_id}")) == "countersign"
    assert await ta.handle_update(_press(f"AP:{a.approval_id}")) == "refused"
    assert await ta.handle_update(_press(f"AP:{a.approval_id}", uid=8)) == "approved"


async def test_the_money_rules_hold(tg, monkeypatch):
    await ta.connect(STAFF)
    await _linked()
    a = await _gate("RELEASE_SUPPLIER_PAYOUT")
    monkeypatch.setenv("AUTH_MONEY_APPROVER_EMAILS", SECOND)
    assert await ta.handle_update(_press(f"AP:{a.approval_id}")) == "refused"
    monkeypatch.setenv("AUTH_MONEY_APPROVER_EMAILS", STAFF)
    monkeypatch.setenv("AUTH_MONEY_APPROVER_NETWORKS", "10.0.0.0/8")
    assert await ta.handle_update(_press(f"AP:{a.approval_id}")) == "console_only"
    assert (await service.get_approval(a.approval_id)).status == "PENDING"


@pytest.mark.parametrize("a", [
    {"action": "CONFIRM_TRADE_COMPLIANCE"},
    {"action": "ISSUE_PO", "risk_flags": ["compliance:hs_unknown"]},
    {"action": "APPROVE_TRANSPORT_DOCUMENT"},
    {"action": "SEND_NEGOTIATION_EMAIL", "risk_flags": ["price_out_of_band"]},
])
def test_what_needs_the_page(a):
    assert ta.console_only(a)


def test_what_does_not():
    assert ta.console_only({"action": "ISSUE_PO", "risk_flags": []}) is None


# -- over HTTP ----------------------------------------------------------------

@pytest.fixture
def api(audit, monkeypatch):
    from services.hitl_approval.router import router
    monkeypatch.setattr("shared.audit_log.staff_relay", AsyncMock())
    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[require_portless] = lambda: SimpleNamespace(user_id="u", email=STAFF, is_portless=True)
    return TestClient(app)


def test_only_the_connected_bot_gets_in(tg, api, monkeypatch):
    head = {ta.SECRET_HEADER: ta.webhook_secret()}
    assert api.post(ta.WEBHOOK_PATH, json={}).status_code == 401
    assert api.post(ta.WEBHOOK_PATH, json={}, headers={ta.SECRET_HEADER: "guess"}).status_code == 401
    assert api.post(ta.WEBHOOK_PATH, json={}, headers=head).json() == {"done": "ignored"}
    assert api.post(ta.WEBHOOK_PATH, content=b"{", headers=head).status_code == 400
    monkeypatch.setattr(ta, "handle_update", AsyncMock(side_effect=RuntimeError("x")))
    assert api.post(ta.WEBHOOK_PATH, json={}, headers=head).json() == {"done": "failed"}
    monkeypatch.setenv("HITL_TELEGRAM_BOT_TOKEN", "")  # no bot: an empty secret opens nothing
    assert api.post(ta.WEBHOOK_PATH, json={}, headers={ta.SECRET_HEADER: ta.webhook_secret()}).status_code == 401


def test_setup_over_http(tg, api):
    assert api.post("/hitl-approval/telegram/link").status_code == 409  # not connected yet
    assert api.get("/hitl-approval/telegram").json()["buttons_on"] is False
    assert api.post("/hitl-approval/telegram/connect").json()["buttons_on"] is True
    assert api.post("/hitl-approval/telegram/link").json()["url"].startswith("https://t.me/portless_bot?start=")
    assert api.delete("/hitl-approval/telegram/link").json() == {"removed": 0}
    assert api.post("/hitl-approval/telegram/test").json() == {"sent": True}


def test_the_webhook_passes_the_sign_in_check():
    """Telegram has no PortLess sign-in; the route itself refuses a call without the secret."""
    from app import app
    r = TestClient(app).post(ta.WEBHOOK_PATH, json={})
    assert r.status_code == 401 and "connected bot" in r.json()["detail"]
    assert TestClient(app).get("/hitl-approval/telegram").json()["detail"] != "not a call from the connected bot"


async def test_kept_in_mongo(tg, monkeypatch):
    from mongomock_motor import AsyncMongoMockClient
    col = AsyncMongoMockClient()["t"]["telegram_approvals"]
    monkeypatch.setattr(ta, "_collection", lambda: col)
    await ta.connect(STAFF)
    assert await _linked() == "linked"
    assert (await ta.status(STAFF))["me_linked"] and await ta.unlink(STAFF) == 1
