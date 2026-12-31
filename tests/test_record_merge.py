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


# ---------------------------------------------------------------------------
# Every other record two jobs can save at once (C38)
# ---------------------------------------------------------------------------

def _stores():
    from agents.negotiation_agent import email_history as eh
    from agents.negotiation_agent import repository as nr
    from agents.negotiation_agent.schemas import NegotiationSession
    from services.dealmaker import repository as dm
    from services.dealmaker.schemas import PiRecord, PoRecord
    from services.docugen import repository as dg
    from services.docugen.schemas import DocumentRecord
    from services.email_processor import repository as ep
    from services.email_processor.schemas import InboundEmailRecord
    from services.exception_resolver import repository as er
    from services.exception_resolver.schemas import ExceptionRecord
    from services.hitl_approval import repository as ha
    from services.hitl_approval.schemas import ApprovalRecord
    from services.shield_link import repository as sl
    from services.shield_link.schemas import ThirdPartyOrderRecord
    from services.sourcing import repository as sr
    from services.sourcing.schemas import QuoteRecord, RfqRecord

    def bare(cls, **cols):
        repo = cls.__new__(cls)
        repo.__dict__.update(cols)
        return repo

    def pair(mem, mongo):
        return {"memory": mem, "mongo": mongo}

    col = lambda n="c": AsyncMongoMockClient()["t"][n]  # noqa: E731
    # name → stores, save, get, model, id, first (field, value), second (field, value), start values
    return {
        "payout": (pair(InMemoryEscrowGuardRepository, lambda: MongoEscrowGuardRepository(col(), col("p"))), "save_payout",
                   "get_payout", PayoutRecord, "payout_id", ("status", "COMPLETED"), ("description", "x"), {"status": "PROCESSING"}),
        "order": (pair(sl.InMemoryShieldLinkRepository, lambda: sl.MongoShieldLinkRepository(col())), "save", "get",
                  ThirdPartyOrderRecord, "tpo_id", ("status", "COMPLETED"), ("ext_ref", "R2"), {"status": "BOOKED"}),
        "approval": (pair(ha.InMemoryHitlApprovalRepository, lambda: ha.MongoHitlApprovalRepository(col())), "save", "get",
                     ApprovalRecord, "approval_id", ("status", "APPROVED"), ("summary", "x"), {"status": "PENDING"}),
        "exception": (pair(er.InMemoryExceptionRepository, lambda: er.MongoExceptionRepository(col())), "save", "get",
                      ExceptionRecord, "exception_id", ("status", "RESOLVED"), ("raw_detail", "x"), {"status": "OPEN"}),
        "pi": (pair(dm.InMemoryDealMakerRepository, lambda: dm.MongoDealMakerRepository(col(), col("p"))), "save_pi", "get_pi",
               PiRecord, "pi_id", ("status", "ACCEPTED"), ("content_hash", "x"), {"status": "SENT"}),
        "po": (pair(dm.InMemoryDealMakerRepository, lambda: dm.MongoDealMakerRepository(col(), col("p"))), "save_po", "get_po",
               PoRecord, "po_id", ("status", "CANCELLED"), ("content_hash", "x"), {"status": "ISSUED"}),
        "rfq": (pair(sr.InMemorySourcingRepository, lambda: sr.MongoSourcingRepository(col(), col("q"))), "save_rfq", "get_rfq",
                RfqRecord, "rfq_id", ("status", "COMPLETE"), ("supplier_ids", ["s9"]), {"status": "PENDING", "supplier_ids": []}),
        "quote": (pair(sr.InMemorySourcingRepository, lambda: sr.MongoSourcingRepository(col(), col("q"))), "save_quote",
                  "get_quote", QuoteRecord, "quote_id", ("supplier_id", "s1"), ("rfq_id", "r2"), {}),
        "document": (pair(dg.InMemoryDocuGenRepository, lambda: dg.MongoDocuGenRepository(col())), "save", "get",
                     DocumentRecord, "doc_id", ("status", "RENDERED"), ("content_hash", "x"), {"status": "PENDING"}),
        "mail_in": (pair(ep.InMemoryEmailProcessorRepository, lambda: bare(ep.MongoEmailProcessorRepository, _col=col())), "save",
                    "get", InboundEmailRecord, "inbound_id", ("negotiation_id", "n1"), ("deal_id", "d2"), {}),
        "mail_out": (pair(eh.InMemoryEmailHistoryRepository, lambda: bare(eh.MongoEmailHistoryRepository, _col=col())), "save",
                     "get", eh.EmailHistoryRecord, "email_id", ("status", eh.EmailStatus.SENT), ("delivery_note", "x"),
                     {"status": eh.EmailStatus.DRAFT}),
        "negotiation": (pair(nr.InMemoryNegotiationRepository, lambda: bare(nr.MongoNegotiationRepository, _sessions=col())),
                        "save_session", "get_session", NegotiationSession, "negotiation_id", ("status", "AGREED"),
                        ("round_no", 7), {"status": "ROUND"}),
    }


@pytest.mark.parametrize("kind", ["memory", "mongo"])
@pytest.mark.parametrize("name", sorted(_stores()))
async def test_two_jobs_saving_one_record_keep_both_changes(name, kind):
    stores, save, get, model, key, first, second, start = _stores()[name]
    repo = stores[kind]()
    save, get = getattr(repo, save), getattr(repo, get)
    await save(make(model, **{key: "X-1", **start}))
    a, b, c = await get("X-1"), await get("X-1"), await get("X-1")
    await save(a.model_copy(update=dict([first])))
    await save(b.model_copy(update=dict([second])))
    now = await get("X-1")
    assert getattr(now, first[0]) == first[1] and getattr(now, second[0]) == second[1]
    if first[0] in model.FINAL:  # finished meanwhile: a third old copy cannot move it on or back
        other = {"payout": "FAILED", "order": "FAILED", "approval": "REJECTED", "exception": "ESCALATED", "pi": "SUPERSEDED",
                 "po": "CONFIRMED", "negotiation": "HITL_PENDING"}.get(name) or type(first[1])("failed")
        other = type(start["status"])(other)
        await save(c.model_copy(update={"status": other}))
        assert (await get("X-1")).status == first[1]
        fresh = await get("X-1")  # who has seen it finished may
        await save(fresh.model_copy(update={"status": other}))
        assert (await get("X-1")).status == other


@pytest.fixture(params=["memory", "mongo"])
def shared_store(request, monkeypatch):
    """The two records kept by modules of shared/orchestration."""
    from shared.orchestration import compliance, supplier_commitment
    compliance.reset_for_tests()
    supplier_commitment.reset_for_tests()
    db = AsyncMongoMockClient()["t"]
    monkeypatch.setattr(compliance, "_collection", lambda n: db[n] if request.param == "mongo" else None)
    monkeypatch.setattr(supplier_commitment, "_mongo", lambda: db["sc"] if request.param == "mongo" else None)
    yield
    compliance.reset_for_tests()
    supplier_commitment.reset_for_tests()


async def test_two_compliance_checks_keep_both_holds(shared_store):
    """Also for the very first record of a deal: a lost hold would let money go."""
    from shared.orchestration import compliance as cp
    a, b = await cp.get_record("D"), await cp.get_record("D")
    a.holds = ["payer_unknown"]
    a.payer = cp.CheckResult(stage="escrow_funded", status="review", findings=[])
    b.holds = ["shipment_hs_mismatch"]
    await cp.save_record(a)
    saved = await cp.save_record(b)
    assert sorted(saved.holds) == ["payer_unknown", "shipment_hs_mismatch"] and saved.payer.status == "review"
    old, new = await cp.get_record("D"), await cp.get_record("D")
    new.holds = ["shipment_hs_mismatch"]  # the payer was accepted
    await cp.save_record(new)
    old.bl_seal_numbers = ["S1"]
    now = await cp.save_record(old)
    assert now.holds == ["shipment_hs_mismatch"] and now.bl_seal_numbers == ["S1"]


async def test_supplier_answer_and_po_answer_are_both_kept(shared_store):
    from shared.orchestration import supplier_commitment as sc
    first = sc.Commitment(deal_id="D", agreed_price=1, quantity_mt=1, attempts=[
        sc.Attempt(supplier_id="S1", price_usd_per_mt=1, requested_at=NOW)])
    await sc._store(first)
    a = await sc.get("D")
    b = a.model_copy(deep=True)
    a.attempts[0].outcome = "declined"
    a.attempts.append(sc.Attempt(supplier_id="S2", price_usd_per_mt=2, requested_at=NOW))
    b.attempts[0].note = "called"
    b.po_ack = "acknowledged"
    await sc._store(a)
    await sc._store(b)
    now = await sc.get("D")
    assert [(x.supplier_id, x.outcome, x.note) for x in now.attempts] == [("S1", "declined", "called"), ("S2", "requested", None)]
    assert now.po_ack == "acknowledged"


def test_merge_keeps_what_each_side_added_and_removed():
    from shared.record_merge import merge
    assert merge(["a", "b"], ["b", "c"], ["a", "b", "d"]) == ["b", "d", "c"]
    assert merge({"a": 1, "b": 1}, {"a": 2, "b": 1}, {"a": 1, "c": 3}) == {"a": 2, "c": 3}
    assert merge({"a": 1, "b": 1}, {"b": 1}, {"a": 1, "b": 5}) == {"b": 5}
    assert merge(None, {"x": 1}, {"y": 2}) == {"y": 2, "x": 1}
    assert merge(1, 2, 3) == 2 and merge(1, 1, 3) == 3
    two = [{"code": "x", "n": 1}], [{"code": "y", "n": 2}], [{"code": "x", "n": 9}]
    assert merge(*two) == [{"code": "x", "n": 9}, {"code": "y", "n": 2}]  # another row, not one row changed twice


async def test_a_list_saved_in_between_is_merged_again_then_given_up(monkeypatch):
    from shared import record_merge as rm
    from shared.orchestration.supplier_commitment import Commitment
    col = AsyncMongoMockClient()["t"]["c"]
    await rm.save_document(col, "deal_id", Commitment(deal_id="D", agreed_price=1, quantity_mt=1))
    rec, real, left = rm.load(Commitment, await col.find_one({"deal_id": "D"})), rm._own_changes, [1]
    raw = next(v for k, v in vars(col).items() if k.endswith("__collection"))

    def raced(*a):
        if left[0]:
            left[0] -= 1
            raw.update_one({"deal_id": "D"}, {"$push": {"skipped": {"n": left[0]}}})
        return real(*a)

    monkeypatch.setattr(rm, "_own_changes", raced)
    await rm.save_document(col, "deal_id", rec.model_copy(update={"skipped": [{"mine": 1}]}))
    assert (await col.find_one({"deal_id": "D"}))["skipped"] == [{"n": 0}, {"mine": 1}]
    left[0] = 99
    with pytest.raises(rm.SaveConflict):
        await rm.save_document(col, "deal_id", rec.model_copy(update={"skipped": [{"mine": 2}]}))


async def test_a_record_deleted_meanwhile_is_written_whole():
    from shared import record_merge as rm
    from shared.orchestration.supplier_commitment import Commitment
    col = AsyncMongoMockClient()["t"]["c"]
    rec = rm.remember(Commitment(deal_id="D", agreed_price=1, quantity_mt=1))
    for change in ({"market": "AE"}, {"skipped": [{"a": 1}]}):
        await col.delete_many({})
        await rm.save_document(col, "deal_id", rec.model_copy(update=change))
        assert (await col.find_one({"deal_id": "D"}))["agreed_price"] == 1
