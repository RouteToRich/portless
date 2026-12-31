"""Customs records upload: who in the US really imports the product, and from whom.

Staff upload an export of US customs records (CSV, Excel or zip) or paste a table from a free company
page (Buyers & Suppliers → "Import customs records"). ``import-records-analyzer-ai`` reads it; each importer
goes into the buyer directory with its yearly tonnes, usual shipment, last arrival and the exporters it buys
from now — our competitors. Nothing is typed twice:

- an importer the directory already knows (same name core and country) is updated, never added again; a
  do-not-contact mark, a check result and its contacts stay as they are;
- forwarders are left out; rows of other products are left out (HS code or product words must match);
- importers without a website or e-mail are looked up with the contact finder afterwards, biggest first
  (``find_contacts``, at most ``DIRECTORY_SOURCES_CONTACT_LOOKUPS``, 10, per upload).

The exporter names are for staff only; no e-mail to a buyer uses them.
"""
from __future__ import annotations

import logging
import os
from datetime import datetime, timezone
from typing import Any

logger = logging.getLogger(__name__)

SOURCE = "customs_records"
MAX_BYTES = 4_000_000
"""The deployed host refuses a larger request."""
_BINARY = (".xlsx", ".xls", ".zip")
_TEXT = (".csv", ".tsv", ".txt", "")


class UploadRefused(ValueError):
    """The file cannot be used; the text says what to do."""


def read_upload(content: bytes, filename: str) -> dict[str, Any]:
    """Pure: the upload as the actor's input — a table as text, a workbook or zip as a file."""
    if not content.strip():
        raise UploadRefused("The file is empty.")
    if len(content) > MAX_BYTES:
        raise UploadRefused("The file is larger than 4 MB. Export fewer months or one product, or upload it as a zip.")
    ext = os.path.splitext(filename or "")[1].lower()
    if ext in _BINARY:
        if not content.startswith((b"PK", b"\xd0\xcf\x11\xe0")):
            raise UploadRefused("This is not a real Excel or zip file. Save it again, or export it as CSV.")
        return {"file": content, "extension": ext}
    if ext not in _TEXT:
        raise UploadRefused("Use a CSV, Excel (xlsx, xls) or zip file.")
    try:
        text = content.decode("utf-8-sig")
    except UnicodeDecodeError:
        text = content.decode("cp1252", errors="replace")
    if len([line for line in text.splitlines() if line.strip()]) < 2:
        raise UploadRefused("The table needs a header line and at least one shipment.")
    return {"table": text}


def combine(companies: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Pure: one entry per importer, biggest first. A supplier's page gives a buyer once per seller or country;
    those rows add up."""
    from .dedupe import name_core
    out: dict[tuple[str, str], dict[str, Any]] = {}
    for c in companies:
        key = (name_core(c["name"]) or c["name"].lower(), c.get("country") or "")
        old = out.get(key)
        if old is None:
            out[key] = dict(c)
            continue
        big, small = sorted((old, c), key=lambda x: -(x.get("annual_volume_mt") or 0))
        sellers: dict[str, dict[str, Any]] = {}
        for s in [*(big.get("current_suppliers") or []), *(small.get("current_suppliers") or [])]:
            had = sellers.setdefault(s["name"], {**s, "shipments": 0})
            had["shipments"] += s.get("shipments") or 0
        out[key] = {**big,
                    **{f: (big.get(f) or 0) + (small.get(f) or 0) or None for f in ("annual_volume_mt", "shipments_12m")},
                    "last_import_date": max(big.get("last_import_date") or "", small.get("last_import_date") or "") or None,
                    "current_suppliers": list(sellers.values())}
    return sorted(out.values(), key=lambda c: -(c.get("annual_volume_mt") or 0))


async def _known(role: str = "buyer") -> dict[tuple[str, str], Any]:
    from .dedupe import name_core
    from .directory import get_directory
    out: dict[tuple[str, str], Any] = {}
    for r in await (await get_directory()).list(role, limit=100_000):
        for name in (r.name, *(r.aliases or [])):
            core = name_core(name)
            if core:
                out.setdefault((core, (r.country or "").upper()), r)
    return out


async def import_file(content: bytes, filename: str, hs_code: str, *, product: str | None = None,
                      company: str | None = None, company_role: str | None = None) -> dict[str, Any]:
    """Analyse one upload and store its importers. Raises ``UploadRefused`` when nothing could be read."""
    from shared.connectors.registry import get_connector

    from .dedupe import name_core
    from .directory import get_directory
    from .directory_sources import record_for
    upload = read_upload(content, filename)
    res = await get_connector("apify_import_records").quote(
        {**upload, "products": [product] if product else [], "hs_codes": [hs_code],
         "company": company, "company_role": company_role})
    if res.get("stub"):
        raise UploadRefused("The customs records reader is not switched on: the Apify token is missing.")
    if res.get("problem"):
        raise UploadRefused(res["problem"])
    store = await get_directory()
    known = await _known()
    now = datetime.now(timezone.utc)
    rows: list[dict[str, Any]] = []
    added = updated = skipped = 0
    for c in combine(res.get("companies", [])):
        rec = record_for(c, hs_code, c.get("country") or "US", now)
        if rec is None:
            skipped += 1
            continue
        old = known.get((name_core(rec.name), rec.country or ""))
        if old is not None:
            rec = rec.model_copy(update={"id": old.id, "name": old.name})
        saved = await store.upsert(rec)
        known.setdefault((name_core(rec.name), rec.country or ""), saved)
        added, updated = added + (old is None), updated + (old is not None)
        rows.append({"id": saved.id, "name": saved.name, "new": old is None, "annual_mt": saved.annual_volume_mt,
                     "shipments": saved.shipments_12m, "last_import": saved.last_import_date,
                     "suppliers": saved.current_suppliers[:3], "email": saved.email,
                     "do_not_contact": saved.do_not_contact})
    missing = [r["id"] for r in rows if not r["email"] and not r["do_not_contact"]]
    return {"added": added, "updated": updated, "skipped": skipped, "importers": rows[:50],
            "find_contacts": missing[: _lookups()], "period": res.get("period"),
            "note": None if rows else "No importer of this product is in the file. Check the product, or the columns of the file."}


def _lookups() -> int:
    try:
        return max(0, int(os.getenv("DIRECTORY_SOURCES_CONTACT_LOOKUPS", "10") or 10))
    except ValueError:
        return 10


async def _store_contacts(store: Any, rec: Any, fields: dict[str, Any]) -> None:
    """The directory keys a company by its website: a found website moves the record there, so that a later
    scan finds the same company instead of adding a second one."""
    from . import dedupe
    from .directory import record_key
    key = record_key(rec.role, rec.name, fields.get("website") or rec.website)
    if key == rec.id:
        await store.set_contact_preference(rec.id, fields)
    elif await store.get(key) is not None:
        await dedupe.merge(rec.role, key, [rec.id], "customs records upload")
    else:
        await store.upsert(rec.model_copy(update={**fields, "id": key}))
        await store.delete(rec.id)


async def find_contacts(ids: list[str]) -> dict[str, Any]:
    """Website, e-mail and phone for stored importers that have no e-mail yet (one paid run). Never raises."""
    from shared.connectors.registry import get_connector

    from .directory import get_directory
    store = await get_directory()
    todo = [r for r in [await store.get(i) for i in ids[: _lookups()]]
            if r is not None and r.role == "buyer" and not r.email and not r.do_not_contact]
    if not todo:
        return {"asked": 0, "found": 0}
    try:
        res = await get_connector("apify_contact_finder").quote(
            {"companies": [{"name": r.name, "country": r.country, "website": r.website} for r in todo]})
    except Exception as exc:  # noqa: BLE001
        logger.warning("CustomsRecords: contact lookup failed: %s", exc)
        return {"asked": len(todo), "found": 0, "error": "The contact finder did not answer."}
    by_name = {(c.get("input_name") or c.get("name") or "").lower(): c for c in res.get("contacts", [])}
    found = 0
    for r in todo:
        c = by_name.get(r.name.lower()) or {}
        if c.get("not_found") or not (c.get("website") or c.get("email")):
            continue
        fields = {k: c[k] for k in ("website", "email", "phone") if c.get(k) and not getattr(r, k)}
        if fields:
            await _store_contacts(store, r, fields)
            found += bool(fields.get("email"))
    return {"asked": len(todo), "found": found}
