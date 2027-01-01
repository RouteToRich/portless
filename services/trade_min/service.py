"""Trade-Min service — 5-phase Global Opportunity Discovery pipeline (§10).

Phase 1: Historical demand  — Comtrade, Volza, ImportGenius, Trademo (concurrent)
Phase 2: Live demand signals — AlibabaRFQ, GDELT, EuTED (concurrent)
Phase 3: Tariff gate        — MacMap (sequential; hard-discard net gap < 1 %)
Phase 4: Seller discovery   — IndiaMART, TradeIndia (concurrent)
Phase 5: Confidence + assemble + MongoDB persist + opportunity.detected event

Each phase's output is the explicit typed input to the next phase.
No shared mutable state between phases.

Connector resilience
--------------------
Every connector call goes through ``_safe_quote()``, which:
  - catches KeyError when env credentials are missing (graceful skip)
  - catches all network / API errors (logs warning, returns None)
  - never propagates exceptions into asyncio.gather
"""
from __future__ import annotations

import asyncio
import contextvars
import logging
import os
import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any
from uuid import uuid4

from shared.bus import get_publisher
from shared.domain.events import DomainEvent, EventTopic

from . import directory, freight_lanes, pair_match, profit, quality, ranking, scan_reports, start_check, validation
from .cache import cache_get, cache_set, make_cache_key
from .config import DEFAULT_CONFIG, TradeMinConfig, settings
from .repository import get_repository
from .schemas import (
    BuyerSignal,
    DemandSignal,
    EnrichedOpportunity,
    MatchEngineSeed,
    ScanCorridorResult,
    ScanRequest,
    SellerCandidate,
    TariffData,
)

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Static lookup tables
# ---------------------------------------------------------------------------

_ISO2_TO_M49: dict[str, str] = {
    "ES": "724", "DE": "276", "US": "842", "AE": "784", "GB": "826",
    "FR": "250", "IT": "380", "NL": "528", "PL": "616", "AU": "036",
    "CA": "124", "JP": "392", "SG": "702", "CN": "156", "BE": "056",
    "CH": "756", "SA": "682", "SE": "752", "DK": "208", "NO": "578",
    "AT": "040", "PT": "620", "IE": "372", "FI": "246", "TR": "792",
    "ZA": "710", "BR": "076", "MX": "484", "KR": "410", "TH": "764",
    "MY": "458", "EG": "818", "NG": "566", "AR": "032",
}

_COUNTRY_VAT_PCT: dict[str, float] = {
    "DE": 7.0,  "FR": 5.5,  "ES": 10.0, "IT": 10.0, "GB": 0.0,
    "NL": 9.0,  "BE": 6.0,  "PL": 8.0,  "SE": 12.0, "DK": 25.0,
    "NO": 15.0, "FI": 14.0, "CH": 2.5,  "AT": 10.0, "PT": 6.0,
    "IE": 13.5, "US": 0.0,  "CA": 5.0,  "AU": 10.0, "JP": 8.0,
    "SG": 9.0,  "AE": 5.0,  "SA": 15.0, "CN": 9.0,  "KR": 10.0,
    "BR": 12.0, "MX": 0.0,  "ZA": 15.0, "EG": 14.0, "NG": 7.5,
    "TR": 8.0,  "TH": 7.0,  "MY": 6.0,  "AR": 21.0, "IN": 0.0,
}

_STATE_TO_PORT_KM: dict[str, float] = {
    "Tamil Nadu": 50.0,       # Chennai / Ennore
    "Maharashtra": 80.0,      # JNPT / Mumbai
    "Gujarat": 120.0,         # Mundra / Kandla
    "Andhra Pradesh": 100.0,  # Visakhapatnam
    "Karnataka": 150.0,       # Mangalore / New Mangalore
    "Kerala": 80.0,           # Kochi / Cochin
    "West Bengal": 60.0,      # Kolkata / Haldia
    "Odisha": 100.0,          # Paradip
    "Goa": 50.0,              # Mormugao
    "Telangana": 320.0,
    "Rajasthan": 500.0,
    "Punjab": 600.0,
    "Haryana": 650.0,
    "Uttar Pradesh": 700.0,
    "Madhya Pradesh": 800.0,
    "Delhi": 650.0,
    "Bihar": 900.0,
}

_HS_COMPETITOR_ORIGINS: dict[str, list[str]] = {
    "0904": ["Vietnam", "Brazil", "Indonesia"],
    "0902": ["China", "Sri Lanka", "Kenya"],
    "0910": ["Guatemala", "Vietnam", "Tanzania"],
    "1001": ["Russia", "Ukraine", "Canada"],
    "2905": ["China", "Germany"],
}

_EU_MARKETS = frozenset({
    "DE", "FR", "ES", "IT", "NL", "PL", "BE", "AT",
    "SE", "DK", "FI", "IE", "PT", "HU", "CZ", "RO",
})

# Phase-1 demand sources — FREE official statistics only.
#   comtrade — global, authoritative (UN); census — US high-resolution.
# (The paid Volza / Trademo / ImportGenius sources were retired; see
#  workflow-implementation.md → "Replaced / Legacy Trade-Min connectors".)
_P1_WEIGHTS: dict[str, float] = {
    "comtrade": 0.70,
    "census":   0.30,
    "national": 0.30,
    # PortLess's own export-market actor (UN Comtrade data + the market's real
    # unit value per kg) — see shared/connectors/apify.py.
    "apify_export_markets": 0.40,
}


# ---------------------------------------------------------------------------
# Inter-phase containers
# ---------------------------------------------------------------------------

@dataclass
class _Phase1Result:
    demand_signals: list[DemandSignal] = field(default_factory=list)
    buyer_signals: list[BuyerSignal] = field(default_factory=list)
    demand_index: float = 0.0
    gross_price_gap_pct: float = 0.0
    active_connectors: int = 0
    source: str = ""
    """The demand source that answered; empty when no live source did."""
    price_gap_measured: bool = False
    """True when a source measured the corridor's price gap (never estimated)."""
    price_benchmark_usd_per_mt: float | None = None
    """Market unit value per MT (export-market actor) — the real buyer price anchor."""
    price_benchmark_source: str | None = None
    market_avg_usd_per_mt: float | None = None
    india_to_market_usd_per_mt: float | None = None
    india_world_fob_usd_per_mt: float | None = None
    import_value_usd: float | None = None
    import_growth_pct: float | None = None
    india_share_pct: float | None = None
    competitors: list[dict] = field(default_factory=list)
    india_price_advantage_pct: float | None = None
    data_period: str | None = None
    market_data_flags: list[str] = field(default_factory=list)


@dataclass
class _Phase2Result:
    demand_signals: list[DemandSignal] = field(default_factory=list)
    buyer_signals: list[BuyerSignal] = field(default_factory=list)
    active_rfq_count: int = 0
    active_tender_count: int = 0
    disruption_detected: bool = False


# ---------------------------------------------------------------------------
# Connector access — cached, never raises
# ---------------------------------------------------------------------------

_connector_cache: dict[str, object | None] = {}


def _build_connector(name: str) -> object | None:
    """Build and cache a connector.  Returns None (and logs) on missing creds."""
    if name in _connector_cache:
        return _connector_cache[name]
    try:
        from shared.connectors.registry import get_connector
        conn = get_connector(name)
        _connector_cache[name] = conn
        return conn
    except KeyError as exc:
        logger.warning(
            "Connector %r skipped — missing env var %s. "
            "Add the credential to the repository-root .env to enable this data source.",
            name, exc,
        )
        # Do NOT cache None here so the connector is retried if env var is later set.
        return None
    except Exception as exc:
        logger.error("Connector %r failed to initialise: %s", name, exc)
        return None


# In-flight calls to cached connectors, keyed by request: corridors scanned in
# parallel ask the same question (the supplier search is per product, not per
# market; the worldwide search too) — one paid actor run answers all of them.
_INFLIGHT: dict[str, "asyncio.Future[dict | None]"] = {}


async def _safe_quote(name: str, req: dict) -> dict | None:
    """``_quote_once`` with identical concurrent calls to a cached connector
    coalesced into one live call."""
    if not DEFAULT_CONFIG.cache_ttl_seconds.get(name):
        return await _quote_once(name, req)
    key = make_cache_key(name, req)
    pending = _INFLIGHT.get(key)
    if pending is not None and not pending.done():
        return await asyncio.shield(pending)
    task = asyncio.ensure_future(_quote_once(name, req))
    _INFLIGHT[key] = task
    try:
        return await asyncio.shield(task)
    finally:
        if _INFLIGHT.get(key) is task:
            _INFLIGHT.pop(key, None)


def _refine(name: str, result: Any) -> Any:
    """Re-apply the company-search filters / name cleanup to a result — cached
    rows were normalised by whatever code ran when they were fetched."""
    if name == "apify_company_search" and isinstance(result, dict) and result.get("companies"):
        from shared.connectors.apify import refine_companies
        companies = refine_companies(result["companies"])
        return {**result, "companies": companies, "total": len(companies)}
    return result


async def _quote_once(name: str, req: dict) -> dict | None:
    return _refine(name, await _quote_raw(name, req))


async def _quote_raw(name: str, req: dict) -> dict | None:
    """Call connector.quote(req) and return the result, or None on any failure.

    Handles:
      - Raw-response caching for slow-changing sources (Comtrade, MacMap) to
        conserve API quota — a cache hit short-circuits the live call.
      - Missing credentials (KeyError in connector __init__)
      - Network timeouts, API errors, unexpected exceptions
    """
    ttl = DEFAULT_CONFIG.cache_ttl_seconds.get(name)
    cache_key: str | None = None
    if ttl and settings.trade_cache_enabled:
        cache_key = make_cache_key(name, req)
        cached = await cache_get(cache_key)
        if cached is not None:
            logger.debug("Connector %r cache hit (%s)", name, cache_key)
            return cached

    conn = _build_connector(name)
    if conn is None:
        return None
    try:
        result = await conn.quote(req)  # type: ignore[union-attr]
    except Exception as exc:
        logger.warning("Connector %r quote() failed: %s", name, exc)
        return None

    # A stub ("nothing ran": no Apify token, run budget used up) is not an answer —
    # caching it would hide the real result for the whole TTL once the token works.
    if cache_key is not None and isinstance(result, dict) and result and not result.get("stub"):
        await cache_set(cache_key, name, result, ttl)  # type: ignore[arg-type]
    return result


async def _noop() -> None:
    """Placeholder awaitable for connectors that do not apply to this market."""
    return None


# Product names the operator picked for the scan in progress (ScanRequest.product_names);
# a context variable so concurrent scans never see each other's names.
_SCAN_PRODUCT_NAMES: contextvars.ContextVar[dict[str, str]] = contextvars.ContextVar("scan_product_names", default={})


def _pitch(text: object) -> str | None:
    """The contact finder's line when it is a sentence for the buyer, not its note to
    the operator ("Write to info@x.com — the general inbox …")."""
    from shared.orchestration.outreach import usable_pitch
    return usable_pitch(text) or None


def _scan_name(hs_code: str) -> str | None:
    name = (_SCAN_PRODUCT_NAMES.get().get(str(hs_code).strip()) or "").strip()
    return name or None


def _keyword_for(hs_code: str) -> str:
    """Search keyword for an HS code: the product name picked for this scan, else the
    catalogue's product name when the operator defined one, else the static HS → keyword map."""
    picked = _scan_name(hs_code)
    if picked:
        return picked
    try:
        from shared import catalogue
        name = catalogue.product_name_for(hs_code)
        if name:
            return name
    except Exception:  # noqa: BLE001
        pass
    from shared.connectors.trade_intel import hs_keyword
    kw = hs_keyword(hs_code)
    if kw == str(hs_code) or not kw:
        # no curated keyword: a term from the official description beats a bare number
        from shared import hs_names
        return hs_names.search_name(hs_code) or kw
    return kw


def _web_searchable(keyword: str) -> bool:
    """A web search for "<keyword> importers, AE" only finds companies when the
    keyword is a product name — a bare HS number ("100630") returns pump models and
    directories. Add the product to the catalogue (PUT /trade-min/catalogue) or the
    static HS → keyword map to search it."""
    return bool(keyword) and not keyword.replace(".", "").isdigit()


def _products_for(hs_code: str) -> list[str]:
    """Bill-of-lading / RFQ words the PortLess actors search for."""
    picked = _scan_name(hs_code)
    if picked:
        return [picked]
    try:
        from shared import catalogue
        words = catalogue.products_for(hs_code)
        if words:
            return words
    except Exception:  # noqa: BLE001
        pass
    return [_keyword_for(hs_code)]


def _site_words(hs_code: str, keyword: str) -> list[str]:
    """The product's names the company search looks for on each site (its ``product_range``)."""
    from . import quality
    words = quality.search_words(keyword, _products_for(hs_code))
    try:
        from shared import catalogue
        line = catalogue.line_for(hs_code)
        words += [v for v in (getattr(line, "local_names", None) or {}).values() if v]
    except Exception:  # noqa: BLE001
        pass
    return list(dict.fromkeys(words))[:12]


def _new_opportunity_id() -> str:
    return f"OPP-{uuid4().hex[:12].upper()}"


# ---------------------------------------------------------------------------
# Phase 1 — Historical demand
# ---------------------------------------------------------------------------

async def _phase1_historical_demand(
    hs_code: str,
    market: str,
    config: TradeMinConfig,
) -> _Phase1Result:
    now = datetime.now(timezone.utc)
    prev_year = str(now.year - 1)

    from shared.connectors import national_trade
    national_name = national_trade.source_for(market) if national_trade.enabled() else None
    comtrade_r, census_r, markets_r, national_r = await asyncio.gather(
        _safe_quote("comtrade", {
            "hs_code": hs_code,
            "period": prev_year,
            "reporter_code": _ISO2_TO_M49.get(market, ""),
            "flow_code": "M",
            "partner_code": "356",
        }),
        # US Census augments Comtrade for the US market (returns empty otherwise,
        # or is skipped entirely when CENSUS_API_KEY is unset).
        _safe_quote("census", {
            "hs_code": hs_code,
            "market": market,
        }),
        # PortLess's export-market actor: UN Comtrade demand for this HS code
        # across markets + what each market pays per kg (buyer price benchmark).
        _safe_quote("apify_export_markets", {
            "hs_code": hs_code,
            "exporter_country": "IN",
            "markets": [market],
        }),
        # National statistics (UK HMRC / Eurostat Comext): monthly value AND weight, so a
        # market with a Comtrade value but no quantity still gets a unit price (todo 17.1).
        _safe_quote(national_name, {"hs_code": hs_code, "market": market, "months": 12,
                                    "hs8_codes": _hs8_for(hs_code)})
        if national_name else _noop(),
    )

    result = _Phase1Result()
    active_weights: dict[str, float] = {}
    connector_data: dict[str, dict] = {}

    for cname, r in [
        ("comtrade", comtrade_r),
        ("census", census_r),
    ]:
        if r is not None and (r.get("records") or r.get("total_records")):
            active_weights[cname] = _P1_WEIGHTS[cname]
            connector_data[cname] = r

    national = national_r if (national_r and national_r.get("quantity_mt")) else None
    if national is None and census_r and census_r.get("unit_value_usd_per_mt") and census_r.get("quantity_mt"):
        # US Census monthly value and weight: the same merge rule as the national sources
        national = {**census_r, "source": "census"}
    if national is not None:
        # recent monthly imports with a quantity = live demand even when Comtrade has nothing
        active_weights["national"] = _P1_WEIGHTS["national"]
        connector_data["national"] = national

    market_row = _pick_market_row(markets_r, market)
    if market_row is not None:
        active_weights["apify_export_markets"] = _P1_WEIGHTS["apify_export_markets"]
        connector_data["apify_export_markets"] = market_row

    result.active_connectors = len(active_weights)

    if result.active_connectors < config.phase1_min_connectors:
        # No live demand source answered: no opportunity is built on invented
        # numbers. The corridor's buyers / suppliers are still searched and kept.
        logger.info(
            "Phase 1: no live demand data for %s×%s (%d/%d sources) — no opportunity",
            hs_code, market, result.active_connectors, config.phase1_min_connectors,
        )
        from . import india_exports
        india_exports.apply_to_phase1(result, hs_code, market, now)  # mirror data still gives an India price
        return result

    # Normalise weights among responding connectors
    total_w = sum(active_weights.values())
    norm_weights = {k: v / total_w for k, v in active_weights.items()}

    scores: list[tuple[str, float]] = []  # (connector, weighted_score)

    for cname in ("comtrade", "census"):
        if cname not in connector_data:
            continue
        score, signals, buyers, gap = _extract_comtrade(
            connector_data[cname], hs_code, market, now, source=cname
        )
        scores.append((cname, score * norm_weights[cname]))
        result.demand_signals.extend(signals)
        result.buyer_signals.extend(buyers)
        # CIF vs FOB of the same import records is the freight + insurance
        # mark-up, not a margin: shown as a gap only when nothing better exists,
        # and never counted as measured (no opportunity is built on it alone).
        if gap and result.gross_price_gap_pct == 0.0:
            result.gross_price_gap_pct = gap

    if "apify_export_markets" in connector_data:
        row = connector_data["apify_export_markets"]
        score, signals, benchmark, gap = _extract_export_market(row, hs_code, market, now)
        scores.append(("apify_export_markets", score * norm_weights["apify_export_markets"]))
        result.demand_signals.extend(signals)
        result.price_benchmark_usd_per_mt = benchmark
        result.price_benchmark_source = (
            ("apify_export_markets:india" if row.get("exporter_unit_value_usd_per_mt") else "apify_export_markets")
            if benchmark else None)
        _corridor_facts(result, row)
        # The actor's gap (what the market pays for India's goods vs India's own
        # export price) is the one measured on the real corridor.
        if gap:
            result.gross_price_gap_pct = gap
            result.price_gap_measured = True

    if "national" in connector_data:
        nat = connector_data["national"]
        qty = float(nat.get("quantity_mt") or 0.0)
        score = min(100.0, qty / 5000.0 * 100.0)  # 5,000 MT in 12 months = a full score
        scores.append(("national", score * norm_weights["national"]))
        result.demand_signals.append(DemandSignal(
            source=nat["source"], signal_type="historical", urgency_tier=1, normalized_value=round(score, 2),
            weight=norm_weights["national"],
            raw_summary=(f"{qty:,.0f} MT imported in {len(nat.get('months') or [])} months "
                         f"({nat['source']}, to {nat.get('data_period')})"),
            fetched_at=now,
        ))
        # One merge rule for every source (todo 17.1): the freshest figure with a quantity is the
        # buyer anchor; the source and its month are recorded; a second source more than
        # SOURCE_DISAGREE_PCT (25) apart is flagged rather than silently ignored.
        anchor = nat.get("india_unit_value_usd_per_mt") or nat.get("unit_value_usd_per_mt")
        if anchor:
            current = result.price_benchmark_usd_per_mt
            if current and abs(anchor - current) / max(anchor, current) * 100.0 > _disagree_pct():
                result.market_data_flags = [*result.market_data_flags, "sources_disagree"]
            if not current or _period_key(nat.get("data_period")) > _period_key(result.data_period):
                result.price_benchmark_usd_per_mt = anchor
                result.price_benchmark_source = (f"{nat['source']}:india" if nat.get("india_unit_value_usd_per_mt")
                                                 else nat["source"])
                result.data_period = nat.get("data_period") or result.data_period
        if not result.market_avg_usd_per_mt and nat.get("unit_value_usd_per_mt"):
            result.market_avg_usd_per_mt = nat["unit_value_usd_per_mt"]
        if not result.india_to_market_usd_per_mt and nat.get("india_unit_value_usd_per_mt"):
            result.india_to_market_usd_per_mt = nat["india_unit_value_usd_per_mt"]

    # India's own export statistics (A.1): the fresher India price, flags, and mirror data when the
    # market's own figures are missing or older than two years (india_exports.py).
    from . import india_exports
    india_exports.apply_to_phase1(result, hs_code, market, now)

    result.demand_index = round(sum(s for _, s in scores), 2)
    result.source = scores[0][0] if scores else ""
    return result


FOUND_BY = ("market_statistics", "national_statistics", "directory", "buyer_enquiry", "supplier_offer",
            "worldwide_search")


def _hs8_for(hs_code: str) -> list[str]:
    """The catalogue line's 8-digit codes for this product (empty when none are recorded)."""
    try:
        from shared import catalogue
        line = catalogue.line_for(hs_code)
        return list(line.hs8_codes) if line is not None else []
    except Exception:  # noqa: BLE001
        return []


def found_by_for(benchmark_source: str | None) -> str:
    """The radar's source chip for a scanned opportunity."""
    src = str(benchmark_source or "")
    return "national_statistics" if src.startswith(("uk_hmrc", "eurostat_comext", "census")) else "market_statistics"


def count_found_by(opps: list[Any]) -> dict[str, int]:
    out: dict[str, int] = {}
    for o in opps:
        key = getattr(o, "found_by", None) or "market_statistics"
        out[key] = out.get(key, 0) + 1
    return out


def _period_key(period: str | None) -> str:
    """Comparable period: "2026-09" as is, a year "2025" as its December ("2025-12")."""
    p = str(period or "").strip()
    if re.fullmatch(r"\d{4}", p):
        return f"{p}-12"
    m = re.match(r"(\d{4})-?(\d{2})", p)
    return f"{m.group(1)}-{m.group(2)}" if m else ""


def _disagree_pct() -> float:
    try:
        return float(os.getenv("SOURCE_DISAGREE_PCT", "25") or 25)
    except ValueError:
        return 25.0


def _corridor_facts(result: _Phase1Result, row: dict) -> None:
    """Trend, India's share and the competing origins from the export-market row."""
    def num(key: str) -> float | None:
        v = _safe_float(row.get(key))
        return v if v is not None and v > 0 else None

    result.market_avg_usd_per_mt = num("unit_value_usd_per_mt")
    result.india_to_market_usd_per_mt = num("exporter_unit_value_usd_per_mt")
    result.india_world_fob_usd_per_mt = num("exporter_world_unit_value_usd_per_mt")
    result.import_value_usd = num("import_value_usd")
    result.import_growth_pct = _safe_float(row.get("growth_1y_pct"))
    result.data_period = str(row.get("latest_period")) if row.get("latest_period") else None
    result.market_data_flags = [str(f) for f in (row.get("flags") or []) if f]
    result.india_share_pct = _safe_float(row.get("exporter_share_pct"))
    comps: list[dict] = []
    for c in row.get("top_suppliers") or []:
        if not isinstance(c, dict):
            continue
        country = str(c.get("country") or c.get("countryCode") or "").strip()
        if not country or country.lower() == "india" or str(c.get("countryCode") or "").upper() in ("IND", "IN"):
            continue
        per_kg = _safe_float(c.get("unitValueUsdPerKg"))
        comps.append({
            "country": country,
            "share_pct": _safe_float(c.get("sharePct")),
            "unit_value_usd_per_mt": round(per_kg * 1000.0, 2) if per_kg else None,
        })
    result.competitors = comps[:5]
    india = result.india_to_market_usd_per_mt
    lead = next((c for c in comps if c.get("unit_value_usd_per_mt")), None)
    if india and lead:
        result.india_price_advantage_pct = round(
            (lead["unit_value_usd_per_mt"] - india) / lead["unit_value_usd_per_mt"] * 100.0, 1)


def _pick_market_row(markets_r: dict | None, market: str) -> dict | None:
    """The export-market actor row for *market* (ISO-2), if the call returned one."""
    if not markets_r:
        return None
    for row in markets_r.get("markets", []) or []:
        if str(row.get("market") or "").upper() == market.upper():
            return row
    return None


def _extract_export_market(
    row: dict, hs_code: str, market: str, now: datetime
) -> tuple[float, list[DemandSignal], float | None, float]:
    """Demand score + price benchmark from one export-market actor row.

    Score: the actor's own 0-100 opportunity score when present, else a log
    scale on the market's import value ($100k -> 0 ... $1B -> 100). Gap: market
    unit value vs India's world export unit value (both per MT), in %.
    """
    import math

    score = row.get("score")
    if score is None:
        value = float(row.get("import_value_usd") or 0.0)
        score = min(100.0, max(0.0, 25.0 * math.log10(max(value, 1.0) / 1e5)))
    score = float(score)
    # Like for like: what this market pays for INDIA's goods (bilateral unit
    # value — same origin, a closer grade mix) against India's own average
    # export price. The all-origin market average is the fallback anchor only.
    benchmark = row.get("exporter_unit_value_usd_per_mt") or row.get("unit_value_usd_per_mt")
    india = row.get("exporter_world_unit_value_usd_per_mt")
    gap = 0.0
    if benchmark and india and float(india) > 0:
        gap = round((float(benchmark) - float(india)) / float(india) * 100.0, 2)
    value_txt = f"${float(row.get('import_value_usd') or 0):,.0f}"
    growth = row.get("growth_1y_pct")
    share = row.get("exporter_share_pct")
    summary = (
        f"{market} imported {value_txt} of HS {hs_code} in {row.get('latest_period') or 'the latest year'}"
        + (f", {growth:+.1f}% YoY" if growth is not None else "")
        + (f"; India's share {share:.1f}%" if share is not None else "")
        + (f"; market pays ${float(benchmark):,.0f}/MT" if benchmark else "")
    )
    return (
        score,
        [DemandSignal(
            source="apify_export_markets",
            signal_type="historical",
            urgency_tier=1,
            normalized_value=round(min(score, 100.0), 2),
            weight=_P1_WEIGHTS["apify_export_markets"],
            raw_summary=summary,
            fetched_at=now,
        )],
        float(benchmark) if benchmark else None,
        gap,
    )


def _extract_comtrade(
    data: dict, hs_code: str, market: str, now: datetime, source: str = "comtrade"
) -> tuple[float, list[DemandSignal], list[BuyerSignal], float]:
    """Extract a demand signal from a Comtrade-shaped payload.

    Shared by both the UN Comtrade and US Census connectors (Census returns the
    same record shape); ``source`` labels the originating connector.
    """
    import math

    records = data.get("records", [])
    total = data.get("total_records", len(records))

    fob_vals = [r["fob_value_usd"] for r in records if r.get("fob_value_usd")]
    cif_vals = [r["cif_value_usd"] for r in records if r.get("cif_value_usd")]
    # Demand from the money imported (same log scale as the export-market actor:
    # $100k → 0 … $1B → 100); the record count only when no value is reported.
    value = sum(cif_vals) or sum(fob_vals)
    if value > 0:
        score = min(100.0, max(0.0, 25.0 * math.log10(max(value, 1.0) / 1e5)))
    else:
        score = min(total / 5.0, 100.0)
    price_gap = 0.0
    if fob_vals and cif_vals:
        avg_fob = sum(fob_vals) / len(fob_vals)
        avg_cif = sum(cif_vals) / len(cif_vals)
        if avg_fob > 0:
            price_gap = round((avg_cif - avg_fob) / avg_fob * 100.0, 2)

    return (
        score,
        [DemandSignal(
            source=source,
            signal_type="historical",
            urgency_tier=1,
            normalized_value=round(score, 2),
            weight=_P1_WEIGHTS.get(source, 0.0),
            raw_summary=f"{total} import records for HS {hs_code} in {market} ({data.get('period', '')})",
            fetched_at=now,
        )],
        [],
        price_gap,
    )


def _extract_volza(
    data: dict, hs_code: str, market: str, now: datetime, config: TradeMinConfig
) -> tuple[float, list[DemandSignal], list[BuyerSignal], float]:
    shipments: list[dict] = data.get("shipments", [])
    total = data.get("pagination", {}).get("total_records", len(shipments))

    unique_buyers = {s["buyer_name"] for s in shipments if s.get("buyer_name")}
    score = min(len(unique_buyers) / 20.0 * 100.0, 100.0)

    # Price gap from unit prices (more accurate than value/weight ratio)
    unit_prices = [s["unit_price_usd"] for s in shipments if s.get("unit_price_usd")]
    price_gap = 0.0
    if unit_prices:
        avg_fob = sum(unit_prices) / len(unit_prices)
        est_cif = avg_fob * 1.15  # 15% logistics mark-up estimate
        price_gap = round((est_cif - avg_fob) / avg_fob * 100.0, 2)

    signals = [DemandSignal(
        source="volza",
        signal_type="manifest",
        urgency_tier=1,
        normalized_value=round(score, 2),
        weight=_P1_WEIGHTS.get("volza", 0.0),
        raw_summary=(
            f"{len(unique_buyers)} unique buyers in {market} for HS {hs_code} "
            f"(total {total} manifests)"
        ),
        fetched_at=now,
    )]

    buyers: list[BuyerSignal] = []
    seen: set[str] = set()
    for s in shipments[:25]:
        name = s.get("buyer_name", "")
        if not name or name in seen:
            continue
        seen.add(name)

        last_date_str: str | None = s.get("shipment_date") or None
        urgency = 1
        if last_date_str:
            try:
                last_dt = datetime.fromisoformat(last_date_str.replace("Z", "+00:00"))
                prob = ranking.reorder_probability(
                    days_since_last_import=(now - last_dt).days,
                    avg_days_between_imports=90.0,
                )
                if prob >= config.reorder_probability_threshold:
                    urgency = 2
            except (ValueError, TypeError):
                pass

        buyers.append(BuyerSignal(
            buyer_name=name,
            buyer_country=s.get("buyer_country", market),
            last_import_date=last_date_str,
            signal_type="manifest",
            source="volza",
            urgency_tier=urgency,
            estimated_order_value_usd=s.get("value_usd"),
            unit_price_usd=s.get("unit_price_usd"),
        ))

    return score, signals, buyers, price_gap


def _extract_importgenius(
    data: dict, hs_code: str, market: str, now: datetime
) -> tuple[float, list[DemandSignal], list[BuyerSignal]]:
    importers: list[dict] = data.get("importers", data.get("data", []))
    score = min(len(importers) / 50.0 * 100.0, 100.0)

    signals = [DemandSignal(
        source="importgenius",
        signal_type="manifest",
        urgency_tier=1,
        normalized_value=round(score, 2),
        weight=_P1_WEIGHTS.get("importgenius", 0.0),
        raw_summary=f"{len(importers)} repeat importers of HS {hs_code} in {market}",
        fetched_at=now,
    )]

    buyers: list[BuyerSignal] = []
    for imp in importers[:15]:
        name = imp.get("importer_name") or imp.get("company_name", "")
        if not name:
            continue
        volume_kg = _safe_float(imp.get("net_weight_kg"))
        buyers.append(BuyerSignal(
            buyer_name=name,
            buyer_country=imp.get("country", market),
            signal_type="manifest",
            source="importgenius",
            urgency_tier=1,
            annual_volume_mt=round(volume_kg / 1000.0, 2) if volume_kg else None,
            estimated_order_value_usd=_safe_float(imp.get("value_usd")),
        ))

    return score, signals, buyers


def _extract_trademo(
    data: dict, hs_code: str, market: str, now: datetime
) -> tuple[float, list[DemandSignal], list[BuyerSignal]]:
    companies: list[dict] = data.get("companies", data.get("buyers", data.get("data", [])))
    score = min(len(companies) / 30.0 * 100.0, 100.0)

    signals = [DemandSignal(
        source="trademo",
        signal_type="manifest",
        urgency_tier=1,
        normalized_value=round(score, 2),
        weight=_P1_WEIGHTS.get("trademo", 0.0),
        raw_summary=f"{len(companies)} high-volume buyers (Trademo) for HS {hs_code} in {market}",
        fetched_at=now,
    )]

    buyers: list[BuyerSignal] = []
    for c in companies[:10]:
        name = c.get("company_name") or c.get("name", "")
        if name:
            buyers.append(BuyerSignal(
                buyer_name=name,
                buyer_country=c.get("country", market),
                risk_score=_safe_float(c.get("risk_score")),
                signal_type="manifest",
                source="trademo",
                urgency_tier=1,
            ))

    return score, signals, buyers


# ---------------------------------------------------------------------------
# Phase 2 — Live demand signals
# ---------------------------------------------------------------------------

async def _phase2_live_signals(
    hs_code: str,
    market: str,
    phase1: _Phase1Result,
    config: TradeMinConfig,  # noqa: ARG001
) -> _Phase2Result:
    now = datetime.now(timezone.utc)

    keyword = _keyword_for(hs_code)
    competitors = _HS_COMPETITOR_ORIGINS.get(hs_code[:4], ["China", "Vietnam"])

    ted_req: dict = {"query": keyword, "limit": 25}
    if market in _EU_MARKETS:
        ted_req["country"] = market

    # Named buyers: web search for importers / distributors of the product in
    # this market (company-contact-finder-ai, any Apify plan) — each row is a
    # real company with a checked e-mail and/or phone from its own website.
    buyer_search_req = {
        "keyword": keyword, "countries": [market], "role": "buyer", "max_results": 5, "hs_code": hs_code,
        "products": _site_words(hs_code, keyword),
    }

    rfq_r, gdelt_r, ted_r, search_r = await asyncio.gather(
        _safe_quote("alibaba_rfq", {"query": keyword, "country": market, "page_size": 20}),
        _safe_quote("gdelt_disruption", {
            "origin_country": competitors[0],
            "product_keyword": keyword,
            "hours_lookback": 72,
        }),
        _safe_quote("eu_ted", ted_req),
        _safe_quote("apify_company_search", buyer_search_req) if _web_searchable(keyword) else _noop(),
    )
    if isinstance(search_r, dict):
        scan_reports.add_diagnostics(search_r.get("diagnostics"))
    if not _web_searchable(keyword):
        logger.warning("Trade-Min: no product name for HS %s — buyer web search skipped "
                       "(add it to the catalogue: PUT /trade-min/catalogue)", hs_code)

    result = _Phase2Result()

    if search_r is not None and search_r.get("companies"):
        found = search_r["companies"]
        result.demand_signals.append(DemandSignal(
            source="apify_company_search",
            signal_type="web_search",
            urgency_tier=1,
            normalized_value=min(len(found) / 10.0 * 100.0, 100.0),
            weight=0.0,
            raw_summary=f"{len(found)} importers / distributors of '{keyword}' in {market} with a checked contact (web search)",
            fetched_at=now,
        ))
        for c in found[:15]:
            result.buyer_signals.append(BuyerSignal(
                buyer_name=c.get("company_name") or c.get("name") or c.get("domain") or "Unknown importer",
                buyer_country=c.get("country") or market,
                company_id=c.get("domain"),
                signal_type="web_search",
                source="apify_company_search",
                urgency_tier=1,
                contact_url=c.get("contact_page_url") or c.get("website"),
                website=c.get("website"),
                email=c.get("email"),
                phone=c.get("phone"),
                address=c.get("address"),
                fit_score=c.get("fit_score"),
                fit_reason=(c.get("summary") or c.get("page_title") or None),
                name_source=c.get("name_source"),
                pitch_angle=_pitch(c.get("first_line")),
                hs_codes=[hs_code],
                email_status=c.get("email_status") or mailbox_status(c),
                vat_number=(str(c.get("vat_id") or "").strip().upper() or None),
                legal_name=c.get("legal_name"),
                people=_people(c.get("people")),
                product_range=c.get("product_range"),
                legal_notice=c.get("legal_notice"),
                linkedin_company_url=c.get("linkedin_company_url"),
            ))

    if rfq_r is not None:
        rfqs: list[dict] = rfq_r.get("rfqs", [])
        result.active_rfq_count += int(rfq_r.get("total", len(rfqs)) or 0)
        if result.active_rfq_count > 0:
            result.demand_signals.append(DemandSignal(
                source="alibaba_rfq",
                signal_type="rfq",
                urgency_tier=3,
                normalized_value=min(result.active_rfq_count / 20.0 * 100.0, 100.0),
                weight=0.0,
                raw_summary=f"{result.active_rfq_count} active RFQs on Alibaba for '{keyword}' in {market}",
                fetched_at=now,
            ))
            for r in rfqs[:10]:
                result.buyer_signals.append(BuyerSignal(
                    buyer_name=f"Alibaba Buyer ({r.get('buyer_country', market)})",
                    buyer_country=r.get("buyer_country", market),
                    signal_type="rfq",
                    source="alibaba_rfq",
                    urgency_tier=3,
                ))

    if gdelt_r is not None and gdelt_r.get("disruption_detected"):
        strength: str = gdelt_r.get("signal_strength", "LOW")
        urgency = 4 if strength == "HIGH" else 3
        result.disruption_detected = True
        result.demand_signals.append(DemandSignal(
            source="gdelt_disruption",
            signal_type="disruption",
            urgency_tier=urgency,
            normalized_value={"LOW": 40.0, "MEDIUM": 70.0, "HIGH": 100.0}.get(strength, 50.0),
            weight=0.0,
            raw_summary=(
                f"Supply disruption in {competitors[0]}: "
                f"{gdelt_r.get('article_count', 0)} articles, strength={strength}"
            ),
            fetched_at=now,
        ))

    if ted_r is not None:
        tenders: list[dict] = ted_r.get("tenders", [])
        result.active_tender_count = ted_r.get("total", len(tenders))
        if result.active_tender_count > 0:
            result.demand_signals.append(DemandSignal(
                source="eu_ted",
                signal_type="tender",
                urgency_tier=3,
                normalized_value=min(result.active_tender_count / 10.0 * 100.0, 100.0),
                weight=0.0,
                raw_summary=f"{result.active_tender_count} EU tenders for '{keyword}' in {market}",
                fetched_at=now,
            ))
            for t in tenders[:5]:
                result.buyer_signals.append(BuyerSignal(
                    buyer_name=t.get("buyer_name", "EU Institution"),
                    buyer_country=t.get("buyer_country", market),
                    signal_type="tender",
                    source="eu_ted",
                    urgency_tier=3,
                    estimated_order_value_usd=_safe_float(t.get("contract_value")),
                    contact_url=t.get("notice_url") or None,
                ))

    return result


# ---------------------------------------------------------------------------
# Phase 3 — Tariff gate (MacMap)
# ---------------------------------------------------------------------------

async def _phase3_tariff_gate(
    hs_code: str,
    market: str,
    gross_price_gap_pct: float,
    config: TradeMinConfig,
) -> TariffData:
    """The tariff profile — and, when the India Trade Portal gives a lower preferential duty under an
    Indian trade agreement (destination_rules.py, A.30), that duty is the one India pays."""
    tariff = await _phase3_tariff_gate_mfn(hs_code, market, gross_price_gap_pct, config)
    try:
        from shared.orchestration import destination_rules
        pref = destination_rules.preferential(hs_code, market)
        mfn = destination_rules.mfn(hs_code, market)
    except Exception:  # noqa: BLE001
        pref = mfn = None
    if not tariff.verified and mfn is not None:
        tariff = tariff.model_copy(update={"applied_duty_pct": round(mfn, 2), "total_landed_cost_add_pct": round(mfn, 2),
                                           "verified": True})
    if pref and (not tariff.verified or pref["rate_pct"] < tariff.applied_duty_pct):
        rate = round(float(pref["rate_pct"]), 2)
        roo = f"{pref.get('agreement') or 'trade agreement'}: {pref.get('rules_of_origin') or 'preferential certificate of origin'}"
        tariff = tariff.model_copy(update={"applied_duty_pct": rate, "total_landed_cost_add_pct": rate,
                                           "rules_of_origin": roo, "verified": True})
    return tariff


async def _phase3_tariff_gate_mfn(
    hs_code: str,
    market: str,
    gross_price_gap_pct: float,  # noqa: ARG001 — kept for future gate logic
    config: TradeMinConfig,  # noqa: ARG001
) -> TariffData:
    now = datetime.now(timezone.utc)
    vat = _COUNTRY_VAT_PCT.get(market, 0.0)

    tariff_req = {"hs_code": hs_code, "reporter_iso2": market, "partner_iso2": "IN"}

    # EU destinations: prefer Access2Markets (adds NTBs + rules of origin); it
    # returns applied_duty_pct=None when its endpoint isn't configured, so we
    # transparently fall back to WITS below.
    if market in _EU_MARKETS:
        a2m = await _safe_quote("access2markets", tariff_req)
        a2m_applied = a2m.get("applied_duty_pct") if a2m else None
        if a2m_applied is not None:
            return TariffData(
                hs_code=hs_code,
                destination_country=market,
                applied_duty_pct=round(float(a2m_applied), 2),
                gst_vat_pct=vat,
                ntb_flags=a2m.get("ntb_flags", []),
                rules_of_origin=a2m.get("rules_of_origin"),
                total_landed_cost_add_pct=round(float(a2m_applied), 2),
                fetched_at=now,
            )

    # World Bank WITS (free) replaces the paid ITC MacMap for the tariff gate.
    raw = await _safe_quote("wits_tariff", tariff_req)

    applied = raw.get("applied_duty_pct") if raw else None
    if applied is None:
        # WITS has no published line for this market/product/year — return a
        # zero-duty placeholder so the pipeline continues. _compute_confidence
        # awards no tariff points when applied_duty_pct == 0 with no ntb_flags
        # (ambiguous; not confirmed viable).
        logger.info("WITS tariff unavailable for %s×%s — tariff unverified", hs_code, market)
        return TariffData(
            hs_code=hs_code,
            destination_country=market,
            applied_duty_pct=0.0,
            gst_vat_pct=vat,
            total_landed_cost_add_pct=0.0,
            verified=False,
            fetched_at=now,
        )

    return TariffData(
        hs_code=hs_code,
        destination_country=market,
        applied_duty_pct=round(float(applied), 2),
        gst_vat_pct=vat,
        total_landed_cost_add_pct=round(float(applied), 2),
        fetched_at=now,
    )


def _parse_macmap(
    raw: dict, hs_code: str, market: str, vat: float, now: datetime
) -> TariffData:
    tariff_block = (
        raw.get("tariffResult")
        or raw.get("tariff")
        or raw.get("data")
        or raw
    )

    applied_duty = 0.0
    details = (
        tariff_block.get("appliedTariffDetails")
        or tariff_block.get("applied_tariff_details")
        or tariff_block.get("appliedTariff")
        or []
    )
    if isinstance(details, list) and details:
        rate_raw = str(
            details[0].get("tariffRate") or details[0].get("rate") or "0"
        ).replace("%", "").strip()
        try:
            applied_duty = float(rate_raw)
        except ValueError:
            pass
    elif isinstance(tariff_block.get("applied"), dict):
        rate_raw = str(tariff_block["applied"].get("rate", "0")).replace("%", "").strip()
        try:
            applied_duty = float(rate_raw)
        except ValueError:
            pass

    ntm_items = raw.get("ntmResult") or raw.get("ntm") or []
    ntb_flags: list[str] = []
    if isinstance(ntm_items, list):
        for ntm in ntm_items[:5]:
            code = ntm.get("ntmCode") or ntm.get("category") or ntm.get("code", "")
            desc = ntm.get("ntmDesc") or ntm.get("description", "")
            if code:
                ntb_flags.append(f"{code}: {desc}" if desc else code)

    roo = None
    roo_raw = raw.get("rooResult") or raw.get("roo")
    if isinstance(roo_raw, dict):
        roo = roo_raw.get("generalRule") or roo_raw.get("rule")
    elif isinstance(roo_raw, list) and roo_raw:
        roo = roo_raw[0].get("rule") or roo_raw[0].get("description")

    return TariffData(
        hs_code=hs_code,
        destination_country=market,
        applied_duty_pct=applied_duty,
        gst_vat_pct=vat,
        ntb_flags=ntb_flags,
        rules_of_origin=roo,
        total_landed_cost_add_pct=round(applied_duty, 2),
        fetched_at=now,
    )


# ---------------------------------------------------------------------------
# Phase 4 — Seller discovery
# ---------------------------------------------------------------------------

async def _phase4_seller_discovery(
    hs_code: str,
    config: TradeMinConfig,  # noqa: ARG001
) -> list[SellerCandidate]:
    keyword = _keyword_for(hs_code)

    # A key present but empty (or a .env placeholder) means the directory is not set up:
    # skip it instead of sending an unauthenticated call that answers 403 on every scan.
    from shared.integration_mode import configured
    im_r, ti_r, search_r = await asyncio.gather(
        _safe_quote("indiamart", {"hs_code": hs_code, "page_size": 20})
        if configured("INDIAMART_API_KEY", "INDIAMART_MOBILE") else _noop(),
        _safe_quote("tradeindia", {"hs_code": hs_code, "limit": 20})
        if configured("TRADEINDIA_API_KEY") else _noop(),
        # Indian exporters / manufacturers by web search (company-contact-finder-ai,
        # any Apify plan). Rows carry a checked contact; price / GSTIN come later
        # from the RFQ reply and the sourcing verification.
        _safe_quote("apify_company_search", {
            "keyword": keyword, "countries": ["IN"], "role": "supplier", "max_results": 5, "hs_code": hs_code,
            "products": _site_words(hs_code, keyword),
        }) if _web_searchable(keyword) else _noop(),
    )
    if isinstance(search_r, dict):
        scan_reports.add_diagnostics(search_r.get("diagnostics"))

    candidates: list[SellerCandidate] = []
    seen: set[str] = set()

    def _add(raw: dict, source: str) -> None:
        cand = _seller_from_raw(raw, source, hs_code)
        key = (cand.company_name or cand.candidate_id).strip().lower()
        if key in seen:
            return
        seen.add(key)
        candidates.append(cand)

    # Web-search rows first — they carry the checked contact the RFQ e-mail needs.
    if search_r is not None:
        for c in search_r.get("companies", [])[:15]:
            _add({
                "company_id": c.get("domain"),
                "company_name": c.get("company_name") or c.get("name") or c.get("domain") or "",
                "city": "",
                "state": "",
                "email": c.get("email"),
                "phone": c.get("phone"),
                "website": c.get("website"),
                "listing_url": c.get("contact_page_url") or c.get("website"),
                "fit_score": c.get("fit_score"),
                "country": c.get("country") or "IN",
                "email_status": c.get("email_status") or mailbox_status(c),
                "address": c.get("address"),
                "fit_reason": c.get("summary") or c.get("page_title"),
                "name_source": c.get("name_source"),
                "vat_id": c.get("vat_id"),
                "people": c.get("people"),
                "product_range": c.get("product_range"),
                "legal_notice": c.get("legal_notice"),
                "linkedin_company_url": c.get("linkedin_company_url"),
                "id_text": " ".join(str(c.get(k) or "") for k in ("vat_id", "summary", "address", "first_line")),
            }, "apify_company_search")

    if im_r is not None:
        for s in im_r.get("sellers", [])[:15]:
            _add(s, "indiamart")

    if ti_r is not None:
        for s in ti_r.get("sellers", [])[:10]:
            _add(s, "tradeindia")

    return candidates


def _normalise_price_per_mt(value: float | None, price_unit: str | None) -> float | None:
    """Seller prices arrive per kg (IndiaMART/TradeIndia listings, actor rows)
    or per MT (mock scenarios). The pipeline — Match Engine corridor, PI/PO
    totals (price x quantity_mt) — is per MT, so convert once, here."""
    if value is None:
        return None
    unit = (price_unit or "").lower().replace(" ", "")
    per_kg = unit.endswith("/kg") or unit.endswith("perkg") or unit == "kg"
    if unit.startswith(("inr", "rs", "₹")):
        # INR -> USD at a conservative fallback rate when no FX is wired in.
        usd = value / 84.0
        return round(usd * 1000.0, 2) if per_kg else round(usd, 2)
    if per_kg:
        return round(value * 1000.0, 2)
    return round(value, 4)


def _seller_from_raw(s: dict, source: str, hs_code: str) -> SellerCandidate:
    state = s.get("state", "")
    unit = s.get("price_unit")
    lo = _normalise_price_per_mt(_safe_float(s.get("min_price")), unit)
    hi = _normalise_price_per_mt(_safe_float(s.get("max_price")), unit)
    if lo is not None and hi is not None:
        mid_price: float | None = round((lo + hi) / 2.0, 4)
    else:
        mid_price = lo
    ids = _indian_ids(s)

    return SellerCandidate(
        candidate_id=s.get("company_id") or f"{source}-{uuid4().hex[:8]}",
        company_name=s.get("company_name", ""),
        location_city=s.get("city", ""),
        location_state=state,
        hs_code=hs_code,
        estimated_fob_price_usd=mid_price,
        annual_capacity_mt=_safe_float(s.get("annual_capacity_mt")),
        source=source,  # type: ignore[arg-type]
        listing_url=s.get("listing_url") or None,
        contact_id=s.get("contact_id") or None,
        supplier_to_port_km=_STATE_TO_PORT_KM.get(state),
        email=s.get("email") or None,
        phone=s.get("phone") or None,
        website=s.get("website") or None,
        gstin=s.get("gstin") or ids.pop("gstin", None),
        iec=s.get("iec") or None,
        udyam=s.get("udyam") or ids.pop("udyam", None),
        export_shipments_12m=(int(s["export_shipments_12m"]) if s.get("export_shipments_12m") else None),
        fit_score=s.get("fit_score"),
        country=(s.get("country") or None) if "country" in s else "IN",
        price_unit="USD/MT",
        email_status=s.get("email_status") or None,
        address=s.get("address") or None,
        fit_reason=s.get("fit_reason") or None,
        name_source=s.get("name_source") or None,
        people=_people(s.get("people")),
        product_range=s.get("product_range"),
        legal_notice=s.get("legal_notice"),
        linkedin_company_url=s.get("linkedin_company_url"),
        **ids,
    )


_MAILBOX = {"deliverable": "ok", "catch_all": "risky", "undeliverable": "invalid"}


def mailbox_status(c: dict) -> str | None:
    """The best address's SMTP result from the search's own mailbox check (A.22), so the scan-time
    check does not pay email-list-qualifier-ai for it again."""
    email = str(c.get("email") or "").lower()
    return _MAILBOX.get(str((c.get("mailboxes") or {}).get(email) or ""))


def _people(rows: Any) -> list[dict]:
    """Contact persons from the contact finder: name, role (title), e-mail — source ``website``."""
    out = []
    now = datetime.now(timezone.utc).isoformat()
    for p in rows or []:
        if isinstance(p, dict) and (p.get("name") or p.get("email")):
            row = {"name": p.get("name"), "role": p.get("title") or p.get("role"), "email": p.get("email"),
                   "phone": p.get("phone"), "language": p.get("language"), "source": "website", "at": now}
            row.update({k: p[k] for k in ("role_group", "source_url") if p.get(k)})
            out.append(row)
    return out[:10]


_GSTIN_RE = re.compile(r"^\d{2}[A-Z]{5}\d{4}[A-Z][A-Z\d]Z[A-Z\d]$")


def _indian_ids(s: dict) -> dict:
    """GSTIN / VAT, CIN (year of incorporation) and Udyam a supplier publishes on its own
    site (todo 12) — read from the row's text, never guessed."""
    from shared import indian_ids
    out: dict = {}
    vat = str(s.get("vat_id") or "").strip().upper()
    if vat and _GSTIN_RE.match(vat):
        if not s.get("gstin"):
            out["gstin"] = vat
    elif vat:
        out["vat_number"] = vat
    text = s.get("id_text") or ""
    cin = indian_ids.find_cin(text)
    if cin:
        out["cin"] = cin
        out["incorporation_year"] = indian_ids.incorporation_year(cin)
    if not s.get("udyam"):
        udyam = indian_ids.find_udyam(text)
        if udyam:
            out["udyam"] = udyam
    return out


# ---------------------------------------------------------------------------
# Phase 5 — Confidence + assemble + persist + emit
# ---------------------------------------------------------------------------

def _compute_confidence(
    phase1: _Phase1Result,
    phase2: _Phase2Result,
    tariff: TariffData,
    sellers: list[SellerCandidate],
    net_price_gap: float,
    config: TradeMinConfig,
    buyers: list[BuyerSignal] | None = None,
    basis: list[str] | None = None,
) -> float:
    """Data confidence 0-100. ``basis`` (when given) receives one line per part
    that scored, for the radar's Confidence tooltip."""
    lines: list[str] = []
    p1_map = {4: 50.0, 3: 40.0, 2: 25.0, 1: 10.0, 0: 0.0}
    score = p1_map.get(phase1.active_connectors, 0.0)
    lines.append(f"market data sources {phase1.active_connectors}/4: {score:.0f}")

    live = 0.0
    if phase2.active_rfq_count > 0:
        live += 15.0
    if phase2.active_tender_count > 0:
        live += 10.0
    if phase2.disruption_detected:
        live = min(live + 5.0, 25.0)
    live = min(live, float(config.confidence_live_max))
    score += live
    if live:
        lines.append(f"live demand (RFQs / tenders / disruption): {live:.0f}")

    if tariff.applied_duty_pct > 0 or tariff.ntb_flags:
        # MacMap actually returned data (not the zero placeholder)
        pts = 0.0
        if net_price_gap >= config.tariff_marginal_floor:
            pts = float(config.confidence_tariff_max)
        elif net_price_gap >= config.tariff_hard_discard_floor:
            pts = 5.0
        score += pts
        lines.append(f"tariff confirmed: {pts:.0f}")
    else:
        lines.append("tariff not confirmed by a source: 0")
    # else: MacMap was unavailable — 0 tariff pts (unverified)

    if len(sellers) >= 3:
        score += float(config.confidence_sellers_max)
        lines.append(f"{len(sellers)} suppliers found: {config.confidence_sellers_max}")
    elif len(sellers) >= 1:
        score += 5.0
        lines.append(f"{len(sellers)} supplier(s) found: 5")

    # Counterparties checked at scan time (validation.py): a corridor whose buyers
    # and suppliers passed the sanctions / e-mail / registry check is worth more
    # than one with the same numbers and nobody verified.
    from . import validation
    v_buyers = sum(1 for b in (buyers or []) if validation.status_of(b) == "verified")
    v_sellers = sum(1 for s in sellers if validation.status_of(s) == "verified")
    half = float(config.confidence_verified_max) / 2.0
    verified_pts = (half if v_buyers else 0.0) + (half if v_sellers else 0.0)
    score += verified_pts
    lines.append(f"verified buyers {v_buyers}, verified suppliers {v_sellers}: {verified_pts:.0f}")

    total = round(min(score, 100.0), 1)
    if basis is not None:
        basis.extend(lines)
        if score > 100.0:
            basis.append("capped at 100")
    return total


def _determine_urgency(phase1: _Phase1Result, phase2: _Phase2Result) -> int:
    if phase2.disruption_detected:
        return 4
    if phase2.active_rfq_count > 0 or phase2.active_tender_count > 0:
        return 3
    if any(b.urgency_tier >= 2 for b in phase1.buyer_signals):
        return 2
    return 1


def _net_gap(phase1: _Phase1Result, tariff: TariffData, market: str) -> tuple[float, float | None]:
    """Gross gap minus import duty minus estimated sea freight (% of the buyer
    price). VAT is not subtracted: a business importer reclaims it."""
    freight_pct: float | None = None
    anchor = phase1.price_benchmark_usd_per_mt
    if anchor and anchor > 0:
        from shared.orchestration import landed_cost as lc
        freight_pct = round(lc.freight_per_mt(market) / anchor * 100.0, 2)
    net = phase1.gross_price_gap_pct - tariff.total_landed_cost_add_pct - (freight_pct or 0.0)
    return round(net, 2), freight_pct


async def _phase5_assemble_and_persist(
    hs_code: str,
    market: str,
    phase1: _Phase1Result,
    phase2: _Phase2Result,
    tariff: TariffData,
    sellers: list[SellerCandidate],
    config: TradeMinConfig,
    gate: dict | None = None,
) -> EnrichedOpportunity | None:
    now = datetime.now(timezone.utc)

    net_price_gap, freight_pct = _net_gap(phase1, tariff, market)
    gap_suspect = ranking.is_suspect_gap(phase1.gross_price_gap_pct, config)

    if net_price_gap < config.tariff_hard_discard_floor and gate is None:
        logger.info(
            "Hard discard %s×%s: net_price_gap=%.2f%% < floor=%.2f%%",
            hs_code, market, net_price_gap, config.tariff_hard_discard_floor,
        )
        return None

    tariff_viable = net_price_gap >= config.tariff_marginal_floor or gate is not None
    status: str = "ACTIVE" if tariff_viable else "MARGINAL"

    arb_rank = ranking.arbitrage_rank(phase1.demand_index, net_price_gap, config, gap_suspect=gap_suspect)
    if arb_rank < config.min_arbitrage_rank and status == "ACTIVE" and gate is None:
        return None

    urgency = _determine_urgency(phase1, phase2)
    confidence_basis: list[str] = []
    confidence = _compute_confidence(
        phase1, phase2, tariff, sellers, net_price_gap, config,
        buyers=phase1.buyer_signals + phase2.buyer_signals, basis=confidence_basis,
    )
    ttl_hours = config.urgency_ttl_hours[urgency]
    expires_at = now + timedelta(hours=ttl_hours)

    opp = EnrichedOpportunity(
        opportunity_id=await _opportunity_id_for(hs_code, market),
        hs_code=hs_code,
        market=market,
        status=status,  # type: ignore[arg-type]
        scanned_at=now,
        demand_signals=phase1.demand_signals + phase2.demand_signals,
        demand_index=phase1.demand_index,
        price_gap_pct=phase1.gross_price_gap_pct,
        source=(phase1.source or (gate or {}).get("source") or "apify_company_search"),  # type: ignore[arg-type]
        price_benchmark_usd_per_mt=phase1.price_benchmark_usd_per_mt,
        price_benchmark_source=phase1.price_benchmark_source,
        found_by=found_by_for(phase1.price_benchmark_source),
        buyer_signals=phase1.buyer_signals + phase2.buyer_signals,
        active_rfq_count=phase2.active_rfq_count,
        active_tender_count=phase2.active_tender_count,
        urgency_tier=urgency,
        tariff_data=tariff,
        net_price_gap_pct=net_price_gap,
        tariff_viable=tariff_viable,
        seller_candidates=sellers,
        arbitrage_rank=arb_rank,
        confidence_score=confidence,
        confidence_basis=confidence_basis,
        expires_at=expires_at,
        market_avg_usd_per_mt=phase1.market_avg_usd_per_mt,
        india_to_market_usd_per_mt=phase1.india_to_market_usd_per_mt,
        india_world_fob_usd_per_mt=phase1.india_world_fob_usd_per_mt,
        import_value_usd=phase1.import_value_usd,
        import_growth_pct=phase1.import_growth_pct,
        india_share_pct=phase1.india_share_pct,
        competitors=phase1.competitors,
        india_price_advantage_pct=phase1.india_price_advantage_pct,
        data_period=phase1.data_period,
        market_data_flags=phase1.market_data_flags,
        freight_pct=freight_pct,
        gap_suspect=gap_suspect,
        gap_note=(f"Gross gap {phase1.gross_price_gap_pct:.0f}% is above {config.suspect_gap_pct:.0f}%: "
                  "most likely a different grade or origin mix, not a real arbitrage. "
                  "Check the price with a supplier quote before trusting it.") if gap_suspect else None,
    )
    pair_match.attach(opp)
    await start_check.annotate(opp, refresh_news=True)
    container_mt, container_type = profit.container_for(opp.hs_code, config)
    await freight_lanes.refresh(market, hs_code, container_type, container_mt)
    await profit.attach(opp, config)
    if gate is not None:
        opp.flags = list(dict.fromkeys([*opp.flags, *gate["flags"]]))
        opp.profit_gate = {k: gate[k] for k in ("buyer_price", "buyer_basis", "supplier_price", "supplier_basis",
                                                "landed_cost", "margin_pct", "floor_pct")}
    from shared.connectors import apify as _apify
    meter = _apify._COST_METER.get()
    if meter is not None:
        opp.scan_cost = dict(meter)

    try:
        repo = await get_repository()
        await repo.save(opp)
    except Exception as exc:
        logger.error("Failed to persist opportunity %s: %s", opp.opportunity_id, exc)

    try:
        await get_publisher().publish(DomainEvent(
            topic=EventTopic.OPPORTUNITY_DETECTED,
            payload={
                "opportunity_id":    opp.opportunity_id,
                "hs_code":           opp.hs_code,
                "market":            opp.market,
                "arbitrage_rank":    opp.arbitrage_rank,
                "confidence_score":  opp.confidence_score,
                "demand_index":      opp.demand_index,
                "net_price_gap_pct": opp.net_price_gap_pct,
                "urgency_tier":      opp.urgency_tier,
                "buyer_count":       len(opp.buyer_signals),
                "seller_count":      len(opp.seller_candidates),
                "tariff_viable":     opp.tariff_viable,
                "expires_at":        opp.expires_at.isoformat() if opp.expires_at else None,
            },
        ))
    except Exception as exc:
        logger.warning("Event publish failed for %s: %s", opp.opportunity_id, exc)

    return opp


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------

async def scan_opportunities(payload: ScanRequest) -> list[EnrichedOpportunity]:
    """Run the 5-phase pipeline for every HS-code × market combination."""
    # A name the web search cannot use (an official HS description, a long phrase) is
    # replaced by the code's search name, so "Vegetables; onions, whole, cut…" searches "dried onions".
    from shared import hs_names
    names = {}
    for k, v in (payload.product_names or {}).items():
        code = str(k).strip()
        term = hs_names.search_keyword(v, code)
        if term:
            names[code] = term
    token = _SCAN_PRODUCT_NAMES.set(names)  # this scan only — reset below for the caller
    report_token = scan_reports.start()
    try:
        found = await _scan_opportunities(payload)
        if found:
            # The scan's prices are yearly averages: read what is due of the real ones in the background.
            from . import profit_inputs
            from shared.connectors.apify import apify_enabled
            if profit_inputs.enabled() and apify_enabled():
                profit_inputs.start(by="scan")
        return found
    finally:
        await scan_reports.finish(report_token)
        _SCAN_PRODUCT_NAMES.reset(token)


async def _scan_opportunities(payload: ScanRequest) -> list[EnrichedOpportunity]:
    config = DEFAULT_CONFIG
    min_rank = max(payload.min_arbitrage_rank, config.min_arbitrage_rank)
    pairs = _scan_pairs(payload, config)

    tasks = [_scan_one(hs, mkt, config) for hs, mkt in pairs]
    if payload.worldwide_search:
        tasks += [_worldwide_counterparties(hs) for hs in dict.fromkeys(hs for hs, _ in pairs)]
    raw = await asyncio.gather(*tasks, return_exceptions=True)

    results: list[EnrichedOpportunity] = []
    for r in raw:
        if isinstance(r, BaseException):
            logger.error("Scan task raised an unhandled exception: %s", r)
        elif r is not None and r.arbitrage_rank >= min_rank:
            # Opportunities below the caller's threshold are still persisted by
            # _phase5 (so /opportunities can surface them later) but are excluded
            # from this scan's response.
            results.append(r)

    # Expected profit first (profit.py), the market score breaks ties.
    results.sort(key=profit.sort_key, reverse=True)
    return results[: config.max_per_scan]


async def scan_corridor(hs_code: str, market: str) -> ScanCorridorResult:
    """One product x market of the scheduled scan (scheduled_scan.py), inside one request. The day's
    corridors share one report. The product's worldwide search is cached, so only the first one pays."""
    token = scan_reports.start(f"SCHED-{datetime.now(timezone.utc):%Y-%m-%d}")
    report = scan_reports.current()
    try:
        await asyncio.gather(_scan_one(hs_code, market, DEFAULT_CONFIG), _worldwide_counterparties(hs_code),
                             return_exceptions=True)
        row = next((c for c in report.corridors), None) if report else None
        return row or ScanCorridorResult(hs_code=hs_code, market=market, result="error", reason="the scan gave no result")
    finally:
        await scan_reports.finish(token)


async def _worldwide_counterparties(hs_code: str) -> None:
    """Importers and manufacturers / exporters of the product in EVERY country
    (search lines without a country), kept in the buyer / supplier directory with
    the company's own country. One search pair per product per scan (cached a
    week); not tied to a corridor, so it never feeds an opportunity or deal —
    the corridor scan keeps searching the market's buyers and India's suppliers."""
    keyword = _keyword_for(hs_code)
    if not _web_searchable(keyword):
        return None
    from shared.connectors.apify import WORLDWIDE
    n = DEFAULT_CONFIG.worldwide_search_max_results
    buyers_r, sellers_r = await asyncio.gather(
        _safe_quote("apify_company_search", {"keyword": keyword, "countries": [WORLDWIDE],
                                             "role": "buyer", "max_results": n, "hs_code": hs_code,
                                             "products": _site_words(hs_code, keyword)}),
        _safe_quote("apify_company_search", {"keyword": keyword, "countries": [WORLDWIDE],
                                             "role": "supplier", "max_results": n, "hs_code": hs_code,
                                             "products": _site_words(hs_code, keyword)}),
    )
    buyers = [
        BuyerSignal(
            buyer_name=c.get("company_name") or c.get("name") or c.get("domain") or "Unknown importer",
            buyer_country=c.get("country") or "",
            company_id=c.get("domain"),
            signal_type="web_search",
            source="apify_company_search",
            urgency_tier=1,
            contact_url=c.get("contact_page_url") or c.get("website"),
            website=c.get("website"),
            email=c.get("email"),
            phone=c.get("phone"),
            address=c.get("address"),
            fit_score=c.get("fit_score"),
            fit_reason=(c.get("summary") or c.get("page_title") or None),
            name_source=c.get("name_source"),
            email_status=c.get("email_status"),
            people=_people(c.get("people")),
            product_range=c.get("product_range"),
            legal_notice=c.get("legal_notice"),
        )
        for c in (buyers_r or {}).get("companies", [])
    ]
    sellers = [
        _seller_from_raw({
            "company_id": c.get("domain"),
            "company_name": c.get("company_name") or c.get("name") or c.get("domain") or "",
            "email": c.get("email"),
            "phone": c.get("phone"),
            "website": c.get("website"),
            "listing_url": c.get("contact_page_url") or c.get("website"),
            "fit_score": c.get("fit_score"),
            "country": c.get("country"),
            "email_status": c.get("email_status"),
            "people": c.get("people"),
            "product_range": c.get("product_range"),
            "legal_notice": c.get("legal_notice"),
        }, "apify_company_search", hs_code)
        for c in (sellers_r or {}).get("companies", [])
    ]
    await directory.record_scan(hs_code, "", buyers, sellers, outcome=directory.WORLDWIDE_OUTCOME)
    return None


def _scan_pairs(payload: ScanRequest, config: TradeMinConfig) -> list[tuple[str, str]]:
    """(hs_code, market) corridors for one scan: explicit request values win;
    otherwise the operator's catalogue (each product line × its own markets);
    otherwise the built-in defaults."""
    try:
        from shared import catalogue
        lines = catalogue.active_lines()
    except Exception:  # noqa: BLE001
        lines = []
    if payload.hs_codes or payload.target_markets:
        hs_codes = payload.hs_codes or sorted({p.hs_code for p in lines}) or list(config.default_hs_codes)
        markets = payload.target_markets or sorted({m for p in lines for m in p.markets}) or list(config.default_markets)
        return [(hs, mkt) for hs in hs_codes for mkt in markets]
    if lines:
        seen: set[tuple[str, str]] = set()
        pairs: list[tuple[str, str]] = []
        for line in lines:
            for mkt in (line.markets or list(config.default_markets)):
                if (line.hs_code, mkt) not in seen:
                    seen.add((line.hs_code, mkt))
                    pairs.append((line.hs_code, mkt))
        return pairs
    return [(hs, mkt) for hs in config.default_hs_codes for mkt in config.default_markets]


async def _scan_one(
    hs_code: str,
    market: str,
    config: TradeMinConfig,
) -> EnrichedOpportunity | None:
    try:
        from shared.connectors import apify as _apify
        _apify.start_cost_meter()
        policy = await start_check.export_policy(hs_code, market)
        if policy.get("severity") == "block":
            # A prohibited product or an embargoed market is never an opportunity
            # (no paid search either): the trade check would stop the deal anyway.
            reason = (policy.get("destination_message") if policy.get("destination_severity") == "block"
                      else policy.get("message")) or "export policy forbids it"
            scan_reports.record(hs_code, market, "dropped", f"export policy: {reason}")
            return None
        # Spend only on safe markets (todo 24): a blocked or review market by its country profile
        # gets no paid run — the scan reports why.
        from shared import country_profiles
        tier = country_profiles.tier(market)
        if tier in ("blocked", "review") and os.getenv("SCAN_REVIEW_MARKETS", "false").strip().lower() not in ("1", "true", "yes", "on"):
            scan_reports.record(hs_code, market, "dropped", f"{tier} market (country profile) — no paid search")
            return None
        phase1 = await _phase1_historical_demand(hs_code, market, config)
        phase2 = await _phase2_live_signals(hs_code, market, phase1, config)
        gate: dict | None = None
        sellers: list[SellerCandidate] | None = None
        if profit_gate_enabled():
            # Profit gate (todo 18.1): the market statistics are one input, not the gate. A corridor
            # stays when a real buyer price and a real supplier price clear the margin floor after
            # the landed costs; a missing price on either side still means no opportunity.
            sellers = await _phase4_seller_discovery(hs_code, config)
            buyers = phase1.buyer_signals + phase2.buyer_signals
            gate = await _profit_gate(hs_code, market, phase1, buyers, sellers, config)
            if not gate["clears"] and (not phase1.source or not phase1.price_gap_measured):
                outcome = f"no opportunity: {gate['reason']}"
                await directory.record_scan(hs_code, market, buyers, sellers, outcome=outcome)
                scan_reports.record(hs_code, market, "dropped", gate["reason"])
                return None
            if not gate["clears"]:
                gate = None  # the measured gap decides, as before
        if gate is None and (not phase1.source or not phase1.price_gap_measured):
            # No live demand data, or no measured price gap: no opportunity (never
            # simulated numbers) — the buyers / suppliers found are still kept.
            sellers = sellers if sellers is not None else await _phase4_seller_discovery(hs_code, config)
            outcome = ("no opportunity: no live demand data for this product and market"
                       if not phase1.source else
                       "no opportunity: no measured price gap for this product and market")
            await directory.record_scan(
                hs_code, market, phase1.buyer_signals + phase2.buyer_signals, sellers, outcome=outcome,
            )
            scan_reports.record(hs_code, market, "dropped", outcome.removeprefix("no opportunity: "))
            return None
        tariff = await _phase3_tariff_gate(
            hs_code, market, phase1.gross_price_gap_pct, config
        )
        net_gap, _freight_pct = _net_gap(phase1, tariff, market)
        # Suppliers are searched even when the tariff gate will drop the corridor:
        # the buyer / supplier directory keeps every counterparty found (the
        # supplier search is per product and cached for a week, so this is cheap).
        sellers = sellers if sellers is not None else await _phase4_seller_discovery(hs_code, config)
        buyers = phase1.buyer_signals + phase2.buyer_signals
        if net_gap < config.tariff_hard_discard_floor and gate is None:
            outcome = (f"no opportunity: net price gap {net_gap:.1f}% after duty and freight is below "
                       f"the {config.tariff_hard_discard_floor:.0f}% floor")
            await directory.record_scan(hs_code, market, buyers, sellers, outcome=outcome)
            scan_reports.record(hs_code, market, "dropped", outcome.removeprefix("no opportunity: "))
            return None
        # Data quality: a "buyer" that is really an Indian exporter, a supplier
        # whose site is about another product, the supplier's town from its address.
        quality.check_buyers(buyers, market)
        quality.check_sellers(sellers, _keyword_for(hs_code), _products_for(hs_code))
        # Check the top buyers / suppliers before the opportunity is shown on the
        # radar (sanctions, e-mail, Indian registries) — written onto the same
        # objects, so the opportunity and the directory both carry the result.
        await validation.validate_scan(buyers, sellers)
        opp = await _phase5_assemble_and_persist(
            hs_code, market, phase1, phase2, tariff, sellers, config, gate=gate
        )
        await directory.record_scan(
            hs_code, market, buyers, sellers,
            outcome=f"opportunity {opp.opportunity_id}" if opp else
                    "no opportunity: arbitrage rank below the minimum",
            opportunity_id=opp.opportunity_id if opp else None,
        )
        if opp:
            ep = opp.profit.expected_profit_usd if opp.profit else None
            scan_reports.record(
                hs_code, market, "opportunity",
                (f"expected profit ${ep:,.0f}" if ep is not None else "no price on one side yet")
                + (f"; {', '.join(opp.flags)}" if opp.flags else ""),
                opp.opportunity_id,
            )
        else:
            scan_reports.record(hs_code, market, "dropped",
                                f"market score below the minimum {config.min_arbitrage_rank:.0f}")
        return opp
    except Exception as exc:
        logger.exception("Unhandled error in _scan_one(%s×%s): %s", hs_code, market, exc)
        scan_reports.record(hs_code, market, "error", f"scan failed: {exc}")
        return None


def profit_gate_enabled() -> bool:
    return os.getenv("RADAR_PROFIT_GATE", "true").strip().lower() not in ("0", "false", "no", "off")


_SOURCES = {"comtrade", "census", "uk_hmrc", "eurostat_comext", "alibaba_rfq", "eu_ted", "indiamart", "tradeindia",
            "apify_export_markets", "apify_company_search"}


async def _profit_gate(hs_code: str, market: str, phase1: _Phase1Result, buyers: list[BuyerSignal],
                       sellers: list[SellerCandidate], config: TradeMinConfig = DEFAULT_CONFIG) -> dict:
    """Buyer price (a buyer's own price → the price book → the market benchmark) − supplier price (a
    supplier's own price → the price book) − landed costs, against the margin floor. Never invents a
    price: a side with none is named in ``missing``."""
    from shared import pricebook
    from shared.orchestration import landed_cost as lc
    bp, b_basis = None, None
    own = profit.buyer_quotes(buyers)
    if own:
        bp, b_basis = max(own), "buyer's own price"
    if bp is None:
        try:
            est = await pricebook.estimate(hs_code, "buyer", market=market)
            if est.median:
                bp, b_basis = est.median, "price book (buyer side)"
        except Exception:  # noqa: BLE001
            pass
    if bp is None and phase1.price_benchmark_usd_per_mt:
        bp, b_basis = phase1.price_benchmark_usd_per_mt, "market unit value"
    sp, s_basis = None, None
    quoted = profit.supplier_quotes(sellers)
    if quoted:
        sp, s_basis = min(quoted), "supplier's listed price"
    if sp is None:
        try:
            est = await pricebook.estimate(hs_code, "supplier", market=market)
            if est.median:
                sp, s_basis = est.median, "price book (supplier side)"
        except Exception:  # noqa: BLE001
            pass
    floor = lc.default_margin_floor_pct()
    missing = [side for side, v in (("buyer price", bp), ("supplier price", sp)) if v is None]
    out = {"clears": False, "buyer_price": bp, "buyer_basis": b_basis, "supplier_price": sp, "supplier_basis": s_basis,
           "landed_cost": None, "margin_pct": None, "floor_pct": floor, "missing": missing, "flags": [],
           "source": next((b.source for b in buyers if b.source in _SOURCES), None)}
    if missing:
        out["reason"] = f"no {' and no '.join(missing)} from any source (nothing is estimated without one)"
        return out
    from . import freight_lanes
    container_mt, kind = profit.container_for(hs_code, config)
    lot, _ = profit.lot_for(hs_code, buyers, config, bp, container_mt)
    freight, _ = await freight_lanes.freight_per_mt(market, kind, profit.known_mt(hs_code))
    estimate = lc.cif_estimate(bp, sp, market, lot, floor, freight)
    landed = estimate.cost
    margin = round((bp - landed) / bp * 100.0, 2)
    out.update(landed_cost=round(landed, 2), margin_pct=margin, clears=estimate.buyer_min is not None and bp >= estimate.buyer_min)
    if not out["clears"]:
        out["reason"] = (f"buyer {bp:,.0f} ({b_basis}) vs landed {landed:,.0f} USD/MT ({s_basis}) is a {margin:.1f}% "
                         f"margin, under the {floor:.0f}% floor")
        return out
    if not phase1.source:
        out["flags"].append("no_market_statistics")
    elif not phase1.price_gap_measured:
        out["flags"].append("price_check_needed")
    out["reason"] = f"margin {margin:.1f}% after landed costs clears the {floor:.0f}% floor"
    return out


def _count_by_status(items: list) -> dict[str, int]:
    out = {"verified": 0, "unverified": 0, "failed": 0}
    for item in items:
        out[validation.status_of(item)] += 1
    return out


def _with_counterparties(opp: EnrichedOpportunity, which: str = "all") -> EnrichedOpportunity:
    """The opportunity as the radar shows it: validation counts always; with
    ``which="verified"`` only verified buyers / suppliers (pairs re-scored on them).
    A copy — the stored opportunity and the deal seed keep every counterparty."""
    counts = {"buyers": _count_by_status(opp.buyer_signals),
              "suppliers": _count_by_status(opp.seller_candidates)}
    update: dict = {"counterparty_counts": counts, "counterparty_filter": which}
    if which == "verified":
        update["buyer_signals"] = [b for b in opp.buyer_signals if validation.status_of(b) == "verified"]
        update["seller_candidates"] = [s for s in opp.seller_candidates if validation.status_of(s) == "verified"]
    return pair_match.attach(opp.model_copy(update=update))


async def list_opportunities(
    limit: int = 100,
    min_rank: float = 0.0,
    urgency_tier: int | None = None,
    counterparties: str = "all",
) -> list[EnrichedOpportunity]:
    opps = await open_opportunities(limit=limit, min_rank=min_rank, urgency_tier=urgency_tier)
    policies: dict[tuple[str, str], dict] = {}
    for o in opps:
        key = (o.hs_code, o.market.upper())
        if key not in policies:
            await start_check.annotate(o)
            policies[key] = {"export_policy": o.export_policy, "market_check": o.market_check,
                             "import_requirements": o.import_requirements}
        else:
            for f, v in policies[key].items():
                setattr(o, f, v)
    # A prohibited product / embargoed market is never listed (confirmations can change it).
    opps = [o for o in opps if not start_check.blocked(o)]
    await _fill_profit(opps)
    deals = await _corridor_deals()
    for o in opps:
        o.corridor_deals = deals.get((o.hs_code, o.market.upper()), [])
        o.readiness = start_check.checklist(o)
    opps.sort(key=profit.sort_key, reverse=True)
    return [_with_counterparties(o, counterparties) for o in opps]


async def _fill_profit(opps: list[EnrichedOpportunity]) -> None:
    """Opportunities without a computed profit (scanned before profit ranking, or
    still missing a price) are computed again, and saved when the result changed."""
    missing = [o for o in opps if o.profit is None or o.profit.expected_profit_usd is None
               or o.profit.version < profit.PROFIT_VERSION or _flags_changed(o)]
    if not missing:
        return
    try:
        repo = await get_repository()
    except Exception:  # noqa: BLE001
        repo = None
    for o in missing:
        before = o.profit.model_dump() if o.profit else None
        await profit.attach(o)
        if repo is not None and o.profit is not None and o.profit.model_dump() != before:
            try:
                await repo.save(o)
            except Exception as exc:  # noqa: BLE001
                logger.debug("Profit backfill not saved for %s: %s", o.opportunity_id, exc)


def _flags_changed(o: EnrichedOpportunity) -> bool:
    """Export policy or news verdict differs from what the stored profit was computed with."""
    sev = (o.export_policy or {}).get("severity")
    verdict = (o.market_check or {}).get("verdict")
    want = {profit.EXPORT_REVIEW} if sev == "review" else set()
    want |= {profit.NEWS_AVOID} if verdict == "avoid" else {profit.NEWS_CAUTION} if verdict == "caution" else set()
    have = set(o.flags or []) & {profit.EXPORT_REVIEW, profit.NEWS_AVOID, profit.NEWS_CAUTION}
    return want != have


_LIVE_DEAL_END = frozenset({"PAID", "CANCELLED", "REFUNDED", "NEGOTIATION_FAILED"})


async def _corridor_deals() -> dict[tuple[str, str], list[dict]]:
    """Deals still running, per (hs_code, market): the radar warns before a second prospect."""
    out: dict[tuple[str, str], list[dict]] = {}
    try:
        from services.deals.repository import get_repository as deals_repo  # type: ignore[import]
        repo = deals_repo()
        if hasattr(repo, "__await__"):
            repo = await repo  # type: ignore[misc]
        deals = await repo.list_active(limit=500)
    except Exception as exc:  # noqa: BLE001 - the radar loads without the deal lookup
        logger.debug("Corridor deals unavailable: %s", exc)
        return out
    for d in deals:
        status = str(getattr(getattr(d, "status", None), "value", getattr(d, "status", "")))
        if status in _LIVE_DEAL_END:
            continue
        key = (str(getattr(d, "hs_code", "") or ""), str(getattr(d, "market", "") or "").upper())
        out.setdefault(key, []).append({
            "deal_id": d.deal_id, "status": status,
            "opportunity_id": getattr(d, "opportunity_id", None),
        })
    return out


async def open_opportunities(
    limit: int = 100,
    min_rank: float = 0.0,
    urgency_tier: int | None = None,
) -> list[EnrichedOpportunity]:
    """The opportunities the radar lists: open (ACTIVE / MARGINAL, not expired), one
    per corridor. The directory counts a company's opportunities against this same
    list, so the two pages cannot disagree."""
    repo = await get_repository()
    opps = await repo.list_active(limit=limit * 2, min_rank=min_rank)
    if urgency_tier is not None:
        opps = [o for o in opps if o.urgency_tier == urgency_tier]
    # One open opportunity per corridor: the latest scan of a product × market.
    latest: dict[tuple[str, str], EnrichedOpportunity] = {}
    for o in opps:
        key = (o.hs_code, o.market)
        if key not in latest or o.scanned_at > latest[key].scanned_at:
            latest[key] = o
    return [o for o in opps if latest[(o.hs_code, o.market)] is o][:limit]


async def _opportunity_id_for(hs_code: str, market: str) -> str:
    """A rescan refreshes the corridor's open opportunity (same id) instead of
    adding a second one; a converted (deal started) or closed one is left alone
    and the new scan gets a fresh id."""
    try:
        repo = await get_repository()
        open_ = [o for o in await repo.list_by_hs_market(hs_code, market)
                 if o.status in ("ACTIVE", "MARGINAL")]
    except Exception as exc:  # noqa: BLE001 - a lookup failure must not stop the scan
        logger.warning("Opportunity lookup failed for %s×%s: %s", hs_code, market, exc)
        open_ = []
    if open_:
        return max(open_, key=lambda o: o.scanned_at).opportunity_id
    return _new_opportunity_id()


async def get_opportunity(opportunity_id: str, counterparties: str = "all") -> EnrichedOpportunity | None:
    repo = await get_repository()
    opp = await repo.get(opportunity_id)
    return _with_counterparties(opp, counterparties) if opp else None


async def get_match_seed(opportunity_id: str) -> MatchEngineSeed | None:
    """Return the pre-seeded Match Engine values for an opportunity.

    The Deals service or DealMaker agent calls this endpoint when creating a
    deal from an opportunity to avoid redundant Volza / IndiaMART API calls.
    """
    opp = await get_opportunity(opportunity_id)
    if opp is None:
        return None
    return _build_match_seed(opp)


def _build_match_seed(opp: EnrichedOpportunity) -> MatchEngineSeed:
    # Real buyer-side prices only: signals whose unit is per MT (the Apify
    # actors always label theirs; legacy manifest sources left it implicit).
    buyer_unit_prices = [
        b.unit_price_usd for b in opp.buyer_signals
        if b.unit_price_usd and b.unit_price_usd > 0 and (b.price_unit in (None, "USD/MT"))
    ]
    buyer_price_source: str | None = None
    if buyer_unit_prices:
        buyer_target_price: float | None = round(sum(buyer_unit_prices) / len(buyer_unit_prices), 4)
        buyer_price_source = "buyer_signals"
    elif opp.price_benchmark_usd_per_mt:
        # No named buyer carries a price — anchor on what the market pays per
        # MT (UN Comtrade unit value via the export-market actor).
        buyer_target_price = round(float(opp.price_benchmark_usd_per_mt), 4)
        buyer_price_source = opp.price_benchmark_source or "apify_export_markets"
    else:
        buyer_target_price = None

    # A counterparty the scan-time check failed (sanctions block, GST / IEC
    # inactive) never seeds a deal; verified ones come first (stable otherwise).
    # A "buyer" flagged as an Indian exporter (quality.py) never seeds the outreach
    # either; a supplier whose site names another product goes behind the others.
    _order = {"verified": 0, "unverified": 1}
    sellers = sorted((s for s in opp.seller_candidates if validation.status_of(s) != "failed"),
                     key=lambda s: (quality.PRODUCT_MISMATCH in s.flags, _order[validation.status_of(s)]))
    buyers = [b for b in opp.buyer_signals
              if validation.status_of(b) != "failed" and quality.ROLE_SUSPECT not in b.flags]

    top_sellers = [
        {
            "supplier_id":        s.candidate_id,
            "company_name":       s.company_name,
            "location":           f"{s.location_city}, {s.location_state}",
            "fob_price_usd":      s.estimated_fob_price_usd,
            "supplier_to_port_km": s.supplier_to_port_km,
            "annual_capacity_mt": s.annual_capacity_mt,
            "source":             s.source,
            "listing_url":        s.listing_url,
            "contact_id":         s.contact_id,
            "email":              s.email,
            "phone":              s.phone,
            "website":            s.website,
            "gstin":              s.gstin,
            "iec":                s.iec,
            "udyam":              s.udyam,
            "export_shipments_12m": s.export_shipments_12m,
            "fit_score":          s.fit_score,
            "validation":         s.validation.model_dump(mode="json") if s.validation else None,
        }
        for s in sellers[:5]
    ]

    def _buyer_rank(b: BuyerSignal) -> tuple:
        has_contact = bool(b.email or b.website or b.contact_url)
        return (_order[validation.status_of(b)], -(b.fit_score or 0), not has_contact,
                -(b.urgency_tier or 0))

    top_buyers = [
        {
            "buyer_name":   b.buyer_name,
            "buyer_country": b.buyer_country,
            "company_id":   b.company_id,
            "source":       b.source,
            "signal_type":  b.signal_type,
            "email":        b.email,
            "website":      b.website,
            "phone":        b.phone,
            "address":      b.address,
            "contact_url":  b.contact_url,
            "unit_price_usd": b.unit_price_usd,
            "price_unit":   b.price_unit,
            "fit_score":    b.fit_score,
            "pitch_angle":  b.pitch_angle,
            "fit_reason":   b.fit_reason,
            "risk_score":   b.risk_score,
            "quantity":     b.quantity,
            "quantity_unit": b.quantity_unit,
            "validation":   b.validation.model_dump(mode="json") if b.validation else None,
        }
        for b in sorted(buyers, key=_buyer_rank)[:5]
    ]

    return MatchEngineSeed(
        opportunity_id=opp.opportunity_id,
        hs_code=opp.hs_code,
        market=opp.market,
        buyer_target_price_usd=buyer_target_price,
        buyer_price_source=buyer_price_source,
        top_buyers=top_buyers,
        top_sellers=top_sellers,
        net_price_gap_pct=opp.net_price_gap_pct,
        urgency_tier=opp.urgency_tier,
        confidence_score=opp.confidence_score,
        tariff_data=opp.tariff_data,
        buyer_signals_count=len(opp.buyer_signals),
        seller_candidates_count=len(opp.seller_candidates),
        profit=opp.profit.model_dump(mode="json") if opp.profit else None,
        lot_mt=opp.profit.lot_mt if opp.profit else None,
        flags=list(opp.flags or []),
    )


async def mark_opportunity_converted(opportunity_id: str) -> bool:
    repo = await get_repository()
    return await repo.mark_converted(opportunity_id)


def describe_sources() -> dict[str, Any]:
    """Which buyer / seller / demand sources the scanner can actually reach.

    Powers ``GET /trade-min/sources`` (the Opportunity Radar header and the
    readiness check). ``mode`` is ``live`` (credentials present), ``stub``
    (no credentials — the source contributes nothing) or ``open`` (no key
    needed).
    """
    import os
    from shared.connectors.apify import describe_actors
    from shared.integration_mode import configured  # a sample key from .env.example is not a key

    apify = describe_actors()
    # Keyed by connector name: two connectors (contact finder + company search)
    # share the company-contact-finder-ai actor.
    actors = {a["connector"]: a for a in apify["actors"]}

    def _mode(live: bool) -> str:
        return "live" if live else "stub"

    blocked: dict[str, str] = {}

    def _actor(connector: str, role: str, label: str, detail: str) -> dict[str, Any]:
        a = actors.get(connector, {})
        note = blocked.get(connector)
        return {
            "name": connector,
            "label": label,
            "role": role,
            "provider": "apify",
            "actor": a.get("actor", ""),
            "mode": "stub" if note else _mode(bool(a.get("live"))),
            "detail": f"{detail} ({note})" if note else detail,
            "external": bool(a.get("external")),
            "cache": a.get("cache"),
        }

    def _more(connector: str, role: str, label: str, detail: str) -> dict[str, Any]:
        from shared.connectors.registry import get_connector
        a = get_connector(connector).describe()
        return {"name": connector, "label": label, "role": role, "provider": "apify", "actor": a["actor"],
                "mode": _mode(bool(a["live"])), "detail": detail, "external": False, "cache": a.get("cache")}

    sources: list[dict[str, Any]] = [
        {"name": "comtrade", "label": "UN Comtrade", "role": "demand", "provider": "un_comtrade",
         "mode": _mode(configured("COMTRADE_SUBSCRIPTION_KEY")),
         "detail": "Historical import volumes + CIF/FOB value ratio (Phase 1)."},
        {"name": "uk_hmrc", "label": "UK HMRC trade statistics", "role": "demand", "provider": "uk_hmrc",
         "mode": "open" if os.getenv("NATIONAL_TRADE_SOURCES_ENABLED", "true").lower() not in ("0", "false", "no", "off")
         else "stub",
         "detail": "UK monthly imports by CN8 with value and kg (Phase 1, market GB)."},
        {"name": "eurostat_comext", "label": "Eurostat Comext", "role": "demand", "provider": "eurostat",
         "mode": "open" if os.getenv("NATIONAL_TRADE_SOURCES_ENABLED", "true").lower() not in ("0", "false", "no", "off")
         else "stub",
         "detail": "EU monthly imports by product and partner with value and 100 kg (Phase 1, EU markets)."},
        {"name": "census", "label": "US Census trade", "role": "demand", "provider": "us_census",
         "mode": _mode(configured("CENSUS_API_KEY")),
         "detail": "US import statistics (Phase 1, US market only)."},
        _actor("apify_export_markets", "demand", "Export markets (Comtrade actor)",
               "Market demand + what each market pays per MT - the buyer price benchmark (Phase 1)."),
        _actor("apify_company_search", "buyers", "Buyer search (importers / distributors)",
               "Named importers and distributors per market from a web search, each with a checked "
               "e-mail / phone from its own site (Phase 2; also finds Indian suppliers in Phase 4)."),
        {"name": "alibaba_rfq", "label": "Alibaba Open Platform RFQ", "role": "buyers", "provider": "alibaba_api",
         "mode": _mode(configured("ALIBABA_APP_KEY", "ALIBABA_APP_SECRET")),
         "detail": "Official RFQ feed (Phase 2) - needs an Alibaba developer app."},
        {"name": "eu_ted", "label": "EU TED tenders", "role": "buyers", "provider": "eu_ted",
         "mode": "open", "detail": "EU institutional tenders (Phase 2, EU markets)."},
        {"name": "gdelt_disruption", "label": "GDELT disruptions", "role": "demand", "provider": "gdelt",
         "mode": "open", "detail": "Supply disruptions in competitor origins (urgency tier 4)."},
        {"name": "wits_tariff", "label": "World Bank WITS tariffs", "role": "tariff", "provider": "wits",
         "mode": "open", "detail": "Applied import duty at HS-6 (Phase 3 tariff gate)."},
        {"name": "mandi_prices", "label": "Mandi prices (Agmarknet)", "role": "sellers", "provider": "data_gov_in",
         "mode": _mode(configured("DATA_GOV_IN_API_KEY")),
         "detail": "Indian wholesale prices: the supplier-side price estimate before any quote "
                   "(needs DATA_GOV_IN_API_KEY from data.gov.in)."},
        {"name": "indiamart", "label": "IndiaMART", "role": "sellers", "provider": "indiamart_api",
         "mode": _mode(configured("INDIAMART_API_KEY", "INDIAMART_MOBILE")),
         "detail": "Seller catalogue search + RFQ dispatch (Phase 4)."},
        {"name": "tradeindia", "label": "TradeIndia", "role": "sellers", "provider": "tradeindia_api",
         "mode": _mode(configured("TRADEINDIA_API_KEY")),
         "detail": "Fallback seller directory (Phase 4)."},
        _actor("apify_contact_finder", "enrichment", "Company contact finder",
               "Buyer/supplier website, checked e-mail, phone, VAT id before the first outbound mail."),
        _actor("apify_counterparty_check", "screening", "Counterparty screening",
               "OFAC / UN / EU / UK sanctions, GLEIF LEI, EU VIES - gates the Proforma Invoice."),
        _actor("apify_email_qualifier", "enrichment", "E-mail deliverability",
               "Verifies a counterparty address before PortLess writes to it."),
        _more("apify_india_export_stats", "demand", "India export statistics",
              "What each market paid for India's goods month by month: the buyer price in the profit."),
        _more("apify_india_b2b", "sellers", "Supplier asking prices",
              "Indian sellers' listed prices: the supplier price in the profit; the sellers join the directory."),
        _more("apify_export_incentives", "sellers", "Export incentives",
              "RoDTEP and duty drawback rates, counted once you confirm eligibility."),
        _more("apify_us_tariff", "tariff", "US import duty on Indian goods",
              "MFN plus the additional duties, per product."),
        _more("apify_india_trade_portal", "tariff", "India Trade Portal",
              "Trade-agreement duty and import rules per market."),
        _more("apify_freight_index", "logistics", "Container freight index",
              "Weekly index per region: tests whether a margin survives today's freight."),
        _actor("apify_carrier_tracking", "logistics", "Carrier tracking (external actor)",
               "Container / BL milestones for shipments in transit; DELIVERED opens the buyer's "
               "acceptance window. Built outside /actor-pipeline; stubs until it exists."),
    ]
    live = sum(1 for src in sources if src["mode"] in ("live", "open"))
    return {
        "apify": {"token_present": apify["token_present"], "owner": apify["owner"],
                  "ai_tier": apify["ai_tier"], "max_items": apify["max_items"],
                  "max_runs_per_day": apify.get("max_runs_per_day", 0),
                  "runs_today": apify.get("runs_today", 0)},
        "live_count": live,
        "total": len(sources),
        "sources": sources,
    }


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _safe_float(value: object) -> float | None:
    if value is None:
        return None
    try:
        return float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None
