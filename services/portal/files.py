"""Photos and documents a party sends on its private page.

They come from outside, so they are only ever stored and handed to staff as a download: the type is
read from the file's own first bytes (pictures and PDF only), never from its name, and nothing is
opened, shown or run on our side.
"""
from __future__ import annotations

import hashlib
import re
from typing import Any

from . import facts, links
from .actions import Refused
from .links import Page

MAX_BYTES = 4_000_000
"""The hosted backend takes 4.5 MB per request."""
MAX_FILES = 30
_EXT = {"image/jpeg": ".jpg", "image/png": ".png", "image/webp": ".webp", "application/pdf": ".pdf"}


def kind_of(data: bytes) -> str | None:
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    return "application/pdf" if data.startswith(b"%PDF-") else None


def _clean(name: str, mime: str) -> str:
    stem = re.sub(r"[^A-Za-z0-9 _.-]", "_", name.rsplit(".", 1)[0]).strip(" .")[:60] or "file"
    return stem + _EXT[mime]


async def save(page: Page, name: str, data: bytes) -> dict[str, Any]:
    from services.shield_link.qc import store_report  # type: ignore[import]
    if len(data) > MAX_BYTES:
        raise Refused("This file is larger than 4 MB. Please send a smaller one.")
    mime = kind_of(data)
    if mime is None:
        raise Refused("Only photos (JPG, PNG, WebP) and PDF files can be sent here.")
    digest = hashlib.sha256(data).hexdigest()
    mine = facts.files_of(await links.state(page.deal_id, page.role), page.email)
    if any(f["sha256"] == digest for f in mine):
        return {"saved": False}  # sent twice
    if len(mine) >= MAX_FILES:
        raise Refused(f"You have sent {MAX_FILES} files, which is the most for one order. Please send more by e-mail.")
    shown = _clean(name, mime)
    uri = await store_report(page.deal_id, f"{page.role}-{digest[:10]}-{shown}", data, mime)
    await links.change(page.deal_id, page.role, push={"files": {
        "id": digest[:16], "name": shown, "mime": mime, "size": len(data), "sha256": digest, "uri": uri,
        "by": page.email, "at": links.now().isoformat()}})
    from shared import audit_log, telegram
    from shared.leader_lock import once
    await audit_log.record("private_page.file", page.email, page.deal_id, {"role": page.role, "name": shown, "sha256": digest})
    if telegram.configured() and await once(f"page-files:{page.deal_id}:{page.role}", 3600):
        await telegram.send_message(f"The {page.side} of {page.deal_id} is sending files on its private page. "
                                    "They are on the deal page in the console.")
    return {"saved": True}


async def load(deal_id: str, role: str, file_id: str) -> tuple[bytes, str, str] | None:
    from services.shield_link.qc import load_report  # type: ignore[import]
    row = next((f for f in (await links.state(deal_id, role)).get("files", []) if f["id"] == file_id), None)
    if row is None:
        return None
    data, _ = await load_report(row["uri"])
    return data, row["mime"], row["name"]
