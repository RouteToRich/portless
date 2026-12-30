"""WhatsApp: consent, news with the private page, incoming calls from Meta, and what is refused."""
from __future__ import annotations

import hashlib
import hmac
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest

from services.portal import links, whatsapp
from shared import provider_connections
from shared.connectors import whatsapp as wa
from shared.connectors.payments import ConnectorError
from tests.factories import run
from tests.test_private_pages import BUYER, _gates, _press, _url, world  # noqa: F401 - the same deal

PHONE = "+971501234567"


@pytest.fixture
def meta(monkeypatch):
    """Meta's API: every message kept; ``fail`` makes it refuse."""
    m = SimpleNamespace(sent=[], fail=None)

    def reply(request: httpx.Request) -> httpx.Response:
        if m.fail:
            return httpx.Response(400, json={"error": {"message": m.fail}})
        if request.method == "GET":
            return httpx.Response(200, json={"verified_name": "PortLess", "display_phone_number": "+91 1"})
        m.sent.append((str(request.url), json.loads(request.content), request.headers["authorization"]))
        return httpx.Response(200, json={"messages": [{"id": "wamid.1"}]})
    real = httpx.AsyncClient
    monkeypatch.setattr(wa.httpx, "AsyncClient", lambda **kw: real(transport=httpx.MockTransport(reply), **kw))
    monkeypatch.setenv("INTEGRATION_MODE", "live")
    monkeypatch.setenv("WHATSAPP_ACCESS_TOKEN", "tok")
    monkeypatch.setenv("WHATSAPP_PHONE_NUMBER_ID", "555")
    monkeypatch.setenv("WHATSAPP_APP_SECRET", "app-secret")
    monkeypatch.setenv("WHATSAPP_VERIFY_TOKEN", "verify-me")
    for v in ("WHATSAPP_API_VERSION", "WHATSAPP_TEMPLATE", "WHATSAPP_TEMPLATE_LANGUAGE"):
        monkeypatch.delenv(v, raising=False)
    monkeypatch.setattr("shared.failure_monitor.record", lambda *a, **k: None)
    seen: dict[str, bool] = {}

    async def once(name, _seconds):
        return not seen.get(name) and not seen.update({name: True})

    async def again_in(name, *_a):
        seen.pop(name, None)
    monkeypatch.setattr("shared.leader_lock.once", once)
    monkeypatch.setattr("shared.leader_lock.again_in", again_in)
    return m


def _agree(w, number="+971 50 123 4567"):
    return _press(w, "whatsapp-on", number=number, agree="yes")


def _call(w, value, secret="app-secret"):
    raw = json.dumps({"entry": [{"changes": [{"value": value}]}]}).encode()
    sig = "sha256=" + hmac.new(secret.encode(), raw, hashlib.sha256).hexdigest()
    return w.client.post("/whatsapp/webhook", content=raw, headers={"x-hub-signature-256": sig})


def _says(text, mid="m1", number=PHONE):
    return {"messages": [{"id": mid, "from": number[1:], "type": "text", "text": {"body": text}}]}


def test_without_keys_the_page_does_not_offer_it(world):  # noqa: F811
    assert "News on WhatsApp" not in world.client.get(_url(world)).text
    assert _agree(world).status_code == 409


def test_a_party_agrees_and_stops_on_its_page(world, meta):  # noqa: F811
    assert "News on WhatsApp" in world.client.get(_url(world)).text
    assert _press(world, "whatsapp-on", number=PHONE).status_code == 409  # no tick
    assert _agree(world, "12").status_code == 409
    assert _agree(world).status_code == 303 and PHONE in world.client.get(_url(world)).text
    assert _press(world, "whatsapp-off").status_code == 303
    assert not run(links.state("D-1", "buyer"))["whatsapp"]
    assert {"whatsapp.agreed", "whatsapp.stopped"} <= set(world.audit) and not meta.sent


def test_news_carries_the_page_and_no_price(world, meta):  # noqa: F811
    assert not run(whatsapp.tell("D-1", "buyer", "pi_issued", BUYER))  # nobody agreed
    _agree(world)
    assert run(whatsapp.tell("D-1", "buyer", "pi_issued", BUYER))
    url, body, auth = meta.sent[-1]
    assert url == "https://graph.facebook.com/v27.0/555/messages" and auth == "Bearer tok" and body["to"] == PHONE[1:]
    values = [p["text"] for p in body["template"]["components"][0]["parameters"]]
    assert values == ["D-1", "your invoice is ready to read and accept", "https://api.portless.test" + _url(world)]
    for kind, side, address in (("refund_sent", "buyer", BUYER), ("pi_issued", "buyer", "x@y.test"), ("pi_issued", "supplier", BUYER)):
        assert not run(whatsapp.tell("D-1", side, kind, address))
    assert len(meta.sent) == 1


def test_a_refused_message_is_shown_to_staff_and_harms_nothing(world, meta):  # noqa: F811
    _agree(world)
    meta.fail = "Template name does not exist"
    assert not run(whatsapp.tell("D-1", "buyer", "pi_issued", BUYER))
    assert "Template name" in run(links.state("D-1", "buyer"))["whatsapp_error"]
    with pytest.raises(ConnectorError, match="Template name"):
        run(wa.check())
    meta.fail = None
    assert run(whatsapp.tell("D-1", "buyer", "pi_issued", BUYER))
    assert run(links.state("D-1", "buyer"))["whatsapp_error"] is None and "PortLess" in run(wa.check())


def test_no_message_while_paused_or_after_the_company_was_replaced(world, meta, monkeypatch):  # noqa: F811
    _agree(world)
    monkeypatch.setattr("shared.orchestration.kill_switch.is_paused", AsyncMock(return_value=True))
    assert not run(whatsapp.tell("D-1", "buyer", "pi_issued", BUYER))
    monkeypatch.setattr("shared.orchestration.kill_switch.is_paused", AsyncMock(return_value=False))
    monkeypatch.setattr(links, "recipient", AsyncMock(return_value="next@gulf.test"))
    assert not run(whatsapp.tell("D-1", "buyer", "pi_issued", "next@gulf.test"))
    assert _call(world, _says("hello")).json() == {"done": ["replaced_party"]} and not meta.sent


def test_meta_proves_the_address_once(world, meta, monkeypatch):  # noqa: F811
    q = {"hub.mode": "subscribe", "hub.verify_token": "verify-me", "hub.challenge": "42"}
    assert world.client.get("/whatsapp/webhook", params=q).text == "42"
    assert world.client.get("/whatsapp/webhook", params={**q, "hub.verify_token": "x"}).status_code == 403
    monkeypatch.setenv("WHATSAPP_VERIFY_TOKEN", "")
    assert world.client.get("/whatsapp/webhook", params={**q, "hub.verify_token": ""}).status_code == 403


def test_a_forged_call_does_nothing(world, meta, monkeypatch):  # noqa: F811
    _agree(world)
    assert _call(world, _says("STOP"), secret="guess").status_code == 401
    assert world.client.post("/whatsapp/webhook", content=b"{}").status_code == 401
    monkeypatch.setenv("WHATSAPP_APP_SECRET", "")
    assert _call(world, _says("STOP"), secret="").status_code == 401
    assert run(links.state("D-1", "buyer"))["whatsapp"]


def test_a_message_goes_to_a_person_and_is_answered_once(world, meta):  # noqa: F811
    _agree(world)
    assert _call(world, _says("we accept, go ahead")).json() == {"done": ["to_a_person"]}
    assert _call(world, _says("we accept, go ahead")).json() == {"done": ["repeated"]}
    assert _call(world, _says("hello?", "m2")).json() == {"done": ["to_a_person"]}
    assert _call(world, {"messages": [{"id": "m3", "from": PHONE[1:], "type": "image"}]}).json() == {"done": ["to_a_person"]}
    gates = _gates(world, "PARSE_INBOUND_EMAIL")
    assert len(gates) == 3 and all(g.status == "PENDING" for g in gates)
    assert not _gates(world, "CONFIRM_PI_ACCEPTANCE")  # a chat text never accepts an invoice
    assert len(meta.sent) == 1 and "/p/D-1/buyer/" in meta.sent[0][1]["text"]["body"]


def test_stop_unknown_numbers_and_failures(world, meta):  # noqa: F811
    _agree(world)
    failed = {"statuses": [{"status": "failed", "recipient_id": PHONE[1:], "errors": [{"title": "Not on WhatsApp"}]},
                           {"status": "delivered", "recipient_id": PHONE[1:]}]}
    assert _call(world, failed).json() == {"done": ["failed_noted"]}
    assert run(links.state("D-1", "buyer"))["whatsapp_error"] == "Not on WhatsApp"
    assert _call(world, _says("hi", "m8", "+4912345")).json() == {"done": ["unknown_number"]}
    meta.fail = "window closed"  # the answer cannot be sent; the stop still counts
    assert _call(world, _says(" Stop. ", "m9")).json() == {"done": ["stopped"]}
    assert not run(links.state("D-1", "buyer"))["whatsapp"]


def test_a_call_that_broke_is_read_again(world, meta, monkeypatch):  # noqa: F811
    _agree(world)
    with monkeypatch.context() as m:
        m.setattr("services.portal.actions._to_a_person", AsyncMock(side_effect=RuntimeError("db")))
        with pytest.raises(RuntimeError):
            _call(world, _says("hello"))
    assert _call(world, _says("hello")).json() == {"done": ["to_a_person"]}


class _Down:
    """A connection that never comes up."""
    async def __aenter__(self):
        return self

    async def __aexit__(self, *_a):
        return False

    async def post(self, *_a, **_k):
        raise httpx.ConnectError("x")


async def test_network_trouble_is_named(meta, monkeypatch):
    monkeypatch.setattr(wa, "_client", _Down)
    with pytest.raises(ConnectorError, match="did not answer"):
        await wa.send_text(PHONE, "hi")
    assert wa._error(httpx.Response(502, text="<html>")) == "WhatsApp answered HTTP 502"


async def test_the_notice_callback_also_tells_by_whatsapp(meta, monkeypatch):
    from services.hitl_approval import callbacks
    tell = AsyncMock(return_value=True)
    monkeypatch.setenv("PORTLESS_PUBLIC_BASE_URL", "https://api.portless.test")
    monkeypatch.setattr(whatsapp, "tell", tell)
    monkeypatch.setattr("agents.negotiation_agent.service.send_approved_email", AsyncMock(return_value="sent"))
    monkeypatch.setattr("agents.negotiation_agent.email_history.get_email_repository", lambda: SimpleNamespace(
        get=AsyncMock(return_value=SimpleNamespace(to_address=BUYER))))
    await callbacks._cb_send_deal_notification("D-1", {"email_id": "E", "party": "buyer", "kind": "pi_issued"})
    tell.assert_awaited_once_with("D-1", "buyer", "pi_issued", BUYER)


async def test_connections_lists_it(meta):
    assert (await provider_connections._whatsapp()).startswith("WhatsApp accepted the keys")
