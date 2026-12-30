"""Files kept in the database when Google Drive cannot take them.

Drive is the first place for every document. Without it (or when an upload fails) files went to the
local disk, which a serverless host throws away: a signed-off PI or an inspection report was gone with
the next request. They now go to Mongo (``stored_files``); the disk is only for a run without Mongo.
"""
from __future__ import annotations

import logging
import uuid
from datetime import datetime, timezone

logger = logging.getLogger(__name__)

PREFIX = "mongo://stored_files/"
MAX_BYTES = 15_000_000
"""One Mongo document holds 16 MB."""


async def keep(deal_id: str, filename: str, data: bytes, mime: str) -> str | None:
    """The file's address, or None when the database cannot keep it."""
    from shared.mongo import collection
    col = collection("stored_files")
    if col is None or len(data) > MAX_BYTES:
        return None
    file_id = uuid.uuid4().hex
    try:
        await col.insert_one({"_id": file_id, "deal_id": deal_id, "filename": filename, "mime": mime, "data": data,
                              "size": len(data), "stored_at": datetime.now(timezone.utc)})
    except Exception as exc:  # noqa: BLE001 - the caller has one more place
        logger.error("Document store: %s (deal %s) not kept: %s", filename, deal_id, exc)
        return None
    return PREFIX + file_id


async def read(uri: str) -> tuple[bytes, str]:
    from shared.mongo import collection
    col = collection("stored_files")
    doc = await col.find_one({"_id": uri.removeprefix(PREFIX)}) if col is not None else None
    if doc is None:
        raise FileNotFoundError(f"Stored document missing in the database: {uri}")
    return bytes(doc["data"]), doc.get("mime") or "application/octet-stream"
