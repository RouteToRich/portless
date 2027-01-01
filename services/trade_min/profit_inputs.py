"""Real prices behind the radar's profit, read by PortLess's own Apify actors.

The profit used to rest on last year's Comtrade averages, one freight figure per region and no export
incentive. ``refresh`` works from the open opportunities themselves (no catalogue needed) and fills:

=================  ==============================  ====================================================
step               actor                           what the profit does with it
=================  ==============================  ====================================================
``india_exports``  india-export-stats-ai           buyer price: what the market paid for India's goods
                                                   in the last 12 months (FOB, brought to CIF)
``listings``       india-b2b-suppliers-ai          supplier price: median asking price (ex works,
                                                   brought to FOB); the sellers join the directory
``incentives``     export-incentives-ai            RoDTEP + drawback **proposed**, never counted as
                                                   income until staff confirm eligibility
``us_duty``        import-tariff-lookup-ai         the duty a US buyer pays on Indian goods, with the
                                                   additional duties no free tariff source has
``trade_portal``   india-trade-portal-ai           normal and trade-agreement duty in other markets
``freight_index``  freight-rate-index-ai           a stress test: the margin if freight cost what the
                                                   public container index says
=================  ==============================  ====================================================

A run takes minutes, so it is a background task (``start``) whose progress ``state`` returns. What was
read stays in Mongo ``profit_inputs`` with its date and is asked again only after ``REFRESH_DAYS``
(``force`` asks now). The list and ``profit.compute`` only read the cache: loading the radar never starts
a paid run. ``weekly`` (deal watcher) keeps it fresh; ``PROFIT_INPUTS_ENABLED=false`` switches that off.
"""
from __future__ import annotations

import asyncio
import logging
import os
import re
import statistics
from collections.abc import Awaitable, Callable
from datetime import datetime, timedelta, timezone
from typing import Any

from .config import DEFAULT_CONFIG, TradeMinConfig
from .schemas import EnrichedOpportunity

logger = logging.getLogger(__name__)

STEPS = ("india_exports", "listings", "incentives", "us_duty", "trade_portal", "freight_index")
REFRESH_DAYS = {"india_exports": 25, "listings": 7, "incentives": 7, "us_duty": 7, "trade_portal": 30, "freight_index": 7}
_USE_DAYS = {"listings": 45, "us_duty": 45, "freight_index": 30}
"""A fact older than this is no longer used in the profit."""
MIN_LISTINGS = 3
STALLED_MINUTES = 12
"""Longer than the slowest single actor run (10 minutes)."""
FEU_PAYLOAD_MT = 26.5
EXTRA_DUTY = "india_extra_duty"

_facts: dict[str, dict[str, Any]] = {}
_state: dict[str, Any] = {"running": False}
_task: asyncio.Task[Any] | None = None
_last: dict[str, datetime] = {}


def enabled() -> bool:
    return os.getenv("PROFIT_INPUTS_ENABLED", "true").strip().lower() not in ("0", "false", "no", "off")


def reset_for_tests() -> None:
    global _task
    _facts.clear()
    _last.clear()
    _state.clear()
    _state["running"] = False
    _task = None


# ── Facts: one small document per answer, with the date it was read ─────────

def _collection() -> Any:
    try:
        from shared.mongo import collection
        return collection("profit_inputs")
    except Exception:  # noqa: BLE001
        return None


def _hs6(hs: Any) -> str:
    return "".join(ch for ch in str(hs or "") if ch.isdigit())[:6]


async def _put(key: str, value: dict[str, Any]) -> None:
    doc = {**value, "key": key, "at": datetime.now(timezone.utc).isoformat()}
    _facts[key] = doc
    col = _collection()
    if col is not None:
        try:
            await col.replace_one({"key": key}, dict(doc), upsert=True)
        except Exception as exc:  # noqa: BLE001
            logger.warning("ProfitInputs: %s not stored (kept in memory): %s", key, exc)


async def load() -> None:
    col = _collection()
    if col is None:
        return
    try:
        for d in [d async for d in col.find({"key": {"$ne": "state"}}, {"_id": 0})]:
            _facts[d["key"]] = d
    except Exception as exc:  # noqa: BLE001
        logger.warning("ProfitInputs: stored facts not read: %s", exc)


def _age_days(doc: dict[str, Any]) -> float:
    return (datetime.now(timezone.utc) - datetime.fromisoformat(doc["at"])).total_seconds() / 86400.0


def _fact(key: str, step: str) -> dict[str, Any] | None:
    doc = _facts.get(key)
    return doc if doc and _age_days(doc) <= _USE_DAYS[step] else None


def _due(step: str, items: list[str], force: bool) -> list[str]:
    """The items never asked, or asked longer ago than the step's refresh interval."""
    return [i for i in items if force or f"asked:{step}:{i}" not in _facts
            or _age_days(_facts[f"asked:{step}:{i}"]) >= REFRESH_DAYS[step]]


async def _asked(step: str, items: list[str]) -> None:
    for i in items:
        await _put(f"asked:{step}:{i}", {})


# ── Supplier asking prices ──────────────────────────────────────────────────

_NOT_GOODS = re.compile(r"\b(machine|machinery|plants?|equipment|grinder|dryer|oleoresin|oils?|extract|pickle|sauce|"
                        r"paste|thokku|chutney|masala|flavou?r|capsules?|essence)\b|(?<!in )\b(?:mesh|net|packing) bags?\s*$", re.I)
_PROCESSED = re.compile(r"\b(dehydrated|dried|dry|powder|flakes?|granules?|minced|chopped|fried|peeled)\b", re.I)


def listing_fits(title: str | None, hs_code: str) -> bool:
    """The listing sells the HS code's goods: not a machine, an extract or a ready food, and not a
    dried / ground form when the code is the fresh vegetable (HS 0701 to 0709)."""
    from shared import hs_names
    text = title or ""
    hs = _hs6(hs_code)
    odd = _NOT_GOODS.search(text)
    if not text.strip() or (odd and odd.group(0).lower() not in (hs_names.search_name(hs) or "").lower()):
        return False
    if "0701" <= hs[:4] <= "0709" and _PROCESSED.search(text):
        return False
    return True


def summarise_listings(companies: list[dict[str, Any]], hs_code: str) -> dict[str, Any] | None:
    """Pure: the asking prices of the fitting listings, one per seller, or None with fewer than three."""
    best: dict[str, float] = {}
    sites = sorted({str(c.get("source") or "").removeprefix("b2b:") for c in companies} - {""})
    for c in companies:
        price = c.get("price_usd_per_mt")
        if price and listing_fits(c.get("listing_title"), hs_code):
            name = str(c.get("name") or "").lower()
            best[name] = min(best.get(name, float("inf")), float(price))
    prices = sorted(best.values())
    if len(prices) < MIN_LISTINGS:
        return None
    q = statistics.quantiles(prices, n=4, method="inclusive")
    return {"median": round(q[1], 2), "low": round(q[0], 2), "high": round(q[2], 2), "sellers": len(prices),
            "sites": sites}


def listing_price(hs_code: str) -> dict[str, Any] | None:
    """The supplier-side estimate for the profit: FOB from the listed ex-works asking prices."""
    f = _fact(f"listings:{_hs6(hs_code)}", "listings")
    if not f:
        return None
    from shared.orchestration.trade_costs import exw_to_fob
    fob = {k: exw_to_fob(float(f[k]), "EXW") for k in ("median", "low", "high")}
    return {**fob, "sellers": f["sellers"], "as_of": f["at"][:10],
            "note": (f"median asking price of {f['sellers']} Indian sellers on {', '.join(f.get('sites') or ['B2B sites'])} ({f['at'][:10]}), "
                     f"{f['median']:,.0f} USD/MT ex works + road to port; a listing, not a quote")}


# ── US duty ─────────────────────────────────────────────────────────────────

def us_duty(hs_code: str, price_usd_per_mt: float | None = None) -> dict[str, Any] | None:
    """The duty a US buyer pays on Indian goods of the code. The code has several 10-digit lines: the
    highest counts. A specific rate (US cents per kg) needs the price to become a percentage."""
    f = _fact(f"us_duty:{_hs6(hs_code)}", "us_duty")
    if not f or not f.get("lines"):
        return None
    best: dict[str, Any] | None = None
    for t in f["lines"]:
        extra = round(sum(a["rate_pct"] or 0.0 for a in t["additional"]), 2)
        base, partial = t["mfn_pct"], False
        if base is None and t.get("mfn_usd_per_mt") and price_usd_per_mt:
            base = t["mfn_usd_per_mt"] / price_usd_per_mt * 100.0
        if base is None:
            base, partial = 0.0, True
        total = round(max(t.get("total_pct") or 0.0, base + extra), 2)
        if best is None or total > best["total_pct"]:
            best = {"total_pct": total, "extra_pct": extra, "mfn_text": t.get("mfn_text"), "partial": partial,
                    "programmes": sorted({a["programme"] for a in t["additional"] if a.get("programme")}),
                    "as_of": f["at"][:10]}
    return best


def duty_note(duty: dict[str, Any]) -> str:
    parts = [f"US duty on Indian goods {duty['total_pct']:g}%: MFN {duty['mfn_text'] or 'rate'}"]
    if duty["extra_pct"]:
        parts.append(f"+ {duty['extra_pct']:g}% {', '.join(duty['programmes'])}")
    if duty["partial"]:
        parts.append("(the per-kg MFN duty is not in the percentage)")
    return " ".join(parts) + f". Anti-dumping duty not checked. Read {duty['as_of']}."


def apply_duty(opp: EnrichedOpportunity, config: TradeMinConfig = DEFAULT_CONFIG) -> bool:
    """Put the duty that was read on the opportunity and move its net gap and market score with it."""
    from shared import trade_agreements
    from shared.orchestration import destination_rules

    from . import ranking
    t = opp.tariff_data
    if t is None:
        return False
    update: dict[str, Any] | None = None
    if opp.market.upper() == "US":
        duty = us_duty(opp.hs_code, opp.india_to_market_usd_per_mt or opp.price_benchmark_usd_per_mt)
        if duty:
            update = {"applied_duty_pct": duty["total_pct"], "verified": not duty["partial"],
                      "extra_duty_pct": duty["extra_pct"] or None, "note": duty_note(duty)}
    else:
        pref = destination_rules.preferential(opp.hs_code, opp.market)
        mfn = destination_rules.mfn(opp.hs_code, opp.market)
        if pref and (mfn is None or pref["rate_pct"] <= mfn):
            update = {"applied_duty_pct": round(float(pref["rate_pct"]), 2), "verified": True,
                      "rules_of_origin": f"{pref.get('agreement') or 'trade agreement'}: "
                                         f"{pref.get('rules_of_origin') or 'preferential certificate of origin'}",
                      "note": (f"{pref['rate_pct']:g}% under the {pref.get('agreement') or 'trade agreement'}"
                               + (f" instead of {mfn:g}%" if mfn is not None and mfn > pref["rate_pct"] else "")
                               + " (India Trade Portal)")}
        elif mfn is not None and not t.verified:
            update = {"applied_duty_pct": round(mfn, 2), "verified": True, "note": f"{mfn:g}% MFN (India Trade Portal)"}
        # No rate under an agreement: say what is known about one, unless the portal answered and had none.
        early = trade_agreements.waiting(opp.market)
        hint = trade_agreements.hint(opp.market) if not pref and (early or not destination_rules.read(opp.hs_code, opp.market)) else None
        if hint and update:
            update["note"] += f". {hint}"
        elif hint:
            before = (t.note or "").split(trade_agreements.HINT)[0].rstrip()
            opp.tariff_data = t.model_copy(update={"note": f"{before} {hint}".strip()})
    if update is None:
        return False
    update["total_landed_cost_add_pct"] = update["applied_duty_pct"]
    moved = update["applied_duty_pct"] - t.total_landed_cost_add_pct
    opp.tariff_data = t.model_copy(update=update)
    if moved and opp.price_gap_pct:
        opp.net_price_gap_pct = round(opp.net_price_gap_pct - moved, 2)
        opp.tariff_viable = opp.net_price_gap_pct >= config.tariff_marginal_floor
        opp.arbitrage_rank = ranking.arbitrage_rank(opp.demand_index, opp.net_price_gap_pct, config,
                                                    gap_suspect=opp.gap_suspect)
    return True


# ── Freight stress test ─────────────────────────────────────────────────────

_LANE_OF_REGION = {"middle_east": "Middle East", "southeast_asia": "South East Asia", "europe": "Europe",
                   "africa": "South Africa", "north_america": "USEC", "latin_america": "Latin America East Coast",
                   "oceania": "Australia"}
_MEDITERRANEAN = frozenset("ES IT GR HR SI TR EG DZ TN MA MT CY".split())


def freight_benchmark(market: str, container_type: str = "dry") -> dict[str, Any] | None:
    """USD per MT at the public container index of the region (KCCI, out of Busan: no index covers the
    lanes out of India), for the stress test only."""
    from shared.orchestration import landed_cost as lc

    from . import freight_lanes
    f = _fact("freight_index:kcci", "freight_index")
    cc = (market or "").upper()
    name = "Mediterranean" if cc in _MEDITERRANEAN else _LANE_OF_REGION.get(lc._REGION_OF.get(cc, ""))  # noqa: SLF001
    lane = next((x for x in (f or {}).get("lanes") or [] if x["lane"] == name), None)
    if not lane:
        return None
    per_mt = lane["usd_per_feu"] / FEU_PAYLOAD_MT * (freight_lanes.reefer_factor() if container_type == "reefer" else 1.0)
    change = lane.get("change_4w_pct")
    return {"usd_per_mt": round(per_mt, 2), "change_4w_pct": change,
            "note": (f"KCCI {name} {lane['usd_per_feu']:,.0f} USD per 40' box, week of {lane.get('week') or f['at'][:10]}"
                     + (f", {change:+.0f}% in 4 weeks" if change is not None else "")
                     + "; the index sails from Korea, so ask a forwarder for the lane from India")}


# ── Refresh ─────────────────────────────────────────────────────────────────

class _Refused(Exception):
    """The run did not happen (budget, plan) or ended without an answer."""


async def _ask(connector: str, request: dict[str, Any]) -> dict[str, Any]:
    from shared.connectors.registry import get_connector
    conn = get_connector(connector)
    res = await conn.quote(request)
    if res.get("stub"):
        raise _Refused("no Apify token, or this actor is switched off")
    run = getattr(conn, "last_run", None) or {}
    if run.get("status") not in (None, "SUCCEEDED") and not res.get("total"):
        raise _Refused(str(run.get("statusMessage") or f"run {run['status']}")[:200])
    return res


async def _step_india_exports(opps: list[EnrichedOpportunity], force: bool) -> str:
    from . import india_exports
    due = _due("india_exports", sorted({f"{_hs6(o.hs_code)}:{o.market.upper()}" for o in opps}), force)
    if not due:
        return ""
    # One run per product: asked together the reader is slow and loses some products' unit, and with it
    # the quantity and the price. A product that still has none is asked again next time.
    async def one(hs: str, markets: list[str]) -> tuple[int, list[str]]:
        rows = (await _ask("apify_india_export_stats", {"hs_codes": [hs], "countries": markets}))["rows"]
        stored, lost = await india_exports.apply(rows), _without_quantity(rows)
        if not lost:
            await _asked("india_exports", [f"{hs}:{m}" for m in markets])
        return stored, lost

    done, failed = await _per_product(due, one, at_once=3)
    lost = [hs for _, missing in done for hs in missing]
    return (f"{sum(n for n, _ in done)} monthly figures for {len(due)} product × market pairs"
            + (f"; no quantity for HS {', '.join(lost)}" if lost else "") + failed)


async def _per_product(due: list[str], one: Callable[[str, list[str]], Awaitable[Any]], at_once: int) -> tuple[list[Any], str]:
    """``one(hs, markets)`` for every product of the due ``hs:market`` pairs, a few at a time: the answers and
    a remark on the failed ones. Raises only when every run failed."""
    by_hs: dict[str, list[str]] = {}
    for d in due:
        by_hs.setdefault(d.split(":")[0], []).append(d.split(":")[1])
    gate = asyncio.Semaphore(at_once)

    async def gated(hs: str, markets: list[str]) -> Any:
        async with gate:
            return await one(hs, markets)

    done = await asyncio.gather(*(gated(hs, m) for hs, m in by_hs.items()), return_exceptions=True)
    failed = [r for r in done if isinstance(r, BaseException)]
    if failed and len(failed) == len(done):
        raise failed[0]
    return [r for r in done if not isinstance(r, BaseException)], f"; {len(failed)} run(s) failed" if failed else ""


def _without_quantity(rows: list[dict[str, Any]]) -> list[str]:
    """Products with export value but no quantity in any month."""
    value = {_hs6(r["hs_code"]) for r in rows if r.get("value_usd")}
    return sorted(value - {_hs6(r["hs_code"]) for r in rows if r.get("quantity_mt")})


async def _step_listings(opps: list[EnrichedOpportunity], force: bool) -> str:
    from shared import hs_names

    from . import directory_sources
    names = {hs: hs_names.search_name(hs) for hs in _due("listings", sorted({_hs6(o.hs_code) for o in opps}), force)}
    names = {hs: n for hs, n in names.items() if n}
    if not names:
        return ""
    res = await _ask("apify_india_b2b", {"products": sorted(set(names.values())), "max_items": min(200, 40 * len(names))})
    found = sellers = 0
    for hs, name in names.items():
        rows = [c for c in res["companies"] if str(c.get("product_query") or "").lower() == name.lower()
                and listing_fits(c.get("listing_title"), hs)]
        summary = summarise_listings(rows, hs)
        if summary:
            await _put(f"listings:{hs}", summary)
            found += 1
        sellers += (await directory_sources.ingest(rows, hs, None))["stored"]
    await _asked("listings", list(names))
    return f"asking prices for {found} of {len(names)} products, {sellers} sellers added to the directory"


async def _step_incentives(opps: list[EnrichedOpportunity], force: bool) -> str:
    from . import incentives
    due = _due("incentives", sorted({_hs6(o.hs_code) for o in opps}), force)
    if not due:
        return ""
    res = await _ask("apify_export_incentives", {"hs_codes": due})
    n = 0
    for hs in due:
        n += bool(await incentives.propose(hs, [r for r in res["incentives"] if r["hs_code"][:6] == hs]))
    await _asked("incentives", due)
    return f"RoDTEP / drawback rates for {n} of {len(due)} products, to be confirmed"


async def _step_us_duty(opps: list[EnrichedOpportunity], force: bool) -> str:
    due = _due("us_duty", sorted({_hs6(o.hs_code) for o in opps if o.market.upper() == "US"}), force)
    if not due:
        return ""
    res = await _ask("apify_us_tariff", {"hs_codes": due})
    n = 0
    for hs in due:
        lines = [t for t in res["tariffs"] if t["hs_code"][:6] == hs]
        if lines:
            await _put(f"us_duty:{hs}", {"lines": lines})
            n += 1
    await _asked("us_duty", due)
    return f"US duty for {n} of {len(due)} products"


async def _step_trade_portal(opps: list[EnrichedOpportunity], force: bool) -> str:
    from shared.orchestration import destination_rules
    from shared import trade_agreements
    pairs = sorted({f"{_hs6(o.hs_code)}:{o.market.upper()}" for o in opps if o.market.upper() != "US"})
    due = _due("trade_portal", pairs, force)
    # An agreement that came into force since the last reading changes the duty from that day.
    due = sorted({*due, *(p for p in pairs if (asked := _facts.get(f"asked:trade_portal:{p}"))
                          and trade_agreements.started_after(p.split(":")[1], datetime.fromisoformat(asked["at"]).date()))})
    if not due:
        return ""

    async def one(hs: str, markets: list[str]) -> int:
        res = await _ask("apify_india_trade_portal", {"hs_codes": [hs], "countries": markets})
        for row in res["requirements"]:
            await destination_rules.apply_itp(row)
        await _asked("trade_portal", [f"{hs}:{m}" for m in markets])
        return len(res["requirements"])

    done, failed = await _per_product(due, one, at_once=2)  # the portal is a slow public site
    return f"duty and import rules for {sum(done)} of {len(due)} product × market pairs{failed}"


async def _step_freight_index(opps: list[EnrichedOpportunity], force: bool) -> str:
    if not _due("freight_index", ["kcci"], force):
        return ""
    res = await _ask("apify_freight_index", {})
    if not res["lanes"]:
        raise _Refused("the index gave no lane")
    await _put("freight_index:kcci", {"lanes": res["lanes"]})
    await _asked("freight_index", ["kcci"])
    return f"container index for {len(res['lanes'])} regions"


_RUN: dict[str, Callable[[list[EnrichedOpportunity], bool], Awaitable[str]]] = {
    "india_exports": _step_india_exports, "listings": _step_listings, "incentives": _step_incentives,
    "us_duty": _step_us_duty, "trade_portal": _step_trade_portal, "freight_index": _step_freight_index,
}


async def recompute(hs_code: str | None = None, market: str | None = None) -> int:
    """Recompute and save the open opportunities a changed input touches; returns how many changed."""
    from . import profit, service
    from .repository import get_repository
    repo = await get_repository()
    changed = 0
    for o in await service.open_opportunities(limit=500):
        if (hs_code and not _hs6(o.hs_code).startswith(_hs6(hs_code)[:6])) or (market and o.market.upper() != market.upper()):
            continue
        before = o.model_dump()
        apply_duty(o)
        await profit.attach(o)
        if o.model_dump() != before:
            await repo.save(o)
            changed += 1
    return changed


async def refresh(opportunity_id: str | None = None, *, force: bool = False) -> dict[str, Any]:
    """Run every step for the open opportunities (or one), then recompute their profit. One step failing
    never stops the others; each reports ``ok`` / ``fresh`` / ``failed`` with a sentence."""
    from shared.connectors.apify import start_cost_meter

    from . import service
    meter = start_cost_meter()
    opps = await service.open_opportunities(limit=500)
    if opportunity_id:
        opps = [o for o in opps if o.opportunity_id == opportunity_id]
    steps: dict[str, dict[str, str]] = {s: {"status": "running", "detail": ""} for s in STEPS}
    _state["steps"] = steps

    async def one(step: str) -> None:
        try:
            detail = await _RUN[step](opps, force)
            steps[step] = {"status": "ok", "detail": detail} if detail else {"status": "fresh", "detail": "already up to date"}
        except Exception as exc:  # noqa: BLE001 - reported to the page, the other steps go on
            logger.warning("ProfitInputs: %s failed: %s", step, exc)
            steps[step] = {"status": "failed", "detail": str(exc)[:200] or type(exc).__name__}
        await _save_state()

    if opps:
        await asyncio.gather(*(one(s) for s in STEPS))
    else:
        steps.clear()
    changed = await recompute()
    return {"opportunities": len(opps), "changed": changed, "steps": steps, "runs": meter["runs"], "usd": meter["usd"]}


def state() -> dict[str, Any]:
    return dict(_state)


async def current() -> dict[str, Any]:
    """The state for the page, whichever instance runs the job: this process's own, else the one in Mongo. A
    job without a sign of life for ``STALLED_MINUTES`` was cut off by its host: it is reported as stopped."""
    col = _collection()
    if _state.get("running") or col is None:
        return state()
    try:
        doc = await col.find_one({"key": "state"}, {"_id": 0})
    except Exception as exc:  # noqa: BLE001
        logger.warning("ProfitInputs: stored state not read: %s", exc)
        return state()
    if not doc:
        return state()
    out = {k: v for k, v in doc.items() if k not in ("key", "at")}
    if out.get("running") and _age_days(doc) * 1440.0 > STALLED_MINUTES:
        steps = {k: v for k, v in (out.get("steps") or {}).items() if v["status"] != "running"}
        out.update(running=False, finished_at=doc["at"], steps=steps,
                   error="the server was stopped before the end; press Refresh prices to read the rest")
    return out


async def _save_state() -> None:
    col = _collection()
    if col is None:
        return
    try:
        await col.replace_one({"key": "state"}, {**_state, "key": "state",
                                                 "at": datetime.now(timezone.utc).isoformat()}, upsert=True)
    except Exception as exc:  # noqa: BLE001
        logger.warning("ProfitInputs: state not stored: %s", exc)


def start(opportunity_id: str | None = None, *, force: bool = False, by: str = "operator") -> dict[str, Any]:
    """Start a refresh in the background; while one runs, its state comes back instead."""
    global _task
    if _state.get("running"):
        return state()
    _state.clear()
    _state.update(running=True, started_at=datetime.now(timezone.utc).isoformat(), by=by, steps={}, error=None)

    async def job() -> None:
        await _save_state()
        try:
            _state.update(await refresh(opportunity_id, force=force))
        except Exception as exc:  # noqa: BLE001
            logger.exception("ProfitInputs: refresh failed")
            _state["error"] = str(exc)[:200]
        finally:
            _state.update(running=False, finished_at=datetime.now(timezone.utc).isoformat())
            await _save_state()

    _task = asyncio.create_task(job())
    return state()


async def run(by: str) -> dict[str, Any]:
    """A refresh of what is due, awaited to its end (a serverless host stops background work)."""
    start(by=by)
    if _task is not None:
        await _task
    return state()


async def weekly(now: datetime | None = None) -> dict[str, Any] | None:
    """Deal watcher: once a day start what is due (each input has its own interval)."""
    if not enabled():
        return None
    now = now or datetime.now(timezone.utc)
    if _last.get("run") and now - _last["run"] < timedelta(days=1):
        return None
    _last["run"] = now
    from shared.connectors.apify import apify_enabled
    if not apify_enabled():
        return {"stub": True}
    start(by="deal watcher")
    return {"started": True}
