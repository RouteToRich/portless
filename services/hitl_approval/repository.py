"""HITL Approval persistence layer.

Protocol + InMemoryFallback + MongoRepository following the project pattern.
"""
from __future__ import annotations

import logging
from datetime import datetime, timezone
from typing import Protocol, runtime_checkable

from shared.record_merge import load, merged, remember, save_document

from .config import settings
from .schemas import ApprovalRecord

logger = logging.getLogger(__name__)

_repository: "HitlApprovalRepository | None" = None
_motor_client = None


@runtime_checkable
class HitlApprovalRepository(Protocol):
    async def save(self, approval: ApprovalRecord) -> None: ...
    async def save_if_pending(self, approval: ApprovalRecord, signatures: int) -> bool: ...
    async def get(self, approval_id: str) -> ApprovalRecord | None: ...
    async def get_by_idempotency_key(self, key: str) -> ApprovalRecord | None: ...
    async def list_by_status(self, status: str | None) -> list[ApprovalRecord]: ...
    async def list_by_deal(self, deal_id: str) -> list[ApprovalRecord]: ...
    async def list_pending_expired(self, now_iso: str) -> list[ApprovalRecord]: ...
    async def set_callback(self, approval_id: str, state: str, error: str | None, expected: str | None) -> bool: ...
    async def list_callbacks(self, state: str) -> list[ApprovalRecord]: ...


class InMemoryHitlApprovalRepository:
    def __init__(self) -> None:
        self._store: dict[str, ApprovalRecord] = {}

    async def save(self, approval: ApprovalRecord) -> None:
        self._store[approval.approval_id] = remember(merged(approval, self._store.get(approval.approval_id)))
        remember(approval)

    async def save_if_pending(self, approval: ApprovalRecord, signatures: int) -> bool:
        """Write only while the stored gate is still PENDING with ``signatures`` approvals —
        two people deciding at the same moment: exactly one write wins."""
        cur = self._store.get(approval.approval_id)
        if cur is None or cur.status != "PENDING" or len(cur.approvals) != signatures:
            return False
        self._store[approval.approval_id] = remember(approval)
        return True

    async def get(self, approval_id: str) -> ApprovalRecord | None:
        return self._store.get(approval_id)

    async def get_by_idempotency_key(self, key: str) -> ApprovalRecord | None:
        for a in self._store.values():
            if a.idempotency_key == key:
                return a
        return None

    async def list_by_status(self, status: str | None) -> list[ApprovalRecord]:
        if status is None:
            return list(self._store.values())
        return [a for a in self._store.values() if a.status == status]

    async def list_by_deal(self, deal_id: str) -> list[ApprovalRecord]:
        return [a for a in self._store.values() if a.deal_id == deal_id]

    async def list_pending_expired(self, now_iso: str) -> list[ApprovalRecord]:
        now = datetime.fromisoformat(now_iso)
        results = []
        for a in self._store.values():
            if a.status == "PENDING" and a.expires_at is not None:
                exp = a.expires_at
                if exp.tzinfo is None:
                    exp = exp.replace(tzinfo=timezone.utc)
                if exp <= now:
                    results.append(a)
        return results

    async def set_callback(self, approval_id: str, state: str, error: str | None, expected: str | None) -> bool:
        """What became of the approved action. With ``expected``, only while it is in that state."""
        cur = self._store.get(approval_id)
        if cur is None or (expected is not None and cur.callback_state != expected):
            return False
        self._store[approval_id] = remember(cur.model_copy(update={
            "callback_state": state, "callback_error": error, "callback_at": datetime.now(timezone.utc)}))
        return True

    async def list_callbacks(self, state: str) -> list[ApprovalRecord]:
        return [a for a in self._store.values() if a.callback_state == state]


class MongoHitlApprovalRepository:
    def __init__(self, col) -> None:
        self._col = col

    async def save(self, approval: ApprovalRecord) -> None:
        await save_document(self._col, "approval_id", approval)

    async def save_if_pending(self, approval: ApprovalRecord, signatures: int) -> bool:
        doc = approval.model_dump(mode="json")
        res = await self._col.replace_one(
            {"approval_id": approval.approval_id, "status": "PENDING", "approvals": {"$size": signatures}}, doc)
        if res.matched_count > 0:
            remember(approval)
        return res.matched_count > 0

    async def get(self, approval_id: str) -> ApprovalRecord | None:
        doc = await self._col.find_one({"approval_id": approval_id})
        if not doc:
            return None
        doc.pop("_id", None)
        return load(ApprovalRecord, doc)

    async def get_by_idempotency_key(self, key: str) -> ApprovalRecord | None:
        doc = await self._col.find_one({"idempotency_key": key})
        if not doc:
            return None
        doc.pop("_id", None)
        return load(ApprovalRecord, doc)

    async def list_by_status(self, status: str | None) -> list[ApprovalRecord]:
        query = {} if status is None else {"status": status}
        results = []
        async for doc in self._col.find(query, sort=[("created_at", -1)]):
            doc.pop("_id", None)
            results.append(load(ApprovalRecord, doc))
        return results

    async def list_by_deal(self, deal_id: str) -> list[ApprovalRecord]:
        results = []
        async for doc in self._col.find({"deal_id": deal_id}, sort=[("created_at", -1)]):
            doc.pop("_id", None)
            results.append(load(ApprovalRecord, doc))
        return results

    async def list_pending_expired(self, now_iso: str) -> list[ApprovalRecord]:
        results = []
        async for doc in self._col.find(
            {"status": "PENDING", "expires_at": {"$lte": now_iso}},
            sort=[("expires_at", 1)],
        ):
            doc.pop("_id", None)
            results.append(load(ApprovalRecord, doc))
        return results

    async def set_callback(self, approval_id: str, state: str, error: str | None, expected: str | None) -> bool:
        query: dict = {"approval_id": approval_id}
        if expected is not None:
            query["callback_state"] = expected
        res = await self._col.update_one(query, {"$set": {
            "callback_state": state, "callback_error": error, "callback_at": datetime.now(timezone.utc).isoformat()}})
        return res.matched_count > 0

    async def list_callbacks(self, state: str) -> list[ApprovalRecord]:
        return [load(ApprovalRecord, doc)
                async for doc in self._col.find({"callback_state": state})]


async def _create_indexes(col) -> None:
    from pymongo import ASCENDING, DESCENDING, IndexModel
    await col.create_indexes([
        IndexModel([("approval_id", ASCENDING)], unique=True, name="approval_id_unique"),
        IndexModel([("deal_id", ASCENDING)], name="deal_id"),
        IndexModel([("status", ASCENDING)], name="status"),
        IndexModel([("callback_state", ASCENDING)], sparse=True, name="callback_state"),
        IndexModel([("idempotency_key", ASCENDING)], sparse=True, name="idempotency"),
        IndexModel([("expires_at", ASCENDING)], sparse=True, name="expires_at"),
        IndexModel([("created_at", DESCENDING)], name="created_at"),
    ])


async def init_repository() -> None:
    global _repository, _motor_client
    from shared.mongo import checked
    uri = settings.hitl_approval_mongo_uri
    if not uri:
        logger.warning("HITL_APPROVAL_MONGO_URI not set — using in-memory fallback")
        _repository = InMemoryHitlApprovalRepository()
        return
    try:
        from shared.mongo import get_client  # one pool per process (B-10)
        client = get_client(uri, serverSelectionTimeoutMS=5_000)
        await checked(client.admin.command("ping"))
        _motor_client = client
        col = client[settings.hitl_approval_mongo_db_name][settings.hitl_approval_collection]
        await checked(_create_indexes(col))
        _repository = MongoHitlApprovalRepository(col)
        logger.info("HitlApproval repository: MongoDB at %s", uri.split("@")[-1])
    except Exception as exc:
        logger.error("HitlApproval: MongoDB failed (%s) — in-memory fallback", exc)
        _repository = InMemoryHitlApprovalRepository()


async def close_repository() -> None:
    global _motor_client
    if _motor_client is not None:
        pass  # shared client: closed once at shutdown by shared.mongo.close_all()
        _motor_client = None


def get_repository() -> HitlApprovalRepository:
    if _repository is None:
        raise RuntimeError("HitlApproval repository not initialised — call init_repository() at startup.")
    return _repository
