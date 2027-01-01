"""Buyer / supplier directory — every counterparty a scan found, kept whether or
not that scan produced an opportunity or a deal.

The opportunity pipeline drops a corridor at the tariff gate or below the
arbitrage-rank floor, and with it the named buyers / suppliers the Apify actors
already paid to find. ``record_scan()`` stores them first, merged per company
(website domain, else name), with the products, markets, opportunities and
the latest scan outcome they appeared in. Served by ``GET /trade-min/buyers``
and ``GET /trade-min/suppliers`` (the console's Buyers & Suppliers page).

Storage: the shared Mongo database, collection ``trade_counterparties``
(``TRADE_COUNTERPARTIES_COLLECTION``); in-memory without ``MONGO_URI``.
"""
from __future__ import annotations

import logging
import re
from datetime import datetime, timezone
from typing import Any
from urllib.parse import urlsplit

from .config import settings
from .schemas import BuyerSignal, CounterpartyRecord, SellerCandidate

logger = logging.getLogger(__name__)

# Placeholder buyers some sources emit without a name or a contact.
_PLACEHOLDER = re.compile(r"^(alibaba buyer|eu institution|unknown)\b", re.IGNORECASE)
_MAX_LIST = 50  # cap on hs_codes / markets / opportunity_ids kept per record
# Outcome of the worldwide search (not a corridor) — never replaces a corridor's outcome.
WORLDWIDE_OUTCOME = "found by the worldwide search (not tied to a scanned market)"


def _domain(url: str | None) -> str:
    if not url:
        return ""
    host = urlsplit(url if "//" in url else f"//{url}").hostname or ""
    return host.lower().removeprefix("www.")


def _slug(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", (text or "").lower()).strip("-")


def record_key(role: str, name: str, website: str | None) -> str:
    return f"{role}:{_domain(website) or _slug(name)}"


def _union(old: list[str], new: list[str]) -> list[str]:
    out = list(old)
    for v in new:
        if v and v not in out:
            out.append(v)
    return out[-_MAX_LIST:]


def clean_record(rec: CounterpartyRecord) -> CounterpartyRecord:
    """The same clean-up as the company search (shared/connectors/apify.py), applied to a
    stored record: a marketing clause or address dropped from the name, a usable e-mail
    only (phone digits glued to the front removed), and the country the company's own
    website / e-mail / phone points to rather than the market that was searched."""
    from shared.connectors.apify import _clean_name, _entity_in_sentence, clean_email, company_country, split_domain_label
    from shared.connectors import found_company as fc
    domain = _domain(rec.website)
    label = domain.split(".")[0] if domain else ""
    by_hand = rec.source == "manual"
    name = (None if by_hand else fc.name_in_title(rec.name)) or _entity_in_sentence(rec.name) or _clean_name(rec.name) or rec.name
    if label and not by_hand and fc.is_page_title(name):
        name = split_domain_label(label)  # "Seafood Supplier, Frozen Food Importer, UK" is a page title
    if label and " " not in name and name.lower() == label.replace("-", ""):
        name = split_domain_label(label)  # "Jimmyandsons" → "Jimmy & Sons"
    email = clean_email(rec.email)
    phone, people = rec.phone, list(rec.people or [])
    if not by_hand:  # what staff typed in is theirs
        email = fc.trade_mailbox(email)
        phone = None if fc.is_placeholder_phone(phone) else phone
        people = [p for p in people if p.get("source") != "website"] + fc.clean_people(
            [p for p in people if p.get("source") == "website"], site=label)
    hs_codes = _right_codes(rec)
    evidence = company_country({"domain": domain, "email": email or "", "phone": phone})
    country = (evidence or rec.country or "").upper() or None
    flags = list(rec.flags or [])
    if fc.NOT_A_TRADER not in flags and not by_hand and fc.is_not_a_trader(domain, rec.name, rec.fit_reason):
        # Kept out of every prospect by the flags that already do so.
        flags = _union(flags, [fc.NOT_A_TRADER, "role_suspect" if rec.role == "buyer" else "product_mismatch"])
    if rec.role == "buyer" and "role_suspect" not in flags and not by_hand and (
            country == "IN" or any(m and m.upper() != "IN" for m in rec.markets)):
        from types import SimpleNamespace
        from .quality import looks_like_indian_exporter
        probe = SimpleNamespace(company_id=domain, website=rec.website, phone=phone, buyer_name=name,
                                fit_reason=rec.fit_reason, buyer_country=country)
        if looks_like_indian_exporter(probe, next((m for m in rec.markets if m and m.upper() != "IN"), "")):
            flags.append("role_suspect")
    if (name, email, phone, country, flags, people, hs_codes) == (
            rec.name, rec.email, rec.phone, rec.country, list(rec.flags or []), list(rec.people or []), list(rec.hs_codes)):
        return rec
    return rec.model_copy(update={"name": name, "email": email, "phone": phone, "country": country, "flags": flags,
                                  "people": people, "hs_codes": hs_codes})


# Until this day the scans searched "glycerine" for 2905.43 (mannitol) and "onions" for 0703.20
# (garlic): the companies found then belong to the product that was searched.
_NAMES_FIXED_ON = datetime(2027, 1, 1, 18, tzinfo=timezone.utc)
_SEARCHED_AS = {"290543": "290545", "070320": "070310"}


def _right_codes(rec: CounterpartyRecord) -> list[str]:
    last = rec.last_seen_at if rec.last_seen_at.tzinfo else rec.last_seen_at.replace(tzinfo=timezone.utc)
    if last >= _NAMES_FIXED_ON or "apify_company_search" not in (rec.sources or [rec.source]):
        return list(rec.hs_codes)
    return list(dict.fromkeys(_SEARCHED_AS.get(c, c) for c in rec.hs_codes))


def _merge(old: CounterpartyRecord | None, new: CounterpartyRecord) -> CounterpartyRecord:
    return clean_record(_merge_raw(clean_record(old) if old is not None else None, new))


def _merge_raw(old: CounterpartyRecord | None, new: CounterpartyRecord) -> CounterpartyRecord:
    if old is None:
        return new
    data = old.model_dump()
    manual = old.source == "manual"
    for field in ("name", "country", "email", "phone", "website", "address", "contact_url",
                  "fit_score", "fit_reason", "gstin", "iec", "estimated_fob_price_usd",
                  "vat_number", "lei", "legal_name", "cin", "udyam", "incorporation_year",
                  "annual_volume_mt", "shipments_12m", "volume_source", "order_size_band",
                  "stated_quantity_mt", "stated_quantity_source", "stated_at", "product_range", "legal_notice",
                  "last_import_date", "typical_shipment_mt", "frequency_days", "current_suppliers",
                  "linkedin_company_url"):
        value = getattr(new, field)
        # A supplier staff added by hand keeps what staff entered; a scan only fills gaps.
        if value not in (None, "", []) and not (manual and data.get(field) not in (None, "")):
            data[field] = value
    data.update(
        source=old.source if manual else new.source,
        sources=_union(old.sources, new.sources),
        hs_codes=_union(old.hs_codes, new.hs_codes),
        markets=_union(old.markets, new.markets),
        opportunity_ids=_union(old.opportunity_ids, new.opportunity_ids),
        flags=_union(old.flags, new.flags),
        last_outcome=(old.last_outcome if new.last_outcome == WORLDWIDE_OUTCOME and old.last_outcome
                      else new.last_outcome or old.last_outcome),
        times_seen=old.times_seen + 1,
        product_facts=_merge_product_facts(old.product_facts, new.product_facts),
        people=_merge_people(old.people, new.people),
        last_seen_at=new.last_seen_at,
        # A newer check replaces the stored one; a scan that checked nothing keeps it.
        validation=(new.validation.model_dump() if new.validation is not None
                    else (old.validation.model_dump() if old.validation is not None else None)),
    )
    return CounterpartyRecord.model_validate(data)


def _merge_product_facts(old: dict[str, Any], new: dict[str, Any]) -> dict[str, Any]:
    """Per product, every new fact by the precedence rules of shared/product_spec.py."""
    if not new:
        return dict(old or {})
    from shared import product_spec
    out = dict(old or {})
    for hs, raw in new.items():
        incoming = raw if isinstance(raw, product_spec.ProductFacts) else product_spec.ProductFacts.model_validate(raw)
        cur = out.get(hs)
        cur_pf = (cur if isinstance(cur, product_spec.ProductFacts) else product_spec.ProductFacts.model_validate(cur)) if cur else None
        for key, fact in incoming.facts.items():
            cur_pf, _ = product_spec.merge(cur_pf, hs, {key: fact.value}, source=fact.source, at=fact.at,
                                           by=fact.by, ref=fact.ref, product=incoming.product)
        out[hs] = cur_pf.model_dump(mode="json") if cur_pf else raw
    return out


def _merge_people(old: list[dict[str, Any]], new: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Contact persons joined by e-mail (else name); a newer row fills empty fields."""
    out: list[dict[str, Any]] = [dict(p) for p in (old or [])]
    for p in new or []:
        key = (p.get("email") or "").lower() or (p.get("name") or "").lower()
        if not key:
            continue
        same = next((o for o in out if ((o.get("email") or "").lower() or (o.get("name") or "").lower()) == key), None)
        if same is None:
            out.append(dict(p))
        else:
            for k, v in p.items():
                if v and not same.get(k):
                    same[k] = v
    return out[:20]


# ---------------------------------------------------------------------------
# Stores
# ---------------------------------------------------------------------------

class InMemoryDirectory:
    def __init__(self) -> None:
        self._store: dict[str, CounterpartyRecord] = {}

    async def upsert(self, rec: CounterpartyRecord) -> CounterpartyRecord:
        merged = _merge(self._store.get(rec.id), rec)
        self._store[rec.id] = merged
        return merged

    async def get(self, record_id: str) -> CounterpartyRecord | None:
        return self._store.get(record_id)

    async def set_validation(self, rec: CounterpartyRecord) -> None:
        if rec.id in self._store:
            self._store[rec.id] = self._store[rec.id].model_copy(update={"validation": rec.validation})

    async def set_contact_preference(self, record_id: str, fields: dict[str, Any]) -> CounterpartyRecord | None:
        rec = self._store.get(record_id)
        if rec is None:
            return None
        # validate, so JSON values (a validation, screening reviews) become models as in Mongo
        self._store[record_id] = CounterpartyRecord.model_validate({**rec.model_dump(), **fields})
        return self._store[record_id]

    async def list(self, role: str, *, hs_code: str | None = None, market: str | None = None,
                   q: str | None = None, country: str | None = None,
                   limit: int = 200, validation: str | None = None) -> list[CounterpartyRecord]:
        rows = [r for r in self._store.values()
                if r.role == role and _matches(r, hs_code, market, q, country, validation)]
        rows.sort(key=lambda r: r.last_seen_at, reverse=True)
        return rows[:limit]

    async def replace(self, rec: CounterpartyRecord) -> None:
        self._store[rec.id] = rec

    async def delete(self, record_id: str) -> None:
        self._store.pop(record_id, None)

    async def clear(self) -> None:
        self._store.clear()


def _cache_seconds() -> float:
    import os
    try:
        return max(0.0, float(os.getenv("DIRECTORY_CACHE_SECONDS", "30")))
    except ValueError:
        return 30.0


class MongoDirectory:
    """Mongo store. The whole-directory read (``list(role)`` with no filter) that a dozen
    callers make per request — do-not-contact guard, duplicates, supply-first, offer checks,
    standby suppliers, outreach view — is served from a per-process copy for
    ``DIRECTORY_CACHE_SECONDS`` (30; 0 = off) and dropped on every write in this process.
    Another instance's write is seen within that window (review board B-13)."""

    def __init__(self, collection: Any) -> None:
        self._col = collection
        self._cache: dict[str, tuple[float, int, list[CounterpartyRecord]]] = {}

    def invalidate(self) -> None:
        self._cache.clear()

    async def upsert(self, rec: CounterpartyRecord) -> CounterpartyRecord:
        self.invalidate()
        doc = await self._col.find_one({"_id": rec.id})
        old = None
        if doc:
            doc.pop("_id", None)
            try:
                old = CounterpartyRecord.model_validate(doc)
            except Exception:  # noqa: BLE001 - a malformed old row is replaced
                old = None
        merged = _merge(old, rec)
        out = merged.model_dump(mode="json", context={"store": True})
        out["_id"] = merged.id
        await self._col.replace_one({"_id": merged.id}, out, upsert=True)
        return merged

    async def get(self, record_id: str) -> CounterpartyRecord | None:
        doc = await self._col.find_one({"_id": record_id})
        if not doc:
            return None
        doc.pop("_id", None)
        try:
            return CounterpartyRecord.model_validate(doc)
        except Exception:  # noqa: BLE001 - a malformed row counts as unknown
            return None

    async def set_contact_preference(self, record_id: str, fields: dict[str, Any]) -> CounterpartyRecord | None:
        self.invalidate()
        doc = {k: (v.isoformat() if isinstance(v, datetime) else v) for k, v in fields.items()}
        res = await self._col.update_one({"_id": record_id}, {"$set": doc})
        if not getattr(res, "matched_count", 1):
            return None
        return await self.get(record_id)

    async def set_validation(self, rec: CounterpartyRecord) -> None:
        self.invalidate()
        await self._col.update_one(
            {"_id": rec.id},
            {"$set": {"validation": rec.validation.model_dump(mode="json") if rec.validation else None}},
        )

    async def list(self, role: str, *, hs_code: str | None = None, market: str | None = None,
                   q: str | None = None, country: str | None = None,
                   limit: int = 200, validation: str | None = None) -> list[CounterpartyRecord]:
        import time
        whole = not any((hs_code, market, q, country, validation))
        ttl = _cache_seconds()
        if whole and ttl:
            hit = self._cache.get(role)
            if hit and hit[0] > time.monotonic() and (hit[1] >= limit or len(hit[2]) < hit[1]):
                return [r.model_copy() for r in hit[2][:limit]]
        rows = await self._query(role, hs_code=hs_code, market=market, q=q, country=country, limit=limit,
                                 validation=validation)
        if whole and ttl:
            self._cache[role] = (time.monotonic() + ttl, limit, rows)
            return [r.model_copy() for r in rows]
        return rows

    async def _query(self, role: str, *, hs_code: str | None, market: str | None, q: str | None,
                     country: str | None, limit: int, validation: str | None) -> list[CounterpartyRecord]:
        query: dict[str, Any] = {"role": role}
        if validation == "unverified":
            query["$and"] = [{"$or": [{"validation": None}, {"validation.status": "unverified"}]}]
        elif validation:
            query["validation.status"] = validation
        if country:
            query["country"] = country.upper()
        if hs_code:
            query["hs_codes"] = hs_code
        if market:
            query["markets"] = market.upper()
        if q:
            rx = {"$regex": re.escape(q), "$options": "i"}
            query["$or"] = [{"name": rx}, {"email": rx}, {"website": rx}, {"country": rx}]
        rows: list[CounterpartyRecord] = []
        async for doc in self._col.find(query).sort("last_seen_at", -1).limit(limit):
            doc.pop("_id", None)
            try:
                rows.append(CounterpartyRecord.model_validate(doc))
            except Exception as exc:  # noqa: BLE001
                logger.warning("Directory: skipping malformed row: %s", exc)
        return rows

    async def replace(self, rec: CounterpartyRecord) -> None:
        self.invalidate()
        out = rec.model_dump(mode="json", context={"store": True})
        out["_id"] = rec.id
        await self._col.replace_one({"_id": rec.id}, out, upsert=True)

    async def delete(self, record_id: str) -> None:
        self.invalidate()
        await self._col.delete_one({"_id": record_id})

    async def clear(self) -> None:
        self.invalidate()
        await self._col.delete_many({})


def _matches(r: CounterpartyRecord, hs_code: str | None, market: str | None, q: str | None,
             country: str | None = None, validation: str | None = None) -> bool:
    if validation and (r.validation.status if r.validation else "unverified") != validation:
        return False
    if country and (r.country or "").upper() != country.upper():
        return False
    if hs_code and hs_code not in r.hs_codes:
        return False
    if market and market.upper() not in r.markets:
        return False
    if q:
        hay = " ".join(filter(None, [r.name, r.email, r.website, r.country, *(x.get("what") for x in r.relations)])).lower()
        if q.lower() not in hay:
            return False
    return True


_directory: InMemoryDirectory | MongoDirectory | None = None


async def get_directory() -> InMemoryDirectory | MongoDirectory:
    global _directory
    if _directory is not None:
        return _directory
    uri = settings.trade_mongo_uri
    if not uri:
        _directory = InMemoryDirectory()
        return _directory
    try:
        from shared.mongo import get_client  # one pool per process (B-10)
        client = get_client(uri, serverSelectionTimeoutMS=5_000, connectTimeoutMS=5_000)
        col = client[settings.trade_mongo_db_name][settings.trade_counterparties_collection]
        await col.create_index([("role", 1), ("last_seen_at", -1)], name="role_last_seen", background=True)
        await col.create_index("hs_codes", name="hs_codes", background=True)
        # point lookups: duplicate check (GSTIN / e-mail / phone / website), do-not-contact guard
        for field in ("gstin", "email", "phone", "website", "do_not_contact"):
            await col.create_index([("role", 1), (field, 1)], name=f"role_{field}", background=True)
        _directory = MongoDirectory(col)
    except Exception as exc:  # noqa: BLE001
        logger.error("Directory: MongoDB unavailable (%s) — buyers/suppliers kept in memory", exc)
        _directory = InMemoryDirectory()
    return _directory


def reset_directory() -> None:
    """Tests: back to a fresh in-memory store."""
    global _directory
    _directory = InMemoryDirectory()


# ---------------------------------------------------------------------------
# Recording
# ---------------------------------------------------------------------------

def _buyer_record(b: BuyerSignal, hs_code: str, market: str, outcome: str,
                  opportunity_id: str | None, now: datetime) -> CounterpartyRecord | None:
    name = (b.buyer_name or "").strip()
    has_contact = bool(b.email or b.phone or b.website or b.contact_url)
    if not name or (_PLACEHOLDER.match(name) and not has_contact):
        return None
    return CounterpartyRecord(
        id=record_key("buyer", name, b.website),
        role="buyer", name=name, country=(b.buyer_country or market or "").upper() or None,
        email=b.email, phone=b.phone, website=b.website, address=b.address, contact_url=b.contact_url,
        source=b.source, sources=[b.source], fit_score=b.fit_score, fit_reason=b.fit_reason,
        hs_codes=[hs_code], markets=[market.upper()] if market else [],  # the corridor scanned
        opportunity_ids=[opportunity_id] if opportunity_id else [],
        last_outcome=outcome, first_seen_at=now, last_seen_at=now, validation=b.validation,
        flags=list(b.flags or []), vat_number=b.vat_number, lei=b.lei, legal_name=b.legal_name,
        annual_volume_mt=b.annual_volume_mt, shipments_12m=b.shipments_12m, people=list(b.people or []),
        product_range=b.product_range, legal_notice=b.legal_notice, linkedin_company_url=b.linkedin_company_url,
        product_facts=_site_facts(hs_code, b.fit_reason, b.website),
        volume_source=b.source if (b.annual_volume_mt or b.shipments_12m) else None,
        order_size_band=_band(b),
    )


def _site_facts(hs_code: str, text: str | None, website: str | None) -> dict[str, Any]:
    from .site_facts import product_facts_json
    try:
        return product_facts_json(hs_code, text, ref=website)
    except Exception:  # noqa: BLE001 - facts never block recording
        return {}


def _band(b: BuyerSignal) -> str | None:
    from .volume import order_size_band
    return order_size_band(text=" ".join(x for x in (b.fit_reason, b.buyer_name) if x),
                           product_lines=len(b.hs_codes or []), annual_volume_mt=b.annual_volume_mt)


def _supplier_record(s: SellerCandidate, hs_code: str, market: str, outcome: str,
                     opportunity_id: str | None, now: datetime) -> CounterpartyRecord | None:
    name = (s.company_name or "").strip()
    if not name:
        return None
    return CounterpartyRecord(
        id=record_key("supplier", name, s.website),
        role="supplier", name=name, country=(s.country or "").upper() or None,
        email=s.email, phone=s.phone, website=s.website, contact_url=s.listing_url,
        source=s.source, sources=[s.source], fit_score=s.fit_score,
        gstin=s.gstin, iec=s.iec, estimated_fob_price_usd=s.estimated_fob_price_usd,
        hs_codes=[hs_code], markets=[market.upper()] if market else [],
        opportunity_ids=[opportunity_id] if opportunity_id else [],
        last_outcome=outcome, first_seen_at=now, last_seen_at=now, validation=s.validation,
        flags=list(s.flags or []), vat_number=s.vat_number, cin=s.cin, udyam=s.udyam, people=list(s.people or []),
        product_range=s.product_range, legal_notice=s.legal_notice, linkedin_company_url=s.linkedin_company_url,
        product_facts=_site_facts(hs_code, s.fit_reason, s.website),
        incorporation_year=s.incorporation_year,
    )


async def record_scan(hs_code: str, market: str, buyers: list[BuyerSignal], sellers: list[SellerCandidate],
                      *, outcome: str, opportunity_id: str | None = None) -> tuple[int, int]:
    """Store the buyers and suppliers one corridor scan found. Never raises."""
    now = datetime.now(timezone.utc)
    stored = [0, 0]
    try:
        directory = await get_directory()
        for i, (items, build) in enumerate(((buyers, _buyer_record), (sellers, _supplier_record))):
            for item in items:
                rec = build(item, hs_code, market, outcome, opportunity_id, now)  # type: ignore[arg-type]
                if rec is not None:
                    await directory.upsert(rec)
                    stored[i] += 1
    except Exception as exc:  # noqa: BLE001 - the directory must never break a scan
        logger.error("Directory: could not record %s×%s: %s", hs_code, market, exc)
    return stored[0], stored[1]


async def clean_existing() -> int:
    """Apply ``clean_record`` to every stored buyer and supplier (ids kept, so links to
    opportunities stay). Returns how many records changed."""
    directory = await get_directory()
    changed = 0
    if isinstance(directory, MongoDirectory):
        async for doc in directory._col.find({}):
            doc_id = doc.pop("_id", None)
            try:
                rec = CounterpartyRecord.model_validate(doc)
            except Exception:  # noqa: BLE001 - leave a malformed row alone
                continue
            cleaned = clean_record(rec)
            if cleaned is not rec:
                out = cleaned.model_dump(mode="json", context={"store": True})
                out["_id"] = doc_id
                await directory._col.replace_one({"_id": doc_id}, out)
                changed += 1
    else:
        for key, rec in list(directory._store.items()):
            cleaned = clean_record(rec)
            if cleaned is not rec:
                directory._store[key] = cleaned
                changed += 1
    return changed


# A "buyer" that makes / ships the product (an Indian exporter found by a buyer search).
_MAKES_PRODUCT = re.compile(
    r"\b(manufactur\w*|exporters?|export house|processors?|processing|mills?|millers?|producers?|growers?|"
    r"packers?|farms?|plantations?|suppliers?|agro|industries)\b", re.IGNORECASE)


async def clean_roles() -> dict[str, int]:
    """Run the role check over the stored directory (todo 18.1 "clean the roles"): a buyer
    flagged ``role_suspect`` that is Indian and makes / ships the product becomes a supplier
    record (merged into an existing one, flag ``moved_from_buyer``, the buyer record removed);
    any other ``role_suspect`` buyer stays out of outreach (``outreach.start_outreach`` skips
    the flag). Staff-held records (do-not-contact, notes, manual) are only flagged, never moved.
    Returns counts."""
    directory = await get_directory()
    counts = {"moved_to_suppliers": 0, "excluded_from_outreach": 0}
    for rec in await directory.list("buyer", limit=100_000):
        rec = clean_record(rec)
        if "role_suspect" not in (rec.flags or []):
            continue
        if "not_a_trader" in rec.flags:
            counts["excluded_from_outreach"] += 1
            continue
        text = " ".join(x for x in (rec.name, rec.fit_reason) if x)
        held = rec.do_not_contact or bool(rec.notes) or bool(rec.manual) or bool(rec.merged_from)
        if (rec.country or "").upper() == "IN" and _MAKES_PRODUCT.search(text) and not held:
            data = rec.model_dump()
            data.update(id=record_key("supplier", rec.name, rec.website), role="supplier",
                        markets=[], validation=None,
                        flags=_union([f for f in rec.flags if f != "role_suspect"], ["moved_from_buyer"]))
            await directory.upsert(CounterpartyRecord.model_validate(data))
            await directory.delete(rec.id)
            counts["moved_to_suppliers"] += 1
        else:
            counts["excluded_from_outreach"] += 1
    return counts


def scrub_operator_note(text: str | None) -> str | None:
    """The contact finder's note to the operator ("Write to info@x.com — the general inbox")
    is not a fact about the company: dropped from stored text fields."""
    if not text:
        return text
    from shared.orchestration.outreach import _OPERATOR_NOTE
    return None if _OPERATOR_NOTE.search(text) else text


async def scrub_notes() -> int:
    """Drop operator notes stored as a company's ``fit_reason`` (todo 19: the filter stops
    them reaching a buyer; the data still held them). Returns records changed."""
    directory = await get_directory()
    changed = 0
    for role in ("buyer", "supplier"):
        for rec in await directory.list(role, limit=100_000):
            cleaned = scrub_operator_note(rec.fit_reason)
            if cleaned != rec.fit_reason:
                await directory.replace(rec.model_copy(update={"fit_reason": cleaned}))
                changed += 1
    return changed


async def with_open_opportunities(rows: list[CounterpartyRecord]) -> list[CounterpartyRecord]:
    """Copies of ``rows`` with ``open_opportunity_ids``: which of each company's
    opportunities the radar lists now. ``opportunity_ids`` is history — an opportunity
    expires (1 to 7 days), becomes a deal, or is replaced by a newer scan of its
    corridor, and the id stays on the record. Never raises: unknown stays ``None``."""
    if not any(r.opportunity_ids for r in rows):
        return [r.model_copy(update={"open_opportunity_ids": []}) for r in rows]
    try:
        from . import service  # imported here: service imports this module
        open_ids = {o.opportunity_id for o in await service.open_opportunities(limit=500)}
    except Exception as exc:  # noqa: BLE001 - the directory still lists without it
        logger.warning("Directory: open opportunities not readable: %s", exc)
        return rows
    return [r.model_copy(update={"open_opportunity_ids": [i for i in r.opportunity_ids if i in open_ids]})
            for r in rows]


async def list_counterparties(role: str, **filters: Any) -> list[CounterpartyRecord]:
    # Cleaned on read, so a name / role fix shows at once; POST /trade-min/directory/clean stores it.
    rows = [clean_record(r) for r in await (await get_directory()).list(role, **filters)]
    return await with_open_opportunities(rows)
