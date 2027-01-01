"""Product catalogue + corridors — what PortLess actually sells, and where.

Until now the scanner's HS codes and markets were constants in
``services/trade_min/config.py`` and the actors' product keywords came from a
static map in ``shared/connectors/trade_intel.py``. The catalogue is the
operator-editable version of both (Catalogue page, ``GET/PUT
/trade-min/catalogue``), persisted in Mongo (``catalogue`` collection) with an
in-memory fallback:

  ProductLine
    hs_code            6-digit HS code (the scan key)
    name               plain product name used as the search keyword
    products           trade words of the product (a supplier's site is checked against them)
    markets            ISO-2 destination markets for this product
    seller_profile     typical seller of the product (kept in the knowledge memory)
    default_quantity_mt / min_order_mt
    active             inactive lines are kept but not scanned

With at least one active line, ``POST /trade-min/scan`` without explicit
codes/markets scans the catalogue, Phase 2/4 keywords come from it, and the
Apify inputs (``products``, ``sellerProfile``, ``goalDescription``) are built
from it. Empty catalogue → the config defaults keep working.
"""
from __future__ import annotations

import logging
from datetime import datetime, timezone
from typing import Any

from pydantic import BaseModel, Field

logger = logging.getLogger(__name__)

_COLLECTION = "catalogue"
_DOC_ID = "global"


class ProductLine(BaseModel):
    product_id: str
    hs_code: str = Field(min_length=4, max_length=10)
    name: str
    products: list[str] = Field(default_factory=list)
    markets: list[str] = Field(default_factory=list)
    seller_profile: str | None = None
    default_quantity_mt: float | None = None
    min_order_mt: float | None = None
    active: bool = True
    notes: str | None = None
    container_mt: float | None = None
    """Tonnes of this product (in its usual packing) in one 20' container; the radar's
    margin per container and default lot use it (else 20 MT)."""
    container_type: str | None = None
    """``dry`` (default) or ``reefer`` (fresh produce) — reefer freight is dearer."""
    export_certificates: list[str] = Field(default_factory=list)
    """Extra certificates this product needs before shipment (export_certs.KINDS keys)."""
    m3_per_mt: float | None = None
    """Stowage factor (m³ one tonne takes when packed): decides whether a 40' HC carries more
    than a 40' dry or the cargo is weight-limited (shared/orchestration/container_choice.py)."""
    local_names: dict[str, str] = Field(default_factory=dict)
    """The product's name per language (``{"de": "Zwiebeln", "ar": "بصل"}``) for the buyer search
    in the market's own language (shared/search_terms.py). Entered and checked by staff."""
    import_requirements: dict[str, list[str]] = Field(default_factory=dict)
    """What the destination needs before the goods arrive, per ISO-2 market or ``*`` for
    every market: e.g. ``{"US": ["FDA food-facility registration", "FDA prior notice"],
    "*": ["phytosanitary certificate"]}``. Shown on the radar row."""
    attributes: list[dict[str, Any]] = Field(default_factory=list)
    """Specification template (shared/product_spec.SpecAttribute): what defines a tradeable lot —
    ``[{"key": "variety", "values": ["red", "pink"], "question": "Which variety?"}, ...]``."""
    hs8_codes: list[str] = Field(default_factory=list)
    """8-digit ITC-HS codes of this exact product (the 6-digit code mixes different goods)."""
    synonyms: list[str] = Field(default_factory=list)
    """Other names for the same product ("shallot", "big onion"); a reply or a search naming one
    maps to this line."""
    form: str | None = None
    """``fresh`` / ``dried`` / ``processed`` — each form is its own product line."""
    quality_requirements: dict[str, list[str]] = Field(default_factory=dict)
    """Market quality rules per ISO-2 market or ``*`` (pesticide MRLs, phytosanitary, labelling):
    they become the QC booking comments and the packing spec notes (todo 13.6)."""


class Catalogue(BaseModel):
    products: list[ProductLine] = Field(default_factory=list)
    updated_by: str | None = None
    updated_at: datetime | None = None


_state = Catalogue()
_loaded = False


def _mongo_collection():
    try:
        from shared.config import settings
        if not settings.mongo_uri:
            return None
        from shared.mongo import get_client
        client: Any = get_client(settings.mongo_uri)
        return client[settings.mongo_db_name][_COLLECTION]
    except Exception as exc:  # noqa: BLE001
        logger.warning("Catalogue: Mongo unavailable (%s) — in-memory only", exc)
        return None


async def load_catalogue() -> Catalogue:
    global _state, _loaded
    col = _mongo_collection()
    if col is not None:
        try:
            doc = await col.find_one({"_id": _DOC_ID})
            if doc:
                doc.pop("_id", None)
                _state = Catalogue(**doc)
        except Exception as exc:  # noqa: BLE001
            logger.warning("Catalogue: could not load: %s", exc)
    _loaded = True
    if _state.products:
        logger.info("Catalogue: %d product line(s) loaded", len(_state.products))
    return _state


def get_catalogue() -> Catalogue:
    return _state


async def set_catalogue(products: list[ProductLine] | list[dict[str, Any]], updated_by: str = "operator") -> Catalogue:
    """Replace the product list. A field the caller did not send keeps its stored value, so an editor
    that knows only some of the fields does not empty the others."""
    global _state
    await load_catalogue()  # what is kept is the stored list, not this instance's older copy
    stored = {p.product_id: p for p in _state.products}
    lines: list[ProductLine] = []
    seen: set[str] = set()
    for raw in products:
        line = raw if isinstance(raw, ProductLine) else ProductLine(**raw)
        old = stored.get(line.product_id)
        if old is not None:
            line = old.model_copy(update={f: getattr(line, f) for f in line.model_fields_set})
        line.hs_code = "".join(ch for ch in line.hs_code if ch.isdigit())
        if len(line.hs_code) < 4:
            raise ValueError(f"HS code {raw!r} must have at least 4 digits")
        line.markets = sorted({m.strip().upper()[:2] for m in line.markets if m and m.strip()})
        line.products = [p.strip() for p in line.products if p and p.strip()]
        if not line.name.strip():
            raise ValueError(f"product line {line.product_id} needs a name")
        if line.product_id in seen:
            raise ValueError(f"duplicate product_id {line.product_id}")
        seen.add(line.product_id)
        lines.append(line)
    _state = Catalogue(products=lines, updated_by=updated_by, updated_at=datetime.now(timezone.utc))
    col = _mongo_collection()
    if col is not None:
        try:
            await col.replace_one({"_id": _DOC_ID}, {"_id": _DOC_ID, **_state.model_dump(mode="json")}, upsert=True)
        except Exception as exc:  # noqa: BLE001
            logger.error("Catalogue: persisting failed (kept in memory): %s", exc)
    logger.info("Catalogue: %d product line(s) saved by %s", len(lines), updated_by)
    return _state


# ---------------------------------------------------------------------------
# Lookups used by the scanner, the actors and the outreach e-mails
# ---------------------------------------------------------------------------

def active_lines() -> list[ProductLine]:
    return [p for p in _state.products if p.active]


def line_for(hs_code: str) -> ProductLine | None:
    hs = (hs_code or "").strip()
    best: ProductLine | None = None
    for p in _state.products:
        if hs == p.hs_code or hs.startswith(p.hs_code) or p.hs_code.startswith(hs[:4]):
            if best is None or len(p.hs_code) > len(best.hs_code):
                best = p
    return best


def product_name_for(hs_code: str) -> str | None:
    line = line_for(hs_code)
    return line.name if line else None


def products_for(hs_code: str) -> list[str]:
    line = line_for(hs_code)
    if not line:
        return []
    names = list(line.products) or [line.name]
    return names + [s for s in line.synonyms if s and s not in names]


def line_for_name(text: str | None) -> ProductLine | None:
    """The line whose name or synonym appears in the text (longest name wins) — "shallot" maps
    to the onion line when staff listed it as a synonym."""
    import re
    t = " " + " ".join((text or "").lower().split()) + " "
    best: tuple[int, ProductLine] | None = None
    for p in _state.products:
        for name in [p.name, *p.synonyms, *p.products]:
            n = " ".join((name or "").lower().split())
            if n and re.search(r"(?<![a-z])" + re.escape(n) + r"(?![a-z])", t):
                if best is None or len(n) > best[0]:
                    best = (len(n), p)
    return best[1] if best else None


def line_for_hs8(code: str | None) -> ProductLine | None:
    digits = "".join(ch for ch in str(code or "") if ch.isdigit())
    if len(digits) >= 8:
        for p in _state.products:
            if digits[:8] in p.hs8_codes:
                return p
    return line_for(digits[:6]) if digits else None


def quality_requirements_for(hs_code: str, market: str | None) -> list[str]:
    """Market quality rules for the product: market-specific first, then ``*``."""
    line = line_for(hs_code)
    if not line:
        return []
    m = (market or "").upper()
    return list(dict.fromkeys([*line.quality_requirements.get(m, []), *line.quality_requirements.get("*", [])]))


def default_quantity_for(hs_code: str) -> float | None:
    line = line_for(hs_code)
    return line.default_quantity_mt if line else None


def container_for(hs_code: str) -> tuple[float | None, str | None]:
    """(MT per 20' container, ``dry`` / ``reefer``) for the product, when the catalogue says: as entered,
    or for bulky goods from the m3 a tonne takes (33 m3 in a 20' box)."""
    line = line_for(hs_code)
    if line is None:
        return None, None
    bulky = round(33.0 / line.m3_per_mt, 2) if line.m3_per_mt and line.m3_per_mt > 1.65 else None
    return line.container_mt or bulky, line.container_type


def import_requirements_for(hs_code: str, market: str) -> list[str]:
    """The destination's requirements for the product: market-specific first, then ``*``."""
    line = line_for(hs_code)
    if not line:
        return []
    reqs = line.import_requirements or {}
    out = list(reqs.get((market or "").upper(), [])) + list(reqs.get("*", []))
    return list(dict.fromkeys(out))


def scan_defaults() -> tuple[list[str], list[str]] | None:
    """(hs_codes, markets) from the active catalogue, or None when empty."""
    lines = active_lines()
    if not lines:
        return None
    codes = sorted({p.hs_code for p in lines})
    markets = sorted({m for p in lines for m in p.markets})
    return codes, markets


def corridors() -> list[dict[str, Any]]:
    return [
        {"hs_code": p.hs_code, "name": p.name, "market": m}
        for p in active_lines() for m in (p.markets or [])
    ]


def reset_for_tests() -> None:
    global _state, _loaded
    _state = Catalogue()
    _loaded = False
