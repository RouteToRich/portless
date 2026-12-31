"""What only a real database shows: work announced twice, two copies of the app, a driver that answers with a
Future, lists over hundreds of deals, and the scripts that check all of it (catalogue_tests, real_db_checks,
restore_check). Nothing here needs a server; with REAL_MONGO_URI set to a throw-away one on this computer the
repository contract runs on it too (tests/test_repositories_contract.py)."""
from __future__ import annotations

import asyncio
import importlib.util
import json
import socket
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml
from mongomock_motor import AsyncMongoMockClient

from shared import leader_lock, reading
from shared.bus.publisher import InProcessEventBus
from shared.domain.events import DomainEvent, EventTopic

ROOT = Path(__file__).resolve().parent.parent


def _script(name):
    spec = importlib.util.spec_from_file_location(name, ROOT / "scripts" / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


ct, rd, rc = _script("catalogue_tests"), _script("real_db_checks"), _script("restore_check")


# --- the driver ---------------------------------------------------------------------------------

class FutureCollection:
    """Motor answers a call with a Future, not a coroutine."""

    def __init__(self):
        self.updates = []

    def update_one(self, *args, **kwargs):
        self.updates.append(args)
        done = asyncio.get_running_loop().create_future()
        done.set_result(None)
        return done


async def test_costs_are_booked_with_the_real_driver(monkeypatch):
    from shared import cost_meter, deal_costs
    col = FutureCollection()
    for module in (cost_meter, deal_costs):
        monkeypatch.setattr(module, "_collection", lambda *a, **k: col)
    with deal_costs.deal_scope("D1"):
        deal_costs.add(llm_calls=1)
    cost_meter.add(llm_calls=1)
    await asyncio.sleep(0)
    assert [u[0]["_id"] for u in col.updates].count("D1") == 1 and len(col.updates) == 3  # the deal and the day


# --- twice at once ------------------------------------------------------------------------------

async def test_a_step_announced_twice_is_handled_one_after_the_other():
    bus, seen, made = InProcessEventBus(), [], []

    async def book(event):
        already = bool(made)
        await asyncio.sleep(0.01)
        if not already:
            made.append(event.topic)
        seen.append(event.topic)
    bus.subscribe(EventTopic.PO_ISSUED, book)
    await asyncio.gather(*(bus.publish(DomainEvent(topic=EventTopic.PO_ISSUED, deal_id="D1", payload={"n": n})) for n in range(2)))
    for _ in range(50):
        await asyncio.sleep(0.01)
        if len(seen) == 2:
            break
    assert len(seen) == 2 and len(made) == 1


async def test_two_copies_do_it_one_after_the_other(monkeypatch):
    held = {}

    async def acquire(name, life, holder=None):
        return held.setdefault(name, holder) == holder

    async def release(name, holder=None):
        if held.get(name) == holder:
            held.pop(name)
    monkeypatch.setattr(leader_lock, "acquire", acquire)
    monkeypatch.setattr(leader_lock, "release", release)
    inside, most = 0, 0

    async def work():
        nonlocal inside, most
        async with leader_lock.one_at_a_time("order:X"):
            inside += 1
            most = max(most, inside)
            await asyncio.sleep(0.01)
            inside -= 1
    await asyncio.gather(*(work() for _ in range(5)))
    assert most == 1 and held == {}
    held["do:order:X"] = "another copy"
    with pytest.raises(leader_lock.Busy):
        async with leader_lock.one_at_a_time("order:X", wait_seconds=0):
            raise AssertionError("must not get in")
    assert held == {"do:order:X": "another copy"}


# --- lists --------------------------------------------------------------------------------------

async def test_a_question_is_asked_once_per_list():
    asked = []

    @reading.once_per_reading
    async def rows(key):
        asked.append(key)
        await asyncio.sleep(0)
        return [key]
    with reading.one_reading():
        with reading.one_reading():
            answers = await asyncio.gather(rows("a"), rows("a"), rows("b"))
        answers[0].append("mine")
        assert await rows("a") == ["a"]
    assert asked == ["a", "b"]
    await rows("a")
    assert asked == ["a", "b", "a"]  # outside a list nothing is kept


async def test_deals_side_by_side_keep_their_order():
    now = most = 0

    async def double(n):
        nonlocal now, most
        now += 1
        most = max(most, now)
        await asyncio.sleep(0.001 * (10 - n))
        now -= 1
        return n * 2
    assert await reading.side_by_side(double, range(10), width=3) == [n * 2 for n in range(10)] and most == 3


# --- the scripts --------------------------------------------------------------------------------

@pytest.mark.parametrize("uri", ["mongodb+srv://cluster0.example.net", "mongodb://db.example.net:27017",
                                 "mongodb://127.0.0.1:1,db.example.net:1", ""])
def test_only_a_throw_away_server_is_used(uri):
    with pytest.raises(SystemExit):
        ct.assert_local(uri)
    ct.assert_local("mongodb://127.0.0.1:27017")


def _row(tc, status="passed", error=None):
    return {"tc_id": tc, "status": status, "error": error}


@pytest.mark.parametrize("rows, known, code, said", [
    ([_row("A")], set(), 0, "1 passed"),
    ([_row("A"), _row("B", "failed", "why")], set(), 1, "FAILED B[0]: why"),
    ([_row("A"), _row("B", "failed")], {"B"}, 0, "known defect B"),
    ([_row("A"), _row("B")], {"B"}, 1, "FIXED B"),
    ([_row("A"), _row("B", "not_automated"), _row("C", "not_automated")], set(), 1, "no step for B"),
    ([], set(), 1, "nothing was tested")], ids=["good", "failed", "known", "fixed", "gaps", "nothing"])
def test_catalogue_verdict(rows, known, code, said):
    got, lines = ct.verdict(rows, known, most=1)
    assert got == code and said in "\n".join(lines)


def test_catalogue_plan_and_a_dead_worker(monkeypatch, tmp_path):
    phases, known = ct.plan("")
    assert phases[0] == "e2e" and len(phases) > 5 and len(known) <= 3
    monkeypatch.setattr(ct.subprocess, "run", lambda *a, **k: SimpleNamespace(stdout="", stderr="crashed"))
    assert ct.run_phase("risk", "", {}, tmp_path)[0]["error"].endswith("crashed")


async def test_a_case_leaves_no_export_policy_behind(monkeypatch):
    from services.automation import engine, seed, steps  # noqa: F401 - steps registers the reset
    from shared.orchestration import compliance
    monkeypatch.setenv("MONGO_URI", "")

    async def confirms(ctx):
        await seed.confirm_hs()
    monkeypatch.setattr(engine, "find_step", lambda text: (confirms, ()))
    case = SimpleNamespace(tc_id="T", steps=[engine.Step("Given", "rice may be exported")])
    for _ in range(2):  # the second case can confirm it again
        out = await engine.run_iteration(case, {}, None, set(), [], [])
        assert out["status"] == "passed" and not compliance._mem_policy and seed._hs_confirmed is False


def test_one_failed_check_does_not_hide_the_next():
    said = []

    def wrong():
        raise AssertionError("booked twice")
    assert rd.run_all([("a", wrong), ("b", lambda: "fine")], said.append) == 1
    assert "FAILED  a" in said[0] and "booked twice" in said[0] and said[1].startswith("ok      b: fine")


def test_deals_are_multiplied_under_new_names():
    import mongomock
    db = mongomock.MongoClient()["t"]
    db["deals"].insert_one({"deal_id": "D-1", "note": ["about D-1"]})
    db["hitl_approvals"].insert_one({"deal_id": "D-1", "approval_id": "A", "payload": {"deal_id": "D-1"}})
    db["audit_log"].insert_one({"deal_id": "D-1"})
    rd.multiply(db, {"D": "D-1"}, 3)
    assert db["deals"].count_documents({}) == 4 and db["audit_log"].count_documents({}) == 1
    assert db["deals"].find_one({"deal_id": "D-1-2"})["note"] == ["about D-1-2"]
    assert len({a["approval_id"] for a in db["hitl_approvals"].find()}) == 4


def test_the_line_to_the_database_can_be_cut():
    server = socket.create_server(("127.0.0.1", 0))

    def answer(near):
        try:
            while data := near.recv(64):
                near.sendall(data)
        except OSError:
            pass

    def echo():
        while True:
            try:
                near, _ = server.accept()
            except OSError:
                return
            threading.Thread(target=answer, args=(near,), daemon=True).start()
    threading.Thread(target=echo, daemon=True).start()
    line = rd.Line(f"mongodb://127.0.0.1:{server.getsockname()[1]}")
    port = int(line.uri.split(":")[2].split("/")[0])

    def says():
        with socket.create_connection(("127.0.0.1", port), timeout=5) as s:
            s.sendall(b"hi")
            return s.recv(64)
    try:
        assert says() == b"hi"
        line.cut()
        with pytest.raises((OSError, AssertionError)):
            assert says() == b"hi"
        line.mend()
        assert says() == b"hi"
    finally:
        server.close()


def _entries(n):
    rows, prev = [], rc.GENESIS
    for seq in range(1, n + 1):
        row = {"seq": seq, "at": "t", "action": "a", "actor": "x", "subject": "s", "detail": {}, "prev_hash": prev}
        row["hash"] = prev = rc._digest(prev, row)
        rows.append(row)
    return rows


async def test_restore_check_agrees_with_the_audit_log(monkeypatch):
    rows = _entries(4)
    assert rc.audit_break(rows) is None and rc.audit_break(rows[1:]) == 2
    rows[2]["detail"] = {"usd": 1}
    assert rc.audit_break(rows) == 3
    from shared import audit_log
    col = AsyncMongoMockClient()["t"]["audit_log"]
    monkeypatch.setattr(audit_log, "_collection", lambda *a, **k: col)
    for n in range(3):
        await audit_log.record("test.action", actor="staff", subject=f"D{n}", detail={"n": n})
    real = [r async for r in col.find({}).sort("seq", 1)]
    assert len(real) == 3 and rc.audit_break(real) is None


def test_restore_check_says_what_is_missing():
    good = {"counts": {"deals": 2, "payouts": 1}, "money": {"paid_in": 9.0, "released": 9.0, "to_suppliers": 8.0}, "audit_break": None}
    assert rc.judge(good) == [] and rc.judge(good, good) == []
    bad = {"counts": {"deals": 0}, "money": {"paid_in": 9.0, "released": 1.0, "to_suppliers": 8.0}, "audit_break": 7}
    said = " | ".join(rc.judge(bad, good))
    assert all(w in said for w in ("no deal", "entry 7", "more than escrow released", "deals: 0 of 2", "payouts: 0 of 1"))


def test_restore_picture_and_address(monkeypatch):
    import mongomock
    db = mongomock.MongoClient()["t"]
    db["deals"].insert_one({"deal_id": "D"})
    db["escrow_holds"].insert_one({"funded_amount": 10, "released_total": 5})
    db["payouts"].insert_many([{"status": "COMPLETED", "amount": 3}, {"status": "FAILED", "amount": 9}])
    seen = rc.picture(db)
    assert seen["money"] == {"paid_in": 10.0, "released": 5.0, "to_suppliers": 3.0} and rc.judge(json.loads(json.dumps(seen))) == []
    monkeypatch.setenv("COPY_URI", "mongodb://x")
    assert rc._address("env:COPY_URI") == "mongodb://x" == rc._address("mongodb://x")


def test_every_change_runs_them_on_a_throw_away_database():
    ci = yaml.safe_load((ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8"))
    job = ci["jobs"]["real-database"]
    commands = "\n".join(s.get("run", "") for s in job["steps"])
    assert "scripts/catalogue_tests.py" in commands and "scripts/real_db_checks.py" in commands
    assert "test_repositories_contract.py" in commands and "secrets." not in json.dumps(job)
    assert all("mongo:" in s["image"] for s in job["services"].values())
