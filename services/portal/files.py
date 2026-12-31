"""Photos and documents a party sends on its private page.

They come from outside, so they are stored and handed to staff only as a download: the type is read
from the file's own first bytes (pictures and PDF only), never from its name, and nothing is shown or
run on our side. The text of a PDF is compared with the order at once (``reader.py``), so the sender
sees on the page what does not fit and can send a corrected one. Attachments of an e-mail from the
same mailbox go the same way.
"""
from __future__ import annotations

import base64
import hashlib
import logging
import re
from typing import Any

from . import facts, i18n, links, post, reader
from .actions import Refused
from .links import Page

logger = logging.getLogger(__name__)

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


async def save(page: Page, name: str, data: bytes, *, via: str = "page") -> dict[str, Any]:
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
        raise Refused("You have sent {n} files, which is the most for one order. Please send more by e-mail.", n=MAX_FILES)
    shown = _clean(name, mime)
    uri = await store_report(page.deal_id, f"{page.role}-{digest[:10]}-{shown}", data, mime)
    reading = await reader.examine(page, data, mime)
    await links.change(page.deal_id, page.role, push={"files": {
        "id": digest[:16], "name": shown, "mime": mime, "size": len(data), "sha256": digest, "uri": uri,
        "by": page.email, "at": links.now().isoformat(), "via": via, "reading": reading}})
    if page.side == links.BUYER:
        from services.escrow_guard import money_back  # type: ignore[import]
        try:  # photos of a bad part: the offer can be worked out now
            await money_back.advance(page.deal_id)
        except Exception as exc:  # noqa: BLE001 - the file is kept; the sweep reports a claim that stands still
            logger.error("Portal files: claim of %s not moved on: %s", page.deal_id, exc)
    from shared import audit_log, telegram
    from shared.leader_lock import once
    await audit_log.record("private_page.file", page.email, page.deal_id, {
        "role": page.role, "name": shown, "sha256": digest, "reading": reading["status"]})
    if telegram.configured() and await once(f"page-files:{page.deal_id}:{page.role}", 3600):
        await telegram.send_message(f"The {WHO[page.side]} of {page.deal_id} is sending files. "
                                    "They are on the deal page in the console.")
    return {"saved": True, "status": reading["status"]}


async def from_email(deal_id: str | None, address: str, attachments: list[Any]) -> int:
    """Attachments of an e-mail whose sender owns a page of this deal. Never raises: the e-mail itself
    is handled as before, and what cannot be kept here stays with it."""
    kept = 0
    try:
        if not deal_id or not any(a.content_b64 for a in attachments):
            return 0
        from services.deals.service import get_deal  # type: ignore[import]
        deal = await get_deal(deal_id)
        role = await links.role_of(deal, None, address)
        if role is None:
            return 0
        page = Page(deal=deal, role=role, email=address.strip().lower(), path="")
        for a in attachments:
            data = base64.b64decode(a.content_b64) if a.content_b64 else b""
            small_picture = kind_of(data) in ("image/jpeg", "image/png", "image/webp") and len(data) < 30_000
            if kind_of(data) is None or small_picture:  # a logo in the signature is no document
                continue
            try:
                kept += int((await save(page, a.filename, data, via="e-mail"))["saved"])
            except Refused as exc:
                logger.info("Portal files: attachment %s of %s not kept: %s", a.filename, deal_id, exc)
    except Exception as exc:  # noqa: BLE001
        logger.warning("Portal files: attachments for %s not kept: %s", deal_id, exc)
    return kept


# -- staff --------------------------------------------------------------------

WHO = {links.BUYER: "buyer", links.SUPPLIER: "supplier", links.CUSTOMS: "customs agent", links.FREIGHT: "forwarder"}
FIELDS = {"hs_code": "HS code", "quantity": "Quantity", "total": "Total", "order_number": "Order number",
          "containers": "Containers", "seals": "Seals", "spec": "Test result"}

WHY = {"cannot_open": "The file cannot be opened.", "scan": "It is a scan without text.",
       "not_this_order": "Nothing in it could be matched with this order."}


def sentence(d: dict[str, Any], lang: str = "en") -> str:
    """One difference in plain words."""
    if d["field"] == "expired":
        return i18n.t("Its validity ended on {date}.", lang, date=d["found"])
    if d["field"] == "names_other_side":
        return "It names the supplier; the buyer would see that."
    name = i18n.t(FIELDS[d["field"]], lang) + (f" ({d['name']})" if d.get("name") else "")
    return i18n.t("{what}: the document says {found}, the order says {expected}.", lang, what=name, found=d["found"],
                  expected=d["expected"])


async def settle(deal_id: str, role: str, file_id: str, by: str) -> bool:
    """Staff looked at it: it is fine as it is."""
    return await links.change_file(deal_id, role, file_id, {"settled_by": by, "settled_at": links.now().isoformat()})


async def ask_correction(deal_id: str, role: str, file_id: str, by: str) -> dict[str, Any]:
    """Staff press a button; the sender gets the differences by e-mail, on its own thread."""
    from services.deals.service import get_deal  # type: ignore[import]
    from shared import company_profile
    row = next((f for f in (await links.state(deal_id, role)).get("files", []) if f["id"] == file_id), None)
    if row is None:
        raise LookupError("no such file")
    deal = await get_deal(deal_id)
    if await links.recipient(deal, role) != row["by"]:
        raise ValueError("this company no longer has a part in the order")
    diffs = (row.get("reading") or {}).get("differences") or []
    if not diffs:
        raise ValueError("nothing in this file differs from the order")
    lines = ["Please leave the supplier's name out of it: this document goes to the buyer." if d["field"] == "names_other_side"
             else sentence(d) for d in diffs]
    body = (f"Hello,\n\nthank you for sending \"{row['name']}\". Some points do not match the order:\n\n"
            + "\n".join(f"- {x}" for x in lines)
            + "\n\nPlease send a corrected document, or tell us if our order is wrong." + company_profile.signature())
    delivered = await post.send(deal_id, role, row["by"], f"Please correct a document for order {deal_id}", body,
                                kind="document_correction", email_id=f"DOCFIX{file_id}")
    await links.change_file(deal_id, role, file_id, {"asked_by": by, "asked_at": links.now().isoformat()})
    return {"sent": delivered, "to": row["by"]}


async def load(deal_id: str, role: str, file_id: str) -> tuple[bytes, str, str] | None:
    from services.shield_link.qc import load_report  # type: ignore[import]
    row = next((f for f in (await links.state(deal_id, role)).get("files", []) if f["id"] == file_id), None)
    if row is None:
        return None
    data, _ = await load_report(row["uri"])
    return data, row["mime"], row["name"]
