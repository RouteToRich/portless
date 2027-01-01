"""Work after the answer, the watchers called from outside, and what a stopped host left half done."""
from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from mongomock_motor import AsyncMongoMockClient

from services.hitl_approval import repository as hitl_repo
from services.hitl_approval import service as hitl
from services.hitl_approval.schemas import ApprovalRecord
from shared import background, heartbeat, leader_lock
from shared import mongo as shared_mongo
from shared.documents import store
from shared.orchestration import recovery, watch_tick
from tests.factories import make

NOW = datetime.now(timezone.utc)


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    monkeypatch.setattr(background, "_settings_read", 0.0)
    db = AsyncMongoMockClient()["t"]
    leader_lock.set_collection_for_tests(db["watcher_locks"])
    hitl_repo._repository = hitl_repo.InMemoryHitlApprovalRepository()
    yield db
    leader_lock.set_collection_for_tests(None)
    hitl_repo._repository = None


# ── the answer waits for the started work ───────────────────────────────────

async def _call(method: str, monkeypatch, serverless: bool = True) -> list[str]:
    order: list[str] = []

    async def work():
        await asyncio.sleep(0.02)
        order.append("work")

    async def app(scope, receive, send):
        background.spawn(work())
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"ok"})

    async def send(message):
        if message["type"] == "http.response.body":
            order.append("answer")

    monkeypatch.setattr(background, "serverless", lambda: serverless)
    monkeypatch.setattr(background, "read_settings_again", AsyncMock())
    await background.ServerlessMiddleware(app)({"type": "http", "method": method}, None, send)
    return order


async def test_a_decision_is_answered_once_its_work_is_done(monkeypatch):
    assert await _call("POST", monkeypatch) == ["work", "answer"]


async def test_a_page_load_is_not_kept_waiting(monkeypatch):
    assert await _call("GET", monkeypatch) == ["answer", "work"]


async def test_nothing_changes_on_a_long_running_server(monkeypatch):
    assert await _call("POST", monkeypatch, serverless=False) == ["answer"]
    assert await background.drain(2.0) == 0


async def test_a_request_waits_only_for_its_own_work(monkeypatch):
    """Found on the live app: the timer's answer waited for the scan it had started in another request."""
    order: list[str] = []
    scan_may_end = asyncio.Event()

    async def scan_step():
        await scan_may_end.wait()
        order.append("scan step")

    async def scan():
        background.spawn(scan_step())  # work started by work still belongs to its request

    async def click():
        await asyncio.sleep(0.01)
        order.append("click work")

    async def app(scope, receive, send):
        background.spawn({"/scan": scan, "/click": click}[scope["path"]]())
        await send({"type": "http.response.body", "body": b"ok"})

    async def ask(path):
        async def send(message):
            order.append(f"{path} answered")
        await background.ServerlessMiddleware(app)({"type": "http", "method": "POST", "path": path}, None, send)

    monkeypatch.setattr(background, "serverless", lambda: True)
    monkeypatch.setattr(background, "read_settings_again", AsyncMock())
    slow = asyncio.create_task(ask("/scan"))
    await asyncio.sleep(0.01)
    await asyncio.wait_for(asyncio.create_task(ask("/click")), 2)
    assert order == ["click work", "/click answered"] and not slow.done()
    scan_may_end.set()
    await asyncio.wait_for(slow, 2)
    assert order[2:] == ["scan step", "/scan answered"]


async def test_work_of_an_unknown_request_is_waited_for():
    future = asyncio.get_running_loop().create_future()  # what the database driver answers with
    assert background._ours(future, object())


async def test_drain_waits_for_work_started_by_work_and_gives_up_in_time():
    seen = []

    async def child():
        seen.append("child")

    async def parent():
        await asyncio.sleep(0)
        background.spawn(child())
    background.spawn(parent())
    assert await background.drain(2.0) == 0 and seen == ["child"]
    slow = background.spawn(asyncio.sleep(5))
    assert await background.drain(0.02) == 1
    slow.cancel()


def test_drain_seconds(monkeypatch):
    monkeypatch.delenv("SERVERLESS_DRAIN_SECONDS", raising=False)
    assert background.drain_seconds() == 200.0
    monkeypatch.setenv("SERVERLESS_DRAIN_SECONDS", "soon")
    assert background.drain_seconds() == 200.0
    monkeypatch.setenv("SERVERLESS_DRAIN_SECONDS", "20")
    assert background.drain_seconds() == 20.0


async def test_settings_are_read_again_at_most_once_a_minute(monkeypatch):
    from shared import catalogue, country_profiles, platform_switches, registrations
    from shared.orchestration import autonomy_policy
    load = AsyncMock()
    load.__module__ = "x"
    monkeypatch.setattr(autonomy_policy, "load_policy", load)
    monkeypatch.setattr(catalogue, "load_catalogue", AsyncMock(side_effect=RuntimeError("away")))
    monkeypatch.setattr(country_profiles, "load", load)
    monkeypatch.setattr(registrations, "held", load)
    monkeypatch.setattr(platform_switches, "load", load)
    await background.read_settings_again()
    await background.read_settings_again()
    assert load.await_count == 4


# ── one instance acts ───────────────────────────────────────────────────────

async def test_once_is_true_for_the_first_caller_only():
    assert await leader_lock.once("digest", 60) is True
    assert await leader_lock.once("digest", 60) is False
    await leader_lock.again_in("digest")
    assert await leader_lock.once("digest", 60) is True


async def test_a_database_hiccup_keeps_the_database_on_serverless(monkeypatch):
    async def fails():
        raise ConnectionError("away")
    monkeypatch.setattr("shared.hosting.serverless", lambda: False)
    with pytest.raises(ConnectionError):
        await shared_mongo.checked(fails())
    monkeypatch.setattr("shared.hosting.serverless", lambda: True)
    await shared_mongo.checked(fails())


# ── files without Google Drive ──────────────────────────────────────────────

async def test_a_document_is_kept_in_the_database_and_read_back(_clean, monkeypatch):
    monkeypatch.setattr("shared.mongo.collection", lambda name, **k: _clean[name])
    uri = await store.keep("D1", "pi.html", b"<p>PI</p>", "text/html")
    assert uri.startswith(store.PREFIX) and await store.read(uri) == (b"<p>PI</p>", "text/html")
    assert await store.keep("D1", "big.pdf", b"x" * (store.MAX_BYTES + 1), "application/pdf") is None
    with pytest.raises(FileNotFoundError):
        await store.read(store.PREFIX + "gone")
    monkeypatch.setattr("shared.mongo.collection", lambda name, **k: None)
    assert await store.keep("D1", "pi.html", b"x", "text/html") is None


# ── the watchers, called from outside ───────────────────────────────────────

async def test_due_watchers_run_once_and_a_failing_one_does_not_stop_the_rest(monkeypatch):
    beats: dict[str, float] = {"fresh": 10.0}
    ran = []

    async def beat(name, *_a, **_k):
        beats[name] = 0.0

    def job(name, result=None, error=None):
        async def run():
            ran.append(name)
            if error:
                raise error
            return result
        return run
    monkeypatch.setattr(heartbeat, "status", AsyncMock(side_effect=lambda: {
        "watchers": [{"name": n, "age_seconds": a} for n, a in beats.items()]}))
    monkeypatch.setattr(heartbeat, "beat", beat)
    failures = AsyncMock()
    monkeypatch.setattr(heartbeat, "fail", failures)
    monkeypatch.setattr(leader_lock, "once", AsyncMock(side_effect=[True, False]))
    monkeypatch.setattr(watch_tick, "JOBS", (("fresh", 60.0, job("fresh")), ("bad", 60.0, job("bad", error=ValueError("x"))),
                                            ("good", 60.0, job("good", 3))))
    out = await watch_tick.step()
    assert ran == ["bad", "good"] and out["done"] and out["problem"]
    assert out["detail"] == {"bad": "failed: ValueError", "good": "3"}
    assert "bad" not in beats  # it is due again at the next call
    failures.assert_awaited_once_with("bad", watch_tick.EXPECTED_SECONDS, "ValueError")
    again = await watch_tick.step()  # a standing fault is reported once a day, kept on System Health
    assert again["detail"] == {"bad": "failed: ValueError"} and again["problem"] is False
    beats["bad"] = 0.0
    assert (await watch_tick.step())["detail"] == "nothing is due"


async def test_a_long_call_leaves_the_rest_for_the_next(monkeypatch):
    monkeypatch.setattr(heartbeat, "status", AsyncMock(return_value={"watchers": []}))
    monkeypatch.setattr(watch_tick, "CALL_SECONDS", -1.0)
    out = await watch_tick.step()
    assert out["done"] is False


async def test_every_job_calls_its_watcher(monkeypatch):
    seen = []

    def spy(name):
        async def run(*_a, **_k):
            seen.append(name)
            return []
        return run
    for path in ("services.email_gateway.main.poll_once", "services.hitl_approval.service.resolve_expired",
                 "services.escrow_guard.service.watch_once", "shared.orchestration.deal_watcher.sweep_stalled_deals",
                 "shared.orchestration.deal_watcher.sweep_data_jobs",
                 "agents.negotiation_agent.service.sweep_stale_negotiations", "shared.orchestration.recovery.sweep",
                 "shared.orchestration.digest.send_if_due", "shared.heartbeat.check_and_alert",
                 "shared.failure_monitor.check_and_alert"):
        monkeypatch.setattr(path, spy(path))
    monkeypatch.setattr("agents.negotiation_agent.service.settings", SimpleNamespace(stale_watcher_enabled=True))
    for _name, _gap, job in watch_tick.JOBS:
        await job()
    assert len(seen) == 10 and "sweep_data_jobs" in seen[-1]


# ── what was left half done ─────────────────────────────────────────────────

def _gate(approval_id="A1", **over):
    return make(ApprovalRecord, approval_id=approval_id, deal_id="D1", action="BOOK_FREIGHT", status="APPROVED",
                decision="APPROVE", callback_state="RUNNING", callback_at=NOW - timedelta(minutes=20), **over)


@pytest.fixture
def raised(monkeypatch):
    events = []

    class Bus:
        async def publish(self, event):
            events.append(event)
    monkeypatch.setattr("shared.bus.get_publisher", lambda: Bus())
    return events


async def test_an_action_that_never_reported_back_goes_to_a_person_once(raised):
    repo = hitl_repo.get_repository()
    await repo.save(_gate())
    await repo.save(_gate("A2").model_copy(update={"callback_at": NOW}))
    assert await recovery.lost_callbacks(NOW) == 1
    assert (await repo.get("A1")).callback_state == "LOST" and (await repo.get("A2")).callback_state == "RUNNING"
    assert await recovery.lost_callbacks(NOW) == 0
    assert len(raised) == 1 and raised[0].payload["category"] == "CALLBACK_FAILED"


async def test_money_steps_cut_off_are_looked_up_by_a_person(raised, monkeypatch):
    old = NOW - timedelta(hours=1)
    payouts = [SimpleNamespace(payout_id="P1", deal_id="D1", status="REQUESTED", ext_ref=None, created_at=old, amount=900.0, currency="USD"),
               SimpleNamespace(payout_id="P2", deal_id="D1", status="REQUESTED", ext_ref="X", created_at=old, amount=1.0, currency="USD")]
    holds = [SimpleNamespace(escrow_id="E1", deal_id="D1", tranches=[
        SimpleNamespace(tranche_id="T1", status="PENDING", claim="c", claim_at=old),
        SimpleNamespace(tranche_id="T2", status="PENDING", claim=None, claim_at=None)])]
    monkeypatch.setattr("services.escrow_guard.repository.get_repository", lambda: SimpleNamespace(
        list_payouts=AsyncMock(return_value=payouts), list_holds=AsyncMock(return_value=holds)))
    assert await recovery.lost_money_steps(NOW) == 2
    assert await recovery.lost_money_steps(NOW) == 0  # said once
    assert {e.payload["stage"] for e in raised} == {"PAYOUT:not_confirmed_as_sent", "TRANCHE:release_cut_off"}


async def test_one_failing_check_does_not_stop_the_others(monkeypatch):
    monkeypatch.setattr(recovery, "lost_callbacks", AsyncMock(side_effect=RuntimeError("x")))
    monkeypatch.setattr(recovery, "lost_money_steps", AsyncMock(return_value=1))
    monkeypatch.setattr(recovery, "unread_mail", AsyncMock(return_value=2))
    monkeypatch.setattr(recovery, "lost_events", AsyncMock(return_value=3))
    monkeypatch.setattr(recovery, "behind", AsyncMock(return_value=4))
    assert await recovery.sweep(NOW) == {"money": 1, "mail": 2, "events": 3, "behind": 4}


async def test_a_mail_cut_off_before_it_was_matched_is_read_again(raised, monkeypatch):
    from services.email_processor import repository as mail_repo
    from services.email_processor import service as mail
    from services.email_processor.schemas import InboundEmailRecord, InboundEmailStatus
    monkeypatch.setattr(mail_repo, "_repository", mail_repo.InMemoryEmailProcessorRepository(), raising=False)
    old = NOW - timedelta(hours=1)
    unread = make(InboundEmailRecord, status=InboundEmailStatus.RECEIVED, updated_at=old, party_hint="buyer")
    matched = make(InboundEmailRecord, status=InboundEmailStatus.MAPPED, updated_at=old, deal_id="D1", subject="Price")
    matched.inbound_id = "IN-2"
    for r in (unread, matched):
        await mail.get_repository().save(r)
    process = AsyncMock()
    monkeypatch.setattr(mail, "_process_inbound", process)
    assert await recovery.unread_mail(NOW) == 2
    assert process.await_args.kwargs["resume"].inbound_id == unread.inbound_id
    assert process.await_args.kwargs["party_override"] == "buyer"
    assert (await mail.get_repository().get("IN-2")).status == InboundEmailStatus.NEEDS_OPERATOR
    assert raised[-1].payload["stage"] == "INBOUND_MAIL:cut_off"


# ── an approved action run again ────────────────────────────────────────────

async def test_a_failed_action_is_run_again_by_someone_who_may_approve_it(monkeypatch):
    repo = hitl_repo.get_repository()
    await repo.save(_gate().model_copy(update={"callback_state": "FAILED", "callback_payload": {"a": 1}}))
    monkeypatch.setattr(hitl, "notify", AsyncMock())
    ran = []

    async def execute(action, deal_id, payload, approval_id):
        ran.append((action, payload))
        await repo.set_callback(approval_id, "DONE", None, None)
    monkeypatch.setattr(hitl, "execute_callback", execute)
    out = await hitl.retry_callback("A1", "ops@portless.in")
    assert out.callback_state == "DONE" and ran == [("BOOK_FREIGHT", {"a": 1})]
    with pytest.raises(hitl.CallbackNotRetryable):
        await hitl.retry_callback("A1", "ops@portless.in")
    with pytest.raises(hitl.ApprovalNotFoundError):
        await hitl.retry_callback("NOPE", "ops@portless.in")


async def test_a_money_action_is_run_again_only_by_a_money_approver_and_without_a_block(monkeypatch):
    monkeypatch.setenv("AUTH_MONEY_APPROVER_EMAILS", "cfo@portless.in")
    repo = hitl_repo.get_repository()
    await repo.save(_gate().model_copy(update={"action": "RELEASE_SUPPLIER_PAYOUT", "callback_state": "LOST"}))
    execute = AsyncMock()
    monkeypatch.setattr(hitl, "execute_callback", execute)
    with pytest.raises(hitl.NotMoneyApprover):
        await hitl.retry_callback("A1", "ops@portless.in")
    monkeypatch.setattr("shared.orchestration.compliance.open_blocks", AsyncMock(return_value=["seal_mismatch"]))
    with pytest.raises(hitl.ComplianceBlockedError):
        await hitl.retry_callback("A1", "cfo@portless.in")
    execute.assert_not_awaited()


# ── the mailbox, read once per call ─────────────────────────────────────────

async def test_the_mailbox_is_read_once_and_one_bad_mail_does_not_stop_it(monkeypatch):
    from services.email_gateway import main as gateway
    monkeypatch.setattr(gateway.settings, "imap_user", "", raising=False)
    assert "no mailbox" in await gateway.poll_once()
    monkeypatch.setattr(gateway.settings, "imap_user", "u", raising=False)
    monkeypatch.setattr(gateway.settings, "imap_password", "p", raising=False)
    got = []

    async def callback(raw, party_override=None):
        got.append((raw, party_override))
        if raw == "bad":
            raise ValueError("x")
    pollers = gateway._pollers(callback)
    for p, mails in zip(pollers, (["bad", "good"], [])):
        async def fetch(mails=mails):
            for m in mails:
                yield m
        monkeypatch.setattr(p, "_fetch_new", fetch)
    monkeypatch.setattr(gateway, "_pollers", lambda _c: pollers)
    assert await gateway.poll_once() == 2 and [m for m, _ in got] == ["bad", "good"]


async def test_no_mailbox_loop_on_a_serverless_host(monkeypatch):
    from services.email_gateway import main as gateway
    monkeypatch.setattr("shared.hosting.serverless", lambda: "Vercel")
    monkeypatch.setattr(gateway, "_pollers", lambda _c: (_ for _ in ()).throw(AssertionError("started")))
    await gateway.on_startup()


# ── gate outcomes in Mongo ──────────────────────────────────────────────────

async def test_gate_outcomes_in_mongo():
    repo = hitl_repo.MongoHitlApprovalRepository(AsyncMongoMockClient()["t"]["approvals"])
    await repo.save(_gate())
    assert [a.approval_id for a in await repo.list_callbacks("RUNNING")] == ["A1"]
    assert await repo.set_callback("A1", "LOST", "cut off", "RUNNING") is True
    assert await repo.set_callback("A1", "RUNNING", None, "FAILED") is False
    assert (await repo.get("A1")).callback_error == "cut off"


async def test_the_digest_goes_out_once_a_day_after_its_hour(monkeypatch):
    from shared.orchestration import digest
    send = AsyncMock(return_value={"telegram": True})
    monkeypatch.setattr(digest, "send_daily_digest", send)
    monkeypatch.setenv("DAILY_DIGEST_ENABLED", "true")
    monkeypatch.setenv("DIGEST_HOUR_UTC", "0")
    await digest.send_if_due()
    await digest.send_if_due()
    assert send.await_count == 1


async def test_the_app_answers_the_watchers_workflow(monkeypatch):
    from httpx import ASGITransport, AsyncClient

    from app import app
    from shared.auth import scheduler_token
    monkeypatch.setattr(watch_tick, "step", AsyncMock(return_value={"done": True}))
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        assert (await c.post("/scheduled/watchers")).status_code == 401
        app.dependency_overrides[scheduler_token.require_scheduler] = lambda: "workflow"
        try:
            monkeypatch.setattr("shared.auth.middleware.resolve_user", AsyncMock(return_value=SimpleNamespace(
                is_portless=True, email="ops@portless.in", user_id="u", org_id=None)))
            staff = {"Authorization": "Bearer x"}
            assert "own loops" in (await c.post("/scheduled/watchers", headers=staff)).json()["detail"]
            monkeypatch.setattr("shared.hosting.serverless", lambda: True)
            assert (await c.post("/scheduled/watchers", headers=staff)).json() == {"done": True}
        finally:
            app.dependency_overrides.clear()


async def test_a_daily_job_runs_once_for_all_instances_and_a_failed_one_again_a_day_later():
    from shared.orchestration.deal_watcher import _once
    done, off, bad = AsyncMock(return_value={"n": 1}), AsyncMock(return_value=None), AsyncMock(side_effect=RuntimeError("x"))
    assert await _once("a", 24, done) == {"n": 1} and await _once("a", 24, done) is None
    assert done.await_count == 1
    await _once("b", 24, off)
    await _once("b", 24, off)
    assert off.await_count == 2  # not due yet: asked again at the next call
    with pytest.raises(RuntimeError):
        await _once("c", 720, bad)
    assert await _once("c", 720, bad) is None
    stub = AsyncMock(return_value={"stub": True})
    await _once("d", 720, stub)
    assert await _once("d", 720, stub) is None and stub.await_count == 1


async def test_a_mail_already_kept_is_not_downloaded_again(monkeypatch):
    from services.email_gateway import main as gateway
    find = AsyncMock(return_value=object())
    monkeypatch.setattr("services.email_processor.repository.get_repository", lambda: SimpleNamespace(find_by_message_id=find))
    assert await gateway._already_stored("<1>") is True
    find.side_effect = RuntimeError("away")
    assert await gateway._already_stored("<1>") is False


@pytest.mark.parametrize("setting,sent,status", [
    ("s" * 32, "s" * 32, 200), ("s" * 32, "t" * 32, 401), ("short", "short", 401), ("", "", 401)])
async def test_a_cron_service_with_the_secret_wakes_the_watchers_and_opens_nothing_else(monkeypatch, setting, sent, status):
    from httpx import ASGITransport, AsyncClient

    from app import app
    from shared.auth.identity import IdentityError
    monkeypatch.setenv("SCHEDULER_SECRET", setting)
    monkeypatch.setattr("shared.hosting.serverless", lambda: True)
    monkeypatch.setattr(watch_tick, "step", AsyncMock(return_value={"done": True}))
    monkeypatch.setattr("shared.auth.middleware.resolve_user", AsyncMock(side_effect=IdentityError(401, "no")))
    headers = {"Authorization": f"Bearer {sent}"}
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        assert (await c.post("/scheduled/watchers", headers=headers)).status_code == status
        assert (await c.get("/deals", headers=headers)).status_code == 401


async def test_a_watcher_that_never_had_a_good_run_is_tried_again(monkeypatch):
    """Real heartbeat store: a refused mailbox password, then a corrected one."""
    monkeypatch.setattr(leader_lock, "once", AsyncMock(return_value=True))
    job = AsyncMock(side_effect=[heartbeat.WatcherProblem("the mailbox refused the sign-in"), 2])
    monkeypatch.setattr(watch_tick, "JOBS", (("inbound_mail_x", 240.0, job),))
    first = await watch_tick.step()
    assert first["detail"] == {"inbound_mail_x": "failed: the mailbox refused the sign-in"} and first["problem"]
    assert (await watch_tick.step())["detail"] == {"inbound_mail_x": "2"}
    assert (await watch_tick.step())["detail"] == "nothing is due"
    row = next(w for w in (await heartbeat.status())["watchers"] if w["name"] == "inbound_mail_x")
    assert row["problem"] is None and not row["stale"]
