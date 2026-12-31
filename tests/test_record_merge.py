"""A save never undoes what somebody else saved in the meantime (escrow stages, deals)."""
from __future__ import annotations

import asyncio
from datetime import datetime, timezone

import pytest
from mongomock_motor import AsyncMongoMockClient

from services.deals.repository import InMemoryFallbackRepository, MongoDealRepository
from services.deals.schemas import DealRecord
from services.escrow_guard import repository as escrow_repository
from services.escrow_guard import service as eg
from services.escrow_guard.repository import (
    EscrowSaveConflict, InMemoryEscrowGuardRepository, MongoEscrowGuardRepository,
)
from services.escrow_guard.schemas import EscrowHoldRecord, PayoutRecord, TrancheSpec
from shared.domain.enums import DealStatus
from tests.factories import make

NOW = datetime(2026, 12, 31, tzinfo=timezone.utc)


def _hold(**kw) -> EscrowHoldRecord:
    stages = [("T1", "PO_ISSUED", 0.3, "RELEASED"), ("T2", "QC_PASSED", 0.4, "PENDING"), ("T3", "CLEARED", 0.2, "PENDING"),
              ("T4", "ACCEPTED", 0.1, "PENDING")]
    base = dict(escrow_id="ESC-1", deal_id="DEAL-1", provider="tazapay", amount=1000.0, currency="USD", status="FUNDED",
                funded_amount=1000.0, created_at=NOW, updated_at=NOW, released_total=300.0, fee_pct=1.0, fees_total=3.0,
                tranches=[TrancheSpec(tranche_id=i, trigger=t, pct=p, amount=1000 * p, status=s) for i, t, p, s in stages])
    return EscrowHoldRecord(**{**base, **kw})


def _release(hold: EscrowHoldRecord, tid: str) -> EscrowHoldRecord:
    t = next(x for x in hold.tranches if x.tranche_id == tid)
    return hold.model_copy(update={
        "tranches": [x.model_copy(update={"status": "RELEASED", "released_at": NOW}) if x is t else x for x in hold.tranches],
        "released_total": hold.released_total + t.amount, "fees_total": round(hold.fees_total + t.amount / 100, 2)})


@pytest.fixture(params=["memory", "mongo"])
def holds(request):
    if request.param == "memory":
        return InMemoryEscrowGuardRepository()
    db = AsyncMongoMockClient()["t"]
    return MongoEscrowGuardRepository(db["holds"], db["payouts"])


def _state(hold):
    return {t.tranche_id: t.status for t in hold.tranches}, hold.released_total, hold.fees_total


async def test_an_old_copy_cannot_take_back_a_released_stage(holds):
    await holds.save_hold(_hold())
    old = await holds.get_hold("ESC-1")
    await holds.save_hold(_release(await holds.get_hold("ESC-1"), "T2"))
    await holds.save_hold(old.model_copy(update={"reconciliation_flagged": True}))
    now = await holds.get_hold("ESC-1")
    assert _state(now) == ({"T1": "RELEASED", "T2": "RELEASED", "T3": "PENDING", "T4": "PENDING"}, 700.0, 7.0)
    assert now.reconciliation_flagged is True


async def test_the_same_payout_read_twice_is_counted_once(holds):
    await holds.save_hold(_hold())
    a, b = await holds.get_hold("ESC-1"), await holds.get_hold("ESC-1")
    await holds.save_hold(_release(a, "T2"))
    await holds.save_hold(_release(b, "T2"))
    assert _state(await holds.get_hold("ESC-1"))[1:] == (700.0, 7.0)


async def test_two_different_changes_are_both_kept(holds):
    await holds.save_hold(_hold(provider_payload={"a": 1}, processed_events=["e0"]))
    a, b = await holds.get_hold("ESC-1"), await holds.get_hold("ESC-1")
    await holds.save_hold(_release(a, "T2").model_copy(update={"processed_events": ["e0", "e1"], "provider_payload": {"a": 1, "x": 1}}))
    await holds.save_hold(_release(b, "T3").model_copy(update={"processed_events": ["e0", "e2"], "provider_payload": {"a": 2}}))
    now = await holds.get_hold("ESC-1")
    assert _state(now) == ({"T1": "RELEASED", "T2": "RELEASED", "T3": "RELEASED", "T4": "PENDING"}, 900.0, 9.0)
    assert now.processed_events == ["e0", "e1", "e2"] and now.provider_payload == {"a": 2, "x": 1}


async def test_an_old_copy_keeps_a_claim_and_a_second_save_of_one_copy_works(holds):
    await holds.save_hold(_hold())
    old = await holds.get_hold("ESC-1")
    assert await holds.claim_tranche("ESC-1", "T2", "tok")
    first = old.model_copy(update={"disputed": True})
    await holds.save_hold(first)
    await holds.save_hold(first.model_copy(update={"disputed": False}))
    now = await holds.get_hold("ESC-1")
    assert next(t for t in now.tranches if t.tranche_id == "T2").claim == "tok" and now.disputed is False


async def test_a_new_stage_plan_replaces_the_old_one(holds):
    await holds.save_hold(_hold())
    h = await holds.get_hold("ESC-1")
    await holds.save_hold(h.model_copy(update={"tranches": h.tranches[:1]}))
    assert len((await holds.get_hold("ESC-1")).tranches) == 1


async def test_a_save_that_loses_the_race_reads_again_and_gives_up_in_the_end(monkeypatch):
    db = AsyncMongoMockClient()["t"]
    repo = MongoEscrowGuardRepository(db["holds"], db["payouts"])
    await repo.save_hold(_hold())
    h, real = await repo.get_hold("ESC-1"), escrow_repository.merge_hold
    left = [2]
    raw = next(v for k, v in vars(db["holds"]).items() if k.endswith("__collection"))  # mongomock itself, without await

    def raced(hold, current):  # somebody else writes between the read and the write
        if left[0]:
            left[0] -= 1
            raw.update_one({"escrow_id": "ESC-1"}, {"$inc": {"rev": 1}, "$set": {"checkout_url": "new"}})
        return real(hold, current)

    monkeypatch.setattr(escrow_repository, "merge_hold", raced)
    await repo.save_hold(h.model_copy(update={"disputed": True}))
    now = await repo.get_hold("ESC-1")
    assert now.disputed and now.checkout_url == "new"
    left[0] = 99
    with pytest.raises(EscrowSaveConflict):
        await repo.save_hold(now.model_copy(update={"disputed": False}))
    assert (await repo.get_hold("ESC-1")).disputed is True


async def test_the_sweep_does_not_report_a_breach_from_an_old_copy(monkeypatch, holds):
    """The live case: the sweep read the escrow, two stages were released and the supplier was paid."""
    await holds.save_hold(_hold())
    stale = await holds.get_hold("ESC-1")
    stale = stale.model_copy()
    await holds.save_hold(_release(await holds.get_hold("ESC-1"), "T2"))
    await holds.save_payout(make(PayoutRecord, payout_id="P1", deal_id="DEAL-1", amount=650.0, currency="USD", status="COMPLETED"))
    events = []

    async def emit(*a, **k):
        events.append(a)

    async def old_list():
        return [stale]

    monkeypatch.setattr(holds, "list_holds", old_list)
    monkeypatch.setattr(eg, "get_repository", lambda: holds)
    monkeypatch.setattr(eg, "_emit", emit)
    assert await eg.check_reconciliation() == 0 and not events
    now = await holds.get_hold("ESC-1")
    assert now.released_total == 700.0 and not now.reconciliation_flagged


@pytest.mark.parametrize("kind", ["memory", "mongo"])
async def test_an_old_deal_copy_cannot_move_the_deal_back(kind):
    repo = InMemoryFallbackRepository() if kind == "memory" else MongoDealRepository(AsyncMongoMockClient()["t"]["deals"])
    await repo.save(make(DealRecord, deal_id="DEAL-1", status=DealStatus.QC_PASSED, created_at=NOW, updated_at=NOW))
    old, new = await repo.get("DEAL-1"), await repo.get("DEAL-1")
    await repo.save(new.model_copy(update={"status": DealStatus.IN_TRANSIT}))
    await asyncio.sleep(0)
    await repo.save(old.model_copy(update={"operator_id": "someone"}))
    now = await repo.get("DEAL-1")
    assert (now.status, now.operator_id) == (DealStatus.IN_TRANSIT, "someone")
    await repo.save(now)  # nothing changed: nothing written
    assert await repo.set_fields("DEAL-1", {"operator_id": "x"}) and (await repo.get("DEAL-1")).operator_id == "x"
