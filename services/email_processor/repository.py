"""Persistence layer for Email Processor — InMemory + MongoDB Motor."""
from __future__ import annotations

import logging
from typing import Any, Protocol, runtime_checkable

from shared.record_merge import load, merged, remember, save_document

from .config import settings
from .schemas import InboundEmailRecord, InboundEmailStatus

logger = logging.getLogger(__name__)


@runtime_checkable
class EmailProcessorRepository(Protocol):
    async def save(self, record: InboundEmailRecord) -> None: ...
    async def get(self, inbound_id: str) -> InboundEmailRecord | None: ...
    async def list_all(
        self,
        status: InboundEmailStatus | None = None,
        negotiation_id: str | None = None,
        limit: int = 100,
    ) -> list[InboundEmailRecord]: ...
    async def find_by_message_id(self, message_id: str) -> InboundEmailRecord | None: ...


# ---------------------------------------------------------------------------
# In-memory fallback (dev / CI)
# ---------------------------------------------------------------------------

class InMemoryEmailProcessorRepository:
    def __init__(self) -> None:
        self._store: dict[str, dict[str, Any]] = {}

    async def save(self, record: InboundEmailRecord) -> None:
        now = self._store.get(record.inbound_id)
        self._store[record.inbound_id] = merged(record, InboundEmailRecord(**now) if now else None).model_dump()
        remember(record)

    async def get(self, inbound_id: str) -> InboundEmailRecord | None:
        doc = self._store.get(inbound_id)
        return load(InboundEmailRecord, doc) if doc else None

    async def list_all(
        self,
        status: InboundEmailStatus | None = None,
        negotiation_id: str | None = None,
        limit: int = 100,
    ) -> list[InboundEmailRecord]:
        docs = list(self._store.values())
        if status:
            docs = [d for d in docs if d.get("status") == status.value]
        if negotiation_id:
            docs = [d for d in docs if d.get("negotiation_id") == negotiation_id]
        return [load(InboundEmailRecord, d) for d in docs[:limit]]

    async def find_by_message_id(self, message_id: str) -> InboundEmailRecord | None:
        for doc in self._store.values():
            if doc.get("message_id") == message_id:
                return load(InboundEmailRecord, doc)
        return None


# ---------------------------------------------------------------------------
# MongoDB Motor repository
# ---------------------------------------------------------------------------

class MongoEmailProcessorRepository:
    def __init__(self, uri: str, db_name: str, collection: str) -> None:
        from shared.mongo import get_client  # one pool per process (B-10)
        client: Any = get_client(uri)
        self._col = client[db_name][collection]

    async def _ensure_indexes(self) -> None:
        from pymongo import ASCENDING, DESCENDING  # type: ignore[import]
        await self._col.create_index([("inbound_id", ASCENDING)], unique=True, background=True)
        await self._col.create_index([("negotiation_id", ASCENDING)], background=True)
        await self._col.create_index([("message_id", ASCENDING)], background=True)
        await self._col.create_index([("status", ASCENDING)], background=True)
        await self._col.create_index([("received_at", DESCENDING)], background=True)

    async def save(self, record: InboundEmailRecord) -> None:
        await save_document(self._col, "inbound_id", record, mode="python")

    async def get(self, inbound_id: str) -> InboundEmailRecord | None:
        doc = await self._col.find_one({"inbound_id": inbound_id}, {"_id": 0})
        return load(InboundEmailRecord, doc) if doc else None

    async def list_all(
        self,
        status: InboundEmailStatus | None = None,
        negotiation_id: str | None = None,
        limit: int = 100,
    ) -> list[InboundEmailRecord]:
        query: dict[str, Any] = {}
        if status:
            query["status"] = status.value
        if negotiation_id:
            query["negotiation_id"] = negotiation_id
        cursor = self._col.find(query, {"_id": 0}).sort("received_at", -1).limit(limit)
        return [load(InboundEmailRecord, doc) async for doc in cursor]

    async def find_by_message_id(self, message_id: str) -> InboundEmailRecord | None:
        doc = await self._col.find_one({"message_id": message_id}, {"_id": 0})
        return load(InboundEmailRecord, doc) if doc else None


# ---------------------------------------------------------------------------
# Init / teardown
# ---------------------------------------------------------------------------

_repository: EmailProcessorRepository | None = None


async def init_repository() -> None:
    global _repository
    from shared.mongo import checked
    if settings.email_processor_mongo_uri:
        repo = MongoEmailProcessorRepository(
            settings.email_processor_mongo_uri,
            settings.email_processor_mongo_db_name,
            settings.email_processor_inbound_collection,
        )
        try:
            await checked(repo._ensure_indexes())
            logger.info("EmailProcessor: MongoDB repository ready")
        except Exception as exc:
            logger.warning(
                "EmailProcessor: MongoDB index creation failed (%s) — using in-memory fallback", exc
            )
            _repository = InMemoryEmailProcessorRepository()
            return
        _repository = repo
    else:
        logger.info("EmailProcessor: EMAIL_PROCESSOR_MONGO_URI not set — using in-memory repository")
        _repository = InMemoryEmailProcessorRepository()


async def close_repository() -> None:
    global _repository
    _repository = None


def get_repository() -> EmailProcessorRepository:
    if _repository is None:
        raise RuntimeError("EmailProcessor repository not initialised — call init_repository() first")
    return _repository
