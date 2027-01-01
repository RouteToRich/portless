"""Shield-Link persistence layer.

Protocol + InMemoryFallback + MongoRepository following the project pattern.
"""
from __future__ import annotations

import logging
from typing import Literal, Protocol, runtime_checkable

from shared.record_merge import load, merged, remember, save_document

from .config import settings
from .schemas import ThirdPartyOrderRecord

logger = logging.getLogger(__name__)

_repository: "ShieldLinkRepository | None" = None
_motor_client = None


@runtime_checkable
class ShieldLinkRepository(Protocol):
    async def save(self, tpo: ThirdPartyOrderRecord) -> None: ...
    async def get(self, tpo_id: str) -> ThirdPartyOrderRecord | None: ...
    async def get_by_deal_and_type(
        self, deal_id: str, order_type: Literal["QC", "FREIGHT", "CHA"]
    ) -> ThirdPartyOrderRecord | None: ...
    async def get_by_ext_ref(self, ext_ref: str) -> ThirdPartyOrderRecord | None: ...
    async def list_by_ext_ref(self, ext_ref: str) -> list[ThirdPartyOrderRecord]: ...
    async def list_by_deal(self, deal_id: str) -> list[ThirdPartyOrderRecord]: ...
    async def get_by_idempotency_key(self, key: str) -> ThirdPartyOrderRecord | None: ...


class InMemoryShieldLinkRepository:
    def __init__(self) -> None:
        self._store: dict[str, ThirdPartyOrderRecord] = {}

    async def save(self, tpo: ThirdPartyOrderRecord) -> None:
        self._store[tpo.tpo_id] = remember(merged(tpo, self._store.get(tpo.tpo_id)))
        remember(tpo)

    async def get(self, tpo_id: str) -> ThirdPartyOrderRecord | None:
        return self._store.get(tpo_id)

    async def get_by_deal_and_type(
        self, deal_id: str, order_type: Literal["QC", "FREIGHT", "CHA"]
    ) -> ThirdPartyOrderRecord | None:
        for t in self._store.values():
            if t.deal_id == deal_id and t.order_type == order_type and t.status != "FAILED":
                return t
        return None

    async def get_by_ext_ref(self, ext_ref: str) -> ThirdPartyOrderRecord | None:
        for t in self._store.values():
            if t.ext_ref == ext_ref:
                return t
        return None

    async def list_by_ext_ref(self, ext_ref: str) -> list[ThirdPartyOrderRecord]:
        return [t for t in self._store.values() if t.ext_ref == ext_ref]

    async def list_by_deal(self, deal_id: str) -> list[ThirdPartyOrderRecord]:
        return [t for t in self._store.values() if t.deal_id == deal_id]

    async def get_by_idempotency_key(self, key: str) -> ThirdPartyOrderRecord | None:
        for t in self._store.values():
            if t.idempotency_key == key:
                return t
        return None


class MongoShieldLinkRepository:
    def __init__(self, col) -> None:
        self._col = col

    async def save(self, tpo: ThirdPartyOrderRecord) -> None:
        await save_document(self._col, "tpo_id", tpo)

    async def get(self, tpo_id: str) -> ThirdPartyOrderRecord | None:
        doc = await self._col.find_one({"tpo_id": tpo_id})
        if not doc:
            return None
        doc.pop("_id", None)
        return load(ThirdPartyOrderRecord, doc)

    async def get_by_deal_and_type(
        self, deal_id: str, order_type: Literal["QC", "FREIGHT", "CHA"]
    ) -> ThirdPartyOrderRecord | None:
        doc = await self._col.find_one(
            {"deal_id": deal_id, "order_type": order_type, "status": {"$ne": "FAILED"}},
            sort=[("created_at", -1)],
        )
        if not doc:
            return None
        doc.pop("_id", None)
        return load(ThirdPartyOrderRecord, doc)

    async def get_by_ext_ref(self, ext_ref: str) -> ThirdPartyOrderRecord | None:
        doc = await self._col.find_one({"ext_ref": ext_ref})
        if not doc:
            return None
        doc.pop("_id", None)
        return load(ThirdPartyOrderRecord, doc)

    async def list_by_ext_ref(self, ext_ref: str) -> list[ThirdPartyOrderRecord]:
        """Orders under one booking number: several when they were booked together."""
        return [load(ThirdPartyOrderRecord, doc) async for doc in self._col.find({"ext_ref": ext_ref}, {"_id": 0}, sort=[("created_at", 1)])]

    async def list_by_deal(self, deal_id: str) -> list[ThirdPartyOrderRecord]:
        # Oldest first, like the in-memory store: callers take the last one as the order in force.
        results = []
        async for doc in self._col.find({"deal_id": deal_id}, sort=[("created_at", 1), ("_id", 1)]):
            doc.pop("_id", None)
            results.append(load(ThirdPartyOrderRecord, doc))
        return results

    async def get_by_idempotency_key(self, key: str) -> ThirdPartyOrderRecord | None:
        doc = await self._col.find_one({"idempotency_key": key})
        if not doc:
            return None
        doc.pop("_id", None)
        return load(ThirdPartyOrderRecord, doc)


async def _create_indexes(col) -> None:
    from pymongo import ASCENDING, DESCENDING, IndexModel
    await col.create_indexes([
        IndexModel([("tpo_id", ASCENDING)], unique=True, name="tpo_id_unique"),
        IndexModel([("deal_id", ASCENDING)], name="deal_id"),
        IndexModel([("deal_id", ASCENDING), ("order_type", ASCENDING)], name="deal_type"),
        IndexModel([("ext_ref", ASCENDING)], sparse=True, name="ext_ref"),
        IndexModel([("idempotency_key", ASCENDING)], sparse=True, name="idempotency"),
        IndexModel([("created_at", DESCENDING)], name="created_at"),
    ])


async def init_repository() -> None:
    global _repository, _motor_client
    from shared.mongo import checked
    uri = settings.shield_link_mongo_uri
    if not uri:
        logger.warning("SHIELD_LINK_MONGO_URI not set — using in-memory fallback")
        _repository = InMemoryShieldLinkRepository()
        return
    try:
        from shared.mongo import get_client  # one pool per process (B-10)
        client = get_client(uri, serverSelectionTimeoutMS=5_000)
        await checked(client.admin.command("ping"))
        _motor_client = client
        col = client[settings.shield_link_mongo_db_name][settings.shield_link_tpo_collection]
        await checked(_create_indexes(col))
        _repository = MongoShieldLinkRepository(col)
        logger.info("ShieldLink repository: MongoDB at %s", uri.split("@")[-1])
    except Exception as exc:
        logger.error("ShieldLink: MongoDB failed (%s) — in-memory fallback", exc)
        _repository = InMemoryShieldLinkRepository()


async def close_repository() -> None:
    global _motor_client
    if _motor_client is not None:
        pass  # shared client: closed once at shutdown by shared.mongo.close_all()
        _motor_client = None


def get_repository() -> ShieldLinkRepository:
    if _repository is None:
        raise RuntimeError("ShieldLink repository not initialised — call init_repository() at startup.")
    return _repository
