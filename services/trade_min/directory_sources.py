"""More buyers and suppliers from list actors: trade fairs, exporter registers, B2B listings, associations.

``run(connector, hs_code, market)`` calls one list actor (those switched on in
``apify_more.VERIFIED``) and ``ingest`` puts its companies into the directory with the source as the
actor names it (``trade_fair:<fair>``, ``registry:<board>``, ``b2b:<site>``, ``association:<name>``), unverified
until the normal check runs:

- **suppliers** keep their registration number (A.9 — the registry check verifies it), GSTIN, listed
  price (A.10: into the price book as ``supplier_listed``, half the weight of a quote), MOQ;
- **buyers** keep association membership, and any import figures the source gives; a forwarder is skipped
  (real import records come from staff uploads: ``customs_records``).

``weekly`` (deal watcher, ``DIRECTORY_SOURCES_ENABLED`` — pinned off in tests) runs every list actor for
the catalogue's products and markets.
"""
from __future__ import annotations

import logging
import os
from datetime import datetime, timedelta, timezone
from typing import Any

logger = logging.getLogger(__name__)

LIST_CONNECTORS = ("apify_trade_fairs", "apify_exporter_registries", "apify_india_b2b", "apify_association_members")
SUPPLIER_CONNECTORS = ("apify_exporter_registries", "apify_india_b2b")
_last: dict[str, datetime] = {}


def enabled() -> bool:
    return os.getenv("DIRECTORY_SOURCES_ENABLED", "true").strip().lower() not in ("0", "false", "no", "off")


def record_for(c: dict[str, Any], hs_code: str, market: str | None, now: datetime) -> Any:
    """Pure-ish: one actor company → a directory record (None for a forwarder or a nameless row)."""
    from .directory import record_key
    from .schemas import CounterpartyRecord
    name = (c.get("name") or "").strip()
    if not name or "forwarder" in (c.get("flags") or []):
        return None
    role = "supplier" if c.get("role") == "supplier" else "buyer"
    country = (c.get("country") or ("IN" if role == "supplier" else market) or "").upper() or None
    volume = c.get("annual_volume_mt") or c.get("shipments_12m")
    return CounterpartyRecord(
        id=record_key(role, name, c.get("website")), role=role, name=name, country=country, email=c.get("email"),
        phone=c.get("phone"), website=c.get("website"), address=c.get("address"), contact_url=c.get("evidence_url"),
        source=c.get("source") or "list", sources=[c.get("source") or "list"], hs_codes=[hs_code],
        markets=[market.upper()] if market else [], gstin=c.get("gstin"),
        estimated_fob_price_usd=c.get("price_usd_per_mt") if role == "supplier" else None,
        annual_volume_mt=c.get("annual_volume_mt"), shipments_12m=c.get("shipments_12m"),
        last_import_date=c.get("last_import_date"), typical_shipment_mt=c.get("typical_shipment_mt"),
        frequency_days=c.get("frequency_days"), current_suppliers=c.get("current_suppliers") or [],
        volume_source=c.get("source") if volume else None,
        flags=list(dict.fromkeys([*(c.get("flags") or []),
                                  *([f"registration:{c['registration_number']}"] if c.get("registration_number") else [])])),
        last_outcome=f"found by {c.get('source')}", first_seen_at=now, last_seen_at=now,
    )


async def ingest(companies: list[dict[str, Any]], hs_code: str, market: str | None) -> dict[str, Any]:
    """Companies → directory records; listed supplier prices → the price book. Never raises."""
    from shared import pricebook
    from shared.orchestration.trade_costs import exw_to_fob
    from .directory import get_directory
    store = await get_directory()
    now = datetime.now(timezone.utc)
    out = {"stored": 0, "skipped": 0, "prices": 0}
    month_ago = now - timedelta(days=30)
    listed = {(o.counterparty_id, o.price_usd_per_mt) for o in await pricebook.observations(hs_code, "supplier")
              if o.kind == "supplier_listed" and pricebook._aware(o.observed_at) > month_ago}  # noqa: SLF001
    for c in companies:
        try:
            rec = record_for(c, hs_code, market, now)
            if rec is None:
                out["skipped"] += 1
                continue
            await store.upsert(rec)
            out["stored"] += 1
            if rec.role == "supplier" and c.get("price_usd_per_mt"):
                # A listing is the price at the seller's door; the book keeps FOB. Read again unchanged, it is
                # the same observation, not a second one.
                fob = exw_to_fob(float(c["price_usd_per_mt"]), "EXW")
                if (rec.id, fob) in listed:
                    continue
                listed.add((rec.id, fob))
                if await pricebook.record(pricebook.PriceObservation(
                        hs_code=hs_code, side="supplier", kind="supplier_listed", price_usd_per_mt=fob,
                        counterparty_id=rec.id, note=f"listed on {c.get('source')}")):
                    out["prices"] += 1
        except Exception as exc:  # noqa: BLE001
            logger.debug("DirectorySources: %s not stored: %s", c.get("name"), exc)
            out["skipped"] += 1
    return out


async def run(connector: str, hs_code: str, market: str | None, *, products: list[str] | None = None) -> dict[str, Any]:
    from shared.connectors.registry import get_connector
    res = await get_connector(connector).quote({"products": products or [], "hs_codes": [hs_code],
                                                "countries": [market] if market else []})
    if res.get("stub"):
        return {"connector": connector, "stub": True}
    return {"connector": connector, **(await ingest(res.get("companies", []), hs_code, market))}


async def weekly(now: datetime | None = None) -> dict[str, Any] | None:
    if not enabled():
        return None
    now = now or datetime.now(timezone.utc)
    if _last.get("run") and now - _last["run"] < timedelta(days=7):
        return None
    _last["run"] = now
    from shared import catalogue
    out: list[dict[str, Any]] = []
    for line in catalogue.active_lines():
        name = getattr(line, "name", "") or ""
        for i, market in enumerate(getattr(line, "markets", None) or [None]):
            # Indian suppliers do not depend on the market: one run per product, not one per market.
            for conn in (LIST_CONNECTORS if i == 0 else [c for c in LIST_CONNECTORS if c not in SUPPLIER_CONNECTORS]):
                try:
                    out.append(await run(conn, str(line.hs_code), market, products=[name] if name else []))
                except Exception as exc:  # noqa: BLE001
                    out.append({"connector": conn, "error": str(exc)[:200]})
    return {"runs": out}


def potential(rec: Any, today: Any = None) -> dict[str, Any] | None:
    """Pure: a buyer's yearly potential and reorder timing from its own import pattern (todo 16.3 / 15.4)
    — annual MT (stated, else typical lot × 365 / frequency, else shipments × typical lot), the next
    order it is due, and ``ranking.reorder_probability`` from the days since the last import."""
    from datetime import date
    from .ranking import reorder_probability
    freq = getattr(rec, "frequency_days", None)
    lot = getattr(rec, "typical_shipment_mt", None)
    annual = getattr(rec, "annual_volume_mt", None)
    if not annual and lot and freq:
        annual = round(lot * 365.0 / freq, 1)
    if not annual and lot and getattr(rec, "shipments_12m", None):
        annual = round(lot * rec.shipments_12m, 1)
    if not annual and not freq:
        return None
    out: dict[str, Any] = {"annual_mt": annual, "basis": getattr(rec, "volume_source", None) or "import records",
                           "next_order_due": None, "reorder_probability": None}
    last = getattr(rec, "last_import_date", None)
    if last and freq:
        today = today or datetime.now(timezone.utc).date()
        last_d = date.fromisoformat(str(last)[:10])
        out["next_order_due"] = (last_d + timedelta(days=freq)).isoformat()
        out["reorder_probability"] = reorder_probability((today - last_d).days, freq)
    return out


def reset_for_tests() -> None:
    _last.clear()
