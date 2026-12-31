"""Escrow-Guard persistence layer.

Protocol + InMemoryFallback + MongoRepository following the project pattern.

Two collections:
  - escrow_holds   — one document per deal (PENDING → FUNDED → RELEASED)
  - payouts        — one document per payout disbursement
"""
from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone
from typing import Any, Protocol, runtime_checkable

from shared.record_merge import SAVE_TRIES, SaveConflict, changes, load, merge, merged, remember, save_document

from .config import settings
from .schemas import EscrowHoldRecord, PayoutRecord

logger = logging.getLogger(__name__)

_repository: "EscrowGuardRepository | None" = None
_motor_client = None

CLAIM_LIFE = timedelta(minutes=15)
"""A release takes seconds; an older claim is from one the host cut off."""


class EscrowSaveConflict(SaveConflict):
    """The escrow kept changing while it was saved; nothing was written."""


def merge_hold(hold: EscrowHoldRecord, current: dict[str, Any]) -> dict[str, Any]:
    """What to store: ``current`` (the escrow as it stands) with only this caller's changes on top.

    A stage somebody else booked as released stays released, and its amount and fee are counted once
    when two readers of the provider book the same payout."""
    diff = changes(hold)
    if diff is None:
        return hold.model_dump(mode="json")
    base = hold._as_read or {}
    out = dict(current)
    booked_already = False
    if "tranches" in diff:
        mine = diff.pop("tranches")
        before = {t["tranche_id"]: t for t in base.get("tranches") or []}
        stored = {t["tranche_id"]: t for t in current.get("tranches") or []}
        if [t["tranche_id"] for t in mine] == list(stored):
            merged = []
            for t in mine:
                was, now = before.get(t["tranche_id"], {}), stored[t["tranche_id"]]
                own = {k: v for k, v in t.items() if k not in was or v != was[k]}
                if own and now.get("status") == "RELEASED" and was.get("status") != "RELEASED":
                    booked_already = booked_already or own.get("status") == "RELEASED"
                    own = {}
                merged.append({**now, **own})
            out["tranches"] = merged
        else:
            out["tranches"] = mine
    for k in ("released_total", "fees_total", "refunded_total"):
        if k in diff:
            new = diff.pop(k)
            if k == "refunded_total" or not booked_already:
                out[k] = round(float(current.get(k) or 0) + float(new or 0) - float(base.get(k) or 0), 2)
    if "money_back" in diff:  # each part by its id: two of them can change at the same time
        out["money_back"] = merge(base.get("money_back") or [], diff.pop("money_back"), current.get("money_back") or [])
    if "processed_events" in diff:
        have = list(current.get("processed_events") or [])
        out["processed_events"] = have + [e for e in diff.pop("processed_events") if e not in have]
    if "provider_payload" in diff:
        was = base.get("provider_payload") or {}
        out["provider_payload"] = {**(current.get("provider_payload") or {}),
                                   **{k: v for k, v in diff.pop("provider_payload").items() if k not in was or v != was[k]}}
    out.update(diff)
    return out


@runtime_checkable
class EscrowGuardRepository(Protocol):
    # Escrow holds
    async def save_hold(self, hold: EscrowHoldRecord) -> None: ...
    async def get_hold(self, escrow_id: str) -> EscrowHoldRecord | None: ...
    async def get_hold_by_deal(self, deal_id: str) -> EscrowHoldRecord | None: ...
    async def get_hold_by_ext_ref(self, ext_ref: str) -> EscrowHoldRecord | None: ...
    async def get_hold_by_idempotency_key(self, key: str) -> EscrowHoldRecord | None: ...
    async def list_holds(self) -> list[EscrowHoldRecord]: ...
    async def claim_tranche(self, escrow_id: str, tranche_id: str, token: str) -> bool: ...
    async def release_claim(self, escrow_id: str, tranche_id: str, token: str) -> None: ...
    async def claim_money(self, escrow_id: str, token: str) -> bool: ...
    async def release_money_claim(self, escrow_id: str, token: str) -> None: ...

    # Payouts
    async def save_payout(self, payout: PayoutRecord) -> None: ...
    async def get_payout(self, payout_id: str) -> PayoutRecord | None: ...
    async def get_payout_by_idempotency_key(self, key: str) -> PayoutRecord | None: ...
    async def get_payout_by_ext_ref(self, ext_ref: str) -> PayoutRecord | None: ...
    async def list_payouts_by_deal(self, deal_id: str) -> list[PayoutRecord]: ...
    async def list_payouts(self) -> list[PayoutRecord]: ...


class InMemoryEscrowGuardRepository:
    def __init__(self) -> None:
        self._holds: dict[str, EscrowHoldRecord] = {}
        self._payouts: dict[str, PayoutRecord] = {}

    # -- holds ----------------------------------------------------------------
    async def save_hold(self, hold: EscrowHoldRecord) -> None:
        current = self._holds.get(hold.escrow_id)
        stored = hold
        if current is not None and current is not hold:
            stored = EscrowHoldRecord(**merge_hold(hold, current.model_dump(mode="json")))
        self._holds[hold.escrow_id] = remember(stored)
        remember(hold)

    async def get_hold(self, escrow_id: str) -> EscrowHoldRecord | None:
        return self._holds.get(escrow_id)

    async def get_hold_by_deal(self, deal_id: str) -> EscrowHoldRecord | None:
        holds = (h for h in self._holds.values() if h.deal_id == deal_id)
        return max(holds, key=lambda h: h.created_at, default=None)

    async def get_hold_by_ext_ref(self, ext_ref: str) -> EscrowHoldRecord | None:
        for h in self._holds.values():
            if h.ext_ref == ext_ref:
                return h
        return None

    async def get_hold_by_idempotency_key(self, key: str) -> EscrowHoldRecord | None:
        for h in self._holds.values():
            if h.idempotency_key == key:
                return h
        return None

    async def list_holds(self) -> list[EscrowHoldRecord]:
        return list(self._holds.values())

    async def claim_tranche(self, escrow_id: str, tranche_id: str, token: str) -> bool:
        """Atomic in one event loop: no await between the check and the write."""
        hold = self._holds.get(escrow_id)
        if hold is None:
            return False
        for i, t in enumerate(hold.tranches):
            if t.tranche_id == tranche_id:
                now = datetime.now(timezone.utc)
                if t.status != "PENDING" or (t.claim and not (t.claim_at and now - t.claim_at > CLAIM_LIFE)):
                    return False
                tranches = list(hold.tranches)
                tranches[i] = t.model_copy(update={"claim": token, "claim_at": now})
                self._holds[escrow_id] = remember(hold.model_copy(update={"tranches": tranches}))
                return True
        return False

    async def release_claim(self, escrow_id: str, tranche_id: str, token: str) -> None:
        hold = self._holds.get(escrow_id)
        if hold is None:
            return
        tranches = [t.model_copy(update={"claim": None}) if t.tranche_id == tranche_id and t.claim == token else t
                    for t in hold.tranches]
        self._holds[escrow_id] = remember(hold.model_copy(update={"tranches": tranches}))

    async def claim_money(self, escrow_id: str, token: str) -> bool:
        hold = self._holds.get(escrow_id)
        now = datetime.now(timezone.utc)
        if hold is None or (hold.money_claim and hold.money_claim_at and now - hold.money_claim_at <= CLAIM_LIFE):
            return False
        self._holds[escrow_id] = remember(hold.model_copy(update={"money_claim": token, "money_claim_at": now}))
        return True

    async def release_money_claim(self, escrow_id: str, token: str) -> None:
        hold = self._holds.get(escrow_id)
        if hold is not None and hold.money_claim == token:
            self._holds[escrow_id] = remember(hold.model_copy(update={"money_claim": None, "money_claim_at": None}))

    # -- payouts --------------------------------------------------------------
    async def save_payout(self, payout: PayoutRecord) -> None:
        self._payouts[payout.payout_id] = remember(merged(payout, self._payouts.get(payout.payout_id)))
        remember(payout)

    async def get_payout(self, payout_id: str) -> PayoutRecord | None:
        return self._payouts.get(payout_id)

    async def get_payout_by_idempotency_key(self, key: str) -> PayoutRecord | None:
        for p in self._payouts.values():
            if p.idempotency_key == key:
                return p
        return None

    async def get_payout_by_ext_ref(self, ext_ref: str) -> PayoutRecord | None:
        for p in self._payouts.values():
            if p.ext_ref == ext_ref:
                return p
        return None

    async def list_payouts_by_deal(self, deal_id: str) -> list[PayoutRecord]:
        return [p for p in self._payouts.values() if p.deal_id == deal_id]

    async def list_payouts(self) -> list[PayoutRecord]:
        return list(self._payouts.values())


class MongoEscrowGuardRepository:
    def __init__(self, holds_col, payouts_col) -> None:
        self._holds = holds_col
        self._payouts = payouts_col

    # -- holds ----------------------------------------------------------------
    async def save_hold(self, hold: EscrowHoldRecord) -> None:
        for _ in range(SAVE_TRIES):
            current = await self._holds.find_one({"escrow_id": hold.escrow_id})
            if current is None:
                doc = {**hold.model_dump(mode="json"), "rev": 1}
                await self._holds.replace_one({"escrow_id": hold.escrow_id}, doc, upsert=True)
                break
            _id, rev = current.pop("_id", None), current.pop("rev", None)
            doc = {**merge_hold(hold, current), "rev": (rev or 0) + 1}
            res = await self._holds.replace_one({"_id": _id, "rev": rev}, doc)  # somebody saved in between: again
            if res.matched_count:
                break
        else:
            raise EscrowSaveConflict(f"escrow {hold.escrow_id} kept changing while it was saved")
        remember(hold)

    async def get_hold(self, escrow_id: str) -> EscrowHoldRecord | None:
        doc = await self._holds.find_one({"escrow_id": escrow_id})
        if not doc:
            return None
        doc.pop("_id", None)
        return load(EscrowHoldRecord, doc)

    async def get_hold_by_deal(self, deal_id: str) -> EscrowHoldRecord | None:
        doc = await self._holds.find_one({"deal_id": deal_id}, sort=[("created_at", -1)])
        if not doc:
            return None
        doc.pop("_id", None)
        return load(EscrowHoldRecord, doc)

    async def get_hold_by_ext_ref(self, ext_ref: str) -> EscrowHoldRecord | None:
        doc = await self._holds.find_one({"ext_ref": ext_ref})
        if not doc:
            return None
        doc.pop("_id", None)
        return load(EscrowHoldRecord, doc)

    async def get_hold_by_idempotency_key(self, key: str) -> EscrowHoldRecord | None:
        doc = await self._holds.find_one({"idempotency_key": key})
        if not doc:
            return None
        doc.pop("_id", None)
        return load(EscrowHoldRecord, doc)

    async def list_holds(self) -> list[EscrowHoldRecord]:
        results = []
        async for doc in self._holds.find({}):
            doc.pop("_id", None)
            results.append(load(EscrowHoldRecord, doc))
        return results

    async def claim_tranche(self, escrow_id: str, tranche_id: str, token: str) -> bool:
        """One atomic update: the tranche must be PENDING and unclaimed (DEF-13)."""
        now = datetime.now(timezone.utc)
        res = await self._holds.update_one(
            {"escrow_id": escrow_id,
             "tranches": {"$elemMatch": {"tranche_id": tranche_id, "status": "PENDING", "claim": None}}},
            {"$set": {"tranches.$.claim": token, "tranches.$.claim_at": now.isoformat()}, "$inc": {"rev": 1}},
        )
        if not getattr(res, "modified_count", 0):  # a claim whose release was cut off
            res = await self._holds.update_one(
                {"escrow_id": escrow_id, "tranches": {"$elemMatch": {
                    "tranche_id": tranche_id, "status": "PENDING", "claim_at": {"$lt": (now - CLAIM_LIFE).isoformat()}}}},
                {"$set": {"tranches.$.claim": token, "tranches.$.claim_at": now.isoformat()}, "$inc": {"rev": 1}},
            )
        return bool(getattr(res, "modified_count", 0))

    async def release_claim(self, escrow_id: str, tranche_id: str, token: str) -> None:
        await self._holds.update_one(
            {"escrow_id": escrow_id, "tranches": {"$elemMatch": {"tranche_id": tranche_id, "claim": token}}},
            {"$set": {"tranches.$.claim": None}, "$inc": {"rev": 1}},
        )

    async def claim_money(self, escrow_id: str, token: str) -> bool:
        """One atomic update: nobody else is deciding a refund or a payout of this escrow."""
        now = datetime.now(timezone.utc)
        res = await self._holds.update_one(
            {"escrow_id": escrow_id, "$or": [{"money_claim": None}, {"money_claim_at": {"$lt": (now - CLAIM_LIFE).isoformat()}}]},
            {"$set": {"money_claim": token, "money_claim_at": now.isoformat()}, "$inc": {"rev": 1}})
        return bool(getattr(res, "modified_count", 0))

    async def release_money_claim(self, escrow_id: str, token: str) -> None:
        await self._holds.update_one({"escrow_id": escrow_id, "money_claim": token},
                                     {"$set": {"money_claim": None, "money_claim_at": None}, "$inc": {"rev": 1}})

    # -- payouts --------------------------------------------------------------
    async def save_payout(self, payout: PayoutRecord) -> None:
        await save_document(self._payouts, "payout_id", payout)

    async def get_payout(self, payout_id: str) -> PayoutRecord | None:
        doc = await self._payouts.find_one({"payout_id": payout_id})
        if not doc:
            return None
        doc.pop("_id", None)
        return load(PayoutRecord, doc)

    async def get_payout_by_idempotency_key(self, key: str) -> PayoutRecord | None:
        doc = await self._payouts.find_one({"idempotency_key": key})
        if not doc:
            return None
        doc.pop("_id", None)
        return load(PayoutRecord, doc)

    async def get_payout_by_ext_ref(self, ext_ref: str) -> PayoutRecord | None:
        doc = await self._payouts.find_one({"ext_ref": ext_ref})
        if not doc:
            return None
        doc.pop("_id", None)
        return load(PayoutRecord, doc)

    async def list_payouts_by_deal(self, deal_id: str) -> list[PayoutRecord]:
        results = []
        async for doc in self._payouts.find({"deal_id": deal_id}, sort=[("created_at", -1)]):
            doc.pop("_id", None)
            results.append(load(PayoutRecord, doc))
        return results

    async def list_payouts(self) -> list[PayoutRecord]:
        return [load(PayoutRecord, doc) async for doc in self._payouts.find({})]


async def _create_indexes(holds_col, payouts_col) -> None:
    from pymongo import ASCENDING, DESCENDING, IndexModel
    await holds_col.create_indexes([
        IndexModel([("escrow_id", ASCENDING)], unique=True, name="escrow_id_unique"),
        IndexModel([("deal_id", ASCENDING)], name="deal_id"),
        IndexModel([("ext_ref", ASCENDING)], sparse=True, name="ext_ref"),
        IndexModel([("idempotency_key", ASCENDING)], sparse=True, name="idempotency"),
        IndexModel([("created_at", DESCENDING)], name="created_at"),
    ])
    await payouts_col.create_indexes([
        IndexModel([("payout_id", ASCENDING)], unique=True, name="payout_id_unique"),
        IndexModel([("deal_id", ASCENDING)], name="deal_id"),
        IndexModel([("idempotency_key", ASCENDING)], unique=True, name="idempotency_unique"),
        IndexModel([("ext_ref", ASCENDING)], sparse=True, name="ext_ref"),
        IndexModel([("created_at", DESCENDING)], name="created_at"),
    ])


async def init_repository() -> None:
    global _repository, _motor_client
    from shared.mongo import checked
    uri = settings.escrow_guard_mongo_uri
    if not uri:
        logger.warning("ESCROW_GUARD_MONGO_URI not set — using in-memory fallback")
        _repository = InMemoryEscrowGuardRepository()
        return
    try:
        from shared.mongo import get_client  # one pool per process (B-10)
        client = get_client(uri, serverSelectionTimeoutMS=5_000)
        await checked(client.admin.command("ping"))
        _motor_client = client
        db = client[settings.escrow_guard_mongo_db_name]
        holds_col = db[settings.escrow_guard_holds_collection]
        payouts_col = db[settings.escrow_guard_payouts_collection]
        await checked(_create_indexes(holds_col, payouts_col))
        _repository = MongoEscrowGuardRepository(holds_col, payouts_col)
        logger.info("EscrowGuard repository: MongoDB at %s", uri.split("@")[-1])
    except Exception as exc:
        logger.error("EscrowGuard: MongoDB failed (%s) — in-memory fallback", exc)
        _repository = InMemoryEscrowGuardRepository()


async def close_repository() -> None:
    global _motor_client
    if _motor_client is not None:
        pass  # shared client: closed once at shutdown by shared.mongo.close_all()
        _motor_client = None


def get_repository() -> EscrowGuardRepository:
    if _repository is None:
        raise RuntimeError("EscrowGuard repository not initialised — call init_repository() at startup.")
    return _repository
