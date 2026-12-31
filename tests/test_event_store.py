"""The next step after a crash: events kept in the database (shared/bus/durable.py) and deals whose
records are ahead of their status (shared/orchestration/catch_up.py). One crash per step."""
from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from mongomock_motor import AsyncMongoMockClient

import services.deals.service  # noqa: F401 - loaded before a test puts a stand-in for its repository
import services.escrow_guard.service  # noqa: F401
import services.shield_link.service  # noqa: F401
import shared.orchestration.continuations  # noqa: F401
import shared.orchestration.resume  # noqa: F401
from services.dealmaker.schemas import PiRecord, PoRecord
from services.deals.schemas import DealRecord, StatusHistoryEntry
from services.escrow_guard.schemas import EscrowHoldRecord, PayoutRecord, TrancheSpec
from services.shield_link.schemas import ThirdPartyOrderRecord
from shared.bus import durable, factory
from shared.bus.durable import BEGAN, MongoEventBus
from shared.domain.enums import DealStatus as S
from shared.domain.events import DomainEvent, EventTopic
from shared.orchestration import catch_up
from tests.factories import make

NOW = datetime.now(UTC)
HOUR = timedelta(hours=1)
LATER = NOW + timedelta(minutes=30)


@pytest.fixture
async def bus():
    b = MongoEventBus(AsyncMongoMockClient().db.event_outbox)
    await b.prepare()
    await b._col.update_one({"_id": BEGAN}, {"$set": {"at": NOW - timedelta(days=5)}})
    return b


def _event(topic=EventTopic.PI_SENT, **payload):
    return DomainEvent(topic=topic, deal_id="D1", payload=payload)


async def _idle(bus):
    while bus._tasks:
        await next(iter(bus._tasks))


async def _state(bus, event):
    return await bus._col.find_one({"_id": event.event_id})


# ── the event store ─────────────────────────────────────────────────────────

async def test_a_finished_step_is_ticked_off_and_not_run_again(bus):
    runs = []

    async def step(event):
        runs.append((event.payload, durable.replaying.get()))
    bus.subscribe(EventTopic.PI_SENT, step)
    e = _event(pi_id="PI-1")
    await bus.publish(e)
    await _idle(bus)
    assert (await _state(bus, e))["state"] == "DONE"
    assert await bus.replay(LATER) == {"again": 0, "given_up": 0}
    assert runs == [({"pi_id": "PI-1"}, False)]


async def test_a_step_cut_off_by_a_crash_runs_again_alone(bus):
    done, cut = [], []

    async def quick(event):
        done.append(1)

    async def slow(event):
        cut.append(durable.replaying.get())
    bus.subscribe(EventTopic.PI_SENT, quick)
    bus.subscribe(EventTopic.PI_SENT, slow)
    real, bus._start = bus._start, lambda coro: real(coro) if coro.cr_frame.f_locals["handler"] is quick else coro.close()
    e = _event()
    await bus.publish(e)
    await _idle(bus)
    bus._start = real
    assert (await _state(bus, e))["left"] == ["slow"]
    assert (await bus.replay(NOW))["again"] == 0        # its request may still be at work
    assert (await bus.replay(LATER))["again"] == 1
    assert done == [1] and cut == [True]                # the repeated step knows that it is one
    assert (await _state(bus, e))["state"] == "DONE"


async def test_a_step_that_keeps_failing_goes_to_a_person_once(bus, monkeypatch):
    clock = [NOW]
    monkeypatch.setattr(durable, "_now", lambda: clock[0])
    tries, told = [], []

    async def step(event):
        tries.append(1)
        raise RuntimeError("provider away")

    async def on_exception(event):
        told.append(event.payload)
    bus.subscribe(EventTopic.PI_SENT, step)
    bus.subscribe(EventTopic.DEAL_EXCEPTION, on_exception)
    e = _event()
    await bus.publish(e)
    await _idle(bus)
    for n in range(1, 8):
        clock[0] = NOW + n * HOUR
        await bus.replay()
        await _idle(bus)
    assert len(tries) == durable.MAX_ATTEMPTS - 1 and len(told) == 1
    assert told[0]["stage"] == "pi.sent:not_finished" and "provider away" in told[0]["error"]
    assert (await _state(bus, e))["state"] == "DEAD"


async def test_a_problem_report_that_fails_makes_no_other_one(bus):
    async def step(event):
        raise RuntimeError("x")
    bus.subscribe(EventTopic.DEAL_EXCEPTION, step)
    await bus.publish(_event(EventTopic.DEAL_EXCEPTION))
    await _idle(bus)
    for n in range(1, 6):
        await bus.replay(NOW + n * HOUR)
    assert await bus._col.count_documents({"state": {"$ne": "BEGAN"}}) == 1


async def test_a_step_still_at_work_here_is_left_alone(bus):
    async def step(event):
        raise AssertionError("ran twice")
    bus.subscribe(EventTopic.PI_SENT, step)
    bus._start = lambda coro: coro.close()
    e = _event()
    await bus.publish(e)
    bus._running.add(f"{e.event_id}:step")
    assert (await bus.replay(LATER))["again"] == 0


async def test_without_the_database_the_step_still_happens():
    runs = []
    broken = SimpleNamespace(insert_one=AsyncMock(side_effect=RuntimeError("away")), update_one=AsyncMock(side_effect=AssertionError))
    bus = MongoEventBus(broken)

    async def step(event):
        runs.append(1)
    bus.subscribe(EventTopic.PI_SENT, step)
    await bus.publish(_event())
    await _idle(bus)
    assert runs == [1]
    await bus._write("x", {})  # a tick that is not written costs one more run, never an error


async def test_a_service_of_its_own_leaves_the_event_for_the_app(bus):
    alone = MongoEventBus(bus._col, consume=False)
    e = _event()
    await alone.publish(e)
    nobody = _event(EventTopic.PO_ISSUED)
    await alone.publish(nobody)
    runs = []

    async def step(event):
        runs.append(event.event_id)
    bus.subscribe(EventTopic.PI_SENT, step)
    assert (await bus.replay(datetime.now(UTC)))["again"] == 1
    assert runs == [e.event_id] and (await _state(bus, nobody))["state"] == "DONE"
    before = await bus._col.count_documents({})
    await bus.publish(_event(EventTopic.PO_ISSUED))  # nobody listens: nothing to keep
    assert await bus._col.count_documents({}) == before


async def test_seen(bus):
    async def step(event):
        pass
    bus.subscribe(EventTopic.PAYOUT_COMPLETED, step)
    await bus.publish(_event(EventTopic.PAYOUT_COMPLETED, payout_id="P1"))
    await _idle(bus)
    ask = lambda since, ref=None, topic=EventTopic.PAYOUT_COMPLETED: bus.seen("D1", topic, since=since, ref=ref)  # noqa: E731
    assert await ask(NOW - HOUR) and await ask(NOW - HOUR, "P1")
    assert not await ask(NOW - HOUR, "P2") and not await ask(NOW - HOUR, topic=EventTopic.PI_SENT)
    assert await ask(NOW - timedelta(days=9), "P2")  # before the store began nobody can tell


@pytest.mark.parametrize("backend,uri,creds,on_vercel,want", [
    ("auto", "", None, False, "inprocess"), ("auto", "mongodb://x", None, False, "mongo"),
    ("auto", "mongodb://x", "a.creds", False, "nats"), ("auto", "mongodb://x", "a.creds", True, "mongo"),
    ("mongo", "", None, False, "mongo"), ("inprocess", "mongodb://x", "a.creds", False, "inprocess")])
def test_which_bus(monkeypatch, backend, uri, creds, on_vercel, want):
    from shared.config import settings
    monkeypatch.setenv("EVENT_BUS_BACKEND", backend)
    monkeypatch.setattr(settings, "mongo_uri", uri)
    monkeypatch.setattr(factory, "_resolve_creds_file", lambda: creds)
    monkeypatch.setattr("shared.hosting.serverless", lambda: on_vercel)
    assert factory._resolve_backend()[0] == want


async def test_the_factory_falls_back_when_the_database_is_away(monkeypatch):
    monkeypatch.setattr("shared.mongo.collection", lambda *_a, **_k: None)
    assert type(await factory._init_mongo(False)).__name__ == "InProcessEventBus"
    monkeypatch.setattr("shared.mongo.collection", lambda *_a, **_k: AsyncMongoMockClient().db.x)
    made = await factory._init_mongo(True)
    assert isinstance(made, MongoEventBus) and made._handlers[EventTopic.PI_SENT]


# ── a crash at each step ────────────────────────────────────────────────────

def _deal(status, reached=NOW - 3 * HOUR):
    return make(DealRecord, deal_id="D1", status=status, created_at=reached,
                status_history=[make(StatusHistoryEntry, transitioned_at=reached)])


def _order(kind="QC", **over):
    return make(ThirdPartyOrderRecord, order_type=kind, deal_id="D1", created_at=over.pop("created_at", NOW - HOUR), **over)


@pytest.fixture
def world(monkeypatch, bus):
    """The records of one deal; what was moved, run again and published."""
    w = SimpleNamespace(pi=None, po=None, hold=None, orders=[], payouts=[], moved=[], stepped=[], settled=[], paid=[], deal=None, bus=bus)
    monkeypatch.setattr("services.dealmaker.repository.get_repository", lambda: SimpleNamespace(
        get_pi_by_deal=AsyncMock(return_value=w.pi), get_po_by_deal=AsyncMock(return_value=w.po)))
    monkeypatch.setattr("services.escrow_guard.repository.get_repository", lambda: SimpleNamespace(
        get_hold_by_deal=AsyncMock(return_value=w.hold), list_holds=AsyncMock(return_value=[w.hold] if w.hold else []),
        list_payouts=AsyncMock(return_value=w.payouts)))
    monkeypatch.setattr("services.shield_link.repository.get_repository", lambda: SimpleNamespace(list_by_deal=AsyncMock(return_value=w.orders)))

    async def listed(limit, status):
        return [w.deal] if w.deal and w.deal.status == status else []
    monkeypatch.setattr("services.deals.repository.get_repository", lambda: SimpleNamespace(list_active=listed))

    async def move(deal_id, request):
        w.moved.append(S(request.target_status))
    monkeypatch.setattr("services.deals.service.update_status", move)
    monkeypatch.setattr("services.deals.service.get_deal", AsyncMock(return_value=_deal(S.IN_TRANSIT)))

    async def step(deal, status):
        w.stepped.append(status)
    monkeypatch.setattr("shared.orchestration.resume._step", step)

    async def settle(hold, now):
        w.settled.append(hold.escrow_id)
    monkeypatch.setattr("services.escrow_guard.service._settle_if_complete", settle)

    async def paid(payout, ref, events):
        w.paid.append(payout.payout_id)
    monkeypatch.setattr("services.escrow_guard.service._payout_completed", paid)
    monkeypatch.setattr("shared.bus.get_publisher", lambda: w.bus)
    monkeypatch.setattr("shared.orchestration.kill_switch.is_paused", AsyncMock(return_value=False))
    monkeypatch.setattr("shared.leader_lock.once", AsyncMock(return_value=True))
    return w


AGO = NOW - HOUR
CRASHES = {
    "invoice issued": (S.NEGOTIATION_AGREED, {"pi": lambda: make(PiRecord, status="SENT", issued_at=AGO)}, S.PI_SENT),
    "invoice accepted": (S.PI_SENT, {"pi": lambda: make(PiRecord, status="ACCEPTED", accepted_at=AGO)}, S.PI_ACCEPTED),
    "escrow opened": (S.PI_ACCEPTED, {"hold": lambda: make(EscrowHoldRecord, status="PENDING", ext_ref="X", updated_at=AGO)}, S.ESCROW_PENDING),
    "buyer paid": (S.ESCROW_PENDING, {"hold": lambda: make(EscrowHoldRecord, status="FUNDED", funded_at=AGO)}, S.ESCROW_FUNDED),
    "order issued": (S.ESCROW_FUNDED, {"po": lambda: make(PoRecord, status="ISSUED", issued_at=AGO)}, S.PO_ISSUED),
    "inspection booked": (S.PO_ISSUED, {"orders": lambda: [_order(status="BOOKED")]}, S.SUPPLIER_DISPATCH_READY),
    "inspection passed": (S.SUPPLIER_DISPATCH_READY, {"orders": lambda: [_order(status="COMPLETED", qc_result="PASS", qc_completed_at=AGO)]}, S.QC_PASSED),
    "inspection failed": (S.SUPPLIER_DISPATCH_READY, {"orders": lambda: [_order(status="COMPLETED", qc_result="FAIL", qc_completed_at=AGO)]}, S.QC_FAILED),
    "freight booked": (S.QC_PASSED, {"orders": lambda: [_order("FREIGHT", status="BOOKED")]}, S.IN_TRANSIT),
    "cargo arrived": (S.IN_TRANSIT, {"orders": lambda: [_order("FREIGHT", status="IN_PROGRESS", last_milestone="ARRIVED", last_milestone_at=AGO)]}, S.CLEARED),
}


@pytest.mark.parametrize("name", CRASHES)
async def test_stopped_between_the_record_and_the_status(world, name):
    status, records, target = CRASHES[name]
    world.deal = _deal(status)
    for k, v in records.items():
        setattr(world, k, v())
    assert await catch_up.sweep(NOW) == 1
    assert world.moved == [target]
    assert world.stepped == (["IN_TRANSIT"] if target == S.IN_TRANSIT else [])


@pytest.mark.parametrize("status", [s for s, _r, _t in CRASHES.values()])
async def test_stopped_between_the_status_and_its_event(world, status):
    from services.deals.service import _STATUS_TO_EVENT
    world.deal = _deal(status)
    n = await catch_up.sweep(NOW)
    assert not world.moved
    assert world.stepped == ([status.value] if status in _STATUS_TO_EVENT else []) and n == len(world.stepped)


async def test_a_step_that_was_started_is_not_started_again(world):
    world.deal = _deal(S.PI_ACCEPTED)

    async def step(event):
        pass
    world.bus.subscribe(EventTopic.PI_ACCEPTED, step)
    await world.bus.publish(_event(EventTopic.PI_ACCEPTED))
    await _idle(world.bus)
    assert await catch_up.sweep(NOW) == 0 and not world.stepped


async def test_too_fresh_too_old_or_from_an_earlier_round(world):
    world.deal = _deal(S.SUPPLIER_DISPATCH_READY)
    failed = lambda at: [_order(status="COMPLETED", qc_result="FAIL", qc_completed_at=at)]  # noqa: E731
    for at in (NOW - timedelta(minutes=5), NOW - timedelta(days=3), NOW - 5 * HOUR):  # the last: before the re-inspection
        world.orders = failed(at)
        assert await catch_up.sweep(NOW) == 0
    world.orders = [_order(status="COMPLETED", qc_result="PASS", qc_completed_at=AGO, leg_id="L1")]
    assert await catch_up.fact_ahead(world.deal) is None  # several suppliers: one leg does not pass the deal
    world.deal, world.orders = _deal(S.PO_ISSUED), [_order(status="BOOKED", superseded=True)]
    assert await catch_up.fact_ahead(world.deal) is None  # the inspection of the supplier that was replaced
    assert not world.moved


async def test_money_booked_without_telling_the_next_step(world):
    heard = []

    async def hear(event):
        heard.append(event.payload)
    world.bus.subscribe(EventTopic.ESCROW_TRANCHE_RELEASED, hear)
    world.hold = make(EscrowHoldRecord, deal_id="D1", escrow_id="E1", status="FUNDED", tranches=[
        make(TrancheSpec, tranche_id="T1", status="RELEASED", released_at=AGO, amount=300.0, pct=0.3),
        make(TrancheSpec, tranche_id="T2", status="PENDING", pct=0.7)])
    world.payouts = [make(PayoutRecord, deal_id="D1", payout_id="P1", status="COMPLETED", completed_at=AGO)]
    assert await catch_up.sweep(NOW) == 2
    await _idle(world.bus)
    assert heard[0]["tranche_id"] == "T1" and heard[0]["next_pending_tranche"] == "T2" and not heard[0]["all_released"]
    assert world.paid == ["P1"] and world.settled == ["E1"]


async def test_nothing_happens_while_the_platform_is_paused(world, monkeypatch):
    monkeypatch.setattr("shared.orchestration.kill_switch.is_paused", AsyncMock(return_value=True))
    status, records, _t = CRASHES["buyer paid"]
    world.deal, world.hold = _deal(status), records["hold"]()
    assert await catch_up.sweep(NOW) == 0 and not world.moved


async def test_without_the_event_store_only_the_moves_are_made_up_for(world):
    from shared.bus.publisher import InProcessEventBus
    world.bus = InProcessEventBus()
    world.deal = _deal(S.PI_ACCEPTED)
    assert await catch_up.sweep(NOW) == 0 and not world.stepped


async def test_one_broken_deal_does_not_stop_the_sweep(world, monkeypatch):
    world.deal = _deal(S.PI_ACCEPTED)
    monkeypatch.setattr(catch_up, "fact_ahead", AsyncMock(side_effect=RuntimeError("x")))
    assert await catch_up.sweep(NOW) == 0
    monkeypatch.setattr("shared.orchestration.resume._step", AsyncMock(side_effect=ValueError("no agreed price")))
    await catch_up._step_again(world.deal)  # said, not raised


async def test_a_repeated_step_goes_on_after_its_own_move(monkeypatch):
    from shared.orchestration import continuations as c
    monkeypatch.setattr("services.deals.service.get_deal", AsyncMock(return_value=_deal(S.ESCROW_PENDING)))
    assert await c._get_deal_in_status("D1", "PI_ACCEPTED", "x") is None
    mark = durable.replaying.set(True)
    try:
        assert await c._get_deal_in_status("D1", "PI_ACCEPTED", "x") is not None
        assert await c._get_deal_in_status("D1", "ESCROW_FUNDED", "x") is None
    finally:
        durable.replaying.reset(mark)


async def test_a_problem_report_delivered_twice_is_one_exception(monkeypatch):
    from services.exception_resolver import repository, service
    from services.exception_resolver.schemas import ExceptionStatus, RaiseExceptionRequest
    repo = repository.InMemoryExceptionRepository() if hasattr(repository, "InMemoryExceptionRepository") else None
    if repo is None:
        name = next(n for n in dir(repository) if n.startswith("InMemory"))
        repo = getattr(repository, name)()
    monkeypatch.setattr(service, "get_repository", lambda: repo)
    ask = RaiseExceptionRequest(deal_id="D1", source_event="deal.exception", source_service="t", detail="x",
                                context={"category": "CONNECTOR_ERROR"}, event_id="EV1")
    monkeypatch.setattr(service, "run_agent", AsyncMock(side_effect=lambda record, *a, **k: record), raising=False)
    await service.raise_exception(ask)
    rows = await repo.list_by_deal("D1")
    rows[0].status = ExceptionStatus.RESOLVED
    await repo.save(rows[0])
    again = await service.raise_exception(ask)
    assert len(await repo.list_by_deal("D1")) == 1 and again.status == ExceptionStatus.RESOLVED


async def test_the_recovery_loop_of_a_long_running_server(monkeypatch):
    import asyncio

    from shared.orchestration import recovery
    assert recovery.recovery_loop_enabled()
    monkeypatch.setenv("RECOVERY_LOOP_ENABLED", "false")
    assert not recovery.recovery_loop_enabled()
    calls = AsyncMock(side_effect=[RuntimeError("x"), {}])
    monkeypatch.setattr(recovery, "sweep", calls)
    monkeypatch.setattr("shared.leader_lock.acquire", AsyncMock(return_value=True))
    beat = AsyncMock()
    monkeypatch.setattr("shared.heartbeat.beat", beat)
    monkeypatch.setattr(asyncio, "sleep", AsyncMock(side_effect=[None, None, asyncio.CancelledError()]))
    await recovery.run_recovery_loop()
    assert calls.await_count == 2 and beat.await_count == 1
