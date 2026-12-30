"""PortLess-owned Apify actors — buyer / seller identification + enrichment.

PortLess generates and publishes its own Apify actors (the ``rich_minds``
account, built with the actor pipeline in ``C:/workArea/pandian/apify-actors``).
This module is the ONE place the backend talks to them. Every actor is reached
through the same ``ApifyActorConnector`` base (run → wait → read dataset) and a
thin subclass that maps the actor's dataset rows onto the shapes the pipeline
already consumes (``BuyerSignal``, ``SellerCandidate``, deal ``Party`` …), so a
paid API could replace any actor later without touching the pipeline.

Actors and where they plug in
-----------------------------
  us-importer-finder-ai       Trade-Min Phase 2 — named US buyers from customs
                              records (shipments, lanes, website/phone, fit)
  alibaba-rfq-leads-ai        Trade-Min Phase 2 — live buying requests (Level 3
                              intent) with buyer country, quantity, target price
  export-market-finder-ai     Trade-Min Phase 1 — UN Comtrade demand + the
                              market's real unit value per kg (buyer price
                              benchmark that replaces the 1.25× FOB heuristic)
  india-supplier-finder-ai    Trade-Min Phase 4 — Indian suppliers with price,
                              MOQ, GSTIN, contact (generate with /actor-pipeline;
                              the expected row schema is documented on the class)
  company-contact-finder-ai   Deal enrichment — buyer/supplier website, checked
                              e-mail, phone, VAT id (E-5 → E-2 → E-3 chain)
  counterparty-check-ai       Deal enrichment — OFAC/UN/EU/UK sanctions, GLEIF
                              LEI, EU VIES before the PI goes out (E-9 / E-10)
  email-list-qualifier-ai     Deal enrichment — deliverability check of a
                              counterparty address before the first outbound mail

Configuration (all optional — the connector degrades to an empty result)
------------------------------------------------------------------------
  APIFY_TOKEN                   API token. When unset the connector also looks
                                in ~/.apify/auth.json (the Apify CLI login) unless
                                APIFY_TOKEN_AUTODISCOVER=false.
  APIFY_ACTOR_OWNER             Apify username that owns the actors (rich_minds)
  APIFY_ACTOR_<KEY>             Per-actor override — a slug, ``owner~slug`` or an
                                actor id. Keys: US_IMPORTER_FINDER,
                                ALIBABA_RFQ_LEADS, EXPORT_MARKET_FINDER,
                                INDIA_SUPPLIER_FINDER, COMPANY_CONTACT_FINDER,
                                COUNTERPARTY_CHECK, EMAIL_LIST_QUALIFIER
  APIFY_ENABLE_AI               true (default) → the actors' AI tier (fit score,
                                reason, pitch angle); false → rule tier (cheaper)
  APIFY_MAX_ITEMS               cap per call (default 25 — each actor's free units)
  APIFY_RUN_TIMEOUT_SECONDS     wall-clock budget per actor run (default 240)
  APIFY_MAX_DISCOVERY_CHARGE_USD cap on what a source Store actor may charge (0.5)
  APIFY_WEBHOOK_SECRET          HMAC secret for actor → PortLess webhooks

Graceful degradation: no token → ``quote()`` returns an empty, well-formed
result (``{"buyers": [], "total": 0, "stub": True}``) and logs once. A run that
fails or times out raises ``ApifyError`` (callers wrap it like any connector).
"""
from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import logging
import math
import os
import re
from pathlib import Path
from typing import Any

import httpx

from .base import Connector

logger = logging.getLogger(__name__)

_DEFAULT_BASE_URL = "https://api.apify.com/v2"
_DEFAULT_OWNER = "rich_minds"
_TERMINAL_RUN_STATUSES = {"SUCCEEDED", "FAILED", "ABORTED", "TIMED-OUT", "TIMING-OUT", "ABORTING"}
_WAIT_CHUNK_SECONDS = 60  # Apify caps waitForFinish at 60s per poll (300s on run start)

_warned_no_token = False

# ── Daily run / spend budget, result cache, tracking pause ────────────────
# APIFY_MAX_RUNS_PER_DAY / APIFY_MAX_USD_PER_DAY counted per UTC day in Mongo
# (platform_costs), a result cache per actor input and the carrier-tracking
# pause after source_refused live in apify_usage (see its docstring).
from . import apify_usage as _usage  # noqa: E402
from .apify_usage import (  # noqa: E402,F401 - re-exported for callers and tests
    _runs_by_day, max_runs_per_day, max_usd_per_day, run_budget_left, runs_today, usage_today, usd_today,
)

_warned_run_cap: str | None = None


def _count_run(actor: str = "other") -> None:
    _usage.count_run(actor)


# ── Cost meter: what one scan / rescore of an opportunity spent ──────────
# ``start_cost_meter()`` in the caller; every finished run inside that context
# adds its count and ``usageTotalUsd``. A run shared by several corridors (the
# in-flight coalescing in trade_min) is counted once, on the corridor that started it.
import contextvars as _cv

_COST_METER: _cv.ContextVar[dict[str, Any] | None] = _cv.ContextVar("apify_cost_meter", default=None)


def start_cost_meter() -> dict[str, Any]:
    meter: dict[str, Any] = {"runs": 0, "usd": 0.0}
    _COST_METER.set(meter)
    return meter


def _meter_run(run: dict[str, Any] | None) -> None:
    try:
        from shared import deal_costs
        deal_costs.add(apify_runs=1, apify_usd=float((run or {}).get("usageTotalUsd") or 0.0))
    except Exception:  # noqa: BLE001 - counting never affects the run
        pass
    meter = _COST_METER.get()
    if meter is None:
        return
    meter["runs"] += 1
    try:
        meter["usd"] = round(meter["usd"] + float((run or {}).get("usageTotalUsd") or 0.0), 4)
    except (TypeError, ValueError):
        pass


def reset_run_budget_for_tests() -> None:
    global _warned_run_cap
    _usage.reset_for_tests()
    _warned_run_cap = None


class ApifyError(Exception):
    """Raised when an actor run cannot be started, fails, or its dataset cannot be read."""


# ---------------------------------------------------------------------------
# Credentials / configuration helpers
# ---------------------------------------------------------------------------

def _autodiscover_token() -> str:
    """Token from the Apify CLI login (~/.apify/auth.json) — dev convenience,
    mirrors the NATS *.creds auto-discovery. Never logged."""
    if os.getenv("APIFY_TOKEN_AUTODISCOVER", "true").strip().lower() in ("0", "false", "no", "off"):
        return ""
    for base in (Path.home(), Path(os.getenv("USERPROFILE", "") or Path.home())):
        path = base / ".apify" / "auth.json"
        try:
            if path.is_file():
                data = json.loads(path.read_text(encoding="utf-8"))
                token = str(data.get("token") or "")
                if token:
                    return token
        except Exception as exc:  # noqa: BLE001
            logger.debug("Apify: could not read %s: %s", path, exc)
    return ""


def apify_token() -> str:
    return os.getenv("APIFY_TOKEN", "").strip() or _autodiscover_token()


def apify_owner() -> str:
    return os.getenv("APIFY_ACTOR_OWNER", _DEFAULT_OWNER).strip() or _DEFAULT_OWNER


def apify_enabled() -> bool:
    return bool(apify_token())


def _flag(name: str, default: bool) -> bool:
    raw = os.getenv(name)
    if raw is None or raw.strip() == "":
        return default
    return raw.strip().lower() not in ("0", "false", "no", "off")


def _int(name: str, default: int) -> int:
    try:
        return int(os.getenv(name, "") or default)
    except ValueError:
        return default


def _float(name: str, default: float) -> float:
    try:
        return float(os.getenv(name, "") or default)
    except ValueError:
        return default


def resolve_actor_ref(key: str, default_slug: str) -> str:
    """``APIFY_ACTOR_<KEY>`` → slug / ``owner~slug`` / actor id; default ``owner~slug``."""
    raw = os.getenv(f"APIFY_ACTOR_{key}", "").strip()
    if not raw:
        return f"{apify_owner()}~{default_slug}"
    if "~" in raw or "/" in raw:
        return raw.replace("/", "~")
    # A bare 17-char id (e.g. Fn26zPbcUPRREJ45V) is an actor id; a slug needs the owner.
    if re.fullmatch(r"[A-Za-z0-9]{17}", raw):
        return raw
    return f"{apify_owner()}~{raw}"


def _safe_float(value: Any) -> float | None:
    if value is None or value == "":
        return None
    try:
        out = float(value)
    except (TypeError, ValueError):
        return None
    if math.isnan(out) or math.isinf(out):
        return None
    return out


def _safe_int(value: Any) -> int | None:
    f = _safe_float(value)
    return int(f) if f is not None else None


def _first(*values: Any) -> Any:
    for v in values:
        if v not in (None, "", [], {}):
            return v
    return None


# ISO-3166 alpha-3 → alpha-2 for the markets PortLess trades with (the
# export-market actor reports ISO-3; the rest of the pipeline speaks ISO-2).
_ISO3_TO_ISO2: dict[str, str] = {
    "USA": "US", "DEU": "DE", "ESP": "ES", "ARE": "AE", "GBR": "GB", "FRA": "FR", "ITA": "IT",
    "NLD": "NL", "POL": "PL", "AUS": "AU", "CAN": "CA", "JPN": "JP", "SGP": "SG", "CHN": "CN",
    "BEL": "BE", "CHE": "CH", "SAU": "SA", "SWE": "SE", "DNK": "DK", "NOR": "NO", "AUT": "AT",
    "PRT": "PT", "IRL": "IE", "FIN": "FI", "TUR": "TR", "ZAF": "ZA", "BRA": "BR", "MEX": "MX",
    "KOR": "KR", "THA": "TH", "MYS": "MY", "EGY": "EG", "NGA": "NG", "ARG": "AR", "IND": "IN",
    "VNM": "VN", "IDN": "ID", "PHL": "PH", "BGD": "BD", "LKA": "LK", "PAK": "PK", "NPL": "NP",
    "QAT": "QA", "KWT": "KW", "OMN": "OM", "BHR": "BH", "JOR": "JO", "ISR": "IL", "GRC": "GR",
    "CZE": "CZ", "HUN": "HU", "ROU": "RO", "NZL": "NZ", "CHL": "CL", "COL": "CO", "PER": "PE",
    "KEN": "KE", "TZA": "TZ", "ETH": "ET", "MAR": "MA", "DZA": "DZ", "TUN": "TN", "RUS": "RU",
    "UKR": "UA", "KAZ": "KZ", "HKG": "HK", "TWN": "TW", "LTU": "LT", "LVA": "LV", "EST": "EE",
    "SVK": "SK", "SVN": "SI", "HRV": "HR", "BGR": "BG", "SRB": "RS", "LUX": "LU", "MLT": "MT",
    "CYP": "CY", "ISL": "IS",
}
_ISO2_TO_ISO3 = {v: k for k, v in _ISO3_TO_ISO2.items()}


def iso2(code: Any) -> str | None:
    if not code:
        return None
    c = str(code).strip().upper()
    if len(c) == 2:
        return c
    return _ISO3_TO_ISO2.get(c, c)


# A search line without a country is a worldwide search ("black pepper exporter").
WORLDWIDE = "ALL"
_WORLDWIDE_ALIASES = frozenset({"", "ALL", "*", "WORLD", "WORLDWIDE", "ANY"})
# ccTLDs sold as generic domains — they say nothing about where the company is.
_GENERIC_CCTLDS = frozenset({"co", "io", "ai", "tv", "me", "cc", "ws", "fm", "am", "to", "ly", "gg", "app"})


def is_worldwide(code: Any) -> bool:
    return code is None or str(code).strip().upper() in _WORLDWIDE_ALIASES


def country_from_domain(domain: str | None) -> str | None:
    """The country a company's own website points to (``acme.co.in`` → ``IN``,
    ``acme.co.uk`` → ``GB``); None for .com / .net and generic ccTLDs."""
    label = (domain or "").lower().rstrip(".").rsplit(".", 1)[-1]
    if len(label) != 2 or not label.isalpha() or label in _GENERIC_CCTLDS:
        return None
    return "GB" if label == "uk" else label.upper()


def iso3(code: Any) -> str | None:
    if not code:
        return None
    c = str(code).strip().upper()
    if len(c) == 3:
        return c
    return _ISO2_TO_ISO3.get(c, c)


# ---------------------------------------------------------------------------
# Base connector — run an actor, wait, read its dataset
# ---------------------------------------------------------------------------

class ApifyActorConnector(Connector):
    """Run one PortLess-owned actor and return its dataset rows.

    Subclasses set ``actor_key`` / ``default_slug`` and implement ``quote()``
    to map rows onto PortLess shapes. ``book()`` starts a run without waiting
    (returns the run id), ``status()`` polls a run, ``webhook_verify`` checks
    the ``X-Signature: sha256=<hmac>`` header the actors send to ``webhookUrl``.
    """

    name = "apify"
    actor_key = "GENERIC"
    default_slug = ""
    empty_key = "items"
    """Top-level list key of an empty ``quote()`` result (``buyers``, ``sellers`` …)."""

    def __init__(self) -> None:
        self._token = apify_token()
        self._base_url = os.getenv("APIFY_BASE_URL", _DEFAULT_BASE_URL).rstrip("/")
        self._timeout = _float("APIFY_RUN_TIMEOUT_SECONDS", 240.0)
        self._max_items = max(1, _int("APIFY_MAX_ITEMS", 25))
        self._enable_ai = _flag("APIFY_ENABLE_AI", True)
        self._max_discovery_charge = _float("APIFY_MAX_DISCOVERY_CHARGE_USD", 0.5)
        self._memory_mbytes = _int("APIFY_MEMORY_MBYTES", 0)
        self._webhook_secret = os.getenv("APIFY_WEBHOOK_SECRET", "")

    # -- identity -----------------------------------------------------------

    @property
    def actor_ref(self) -> str:
        return resolve_actor_ref(self.actor_key, self.default_slug)

    @property
    def configured(self) -> bool:
        return bool(self._token)

    def describe(self) -> dict[str, Any]:
        return {
            "connector": self.name,
            "actor": self.actor_ref,
            "live": self.configured,
            "ai_tier": self._enable_ai,
            "max_items": self._max_items,
            "external": self.external,
            "cache": _usage.cache_stats(self.actor_key),
        }

    external = False
    """True for the slots whose actor is built outside /actor-pipeline (not run
    automatically by the pool); the connector stubs until it exists."""

    def _empty(self, **extra: Any) -> dict[str, Any]:
        return {self.empty_key: [], "total": 0, "actor": self.actor_ref, "stub": True, **extra}

    def _common_input(self, max_items: int | None = None) -> dict[str, Any]:
        """Input keys every PortLess actor accepts (see each .actor/input_schema.json)."""
        return {
            "enableAi": self._enable_ai,
            "maxQualified": min(self._max_items, max_items or self._max_items),
            "maxDiscoveryChargeUsd": self._max_discovery_charge,
            # PortLess keeps its own memory of what it saw — the actors' cross-run
            # dedupe would otherwise hide a buyer/supplier from the next scan.
            "dedupeAcrossRuns": False,
            "llmProvider": "apify",
        }

    # -- HTTP ---------------------------------------------------------------

    def _headers(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self._token}", "Content-Type": "application/json"}

    async def run(self, actor_input: dict[str, Any], *, max_items: int | None = None) -> list[dict[str, Any]]:
        """Start the actor, wait (bounded by APIFY_RUN_TIMEOUT_SECONDS), return dataset rows.

        Returns ``[]`` without any network call when no token is configured.
        Partial results are returned when the budget runs out (the run is
        aborted so it stops charging); a FAILED run raises ``ApifyError``.
        """
        global _warned_no_token
        if not self.configured:
            if not _warned_no_token:
                logger.warning(
                    "Apify: APIFY_TOKEN not set (and no ~/.apify/auth.json) — actor %s "
                    "skipped; buyer/seller identification runs on the remaining sources",
                    self.actor_ref,
                )
                _warned_no_token = True
            return []

        limit = min(self._max_items, max_items or self._max_items)
        key = None
        if _usage.caches(self.actor_key):
            key = _usage.cache_key(self.actor_ref, actor_input, limit)
            hit = await _usage.cache_get(key)
            if hit is not None:
                _usage.note_cache(self.actor_key, "hits")
                self.last_run = {**(hit.get("run") or {}), "status": "SUCCEEDED", "cached": True,
                                 "usageTotalUsd": 0.0}
                logger.info("Apify: %s served from the result cache (%d row(s))", self.actor_ref,
                            len(hit.get("rows") or []))
                return [r for r in (hit.get("rows") or []) if isinstance(r, dict)]
            _usage.note_cache(self.actor_key, "misses")

        refusal = await _usage.reserve_run(self.actor_key)
        if refusal:
            global _warned_run_cap
            today = _usage.day_key()
            if _warned_run_cap != today:
                logger.warning("Apify: %s — actor %s skipped until tomorrow", refusal, self.actor_ref)
                _warned_run_cap = today
            self.last_run = {"status": "BUDGET_REFUSED", "statusMessage": refusal}
            return []

        first_wait = int(min(self._timeout, 300))
        params: dict[str, Any] = {"waitForFinish": first_wait}
        if self._memory_mbytes:
            params["memory"] = self._memory_mbytes
        deadline = asyncio.get_event_loop().time() + self._timeout

        async with httpx.AsyncClient(timeout=first_wait + 30) as client:
            resp = await client.post(
                f"{self._base_url}/acts/{self.actor_ref}/runs",
                params=params, json=actor_input, headers=self._headers(),
            )
            if resp.status_code not in range(200, 300):
                await _usage.release_run(self.actor_key)
                raise ApifyError(
                    f"Apify run start failed for {self.actor_ref}: HTTP {resp.status_code} — {resp.text[:300]}"
                )
            run = resp.json().get("data") or {}
            run_id = run.get("id")
            status = run.get("status")

            while status not in _TERMINAL_RUN_STATUSES and run_id:
                remaining = deadline - asyncio.get_event_loop().time()
                if remaining <= 0:
                    logger.warning(
                        "Apify: run %s of %s exceeded %.0fs — aborting, using partial results",
                        run_id, self.actor_ref, self._timeout,
                    )
                    try:
                        await client.post(f"{self._base_url}/actor-runs/{run_id}/abort",
                                          headers=self._headers(), params={"gracefully": "true"})
                    except Exception as exc:  # noqa: BLE001
                        logger.debug("Apify: abort failed for %s: %s", run_id, exc)
                    break
                wait = int(min(_WAIT_CHUNK_SECONDS, max(1, remaining)))
                poll = await client.get(
                    f"{self._base_url}/actor-runs/{run_id}",
                    params={"waitForFinish": wait}, headers=self._headers(),
                )
                if poll.status_code not in range(200, 300):
                    raise ApifyError(f"Apify run poll failed for {run_id}: HTTP {poll.status_code}")
                run = poll.json().get("data") or {}
                status = run.get("status")

            self.last_run = run
            _meter_run(run)
            try:
                await _usage.record_usd(self.actor_key, float(run.get("usageTotalUsd") or 0.0))
            except (TypeError, ValueError):
                pass
            if status == "FAILED":
                raise ApifyError(f"Apify run {run_id} of {self.actor_ref} FAILED: {run.get('statusMessage')}")

            dataset_id = run.get("defaultDatasetId")
            if not dataset_id:
                return []
            items = await client.get(
                f"{self._base_url}/datasets/{dataset_id}/items",
                params={"clean": "true", "limit": limit, "format": "json"},
                headers=self._headers(),
            )
            if items.status_code not in range(200, 300):
                raise ApifyError(f"Apify dataset read failed for {dataset_id}: HTTP {items.status_code}")
            rows = items.json()
            if not isinstance(rows, list):
                return []
            logger.info("Apify: %s run %s → %d row(s) (status %s)", self.actor_ref, run_id, len(rows), status)
            rows = [r for r in rows if isinstance(r, dict)]
            if key is not None and status == "SUCCEEDED":
                await _usage.cache_put(self.actor_key, key, rows, run)
            return rows

    last_run: dict[str, Any] | None = None
    """The last finished run of this connector instance (set by ``run``)."""

    async def run_output(self) -> dict[str, Any] | None:
        """The ``OUTPUT`` record of the last run (the actors write ``ok`` /
        ``outcome`` / ``sourceError`` there) — None when unavailable."""
        store = (self.last_run or {}).get("defaultKeyValueStoreId")
        if not store or not self.configured:
            return None
        try:
            async with httpx.AsyncClient(timeout=30) as client:
                resp = await client.get(f"{self._base_url}/key-value-stores/{store}/records/OUTPUT",
                                        headers=self._headers())
            if resp.status_code not in range(200, 300):
                return None
            data = resp.json()
            return data if isinstance(data, dict) else None
        except Exception as exc:  # noqa: BLE001
            logger.debug("Apify: OUTPUT read failed for %s: %s", self.actor_ref, exc)
            return None

    # -- Connector interface -------------------------------------------------

    async def quote(self, request: dict[str, Any]) -> dict[str, Any]:  # pragma: no cover - abstract
        raise NotImplementedError

    async def book(self, request: dict[str, Any]) -> dict[str, Any]:
        """Start a run without waiting (long discovery jobs). Returns the run id."""
        if not self.configured:
            return {"run_id": None, "actor": self.actor_ref, "stub": True}
        async with httpx.AsyncClient(timeout=30) as client:
            resp = await client.post(
                f"{self._base_url}/acts/{self.actor_ref}/runs",
                json=request.get("input", {}), headers=self._headers(),
            )
            if resp.status_code not in range(200, 300):
                raise ApifyError(f"Apify run start failed: HTTP {resp.status_code}")
            data = resp.json().get("data") or {}
            return {"run_id": data.get("id"), "status": data.get("status"), "actor": self.actor_ref}

    async def status(self, ext_ref: str) -> dict[str, Any]:
        if not self.configured:
            return {"run_id": ext_ref, "status": "UNKNOWN", "stub": True}
        async with httpx.AsyncClient(timeout=30) as client:
            resp = await client.get(f"{self._base_url}/actor-runs/{ext_ref}", headers=self._headers())
            if resp.status_code not in range(200, 300):
                raise ApifyError(f"Apify run status failed: HTTP {resp.status_code}")
            data = resp.json().get("data") or {}
            return {"run_id": ext_ref, "status": data.get("status"), "dataset_id": data.get("defaultDatasetId")}

    async def webhook_verify(self, headers: dict[str, str], body: bytes) -> bool:
        """The actors sign every ``webhookUrl`` POST: ``X-Signature: sha256=<HMAC-SHA256(body)>``."""
        if not self._webhook_secret:
            logger.warning("Apify: APIFY_WEBHOOK_SECRET not set — accepting all actor webhooks")
            return True
        sig = headers.get("x-signature") or headers.get("X-Signature") or ""
        sig = sig.split("=", 1)[1] if sig.startswith("sha256=") else sig
        expected = hmac.new(self._webhook_secret.encode(), body, hashlib.sha256).hexdigest()
        return hmac.compare_digest(sig, expected)


# ---------------------------------------------------------------------------
# Buyer identification
# ---------------------------------------------------------------------------

class ApifyUsImporterConnector(ApifyActorConnector):
    """``us-importer-finder-ai`` — named US importers from customs records.

    quote(request): ``hs_code`` (6-digit), ``products`` (list of bill-of-lading
    words, optional), ``origin_country`` (default IN), ``unit_value_usd_per_kg``
    (benchmark so the actor estimates each importer's annual value),
    ``goal`` (plain-words buyer description), ``max_items``.

    Returns ``{"buyers": [...], "total": n}`` — each buyer carries the fields
    ``BuyerSignal`` needs plus website/phone/contact_route and the actor's fit
    score / pitch angle. ``unit_price_usd`` is the benchmark expressed per MT
    (``price_unit = "USD/MT"``) so the Match Engine corridor is unit-consistent.
    """

    name = "apify_us_importers"
    actor_key = "US_IMPORTER_FINDER"
    default_slug = "us-importer-finder-ai"
    empty_key = "buyers"

    async def quote(self, request: dict[str, Any]) -> dict[str, Any]:
        hs_code = str(request.get("hs_code") or "").strip()
        products = [p for p in (request.get("products") or []) if p]
        if not hs_code and not products:
            raise ValueError("apify_us_importers: hs_code or products required")
        actor_input: dict[str, Any] = {
            **self._common_input(request.get("max_items")),
            "sourceMode": "live",  # the actor's enum is live | dataset | list
            "originCountry": (request.get("origin_country") or "IN").upper(),
            "hsCodes": [hs_code] if hs_code else [],
            "products": products,
            "goalDescription": request.get("goal") or (
                f"Regular US importers of HS {hs_code or products[0]} who already buy from Asia "
                f"and could switch to or add an Indian merchant exporter with escrow + third-party QC."
            ),
            "minScore": int(request.get("min_score", 50)),
            "mostRecentWithinMonths": int(request.get("recent_months", 6)),
            "minShipments12m": int(request.get("min_shipments_12m", 3)),
            "excludeForwarders": True,
            "maxImporters": int(request.get("max_importers", 30)),
        }
        bench = _safe_float(request.get("unit_value_usd_per_kg"))
        if bench:
            actor_input["unitValueUsdPerKg"] = bench
            actor_input["unitValueSource"] = request.get("unit_value_source") or "PortLess export-market benchmark"
        rows = await self.run(actor_input, max_items=request.get("max_items"))
        if not rows and not self.configured:
            return self._empty()
        buyers = [self._buyer(r, bench) for r in rows if r.get("name")]
        return {"buyers": buyers, "total": len(buyers), "actor": self.actor_ref}

    @staticmethod
    def _buyer(r: dict[str, Any], bench_per_kg: float | None) -> dict[str, Any]:
        weight_kg = _safe_float(r.get("weightKg12m"))
        phones = r.get("phone")
        return {
            "buyer_name": r.get("name"),
            "buyer_country": "US",
            "company_id": r.get("itemId") or r.get("dedupeKey"),
            "signal_type": "manifest",
            "source": "apify_us_importers",
            "last_import_date": r.get("lastArrival"),
            "annual_volume_mt": round(weight_kg / 1000.0, 3) if weight_kg else None,
            "estimated_order_value_usd": _safe_float(r.get("estValueUsd12m")),
            "unit_price_usd": round(bench_per_kg * 1000.0, 2) if bench_per_kg else None,
            "price_unit": "USD/MT" if bench_per_kg else None,
            "shipments_12m": _safe_int(r.get("shipments12m")),
            "growth_pct": _safe_float(r.get("growthPct")),
            "website": r.get("website"),
            "phone": phones if isinstance(phones, str) else None,
            "contact_url": _first(r.get("contactRoute"), r.get("website"), r.get("url")),
            "address": ", ".join(str(x) for x in (r.get("address"), r.get("city"), r.get("state")) if x) or None,
            "hs_codes": [str(h) for h in (r.get("hsCodes") or [])][:10],
            "buys_from_origin": r.get("buysFromOrigin"),
            "origin_share_pct": _safe_float(r.get("originSharePct")),
            "fit_score": _safe_int(r.get("score")),
            "fit_reason": r.get("fitReason") or "",
            "pitch_angle": r.get("pitchAngle") or r.get("generatedText") or "",
            "company_type": r.get("companyType"),
            "flags": list(r.get("flags") or []),
            "source_actor": r.get("sourceActor"),
        }


class ApifyAlibabaRfqConnector(ApifyActorConnector):
    """``alibaba-rfq-leads-ai`` — live buying requests (Level-3 intent) matched to products.

    quote(request): ``products`` / ``query`` (keyword), ``country`` (ISO-2 buyer
    country, optional — filtered client-side as well), ``posted_within_days``
    (default 14), ``max_items``. Returns ``{"rfqs": [...], "total": n}`` with
    the same keys the legacy Alibaba Open-Platform connector produced (rfq_id,
    title, buyer_country, quantity, posted_at, …) plus buyer name, target price
    (converted to USD/MT when the buyer stated USD per kg/ton), fit score and
    the actor's quote reply draft.
    """

    name = "apify_alibaba_rfq"
    actor_key = "ALIBABA_RFQ_LEADS"
    default_slug = "alibaba-rfq-leads-ai"
    empty_key = "rfqs"

    async def quote(self, request: dict[str, Any]) -> dict[str, Any]:
        products = [p for p in (request.get("products") or []) if p]
        if request.get("query") and request["query"] not in products:
            products.append(request["query"])
        if not products:
            raise ValueError("apify_alibaba_rfq: products or query required")
        country = iso2(request.get("country"))
        actor_input: dict[str, Any] = {
            **self._common_input(request.get("max_items")),
            "sourceMode": "actor",
            "products": products,
            "sellerProfile": request.get("seller_profile") or (
                "Indian merchant exporter (PortLess): verified Indian manufacturers, third-party "
                "pre-shipment inspection (SGS/QIMA/BV/Intertek/TUV), neutral escrow payment, "
                "FOB/CIF terms, 20-40 MT lots."
            ),
            "minScore": int(request.get("min_score", 50)),
            "postedWithinDays": int(request.get("posted_within_days", 14)),
            "onlyOpenRequests": True,
            "draftReplies": bool(request.get("draft_replies", False)),
            "includeBuyerName": True,
            "maxRequestsToRead": int(request.get("max_requests_to_read", 200)),
        }
        if country:
            actor_input["buyerCountries"] = [country]
        rows = await self.run(actor_input, max_items=request.get("max_items"))
        if not rows and not self.configured:
            return self._empty()
        rfqs = []
        for r in rows:
            row = self._rfq(r)
            if country and row.get("buyer_country") and row["buyer_country"] != country:
                continue
            rfqs.append(row)
        return {"rfqs": rfqs, "total": len(rfqs), "actor": self.actor_ref}

    @staticmethod
    def _target_price_per_mt(r: dict[str, Any]) -> float | None:
        price = _safe_float(r.get("targetPrice"))
        if not price or str(r.get("targetPriceCurrency") or "USD").upper() not in ("USD", "US$", "$"):
            return None
        unit = str(r.get("quantityUnit") or "").lower()
        if unit in ("kg", "kgs", "kilogram", "kilograms"):
            return round(price * 1000.0, 2)
        if unit in ("ton", "tons", "tonne", "tonnes", "mt", "metric ton", "metric tons"):
            return round(price, 2)
        return None

    @classmethod
    def _rfq(cls, r: dict[str, Any]) -> dict[str, Any]:
        per_mt = cls._target_price_per_mt(r)
        return {
            "rfq_id": r.get("rfqId") or r.get("itemId"),
            "title": r.get("subjectEnglish") or r.get("subject") or "",
            "description": (r.get("descriptionEnglish") or r.get("description") or "")[:1000],
            "buyer_name": r.get("buyerName"),
            "buyer_country": iso2(r.get("buyerCountryCode")) or r.get("buyerCountry"),
            "quantity": _safe_float(r.get("quantity")),
            "quantity_unit": r.get("quantityUnit"),
            "posted_at": r.get("postedAt"),
            "quotes_left": _safe_int(r.get("quotesLeft")),
            "buyer_stars": _safe_int(r.get("buyerStars")),
            "verified_buyer": bool(r.get("buyerTags")),
            "target_price": _safe_float(r.get("targetPrice")),
            "target_price_currency": r.get("targetPriceCurrency"),
            "unit_price_usd": per_mt,
            "price_unit": "USD/MT" if per_mt else None,
            "incoterm": r.get("incoterm"),
            "destination": r.get("destination"),
            "deadline": r.get("deadline"),
            "url": r.get("url"),
            "quote_url": r.get("quoteUrl"),
            "contact_url": _first(r.get("contactRoute"), r.get("quoteUrl"), r.get("url")),
            "hs_code_suggested": r.get("hsCodeSuggested"),
            "fit_score": _safe_int(r.get("score")),
            "label": r.get("label"),
            "fit_reason": r.get("fitReason") or "",
            "quote_reply": r.get("quoteReply"),
            "temperature": r.get("temperature"),
            "flags": list(r.get("flags") or []),
            "sourcing_type": "rfq",
            "source_actor": r.get("sourceActor"),
        }


class ApifyExportMarketConnector(ApifyActorConnector):
    """``export-market-finder-ai`` — UN Comtrade demand per market + real unit values.

    quote(request): ``hs_code``, ``exporter_country`` (default IN), ``markets``
    (ISO-2 list, optional). Returns ``{"markets": [...]}``; each market carries
    import value, growth, the exporter's share and — the number the margin
    corridor needs — ``unit_value_usd_per_mt`` (what the market pays per MT)
    next to India's own ``exporter_unit_value_usd_per_mt``.
    """

    name = "apify_export_markets"
    actor_key = "EXPORT_MARKET_FINDER"
    default_slug = "export-market-finder-ai"
    empty_key = "markets"

    async def quote(self, request: dict[str, Any]) -> dict[str, Any]:
        hs_code = str(request.get("hs_code") or "").strip()
        if not hs_code:
            raise ValueError("apify_export_markets: hs_code required")
        markets = [iso2(m) for m in (request.get("markets") or []) if m]
        actor_input: dict[str, Any] = {
            **self._common_input(request.get("max_items")),
            "sourceMode": "live",
            "hsCodes": [hs_code],
            "exporterCountry": (request.get("exporter_country") or "IN").upper(),
            "minScore": int(request.get("min_score", 0)),
            "minImportValueUsd": int(request.get("min_import_value_usd", 250_000)),
            "frequency": "M" if _flag("EXPORT_MARKET_MONTHLY", False) else "A",
            **({"months": 12} if _flag("EXPORT_MARKET_MONTHLY", False) else {}),
        }
        actor_input["enableAi"] = bool(request.get("enable_ai", False))  # rules are enough here
        if markets:
            # The actor's markets enum is ISO-2 (US, AE, …), not ISO-3.
            actor_input["markets"] = [m for m in markets if m]
        comtrade_key = os.getenv("COMTRADE_SUBSCRIPTION_KEY", "").strip()
        if comtrade_key:
            actor_input["comtradeKey"] = comtrade_key
        rows = await self.run(actor_input, max_items=request.get("max_items"))
        if not rows and not self.configured:
            return self._empty()
        out = [self._market(r) for r in rows if r.get("marketCountryCode") or r.get("marketCountry")]
        if markets:
            wanted = set(markets)
            out = [m for m in out if m.get("market") in wanted] or out
        return {"markets": out, "total": len(out), "actor": self.actor_ref}

    @staticmethod
    def _market(r: dict[str, Any]) -> dict[str, Any]:
        per_kg = _safe_float(r.get("unitValueUsdPerKg"))
        exp_per_kg = _safe_float(r.get("exporterUnitValueUsdPerKg"))
        world_per_kg = _safe_float(r.get("exporterWorldUnitValueUsdPerKg"))
        monthly = monthly_figures(r.get("monthly"))
        last12 = last_12_months(monthly)
        return {
            "monthly": monthly,
            "last_12m": last12,
            "data_period": (last12 or {}).get("period") or r.get("dataPeriod") or r.get("latestPeriod"),
            "origins": [{"country": iso2(o.get("country")) or o.get("country"), "value_usd": _safe_float(o.get("valueUsd")),
                         "net_weight_mt": _safe_float(o.get("netWeightMt")),
                         "unit_value_usd_per_mt": _safe_float(o.get("unitValueUsdPerMt")),
                         "share_pct": _safe_float(o.get("sharePct")),
                         "india_price_advantage_pct": _safe_float(o.get("indiaPriceAdvantagePct"))}
                        for o in (r.get("origins") or []) if isinstance(o, dict)][:10],
            "market": iso2(r.get("marketCountryCode")) or r.get("marketCountry"),
            "market_name": r.get("marketCountry"),
            "hs_code": r.get("hsCode"),
            "hs_description": r.get("hsDescription"),
            "latest_period": r.get("latestPeriod"),
            "import_value_usd": _safe_float(r.get("importValueUsd")),
            "growth_1y_pct": _safe_float(r.get("growth1yPct")),
            "cagr_pct": _safe_float(r.get("cagrPct")),
            "exporter_value_usd": _safe_float(r.get("exporterValueUsd")),
            "exporter_share_pct": _safe_float(r.get("exporterSharePct")),
            "unit_value_usd_per_kg": per_kg,
            # The last 12 months (monthly mode, A.26) beat the annual figure, which is often two years old.
            "unit_value_usd_per_mt": (last12 or {}).get("unit_value_usd_per_mt") or (round(per_kg * 1000.0, 2) if per_kg else None),
            "exporter_unit_value_usd_per_mt": round(exp_per_kg * 1000.0, 2) if exp_per_kg else None,
            "exporter_world_unit_value_usd_per_mt": round(world_per_kg * 1000.0, 2) if world_per_kg else None,
            "top_suppliers": list(r.get("topSuppliers") or [])[:5],
            "score": _safe_int(r.get("score")),
            "flags": list(r.get("flags") or []),
            "summary": r.get("summary") or r.get("generatedText") or "",
            "next_step": r.get("recommendedNextStep") or "",
            "url": r.get("url"),
            "mirror": bool(r.get("mirror")),
        }


def monthly_figures(raw: Any) -> list[dict[str, Any]]:
    """A.26 monthly rows → ``period`` / ``import_value_usd`` / ``net_weight_mt`` / ``unit_value_usd_per_mt``."""
    out = []
    for m in raw or []:
        if isinstance(m, dict) and m.get("period"):
            out.append({"period": str(m["period"]), "import_value_usd": _safe_float(m.get("importValueUsd")),
                        "net_weight_mt": _safe_float(m.get("netWeightMt")),
                        "unit_value_usd_per_mt": _safe_float(m.get("unitValueUsdPerMt"))})
    return sorted(out, key=lambda m: m["period"])


def last_12_months(monthly: list[dict[str, Any]]) -> dict[str, Any] | None:
    """Pure: value, tonnes and the weighted unit value of the latest 12 months that carry both."""
    rows = [m for m in monthly if m.get("import_value_usd") and m.get("net_weight_mt")][-12:]
    if not rows:
        return None
    value = sum(m["import_value_usd"] for m in rows)
    mt = sum(m["net_weight_mt"] for m in rows)
    return {"period": f"{rows[0]['period']}..{rows[-1]['period']}", "months": len(rows),
            "import_value_usd": round(value, 2), "net_weight_mt": round(mt, 2),
            "unit_value_usd_per_mt": round(value / mt, 2) if mt else None}


# ---------------------------------------------------------------------------
# Seller identification
# ---------------------------------------------------------------------------

class ApifyIndiaSupplierConnector(ApifyActorConnector):
    """``india-supplier-finder-ai`` — Indian manufacturers/exporters for an HS code.

    This actor is the seller-side twin of the buyer actors and is generated
    with ``/actor-pipeline`` (source: IndiaMART / TradeIndia Store actors +
    GSTN format check). Until it exists the connector returns an empty result
    and Phase 4 keeps the IndiaMART / TradeIndia API connectors.

    Expected dataset row (the mapper tolerates the usual aliases):
      name / companyName, city, state, productName, minPrice, maxPrice,
      priceUnit ("USD/kg" | "USD/MT" | "INR/kg"), moq, annualCapacityMt,
      url / listingUrl, contactId, bestEmail / email, phone, website,
      gstin, iec, udyam, score, fitReason, generatedText (RFQ draft)
    """

    name = "apify_india_suppliers"
    actor_key = "INDIA_SUPPLIER_FINDER"
    default_slug = "india-supplier-finder-ai"
    empty_key = "sellers"

    async def quote(self, request: dict[str, Any]) -> dict[str, Any]:
        hs_code = str(request.get("hs_code") or "").strip()
        keyword = request.get("keyword") or request.get("query") or ""
        if not hs_code and not keyword:
            raise ValueError("apify_india_suppliers: hs_code or keyword required")
        actor_input: dict[str, Any] = {
            **self._common_input(request.get("max_items")),
            "sourceMode": "actor",
            "hsCodes": [hs_code] if hs_code else [],
            "products": [keyword] if keyword else [],
            "originCountry": "IN",
            "goalDescription": request.get("goal") or (
                f"Indian manufacturers / exporters of HS {hs_code or keyword} with GST registration, "
                f"export capacity of 20+ MT per month and a reachable sales contact."
            ),
            "minScore": int(request.get("min_score", 40)),
        }
        if request.get("state"):
            actor_input["states"] = [request["state"]]
        rows = await self.run(actor_input, max_items=request.get("max_items"))
        if not rows and not self.configured:
            return self._empty()
        sellers = [self._seller(r, hs_code) for r in rows if _first(r.get("name"), r.get("companyName"), r.get("company_name"))]
        return {"sellers": sellers, "total": len(sellers), "actor": self.actor_ref}

    @staticmethod
    def _seller(r: dict[str, Any], hs_code: str) -> dict[str, Any]:
        unit = str(_first(r.get("priceUnit"), r.get("price_unit"), "USD/kg"))
        phones = r.get("phones") or []
        phone = _first(r.get("phone"), phones[0].get("number") if phones and isinstance(phones[0], dict) else (phones[0] if phones else None))
        return {
            "company_id": _first(r.get("itemId"), r.get("dedupeKey"), r.get("companyId"), r.get("company_id")),
            "company_name": _first(r.get("name"), r.get("companyName"), r.get("company_name")),
            "city": _first(r.get("city"), r.get("locationCity"), ""),
            "state": _first(r.get("state"), r.get("locationState"), ""),
            "product_name": _first(r.get("productName"), r.get("product_name"), ""),
            "hs_code": hs_code or r.get("hsCode") or "",
            "min_price": _safe_float(_first(r.get("minPrice"), r.get("min_price"), r.get("unitPrice"))),
            "max_price": _safe_float(_first(r.get("maxPrice"), r.get("max_price"))),
            "price_unit": unit,
            "min_order_qty": _first(r.get("moq"), r.get("minOrderQty"), r.get("min_order_qty"), ""),
            "annual_capacity_mt": _safe_float(_first(r.get("annualCapacityMt"), r.get("annual_capacity_mt"))),
            "listing_url": _first(r.get("listingUrl"), r.get("url"), ""),
            "contact_id": _first(r.get("contactId"), r.get("contact_id"), ""),
            "email": _first(r.get("bestEmail"), r.get("email")),
            "phone": phone,
            "website": r.get("website"),
            "gstin": _first(r.get("gstin"), r.get("gstNumber")),
            "iec": _first(r.get("iec"), r.get("iecNumber")),
            "udyam": r.get("udyam"),
            "export_shipments_12m": _safe_int(_first(r.get("exportShipments12m"), r.get("shipments12m"))),
            "fit_score": _safe_int(r.get("score")),
            "fit_reason": r.get("fitReason") or "",
            "rfq_draft": r.get("generatedText") or "",
            "source_actor": r.get("sourceActor"),
        }


# ---------------------------------------------------------------------------
# Enrichment: contacts, screening, e-mail deliverability
# ---------------------------------------------------------------------------

class ApifyContactFinderConnector(ApifyActorConnector):
    """``company-contact-finder-ai`` — company name → website, checked e-mail, phones, VAT id.

    quote(request): ``companies`` = list of ``{"name", "country", "website"?}``,
    ``goal`` (one sentence about the offer). Returns ``{"contacts": [...]}``
    keyed by the input name (``input_name``) so callers can match results back.
    """

    name = "apify_contact_finder"
    actor_key = "COMPANY_CONTACT_FINDER"
    default_slug = "company-contact-finder-ai"
    empty_key = "contacts"

    async def quote(self, request: dict[str, Any]) -> dict[str, Any]:
        companies = [c for c in (request.get("companies") or []) if c and c.get("name")]
        if not companies:
            raise ValueError("apify_contact_finder: companies required")
        lines = []
        for c in companies:
            parts = [str(c["name"]).strip()]
            if c.get("country"):
                parts.append(str(iso2(c["country"])))
            if c.get("website"):
                parts.append(str(c["website"]))
            lines.append(", ".join(parts))
        actor_input: dict[str, Any] = {
            **self._common_input(len(companies)),
            "sourceMode": "live",
            "companies": lines,
            "goalDescription": request.get("goal") or (
                "PortLess is an Indian merchant exporter: verified suppliers, third-party "
                "inspection and neutral escrow — we want the purchasing / import contact."
            ),
            "minScore": 1,
            "includeNotFound": True,
            "preferRoles": ["purchasing", "export", "sales", "general"],
            "domainOnly": False,
            "verifyMailbox": bool(request.get("verify_mailbox", False)),
        }
        rows = await self.run(actor_input, max_items=len(companies))
        if not rows and not self.configured:
            return self._empty()
        contacts = [self._contact(r) for r in rows]
        return {"contacts": contacts, "total": len(contacts), "actor": self.actor_ref}

    @staticmethod
    def _contact(r: dict[str, Any]) -> dict[str, Any]:
        phones = r.get("phones") or []
        phone = None
        if phones:
            p0 = phones[0]
            phone = p0.get("number") or p0.get("phone") if isinstance(p0, dict) else str(p0)
        people = []
        for p in (r.get("people") or [])[:10]:
            if isinstance(p, dict):
                people.append({k: v for k, v in {
                    "name": p.get("name"), "title": p.get("title") or p.get("role"), "email": p.get("email"),
                    "phone": p.get("phone"), "role_group": p.get("roleGroup"), "source_url": p.get("sourceUrl"),
                }.items() if v is not None or k in ("name", "title", "email")})
        status = r.get("mailboxStatus") or r.get("bestEmailStatus")
        if status in ("valid", "ok"):
            status = "ok"
        elif status in ("invalid",):
            status = "invalid"
        elif status in ("risky", "catch_all", "unknown"):
            status = "risky"
        elif status is None and r.get("bestEmail"):
            status = "unverified"
        return {
            "input_name": r.get("inputName") or r.get("name"),
            "name": r.get("legalName") or r.get("name"),
            "country": iso2(r.get("inputCountry")),
            "website": r.get("website"),
            "domain": r.get("domain"),
            "confidence": _safe_float(r.get("websiteConfidence")),
            "email": r.get("bestEmail"),
            "email_role": r.get("bestEmailRole"),
            "email_status": status,
            "email_reason": r.get("bestEmailReason"),
            "emails": [e.get("email") if isinstance(e, dict) else e for e in (r.get("emails") or [])][:10],
            "phone": phone,
            "address": r.get("address"),
            "vat_id": r.get("vatId"),
            "legal_name": r.get("legalName"),
            "industry": r.get("industry"),
            "contact_route": r.get("contactRoute"),
            "contact_page_url": r.get("contactPageUrl"),
            "people": people,
            "linkedin_company_url": r.get("linkedinCompanyUrl"),
            "product_range": _product_range(r.get("productRange")),
            "legal_notice": _legal_notice(r.get("legalNotice")),
            "phones_typed": [{"number": p.get("number"), "type": p.get("type"), "whatsapp": bool(p.get("whatsapp")),
                              "label": p.get("label")} for p in phones if isinstance(p, dict) and p.get("number")],
            "mailboxes": {str(e.get("email")).lower(): e.get("mailbox") for e in (r.get("emails") or [])
                          if isinstance(e, dict) and e.get("email") and e.get("mailbox")},
            "country_source": r.get("countrySource"),
            "first_line": r.get("generatedText") or "",
            "not_found": bool(r.get("notFound")),
            "not_found_reason": r.get("notFoundReason"),
            "fit_score": _safe_int(r.get("score")),
            "source_path": r.get("sourcePath"),
        }


def _product_range(raw: Any) -> dict[str, Any] | None:
    """A.4: what the company's own site lists — only claims with evidence."""
    if not isinstance(raw, dict):
        return None
    return {"lists_product": raw.get("listsProduct"), "matched_terms": list(raw.get("matchedTerms") or [])[:10],
            "other_products": list(raw.get("otherProducts") or [])[:10], "private_label": raw.get("privateLabel"),
            "pack_sizes": list(raw.get("packSizes") or [])[:10], "organic": raw.get("organic"),
            "certifications_claimed": list(raw.get("certifications") or [])[:10],
            "evidence_urls": list(raw.get("evidenceUrls") or [])[:5]}


def _legal_notice(raw: Any) -> dict[str, Any] | None:
    """A.19: the legal-notice (Impressum / Mentions legales) facts, None when the page had none."""
    if not isinstance(raw, dict) or not any(raw.get(k) for k in ("registerNumber", "vatId", "legalName")):
        return None
    return {"legal_name": raw.get("legalName"), "legal_form": raw.get("legalForm"),
            "register_court": raw.get("registerCourt"), "register_number": raw.get("registerNumber"),
            "vat_id": raw.get("vatId"), "managing_directors": list(raw.get("managingDirectors") or [])[:5],
            "registered_address": raw.get("registeredAddress"), "source_url": raw.get("sourceUrl")}


# Sites that list OTHER companies (directories, marketplaces, associations, news) —
# a web search for "rice importers, AE" returns them next to real importers.
_NOT_A_COMPANY_DOMAINS = (
    "indiamart.", "tradeindia.", "alibaba.", "exportersindia.", "exportmandi.", "justdial.",
    "yellowpages", "wikipedia.", "linkedin.", "facebook.", "instagram.", "youtube.", "volza.",
    "zauba", "made-in-china.", "go4worldbusiness.", "kompass.", "dnb.com", "airea.net", "apeda.",
    "climateactiontracker.", "tradekey.", "ec21.", "globalsources.", "amazon.", "statista.",
    "reuters.", "economictimes.", "thehindu", "business-standard.", "gov.", "nic.in",
    # seen in live scans (2026-11-06): marketplaces, data sites, boards, trade press
    "chemicalbook.", "tradologie.", "tradeling.", "cbi.eu", "world-grain.", "sio365.", "needsinfo.",
    "uswheat.org", "kswheat.", "indianspices.com", "hazchem.", "chemicalsuppliers.", "exportgenius.",
    "connect2india.", "seair.", "eximpedia.", "importyeti.", "panjiva.", "bizvibe.", "ensun.",
    # research publishers / market-data sites (2026-11-06 glycerol scan)
    "intechopen.", "isimarkets.", "researchgate.", "sciencedirect.", "springer.", "mdpi.",
    "ceicdata.", "mordorintelligence.", "grandviewresearch.", "imarcgroup.",
    # lead lists, trade-data and promotion sites (2026-11-17 review of cached searches)
    "ibef.org", "eximhub.", "megafishnet.", "tradeatlas.", "infodriveindia.", "exportimportdata.",
    "52wmb.", "tendata.", "importgenius.", "trademo.", "eximtradeinfo.", "fieo.org", "agriexchange.",
    "fibre2fashion.", "europages.", "exporthub.", "tradewheel.",
)
_NOT_A_COMPANY_NAME = re.compile(
    r"\b(association|council|federation|directory|marketplace|chamber|ministry|list of|"
    r"news|price (?:list|today|trend)|market (?:report|potential|data)|how to|spices board|commission|"
    r"manufacturing process|wikipedia|brand equity|india inc)\b|\.pdf\b|^https?://|"
    # lead-list pages: "Seafood Buyers in Spain: 150+ Verified Buyers", "importers database"
    r"\b\d+\+?\s+(?:verified\s+)?(?:buyers|importers|suppliers|exporters|companies)\b|"
    r"\b(?:buyers|importers|suppliers|exporters)\s+(?:list|database|data|directory)\b", re.IGNORECASE)
# Page titles written for search engines, not company names.
_SEO_TITLE = re.compile(
    r"^(?:best|top|leading|current|cheap|buy|premium|wholesale|indian|basmati|rice)\b|"
    r"\b(?:exporters?|importers?|suppliers?|manufacturers?|traders?|distributors?|wholesalers?|"
    r"markets?)\b.*\b(?:in|from|to)\b", re.IGNORECASE)


# A product listing or pack size, not a company: "88 Motta white Rice 20 KG".
_PRODUCT_TITLE = re.compile(r"\b\d+\s?(?:kg|kgs|g|gm|lb|lbs|mt|ton|tons)\b", re.IGNORECASE)
_LEGAL_SUFFIX = re.compile(
    r"\b(?:l\.?l\.?c|ltd|limited|pvt|private|inc|corp|gmbh|fze|fzco|fzc|llp|trading|co\.)\b", re.IGNORECASE)


# A marketing clause before the name: "For over a decade, Punjab Foodstuff Trading LLC",
# "Since 1985, Acme Rice Mills", "Established in 2001, X Exports".
_LEAD_CLAUSE = re.compile(
    r"^(?:for\s+(?:over|more\s+than)|since|with\s+(?:over|more\s+than)|established|founded|serving|trusted|"
    r"leading|over\s+\d+|more\s+than\s+\d+|we\s+are|we're|today|now|currently|here|hello|hi)\b[^,]{0,60},\s*(?P<name>.+)$",
    re.IGNORECASE)
_NOT_A_NAME_START = re.compile(r"^(?:we|our|us|they|it|this)\b", re.IGNORECASE)


def _clean_name(text: str) -> str:
    text = re.sub(r"^\s*welcome\s+to\s+(?:the\s+)?", "", text or "", flags=re.IGNORECASE).strip(" ,.-|")
    lead = _LEAD_CLAUSE.match(text)
    if lead and len(lead.group("name").split()) >= 2 and not _NOT_A_NAME_START.match(lead.group("name")):
        text = lead.group("name").strip(" ,.-|")
    # "21, Warsan 1, Dubai, UAE, PO BOX 455012 Arham Foodstuff Trading L.L.C" → the name after the address
    if "," in text and re.search(r"\d|p\.?\s?o\.?\s?box", text, re.IGNORECASE):
        tail = text.rsplit(",", 1)[-1]
        tail = re.sub(r"^.*?p\.?\s?o\.?\s?box\s*\d+\s*", "", tail, flags=re.IGNORECASE).strip()
        if (_LEGAL_SUFFIX.search(tail) or len(tail.split()) >= 2) and not _NOT_A_NAME_START.match(tail):
            text = tail
    return " ".join(text.split())


def _usable(name: str) -> bool:
    return bool(name) and len(name) <= 60 and not _SEO_TITLE.search(name) and not _PRODUCT_TITLE.search(name)


def _domain_label(row: dict[str, Any]) -> str:
    domain = (row.get("domain") or "").lower().removeprefix("www.")
    return domain.split(".")[0] if domain else ""


_LEGAL_WORDS = frozenset({"ltd", "limited", "pvt", "private", "llc", "inc", "corp", "gmbh", "fze", "fzco",
                          "fzc", "llp", "co", "s", "l", "sl", "sa", "the", "and", "of"})


def _names_the_site(name: str, label: str) -> bool:
    """True when a name is the site owner's: it shares a word with the domain
    ("Pepperia Spices" on pepperiaexports.com; "Black Pepper" on biova.de is not) or
    its initials are the domain ("Hindustan Unilever Ltd" on hul.co.in). Without a
    domain to compare, a legal form (Ltd, LLC, GmbH…) is enough. A legal name that
    names someone else — a client listed on the page ("Gas Authority of India Ltd"
    on magellanium.com) — is not the company."""
    squashed = re.sub(r"[^a-z0-9]", "", label.lower())
    if not squashed:
        return bool(_LEGAL_SUFFIX.search(name))
    words = re.findall(r"[a-z0-9]+", name.lower())
    if any(len(w) >= 4 and w in squashed for w in words):
        return True
    initials = "".join(w[0] for w in words if w not in _LEGAL_WORDS)
    return len(initials) >= 2 and squashed.startswith(initials)


# A company inside a marketing sentence: "As Cumin Exporters in India, our motto at
# VORA SPICE MILLS LLP" → "VORA SPICE MILLS LLP" (the last run of capitalised words
# ending in a legal form).
_ENTITY_IN_SENTENCE = re.compile(
    r"((?:[A-Z][\w&.'-]*\s+){1,6}(?:L\.?L\.?P|LLC|L\.L\.C|Ltd\.?|Limited|Pvt\.?\s+Ltd\.?|"
    r"Private\s+Limited|GmbH|Inc\.?|Corp\.?|FZE|FZCO))(?!\w)")

# Words a run-together domain label is split on: "jimmyandsons" → "Jimmy & Sons".
_DOMAIN_WORDS = (
    "international", "enterprises", "industries", "exporters", "overseas", "products", "trading",
    "traders", "exports", "export", "imports", "impex", "global", "spices", "spice", "foods",
    "food", "agro", "agri", "farms", "group", "sons", "and", "india", "masala", "mills",
    "pepper", "chilli", "herbs", "organic", "naturals", "natural", "world", "foodstuff", "company",
    "service", "services", "wholesale", "wholesales", "wholesaler", "distribution", "distributors",
    "supply", "supplies", "seafood", "fish", "fresh", "rice", "trade", "import", "commodities", "nuts",
)
_SENTENCE_LEAD = frozenset({"at", "by", "our", "the", "from", "with", "as", "in", "of"})


def _entity_in_sentence(text: str) -> str:
    """The legal entity named inside a long sentence, else ""."""
    if len((text or "").split()) < 6:
        return ""
    found = _ENTITY_IN_SENTENCE.findall(text)
    if not found:
        return ""
    name = found[-1].strip(" ,.-")
    name = re.split(r"(?<=\w)\.\s+(?=[A-Z])", name)[-1]  # "UAE. Hazchem Chemicals LLC" → after the sentence end
    words = name.split()
    while words and words[0].lower() in _SENTENCE_LEAD:
        words.pop(0)
    return " ".join(words) if len(words) >= 2 else ""


_DOMAIN_LEGAL = frozenset({"llp", "pvt", "ltd", "llc", "gmbh", "inc", "fze"})


def _segment(chunk: str) -> list[str]:
    """Split one lower-case run into known words + leftovers, fewest leftover letters
    first, then fewest pieces ("naturalspicesllp" → natural · spices · llp)."""
    vocab = set(_DOMAIN_WORDS) | _DOMAIN_LEGAL
    n = len(chunk)
    best: list[tuple[int, int, list[str]] | None] = [None] * (n + 1)
    best[0] = (0, 0, [])
    for i in range(1, n + 1):
        for j in range(i):
            prev = best[j]
            if prev is None:
                continue
            piece = chunk[j:i]
            if piece == "and" and (j == 0 or i == n):
                continue  # "andhra…" is not "and hra"; "and" joins two words
            unknown = 0 if piece in vocab or (piece == "co" and i == n and prev[2][-1:] == ["and"]) else len(piece)
            if unknown and prev[2] and prev[2][-1] not in vocab:
                continue  # leftovers are one piece, never two side by side
            if unknown and len(piece) < 3 and not (j == 0 and i == n):
                continue  # "pepperia" stays whole, never "pepper · ia"
            cand = (prev[0] + unknown, prev[1] + 1, [*prev[2], piece])
            if best[i] is None or cand[:2] < best[i][:2]:  # type: ignore[index]
                best[i] = cand
    return best[n][2] if best[n] else [chunk]  # type: ignore[index]


def split_domain_label(label: str) -> str:
    """A run-together domain label → title-cased words where known words split it."""
    words: list[str] = []
    for chunk in (label or "").lower().replace("_", "-").split("-"):
        if chunk:
            words.extend(_segment(chunk))
    out: list[str] = []
    for i, w in enumerate(words):
        if w == "co" and i == len(words) - 1 and i > 0 and words[i - 1] == "and":
            out.append("Co")  # "fishandco" -> "Fish & Co"
        elif w == "and" and 0 < i < len(words) - 1:
            out.append("&")
        elif w in _DOMAIN_LEGAL:
            out.append(w.upper() if w != "gmbh" else "GmbH")
        else:
            out.append(w.title())
    return " ".join(out)


def company_name_source(row: dict[str, Any]) -> str:
    """``domain`` when ``_company_name`` could only read the name from the website
    address, else ``site`` (legal name or page title)."""
    label = _domain_label(row)
    return "domain" if label and _company_name(row) == split_domain_label(label) else "site"


def _company_name(row: dict[str, Any]) -> str:
    """The company's name: its stated legal name, else a page title that names the
    site, else the website's domain ("biova.de" → "Biova")."""
    label = _domain_label(row)
    cleaned = _clean_name(row.get("legal_name") or "")
    legal = _entity_in_sentence(cleaned) or cleaned
    legal = re.sub(r"^(?:ltd|limited|llc|inc)\.?,\s*", "", legal, flags=re.IGNORECASE)
    # "There are many chemical manufacturers in the UAE. Hazchem Chemicals LLC" → the last sentence
    sentences = re.split(r"(?<=\w)\.\s+(?=[A-Z])", legal)
    if len(sentences) > 1 and len(sentences[0].split()) >= 5:  # not "Pvt. Ltd"
        legal = sentences[-1].strip()
    if legal and not _PRODUCT_TITLE.search(legal) and len(legal) <= 80 and _names_the_site(legal, label):
        return legal
    title = (row.get("name") or "").strip()
    entity = _entity_in_sentence(_clean_name(title))
    if entity and _names_the_site(entity, label):
        return entity
    head = "" if re.match(r"^https?://", title) else \
        _clean_name(re.split(r"\s+[|:–—-]\s+|:\s+|\s+\|\s*", title, maxsplit=1)[0])
    if _usable(head) and _names_the_site(head, label):
        return head
    if label:
        return split_domain_label(label)
    return head or title


def _not_a_company(row: dict[str, Any]) -> bool:
    """A directory, marketplace, association, publisher or article — not a buyer/seller."""
    domain = (row.get("domain") or "").lower()
    title = row.get("page_title") if "page_title" in row else row.get("name")
    return any(bad in domain for bad in _NOT_A_COMPANY_DOMAINS) or bool(_NOT_A_COMPANY_NAME.search(title or ""))


_EMAIL = re.compile(r"^[a-z0-9._%+-]+@[a-z0-9.-]+\.[a-z]{2,}$")
_NOT_A_MAILBOX = re.compile(
    r"\.(?:png|jpe?g|gif|webp|svg|bmp|ico|css|js)$|@(?:example|domain|yourdomain|email|sentry|wixpress|"
    r"sentry-next\.wixpress|godaddy|test)\.", re.IGNORECASE)


def clean_email(email: Any) -> str | None:
    """A usable mailbox or None: lower-cased, "mailto:" removed, phone digits glued to the
    front dropped ("38844info@acme.com" → "info@acme.com"), file names and placeholder
    domains refused."""
    e = str(email or "").strip().lower().removeprefix("mailto:").strip(" .,;<>")
    if not e:
        return None
    e = re.sub(r"^\d{3,}(?=[a-z])", "", e)
    if not _EMAIL.match(e) or _NOT_A_MAILBOX.search(e):
        return None
    return e


# Country calling codes → ISO-2, longest prefix first (+1 is read as the US).
_PHONE_COUNTRY = {
    "971": "AE", "966": "SA", "974": "QA", "968": "OM", "973": "BH", "965": "KW", "961": "LB", "962": "JO",
    "964": "IQ", "880": "BD", "977": "NP", "234": "NG", "254": "KE", "212": "MA", "216": "TN", "213": "DZ",
    "91": "IN", "44": "GB", "49": "DE", "34": "ES", "33": "FR", "31": "NL", "39": "IT", "32": "BE",
    "41": "CH", "43": "AT", "65": "SG", "60": "MY", "62": "ID", "66": "TH", "84": "VN", "86": "CN",
    "81": "JP", "82": "KR", "61": "AU", "64": "NZ", "27": "ZA", "20": "EG", "90": "TR", "92": "PK",
    "94": "LK", "98": "IR", "55": "BR", "52": "MX", "7": "RU", "1": "US",
}


def country_from_phone(phone: Any) -> str | None:
    digits = re.sub(r"[^\d+]", "", str(phone or ""))
    if digits.startswith("00"):
        digits = "+" + digits[2:]
    if not digits.startswith("+"):
        return None
    digits = digits[1:]
    for size in (3, 2, 1):
        code = _PHONE_COUNTRY.get(digits[:size])
        if code:
            return code
    return None


def company_country(row: dict[str, Any], searched: str | None = None) -> str | None:
    """Where the company is: its website's ccTLD, else its e-mail's, else its phone's
    country code, else the market that was searched — so a Dutch firm found by a UAE
    search is filed as NL, not as a UAE buyer."""
    email = row.get("email") or ""
    return (country_from_domain(row.get("domain"))
            or country_from_domain(email.rsplit("@", 1)[-1] if "@" in email else None)
            or country_from_phone(row.get("phone"))
            or (searched or None))


def refine_companies(companies: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Re-apply the current filters and name cleanup to company-search rows.

    The search output is cached for days (trade-min api_cache); running the rows
    through this on every read means a filter or name fix applies to cached scans
    too, not only to the next paid actor run."""
    out: list[dict[str, Any]] = []
    for c in companies or []:
        if not isinstance(c, dict) or _not_a_company(c):
            continue
        row = dict(c)
        had_contact = bool(row.get("email") or row.get("emails") or row.get("phone"))
        emails = [m for m in (clean_email(x) for x in (row.get("emails") or [])) if m]
        row["email"] = clean_email(row.get("email")) or (emails[0] if emails else None)
        row["emails"] = list(dict.fromkeys(([row["email"]] if row["email"] else []) + emails))
        if had_contact and not (row["email"] or row.get("phone")):
            continue  # every address it had was unusable — nothing left to reach them by
        row.setdefault("searched_country", row.get("country"))
        row["country"] = company_country(row, row.get("searched_country"))
        if "page_title" in row:  # quote() kept the page title in page_title; name is ours
            named = {**row, "name": row.get("page_title")}
        else:
            named = row
        row["company_name"] = _company_name(named)
        row["name_source"] = company_name_source(named)
        out.append(row)
    return out


class ApifyCompanySearchConnector(ApifyActorConnector):
    """``company-contact-finder-ai`` in SEARCH mode — the buyer AND supplier discovery
    source that runs on any Apify plan.

    The actor's own Google reader turns "what the companies do, 2-letter country"
    lines (``rice importers, AE``) into company websites, then reads each site for a
    checked e-mail, phones, address and VAT id. Unlike us-importer-finder-ai /
    alibaba-rfq-leads-ai it calls no third-party Store Actor, so it is not blocked by
    a plan that cannot run public Actors.

    quote(request): ``queries`` = list of ``"what, CC"`` lines (or ``keyword`` +
    ``countries`` + ``role`` to build them), ``role`` = ``buyer`` | ``supplier``,
    ``max_results`` = company websites per line. Returns ``{"companies": [...]}`` —
    the contact-finder row shape plus ``company_name``, ``role``, ``query``.
    Directories, marketplaces and associations are dropped.
    """

    name = "apify_company_search"
    actor_key = "COMPANY_CONTACT_FINDER"
    default_slug = "company-contact-finder-ai"
    empty_key = "companies"

    _BUYER_TERMS = ("importers", "wholesale distributors")
    _SUPPLIER_TERMS = ("exporter", "manufacturer")

    @classmethod
    def build_queries(cls, keyword: str, countries: list[str], role: str, hs_code: str | None = None) -> list[str]:
        """``"<keyword> <term>, CC"`` per country; ``ALL`` (``WORLDWIDE``) → the line
        without a country, a worldwide search. Buyer markets with another language get one
        more line in it (``shared.search_terms``: local terms + the catalogue's local name)."""
        terms = cls._SUPPLIER_TERMS if role == "supplier" else cls._BUYER_TERMS
        lines: list[str] = []
        for cc in countries:
            if is_worldwide(cc):
                lines.extend(f"{keyword} {t}" for t in terms)
            elif code := iso2(cc):
                lines.extend(f"{keyword} {t}, {code}" for t in terms)
                if role == "buyer":
                    from shared.search_terms import local_buyer_line
                    local = local_buyer_line(keyword, code, hs_code)
                    if local:
                        lines.append(local)
        return list(dict.fromkeys(lines))

    async def quote(self, request: dict[str, Any]) -> dict[str, Any]:
        role = "supplier" if request.get("role") == "supplier" else "buyer"
        queries = [q for q in (request.get("queries") or []) if q and str(q).strip()]
        if not queries and request.get("keyword"):
            countries = request.get("countries") or (["IN"] if role == "supplier" else [])
            queries = self.build_queries(str(request["keyword"]).strip(), countries, role, request.get("hs_code"))
        if not queries:
            raise ValueError("apify_company_search: queries (or keyword + countries) required")
        per_query = max(1, min(int(request.get("max_results") or 5), 20))
        india_only = all(q.rstrip().upper().endswith(", IN") for q in queries)
        actor_input: dict[str, Any] = {
            **self._common_input(len(queries) * per_query),
            "sourceMode": "live",
            "searchQuery": "\n".join(queries),
            "maxSearchResults": per_query,
            "goalDescription": request.get("goal") or (
                "PortLess is an Indian merchant exporter. We want overseas importers / distributors "
                "that buy this product (buyers)." if role == "buyer" else
                "PortLess is an Indian merchant exporter. We want Indian manufacturers / exporters "
                "that make and ship this product (suppliers)." if india_only else
                "PortLess is a merchant exporter. We want manufacturers / exporters, in any country, "
                "that make and ship this product (suppliers)."
            ),
            "minScore": int(request.get("min_score", 30)),
            "preferRoles": (["purchasing", "general", "sales"] if role == "buyer"
                            else ["export", "sales", "general"]),
        }
        if _flag("COMPANY_SEARCH_VERIFY_MAILBOX", False):
            # One paid e-mail check (todo 23.1): the search checks the mailboxes, so the scan-time
            # validation skips email-list-qualifier-ai for every address that already has a status.
            actor_input["verifyMailbox"] = True
        if request.get("allowed_countries"):
            actor_input["allowedCountries"] = [c for c in (iso2(x) for x in request["allowed_countries"]) if c]
        rows = await self.run(actor_input, max_items=len(queries) * per_query)
        if not rows and not self.configured:
            return self._empty()
        companies: list[dict[str, Any]] = []
        seen: set[str] = set()
        for r in rows:
            c = ApifyContactFinderConnector._contact(r)
            domain = (c.get("domain") or "").lower()
            if c["not_found"] or not (c.get("email") or c.get("phone")):
                continue
            if _not_a_company(c):
                continue
            key = domain or (c.get("name") or "").lower()
            if key in seen:
                continue
            seen.add(key)
            if not c.get("country"):  # a worldwide line: the site's own ccTLD, when it has one
                c["country"] = country_from_domain(domain)
            found_by = str(r.get("foundBy") or "")
            c.update({
                "company_name": _company_name(c),
                "name_source": company_name_source(c),
                "page_title": c.get("name"),
                "role": role,
                "query": found_by.removeprefix("search:").strip() or None,
                "summary": r.get("summary"),
            })
            companies.append(c)
        diagnostics = None
        if self.configured and self.last_run:
            diagnostics = search_diagnostics(await self.run_output())
        return {"companies": companies, "total": len(companies), "queries": queries,
                "diagnostics": diagnostics, "actor": self.actor_ref}


def search_diagnostics(output: dict[str, Any] | None) -> list[dict[str, Any]] | None:
    """A.8: per query — results seen, sites opened, kept, and why the rest were dropped."""
    if not isinstance(output, dict) or not isinstance(output.get("queries"), list):
        return None
    out = []
    for q in output["queries"]:
        if not isinstance(q, dict):
            continue
        dropped = q.get("dropped") if isinstance(q.get("dropped"), dict) else {}
        out.append({"query": q.get("query"), "country": q.get("country"), "language": q.get("language"),
                    "google_domain": q.get("googleDomain"), "results_seen": _safe_int(q.get("resultsSeen")),
                    "sites_opened": _safe_int(q.get("sitesOpened")), "kept": _safe_int(q.get("kept")),
                    "dropped": {k: _safe_int(v) or 0 for k, v in dropped.items()}})
    return out


class ApifyCounterpartyCheckConnector(ApifyActorConnector):
    """``counterparty-check-ai`` — OFAC/UN/EU/UK sanctions, GLEIF LEI, EU VIES.

    quote(request): ``counterparties`` = list of ``{"name", "country", "vat_number"?, "lei"?}``.
    Returns ``{"results": [...]}`` with a ``verdict`` of ``clear`` / ``review`` /
    ``block`` per counterparty, the hits behind it, LEI/VAT facts and the
    evidence certificate URL. ``listsUnavailable`` non-empty ⇒ never ``clear``.
    """

    name = "apify_counterparty_check"
    actor_key = "COUNTERPARTY_CHECK"
    default_slug = "counterparty-check-ai"
    empty_key = "results"

    async def quote(self, request: dict[str, Any]) -> dict[str, Any]:
        parties = [p for p in (request.get("counterparties") or []) if p and p.get("name")]
        if not parties:
            raise ValueError("apify_counterparty_check: counterparties required")
        items = []
        for p in parties:
            item: dict[str, Any] = {"name": str(p["name"]).strip()}
            if p.get("country"):
                item["country"] = iso2(p["country"])
            if p.get("vat_number"):
                item["vatNumber"] = p["vat_number"]
            if p.get("lei"):
                item["lei"] = p["lei"]
            if p.get("registration_number"):
                item["registrationNumber"] = p["registration_number"]
            items.append(item)
        actor_input: dict[str, Any] = {
            **self._common_input(len(parties)),
            "sourceMode": "list",
            "itemsList": items,
            "counterparties": [", ".join(x for x in (i["name"], i.get("country")) if x) for i in items],
            "minScore": 0,
            "includeNoMatch": True,
            "screenParents": True,
            "checkVat": True,
            # Without "tradeRisk": for every Indian company it reads the Japanese refusals, APEDA and MPEDA page by
            # page, minutes per run, so the sanctions answer never came in time. PortLess has all three from its
            # own actors (import-refusals-ai, india-exporter-registries-ai).
            "extraChecks": ["registers", "domain", "media"],
            "minNameScore": int(request.get("min_name_score", 85)),
        }
        rows = await self.run(actor_input, max_items=len(parties))
        if not rows and not self.configured:
            return self._empty()
        results = [self._result(r) for r in rows]
        return {"results": results, "total": len(results), "actor": self.actor_ref}

    @staticmethod
    def _result(r: dict[str, Any]) -> dict[str, Any]:
        verdict = str(r.get("verdict") or "review").lower()
        if verdict not in ("clear", "review", "block"):
            verdict = "review"
        unavailable = list(r.get("listsUnavailable") or [])
        if verdict == "clear" and unavailable:
            verdict = "review"
        hits = []
        for h in (r.get("sanctionsHits") or [])[:10]:
            if isinstance(h, dict):
                hits.append({
                    "list": h.get("list"), "entry_name": h.get("entryName") or h.get("matchedName"),
                    "score": _safe_int(h.get("score") or h.get("nameScore")), "programme": h.get("programme") or h.get("program"),
                })
        return {
            "name": r.get("name"),
            "country": iso2(r.get("country")),
            "verdict": verdict,
            "reason": r.get("verdictReason") or r.get("generatedText") or "",
            "hits": hits,
            "hit_count": _safe_int(r.get("hitCount")) or len(hits),
            "best_hit_score": _safe_int(r.get("bestHitScore")),
            "lei": r.get("lei"),
            "lei_status": r.get("leiStatus"),
            "legal_name": r.get("legalName"),
            "jurisdiction": r.get("jurisdiction"),
            "legal_address": r.get("legalAddress"),
            "vat_number": r.get("vatNumber"),
            "vat_valid": r.get("vatValid"),
            "vat_name": r.get("vatName"),
            "lists_checked": r.get("listsChecked") or {},
            "lists_unavailable": unavailable,
            "evidence_url": r.get("evidenceUrl"),
            "checked_at": r.get("checkedAt") or r.get("scrapedAt"),
            "next_step": r.get("recommendedNextStep") or "",
            "domain_created": r.get("domainCreated"),
            "domain_age_years": _safe_float(r.get("domainAgeYears")),
            "site_last_updated": r.get("siteLastUpdated"),
            "employee_range": r.get("employeeRange"),
            "adverse_media": [{"title": h.get("title"), "url": h.get("url"), "date": h.get("date"),
                               "risk_words": list(h.get("riskWords") or []), "score": _safe_int(h.get("nameMatchScore"))}
                              for h in (r.get("adverseMedia") or [])[:10] if isinstance(h, dict)],
            "adverse_media_verdict": (str(r.get("adverseMediaVerdict") or "").lower() or None),
            "review_rating": _safe_float(r.get("reviewRating")),
            "flags": list(r.get("flags") or []),
            "is_sample": bool(r.get("isSample")),
            "score": _safe_int(r.get("score")),
        }


class ApifyEmailQualifierConnector(ApifyActorConnector):
    """``email-list-qualifier-ai`` — deliverability check before the first outbound mail.

    quote(request): ``emails`` (list). Returns ``{"emails": [...]}`` — an
    address missing from the output did not pass the verifier (the actor only
    delivers qualified rows), so callers treat absence as ``invalid``.
    """

    name = "apify_email_qualifier"
    actor_key = "EMAIL_LIST_QUALIFIER"
    default_slug = "email-list-qualifier-ai"
    empty_key = "emails"

    async def quote(self, request: dict[str, Any]) -> dict[str, Any]:
        emails = sorted({str(e).strip().lower() for e in (request.get("emails") or []) if e and "@" in str(e)})
        if not emails:
            raise ValueError("apify_email_qualifier: emails required")
        actor_input: dict[str, Any] = {
            **self._common_input(len(emails)),
            "sourceMode": "actor",
            "ownSource": True,
            "emails": emails,
            "minScore": 0,
            "minVerifierScore": int(request.get("min_verifier_score", 60)),
            "allowRoleEmails": True,      # purchasing@ / sales@ are the B2B norm
            "allowCatchAll": True,        # flagged risky, not dropped
            "allowFreeProviders": True,
            "fixTypos": True,
        }
        actor_input["enableAi"] = False  # deliverability only — no ICP scoring needed
        rows = await self.run(actor_input, max_items=len(emails))
        if not rows and not self.configured:
            return self._empty()
        out = []
        seen: set[str] = set()
        for r in rows:
            email = str(r.get("email") or "").lower()
            if not email:
                continue
            seen.add(email)
            risky = bool(r.get("isCatchAll")) or (r.get("mxFound") is False) or r.get("riskType")
            out.append({
                "email": email,
                "status": "risky" if risky else "ok",
                "score": _safe_int(r.get("verifierScore")),
                "is_role": r.get("isRoleBased"),
                "is_catch_all": r.get("isCatchAll"),
                "is_disposable": r.get("isDisposable"),
                "mx_found": r.get("mxFound"),
                "typo_suggestion": r.get("typoSuggestion"),
                "corrected_from": r.get("correctedFrom"),
                "disposition": r.get("disposition"),
                "reason": r.get("reason") or r.get("dispositionNote"),
            })
        # The actor only delivers qualified rows, so a missing address failed the verifier —
        # but only when the run finished on its own. A run that timed out / was aborted /
        # failed, or whose dataset was cut at the row limit, says nothing about the rest:
        # those addresses are ``unchecked`` (kept for outreach), never ``invalid``.
        run = self.last_run
        complete = run is None or (str(run.get("status") or "") == "SUCCEEDED" and len(rows) < len(emails)
                                   and len(rows) < self._max_items) or len(seen) >= len(emails)
        for email in emails:
            if email not in seen:
                if complete:
                    out.append({"email": email, "status": "invalid", "score": 0,
                                "reason": "not delivered by the verifier"})
                else:
                    out.append({"email": email, "status": "unchecked", "score": None,
                                "reason": f"verifier run ended {(run or {}).get('status') or 'incomplete'} "
                                          "before checking this address"})
        return {"emails": out, "total": len(out), "actor": self.actor_ref}


# ---------------------------------------------------------------------------
# Logistics: carrier / container tracking
# ---------------------------------------------------------------------------

_MILESTONE_WORDS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("DELIVERED", ("delivered", "proof of delivery", "pod ", "empty return", "empty container returned",
                   "received by consignee", "delivery complete")),
    ("CLEARED", ("customs cleared", "customs release", "released by customs", "cleared customs",
                 "import cleared", "clearance complete")),
    ("ARRIVED", ("arrived", "discharged", "unloaded", "at destination", "gate out", "available for pickup",
                 "vessel arrival", "berthed")),
    ("DEPARTED", ("departed", "sailed", "loaded on vessel", "on board", "vessel departure", "gate in",
                  "loaded")),
    ("IN_TRANSIT", ("in transit", "transhipment", "transshipment", "on the way", "en route", "at sea")),
)


def carrier_milestone(raw_status: Any) -> str | None:
    """Normalise a carrier's free-text event into the shield-link milestone
    vocabulary (DEPARTED / IN_TRANSIT / ARRIVED / CLEARED / DELIVERED)."""
    text = str(raw_status or "").strip().lower()
    if not text:
        return None
    upper = text.upper().replace(" ", "_")
    if upper in ("DEPARTED", "IN_TRANSIT", "ARRIVED", "CLEARED", "DELIVERED"):
        return upper
    for milestone, words in _MILESTONE_WORDS:
        if any(w in text for w in words):
            return milestone
    return None


# multi-carrier-tracking-ai's container status (its dataset schema) -> milestone.
_TRACKER_STATUS: dict[str, str | None] = {
    "BOOKED": None,
    "IN_TRANSIT": "IN_TRANSIT",
    "ARRIVED": "ARRIVED",
    "DISCHARGED": "ARRIVED",
    "DELIVERED": "DELIVERED",
    "EMPTY_RETURNED": "DELIVERED",
}
# DCSA event codes (``milestone`` on a row) that settle an UNKNOWN status.
_DCSA_MILESTONE: dict[str, str] = {
    "LOAD": "DEPARTED", "DEPA": "DEPARTED", "ARRI": "ARRIVED", "DISC": "ARRIVED",
    "GTOT": "ARRIVED", "STRP": "DELIVERED", "DROP": "DELIVERED",
}
# Freight forwarders / platforms are not ocean carriers: the tracker routes by
# the container owner prefix instead of a forwarder name.
_NOT_CARRIERS = {"cogoport", "freightos", "stub", "manual", "operator", ""}

_last_tracking_outcome: dict[str, Any] = {}


def last_tracking_outcome() -> dict[str, Any]:
    """What the last carrier-tracking call ended with (for readiness / the UI)."""
    return dict(_last_tracking_outcome)


def _note_tracking(status: str, detail: str = "") -> None:
    from datetime import datetime, timezone
    _last_tracking_outcome.clear()
    _last_tracking_outcome.update({"status": status, "detail": detail,
                                   "at": datetime.now(timezone.utc).isoformat()})


class ApifyCarrierTrackingConnector(ApifyActorConnector):
    """``multi-carrier-tracking-ai`` -- carrier milestones for a booked shipment.

    quote(request): ``container_number`` / ``bl_number`` / ``booking_ref`` (at
    least one), ``carrier`` (SCAC or line name, optional; a forwarder name is
    ignored -- the actor routes by the container owner prefix), ``reference``
    (ours, echoed back). Returns ``{"shipments": [{"ref", "carrier",
    "milestone", "raw_status", "location", "timestamp", "eta", "delivered",
    "events"}], "not_tracked": [...]}`` with ``milestone`` in the shield-link
    vocabulary (DEPARTED / IN_TRANSIT / ARRIVED / DELIVERED).

    The actor looks numbers up through the public carrier Actors (MSC, Maersk,
    CMA CGM ...) in ``live`` mode. An Apify plan that cannot run public Store
    Actors ends the run SUCCEEDED with 0 rows and ``OUTPUT.ok: false`` --
    returned here as ``source_refused`` (never raised), so the watcher's poll
    reports it and the acceptance window falls back to
    ``INSPECTION_WINDOW_FALLBACK_DAYS`` after customs clearance.
    """

    name = "apify_carrier_tracking"
    actor_key = "CARRIER_TRACKING"
    default_slug = "multi-carrier-tracking-ai"
    empty_key = "shipments"

    @staticmethod
    def _milestone(row: dict[str, Any]) -> tuple[str | None, Any]:
        status = str(row.get("status") or "").strip()
        description = row.get("milestoneDescription")
        raw = description or status or row.get("latestEvent") or row.get("lastEvent")
        if isinstance(raw, dict):
            raw = _first(raw.get("status"), raw.get("description"), raw.get("event"))
        key = status.upper().replace(" ", "_")
        if key in _TRACKER_STATUS:
            return _TRACKER_STATUS[key], raw
        code = str(row.get("milestone") or "").upper()
        if code in _DCSA_MILESTONE and row.get("milestoneIsActual") is not False:
            return _DCSA_MILESTONE[code], raw
        raw_text = raw if isinstance(raw, str) else ""
        return (carrier_milestone(status) or carrier_milestone(description)
                or carrier_milestone(raw_text) or carrier_milestone(code)), raw

    async def quote(self, request: dict[str, Any]) -> dict[str, Any]:
        refs = [str(request.get(k) or "").strip().upper().replace(" ", "")
                for k in ("container_number", "bl_number", "booking_ref")]
        refs = list(dict.fromkeys(r for r in refs if r))
        if not refs:
            raise ValueError("apify_carrier_tracking: container_number, bl_number or booking_ref required")
        carrier = str(request.get("carrier") or "").strip()
        if carrier.lower() in _NOT_CARRIERS:
            carrier = ""
        reference = str(request.get("reference") or "").replace(",", " ").strip()
        # One line per number: "NUMBER, carrier, reference" (the actor's format).
        lines = [", ".join([r, carrier, reference]).rstrip(", ") if (carrier or reference) else r for r in refs]
        actor_input: dict[str, Any] = {
            **self._common_input(len(refs)),
            "sourceMode": "live",
            "autoSwitchToLive": False,
            "trackingNumbers": lines,
            "includeEvents": True,
            "minScore": 0,            # every container, not only the ones "needing attention"
            "pollPolicy": "every",    # PortLess decides when to stop polling
            "failOnSourceError": False,
            "enableAi": False,        # tracking is deterministic -- no scoring tier
        }
        if self.configured and _usage.tracking_paused():
            detail = ("carrier tracking paused for today after source_refused: "
                      + (_usage.tracking_refused_detail() or "the carrier source refused the run")
                      + " — tracking: staff milestones only")
            return {"shipments": [], "total": 0, "actor": self.actor_ref, "source_refused": True,
                    "paused": True, "detail": detail}
        rows = await self.run(actor_input, max_items=len(refs))
        if not rows and not self.configured:
            return self._empty()
        if not rows:
            out = await self.run_output() or {}
            if out.get("ok") is False or out.get("outcome") == "source_refused":
                detail = str(out.get("sourceError") or out.get("outcome") or "carrier source refused")
                if "plan" in detail.lower() and "public" in detail.lower():
                    detail = ("the Apify plan cannot run the public carrier Actors (MSC, Maersk ...) that "
                              "multi-carrier-tracking-ai calls -- upgrade the plan, take milestones from the "
                              "forwarder webhook, or record them by hand")
                logger.warning("Apify carrier tracking: %s — no more tracking runs today "
                               "(APIFY_CARRIER_TRACKING_RETRY_REFUSED=true once the actor can run)", detail)
                _note_tracking("source_refused", detail)
                _usage.note_tracking_refused(detail)
                return {"shipments": [], "total": 0, "actor": self.actor_ref,
                        "source_refused": True, "detail": detail}
        shipments: list[dict[str, Any]] = []
        not_tracked: list[dict[str, Any]] = []
        for r in rows:
            ref = _first(r.get("trackingNumber"), r.get("containerNumber"), r.get("blNumber"),
                         r.get("bookingRef"), r.get("name"), r.get("ref"))
            if r.get("problem"):
                not_tracked.append({"ref": ref, "problem": r.get("problem"),
                                    "detail": r.get("problemDetail")})
                continue
            milestone, raw_status = self._milestone(r)
            delivered = bool(r.get("delivered")) or milestone == "DELIVERED"
            pod = r.get("pod") if isinstance(r.get("pod"), dict) else {}
            shipments.append({
                "ref": ref,
                "carrier": _first(r.get("carrier"), r.get("carrierName"), r.get("carrierScac"), r.get("scac")),
                "milestone": "DELIVERED" if delivered else milestone,
                "raw_status": raw_status,
                "location": _first(r.get("milestoneLocation"), r.get("location"), r.get("lastLocation"),
                                   r.get("currentLocation")),
                "timestamp": _first(r.get("milestoneTime"), r.get("eventAt"), r.get("lastEventAt"),
                                    r.get("timestamp"), r.get("checkedAt")),
                "eta": _first(r.get("etaUtc"), r.get("eta"), r.get("estimatedArrival")),
                "ata": r.get("ata"),
                "port_of_discharge": pod.get("name") if pod else None,
                "vessel": r.get("vessel"),
                "voyage": r.get("voyage"),
                "tracking_url": r.get("url"),
                "delivered": delivered,
                "events": r.get("events") if isinstance(r.get("events"), list) else [],
            })
        _note_tracking("ok" if shipments else ("not_tracked" if not_tracked else "no_event"),
                       "; ".join(f"{n['ref']}: {n.get('detail') or n['problem']}" for n in not_tracked))
        return {"shipments": shipments, "not_tracked": not_tracked, "total": len(shipments),
                "actor": self.actor_ref}


# ---------------------------------------------------------------------------
# Registry helpers
# ---------------------------------------------------------------------------

# Retired slots (todo 23.1): registered nowhere and not listed on GET /trade-min/sources,
# kept so their normalisers can be pointed at A.2 / A.16 / A.10 once those actors exist.
DORMANT_CONNECTORS: tuple[type[ApifyActorConnector], ...] = (
    ApifyUsImporterConnector,
    ApifyAlibabaRfqConnector,
    ApifyIndiaSupplierConnector,
)

APIFY_CONNECTORS: tuple[type[ApifyActorConnector], ...] = (
    ApifyExportMarketConnector,
    ApifyContactFinderConnector,
    ApifyCompanySearchConnector,
    ApifyCounterpartyCheckConnector,
    ApifyEmailQualifierConnector,
    ApifyCarrierTrackingConnector,
)


def describe_actors() -> dict[str, Any]:
    """Configuration snapshot for the readiness check and the UI sources panel."""
    return {
        "token_present": apify_enabled(),
        "owner": apify_owner(),
        "ai_tier": _flag("APIFY_ENABLE_AI", True),
        "max_items": _int("APIFY_MAX_ITEMS", 25),
        "max_runs_per_day": max_runs_per_day(),
        "runs_today": runs_today(),
        "max_usd_per_day": max_usd_per_day(),
        "usd_today": usd_today(),
        "cache_enabled": _usage.cache_enabled(),
        "actors": [cls().describe() for cls in APIFY_CONNECTORS],
    }
