"""PortLess side of the list / rule / statistics actors on the ``rich_minds`` account (todo "Apify actors",
A.1 to A.38), plus the four that feed the radar's profit: export incentives, US import tariff, freight index.

Each connector maps the rows its actor **really returns** onto a PortLess shape (contracts read from live runs
on 2026-12-30). A slot runs only with the token and when it is switched on:

- ``VERIFIED``: published, run live and useful for PortLess, on by default;
- every other slot is off: needs a file (APMC traders), or its
  rows were not usable for trade when tried (importer lists, local business, B2B directories, food tender awards).

``APIFY_ACTOR_<KEY>_BUILT`` true / false overrides either way. A slot that is off returns the empty stub
result (``stub: True``) and costs nothing. An actor started without its filter answers with demo rows, so a
connector never starts a run without one, and rows marked ``sample`` are dropped.

Normalisers are pure (``row`` dict to PortLess dict).
"""
from __future__ import annotations

import hashlib
import logging
import os
import re
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

import httpx

from .apify import ApifyActorConnector, ApifyError, _first, _safe_float, _safe_int, iso2

logger = logging.getLogger(__name__)


VERIFIED: frozenset[str] = frozenset({
    "TRADE_REGULATION_WATCH", "INDIA_TRADE_PORTAL", "DESTINATION_RULE_WATCH", "IMPORT_REFUSALS",
    "INDIA_EXPORTER_REGISTRIES", "INDIA_EXPORTER_REGISTRIES_LIST", "BUY_LEADS", "TRADE_FAIR_EXHIBITORS",
    "INDIA_B2B_SUPPLIERS", "TRADE_ASSOCIATION_MEMBERS", "INDIA_EXPORT_STATS", "COUNTRY_RISK_FEED",
    "EXPORT_INCENTIVES", "IMPORT_TARIFF_LOOKUP", "FREIGHT_RATE_INDEX", "IMPORT_RECORDS_ANALYZER",
})
"""Actor slots whose published actor was run live and mapped; the rest wait for ``APIFY_ACTOR_<KEY>_BUILT``."""


def _built(key: str) -> bool:
    raw = os.getenv(f"APIFY_ACTOR_{key}_BUILT", "").strip().lower()
    if raw:
        return raw in ("1", "true", "yes", "on")
    return key in VERIFIED


def _name_key(name: Any) -> str:
    return re.sub(r"[^a-z0-9]", "", re.sub(r"\b(pvt|private|ltd|limited|llp|m/s)\b", "", str(name or "").lower()))


def _titles(values: Any) -> list[str]:
    """Rows of a rules section as text: a plain string, or the ``title`` / ``name`` of a linked document."""
    out = []
    for v in values or []:
        text = (v.get("title") or v.get("name") or v.get("text")) if isinstance(v, dict) else v
        if text:
            out.append(str(text))
    return out


def _hs(value: Any) -> str:
    return "".join(ch for ch in str(value or "") if ch.isdigit())


def _hs_list(values: Any) -> list[str]:
    return [h for h in (_hs(v) for v in (values or [])) if len(h) >= 4]


class _PendingActor(ApifyActorConnector):
    """A slot that is on only when its actor is verified or switched on (``_built``)."""

    external = True
    row_cap = 0
    """Rows one run may return when that is more than ``APIFY_MAX_ITEMS`` (own actors: no charge per row)."""
    run_timeout = 0.0
    """Seconds a slow reader needs; background jobs only."""

    def __init__(self) -> None:
        super().__init__()
        self._max_items = max(self._max_items, self.row_cap)
        self._timeout = max(self._timeout, self.run_timeout)

    @property
    def configured(self) -> bool:
        return bool(self._token) and _built(self.actor_key)

    def describe(self) -> dict[str, Any]:
        return {**super().describe(), "built": _built(self.actor_key)}

    async def _rows(self, actor_input: dict[str, Any], max_items: int | None = None) -> list[dict[str, Any]] | None:
        if not self.configured:
            return None
        rows = await self.run({**self._common_input(max_items), **actor_input}, max_items=max_items)
        return [r for r in rows if not (r.get("sample") or r.get("isSample"))]

    def _nothing_asked(self) -> dict[str, Any]:
        """The caller gave no filter: a run would only return demo rows."""
        return {self.empty_key: [], "total": 0, "actor": self.actor_ref, "skipped": "no filter given"}


# ── A.29 trade-regulation-watch-ai ──────────────────────────────────────────

class ApifyRegulationWatchConnector(_PendingActor):
    name = "apify_regulation_watch"
    actor_key = "TRADE_REGULATION_WATCH"
    default_slug = "trade-regulation-watch-ai"
    empty_key = "items"
    row_cap = 200
    run_timeout = 600.0

    async def quote(self, request: dict[str, Any]) -> dict[str, Any]:
        if self.configured and not (request.get("hs_codes") or request.get("since")):
            return self._nothing_asked()
        rows = await self._rows({"sourceMode": "live", "hsCodes": request.get("hs_codes") or [],
                                 **({"since": request["since"]} if request.get("since") else {"lookbackDays": 60}),
                                 "sources": request.get("sources") or []}, max_items=int(request.get("max_items") or 200))
        if rows is None:
            return self._empty()
        items = [self.item(r) for r in rows]
        return {"items": items, "total": len(items), "actor": self.actor_ref}

    @staticmethod
    def item(r: dict[str, Any]) -> dict[str, Any]:
        return {"source": r.get("source"), "number": r.get("number"), "date": r.get("date"),
                "title": (r.get("title") or r.get("name") or "")[:500], "type": r.get("type") or "other",
                "url": _first(r.get("pdfUrl"), r.get("url"), r.get("sourceUrl")),
                "text": (r.get("pdfText") or r.get("summary") or r.get("generatedText") or "")[:4000],
                "hs_codes": _hs_list(r.get("hsCodes")), "products": [str(p) for p in r.get("products") or []],
                "effective_from": r.get("effectiveFrom"), "hash": r.get("textHash") or r.get("rowId")}


# ── A.30 india-trade-portal-ai ──────────────────────────────────────────────

class ApifyIndiaTradePortalConnector(_PendingActor):
    name = "apify_india_trade_portal"
    actor_key = "INDIA_TRADE_PORTAL"
    default_slug = "india-trade-portal-ai"
    empty_key = "requirements"
    row_cap = 100
    run_timeout = 900.0

    async def quote(self, request: dict[str, Any]) -> dict[str, Any]:
        if self.configured and not (request.get("hs_codes") and request.get("countries")):
            return self._nothing_asked()
        rows = await self._rows({"sourceMode": "live", "hsCodes": request.get("hs_codes") or [],
                                 "countries": request.get("countries") or [], "nationalLines": "first"}, max_items=100)
        if rows is None:
            return self._empty()
        out = [self.requirement(r) for r in rows]
        return {"requirements": out, "total": len(out), "actor": self.actor_ref}

    @staticmethod
    def requirement(r: dict[str, Any]) -> dict[str, Any]:
        prefs, mfn = [], _safe_float(r.get("mfnTariffPct"))
        for p in r.get("preferentialTariffs") or []:
            if not isinstance(p, dict):
                continue
            rate = _safe_float(p.get("ratePct"))
            # The portal lists the EU's normal rate as "Basic Customs Duty" next to the preferences:
            # it is the MFN duty, never a preference.
            if p.get("agreementShort") == "BCD" or str(p.get("agreement") or "").lower() == "basic customs duty":
                mfn = mfn if mfn is not None else rate
                continue
            prefs.append({"agreement": p.get("agreement"), "rate_pct": rate,
                          "rules_of_origin": _first(p.get("rulesOfOriginText"), p.get("rulesOfOrigin"))})
        return {"hs_code": _hs(r.get("hsCode")), "country": iso2(r.get("country")),
                "mfn_pct": mfn, "preferential": prefs,
                "sps": _titles(r.get("spsMeasures")), "tbt": _titles(r.get("tbtMeasures")),
                "other_ntm": _titles(r.get("otherNtm")), "licensing": r.get("importLicensing"),
                "documents": _titles(r.get("borderDocuments")),
                "url": _first(r.get("pageUrl"), r.get("url"), r.get("sourceUrl")),
                "read_on": _first(r.get("readOn"), r.get("fetchedAt")), "hashes": dict(r.get("sectionHashes") or {}),
                "changed": list(r.get("changed_sections") or r.get("changedSections") or [])}


# ── A.31 destination-rule-watch-ai ──────────────────────────────────────────

class ApifyDestinationRulesConnector(_PendingActor):
    name = "apify_destination_rules"
    actor_key = "DESTINATION_RULE_WATCH"
    default_slug = "destination-rule-watch-ai"
    empty_key = "rules"

    async def quote(self, request: dict[str, Any]) -> dict[str, Any]:
        if self.configured and not (request.get("countries") or request.get("hs_codes")):
            return self._nothing_asked()
        rows = await self._rows({"sourceMode": "live", "countries": request.get("countries") or [],
                                 "hsCodes": request.get("hs_codes") or [],
                                 **({"since": request["since"]} if request.get("since") else {})})
        if rows is None:
            return self._empty()
        out = [self.rule(r) for r in rows]
        return {"rules": out, "total": len(out), "actor": self.actor_ref}

    @staticmethod
    def rule(r: dict[str, Any]) -> dict[str, Any]:
        return {"country": iso2(r.get("country")),
                "regulator": _first(r.get("regulator"), f"wto_{str(r['agreement']).lower()}" if r.get("agreement") else None),
                "hs_codes": _hs_list(r.get("hsCodes")),
                "products": list(r.get("products") or []), "measure": (r.get("measure") or r.get("title") or "")[:1000],
                "measure_type": r.get("measureType") or "other", "published_on": r.get("publishedOn"),
                "in_force_from": r.get("inForceFrom"), "url": _first(r.get("link"), r.get("sourceUrl"))}


# ── A.33 import-refusals-ai ─────────────────────────────────────────────────

class ApifyImportRefusalsConnector(_PendingActor):
    name = "apify_import_refusals"
    actor_key = "IMPORT_REFUSALS"
    default_slug = "import-refusals-ai"
    empty_key = "refusals"
    row_cap = 200
    run_timeout = 600.0

    async def quote(self, request: dict[str, Any]) -> dict[str, Any]:
        # The country of origin alone is a filter here: every refused Indian exporter, whatever the product.
        rows = await self._rows({"sourceMode": "live", "originCountries": ["IN"], "hsCodes": request.get("hs_codes") or [],
                                 "products": request.get("products") or [],
                                 **({"since": request["since"]} if request.get("since") else {})},
                                max_items=int(request.get("max_items") or 200))
        if rows is None:
            return self._empty()
        out = [self.refusal(r) for r in rows]
        return {"refusals": out, "total": len(out), "actor": self.actor_ref}

    @staticmethod
    def refusal(r: dict[str, Any]) -> dict[str, Any]:
        # ``country`` in the row is the origin (India); the refusing country is ``importingCountry``.
        where = r.get("importingCountry") or r.get("country")
        return {"country": iso2(where) or where, "authority": r.get("authority"),
                "date": _first(r.get("publishedOn"), r.get("date")),
                "product": r.get("product"), "hs_code": _hs(r.get("hsCode")), "exporter": r.get("exporterName"),
                "exporter_city": r.get("exporterCity"), "hazard": (r.get("hazard") or "").lower().replace("_", " ") or None,
                "hazard_detail": r.get("hazardDetail"), "action": r.get("action"), "reference": r.get("reference"),
                "url": _first(r.get("link"), r.get("url"), r.get("sourceUrl"))}


# ── A.34 india-exporter-registries-ai (lookup mode) ─────────────────────────

class ApifyRegistryLookupConnector(_PendingActor):
    name = "apify_registry_lookup"
    actor_key = "INDIA_EXPORTER_REGISTRIES"
    default_slug = "india-exporter-registries-ai"
    empty_key = "lookups"
    KINDS = {"mpeda": "mpeda", "apeda": "apeda", "apeda_rcmc": "apeda"}

    async def quote(self, request: dict[str, Any]) -> dict[str, Any]:
        # The public registers the actor can read: MPEDA by number, APEDA by company name. FSSAI, the Spices
        # Board and the others sit behind a captcha: a lookup there is refused, so it is never sent.
        lookups = [{"kind": self.KINDS[x["kind"]], **({"number": x["number"]} if self.KINDS[x["kind"]] == "mpeda"
                                                      else {"name": x["name"]})}
                   for x in request.get("lookups") or []
                   if x.get("kind") in self.KINDS and x.get("number" if self.KINDS[x["kind"]] == "mpeda" else "name")]
        if not lookups:
            return self._empty()
        rows = await self._rows({"sourceMode": "live", "lookups": lookups}, max_items=len(lookups))
        if rows is None:
            return self._empty()
        out = [self.lookup(r) for r in rows]
        return {"lookups": out, "total": len(out), "actor": self.actor_ref}

    @staticmethod
    def lookup(r: dict[str, Any]) -> dict[str, Any]:
        status = str(r.get("status") or "").lower()
        kind = _first(r.get("lookupKind"), r.get("kind"))
        if status == "listed":
            # APEDA's list is searched by name and shows no number: only the very same name counts.
            same = _name_key(r.get("companyName")) == _name_key(r.get("lookupQuery"))
            status = "active" if same and _name_key(r.get("companyName")) else "unknown"
        return {"kind": "apeda_rcmc" if kind == "apeda" else kind, "asked": r.get("lookupQuery"),
                "number": str(_first(r.get("number"), r.get("registrationNumber"), r.get("lookupQuery")) or "").strip(),
                "status": status if status in ("active", "expired", "suspended", "not_found") else "unknown",
                "valid_until": r.get("validUntil"), "company": r.get("companyName"), "address": r.get("address"),
                "category": r.get("licenceCategory"), "checked_at": _first(r.get("checkedAt"), r.get("fetchedAt")),
                "url": r.get("sourceUrl")}


# ── A.38 multi-carrier-tracking-ai (courier AWBs) ───────────────────────────

class ApifyCourierTrackingConnector(_PendingActor):
    name = "apify_courier_tracking"
    actor_key = "COURIER_TRACKING"
    default_slug = "multi-carrier-tracking-ai"
    empty_key = "parcels"

    async def quote(self, request: dict[str, Any]) -> dict[str, Any]:
        lines = [f"{p['awb']}, {p.get('courier') or ''}".rstrip(", ") for p in request.get("parcels") or [] if p.get("awb")]
        if not lines:
            return self._empty()
        rows = await self._rows({"sourceMode": "live", "mode": "courier", "trackingNumbers": lines}, max_items=len(lines))
        if rows is None:
            return self._empty()
        out = [self.parcel(r) for r in rows]
        return {"parcels": out, "total": len(out), "actor": self.actor_ref}

    @staticmethod
    def parcel(r: dict[str, Any]) -> dict[str, Any]:
        status = str(r.get("status") or "").lower()
        return {"awb": str(r.get("trackingNumber") or "").strip(), "courier": r.get("courier"),
                "status": status or "unknown", "last_scan": r.get("lastScan"), "last_scan_at": r.get("lastScanAt"),
                "delivered_at": r.get("deliveredAt"), "signed_by": r.get("signedBy"),
                "delivered": status == "delivered" or bool(r.get("deliveredAt"))}


# ── A.16 buy-leads-ai / A.17 food-tenders-ai ────────────────────────────────

class ApifyBuyLeadsConnector(_PendingActor):
    name = "apify_buy_leads"
    actor_key = "BUY_LEADS"
    default_slug = "buy-leads-ai"
    empty_key = "leads"

    async def quote(self, request: dict[str, Any]) -> dict[str, Any]:
        if self.configured and not request.get("products"):
            return self._nothing_asked()
        rows = await self._rows({"sourceMode": "live", "products": request.get("products") or [],
                                 "countries": request.get("countries") or [],
                                 "postedWithinDays": int(request.get("posted_within_days") or 14)})
        if rows is None:
            return self._empty()
        # Most requests on these boards are Indian domestic buyers: not an export lead.
        out = [lead for lead in (self.lead(r) for r in rows) if lead["country"] != "IN"]
        return {"leads": out, "total": len(out), "actor": self.actor_ref}

    @staticmethod
    def lead(r: dict[str, Any]) -> dict[str, Any]:
        qty = _safe_float(r.get("quantityMt"))
        return {"source": f"buy_lead:{r.get('board') or 'board'}", "kind": "buy_request",
                "buyer_name": r.get("buyerName"), "country": iso2(r.get("country")), "product": r.get("product"),
                "hs_code": _hs(r.get("hsCode")) or None, "quantity_mt": qty, "quantity_raw": r.get("quantity"),
                "unit": r.get("unit"), "incoterm": r.get("incoterm"), "destination": r.get("destination"),
                "posted_on": r.get("postedOn"), "deadline": r.get("deadline"), "url": _first(r.get("leadUrl"), r.get("url"), r.get("sourceUrl")),
                "contact_shown": bool(r.get("contactShown")), "flags": ["unverified_lead"]}


class ApifyFoodTendersConnector(_PendingActor):
    name = "apify_food_tenders"
    actor_key = "FOOD_TENDERS"
    default_slug = "food-tenders-ai"
    empty_key = "leads"

    async def quote(self, request: dict[str, Any]) -> dict[str, Any]:
        rows = await self._rows({"sourceMode": "live", "products": request.get("products") or [],
                                 "countries": request.get("countries") or []})
        if rows is None:
            return self._empty()
        # An awarded contract is a price record, not an open tender.
        out = [t for t in (self.tender(r) for r in rows) if not t["awarded_to"]]
        return {"leads": out, "total": len(out), "actor": self.actor_ref}

    @staticmethod
    def tender(r: dict[str, Any]) -> dict[str, Any]:
        qty = _safe_float(r.get("quantity"))
        unit = str(r.get("unit") or "").lower()
        if qty is not None and unit in ("kg", "kgs", "kilogram", "kilograms"):
            qty = qty / 1000.0
        elif unit not in ("", "mt", "t", "ton", "tons", "tonne", "tonnes", "metric ton", "metric tons"):
            qty = None
        return {"source": "food_tender", "kind": "tender", "buyer_name": r.get("buyer"), "country": iso2(r.get("country")),
                "product": _first(r.get("product"), r.get("title")), "hs_code": None, "quantity_mt": qty,
                "quantity_raw": r.get("quantity"), "unit": r.get("unit"), "deadline": r.get("deadline"),
                "posted_on": r.get("publishedOn"), "awarded_to": r.get("awardedTo"),
                "award_value_usd": _safe_float(r.get("awardValueUsd")), "url": _first(r.get("tenderUrl"), r.get("url"), r.get("sourceUrl")),
                "urgency_tier": 3, "flags": []}


PENDING_CONNECTORS: tuple[type[_PendingActor], ...] = (
    ApifyRegulationWatchConnector, ApifyIndiaTradePortalConnector, ApifyDestinationRulesConnector,
    ApifyImportRefusalsConnector, ApifyRegistryLookupConnector, ApifyCourierTrackingConnector,
    ApifyBuyLeadsConnector, ApifyFoodTendersConnector,
)

# ── Directory and statistics actors (A.1, A.2, A.5, A.9, A.10, A.11, A.12, A.13, A.14, A.15) ──

class _CompanyListActor(_PendingActor):
    """An actor whose rows are companies for the directory; ``company()`` maps one row."""

    empty_key = "companies"
    role = "buyer"
    source_prefix = "list"
    row_cap = 100
    run_timeout = 600.0

    FILTERS = ("products", "hsCodes", "countries", "categories", "fairs", "registries", "queries", "urls", "associations")

    def actor_input(self, request: dict[str, Any]) -> dict[str, Any]:
        return {"sourceMode": "live", "products": request.get("products") or [], "hsCodes": request.get("hs_codes") or [],
                "countries": request.get("countries") or []}

    async def quote(self, request: dict[str, Any]) -> dict[str, Any]:
        actor_input = self.actor_input(request)
        if self.configured and not any(v for k, v in actor_input.items() if k in self.FILTERS):
            return self._nothing_asked()
        rows = await self._rows(actor_input, max_items=int(request.get("max_items") or 100))
        if rows is None:
            return self._empty()
        out = [c for c in (self.company(r) for r in rows) if c.get("name")]
        return {"companies": out, "total": len(out), "role": self.role, "actor": self.actor_ref}

    def company(self, r: dict[str, Any]) -> dict[str, Any]:
        return {"name": (r.get("companyName") or r.get("name") or "").strip(), "role": self.role,
                "country": iso2(r.get("country")) or r.get("country"), "city": r.get("city"), "website": r.get("website"),
                "email": _first(r.get("email"), r.get("bestEmail"), r.get("companyEmail"), r.get("contactEmail")),
                "phone": r.get("phone"), "source": self.source_prefix,
                "evidence_url": _first(r.get("exhibitorUrl"), r.get("memberUrl"), r.get("directoryUrl"),
                                       r.get("listingUrl"), r.get("articleUrl"), r.get("evidenceUrl"), r.get("placeUrl"),
                                       r.get("url"), r.get("sourceUrl")),
                "products": list(r.get("products") or r.get("categories") or [])[:10], "flags": []}


class ApifyTradeFairConnector(_CompanyListActor):
    name = "apify_trade_fairs"
    actor_key = "TRADE_FAIR_EXHIBITORS"
    default_slug = "trade-fair-exhibitors-ai"

    def actor_input(self, request: dict[str, Any]) -> dict[str, Any]:
        return {"sourceMode": "live", "fairs": request.get("fairs") or [], "categories": request.get("products") or [],
                "countries": request.get("countries") or [], "role": request.get("role") or "buyer"}

    def company(self, r: dict[str, Any]) -> dict[str, Any]:
        c = super().company(r)
        c.update(role=r.get("role") or "buyer", source=f"trade_fair:{r.get('fair') or 'fair'}",
                 fair=r.get("fair"), edition=r.get("edition"), stand=r.get("stand"))
        return c


class ApifyExporterRegistriesConnector(_CompanyListActor):
    name = "apify_exporter_registries"
    actor_key = "INDIA_EXPORTER_REGISTRIES_LIST"
    default_slug = "india-exporter-registries-ai"
    role = "supplier"

    def actor_input(self, request: dict[str, Any]) -> dict[str, Any]:
        return {"sourceMode": "live", "registries": request.get("registries") or [],
                "products": request.get("products") or [], "states": request.get("states") or []}

    def company(self, r: dict[str, Any]) -> dict[str, Any]:
        c = super().company(r)
        c.update(country="IN", source=f"registry:{r.get('registry') or 'board'}", registry=r.get("registry"),
                 registration_number=r.get("registrationNumber"), registration_type=r.get("registrationType"),
                 valid_until=r.get("validUntil"), state=r.get("state"), address=r.get("address"))
        return c


class ApifyIndiaB2BConnector(_CompanyListActor):
    name = "apify_india_b2b"
    actor_key = "INDIA_B2B_SUPPLIERS"
    default_slug = "india-b2b-suppliers-ai"
    role = "supplier"
    row_cap = 200

    def company(self, r: dict[str, Any]) -> dict[str, Any]:
        c = super().company(r)
        flags = {str(f) for f in r.get("flags") or []}
        # An asking price far off the other listings of the product is a typo or another pack size.
        price = None if "price_outlier" in flags else _safe_float(r.get("priceUsdPerMt"))
        c.update(country="IN", source=f"b2b:{r.get('site') or 'listing'}", state=r.get("state"),
                 price_usd_per_mt=price, moq=_safe_float(r.get("moq")), moq_unit=r.get("moqUnit"),
                 moq_mt=_safe_float(r.get("moqTonnes")), listing_title=r.get("productTitle"),
                 product_query=r.get("productQuery"), seller_url=r.get("sellerUrl"),
                 gstin=r.get("gstin"), gst_verified=bool(r.get("gstVerified")),
                 years_in_business=_safe_int(r.get("yearsInBusiness")),
                 flags=["masked_phone"] if r.get("maskedPhone") or "masked_phone" in flags else [])
        return c


class ApifyApmcTradersConnector(_CompanyListActor):
    name = "apify_apmc_traders"
    actor_key = "APMC_TRADERS"
    default_slug = "apmc-traders-ai"
    role = "supplier"

    def company(self, r: dict[str, Any]) -> dict[str, Any]:
        c = super().company(r)
        c.update(name=(r.get("traderName") or c["name"] or "").strip(), country="IN", source="apmc",
                 licence_number=r.get("licenceNumber"), mandi=r.get("mandi"), state=r.get("state"))
        return c


class ApifyAssociationMembersConnector(_CompanyListActor):
    name = "apify_association_members"
    actor_key = "TRADE_ASSOCIATION_MEMBERS"
    default_slug = "trade-association-members-ai"

    def actor_input(self, request: dict[str, Any]) -> dict[str, Any]:
        # The associations it reads are the spice trade's: nothing to ask for another product.
        spices = any(_hs(h).startswith("09") for h in request.get("hs_codes") or [])
        return {"sourceMode": "live", "countries": (request.get("countries") or []) if spices else []}

    def company(self, r: dict[str, Any]) -> dict[str, Any]:
        c = super().company(r)
        c.update(source=f"association:{r.get('association') or 'association'}", flags=["association_member"])
        return c


class ApifyImporterListsConnector(_CompanyListActor):
    name = "apify_importer_lists"
    actor_key = "IMPORTER_LIST_EXTRACTOR"
    default_slug = "importer-list-extractor-ai"

    def actor_input(self, request: dict[str, Any]) -> dict[str, Any]:
        return {"sourceMode": "live", "queries": request.get("queries") or [], "urls": request.get("urls") or []}

    def company(self, r: dict[str, Any]) -> dict[str, Any]:
        c = super().company(r)
        c.update(source="article", mentions=_safe_int(r.get("mentions")) or 1)
        return c


class ApifyBusinessDirectoryConnector(_CompanyListActor):
    name = "apify_business_directories"
    actor_key = "B2B_DIRECTORY_COMPANIES"
    default_slug = "b2b-directory-companies-ai"

    def company(self, r: dict[str, Any]) -> dict[str, Any]:
        c = super().company(r)
        c.update(source=f"directory:{r.get('directory') or 'directory'}", activity=r.get("activity"),
                 registration_number=r.get("registrationNumber"))
        return c


class ApifyLocalBusinessConnector(_CompanyListActor):
    name = "apify_local_business"
    actor_key = "LOCAL_BUSINESS_LEADS"
    default_slug = "local-business-leads-ai"

    def actor_input(self, request: dict[str, Any]) -> dict[str, Any]:
        return {"sourceMode": "live", "queries": request.get("queries") or [], "maxPerQuery": 10}

    def company(self, r: dict[str, Any]) -> dict[str, Any]:
        c = super().company(r)
        c.update(source="places", address=r.get("address"), rating=_safe_float(r.get("rating")))
        return c


class ApifyImportRecordsConnector(_PendingActor):
    """``import-records-analyzer-ai``: US customs records staff upload → real importers and whom they buy from.

    quote(request): ``table`` (CSV / TSV text) or ``file`` (xlsx / xls / zip bytes) with ``extension``;
    ``hs_codes`` / ``products`` keep the bills that match either; ``company`` + ``company_role``
    (``supplier`` | ``importer``) for a page that lists one company's shipments and names it only in its title.
    A file is put into PortLess's own Apify store for the run and deleted again. ``problem`` in the answer is
    the reason, in plain words, why nothing could be read.
    """

    name = "apify_import_records"
    actor_key = "IMPORT_RECORDS_ANALYZER"
    default_slug = "import-records-analyzer-ai"
    empty_key = "companies"
    row_cap = 500
    STORE = "portless-customs-records"

    async def quote(self, request: dict[str, Any]) -> dict[str, Any]:
        if not self.configured:
            return self._empty()
        if not (request.get("table") or request.get("file")):
            return self._nothing_asked()
        role = request.get("company_role") if request.get("company") else None
        actor_input = {"sourceMode": "files", "enableAi": False, "minScore": 0, "excludeForwarders": True,
                       "historyDatasetName": "", "view": "exporter_clients" if role == "supplier" else "importers",
                       "products": request.get("products") or [], "hsCodes": request.get("hs_codes") or [],
                       **({"fileCompany": request["company"], "fileCompanyRole": role} if role else {})}
        async with self._stored(request.get("file"), request.get("extension") or ".xlsx") as where:
            rows = await self._rows({**actor_input, **(where or {"pastedTable": request.get("table")})}, self.row_cap) or []
        out = [c for c in (self.company(r) for r in rows) if c["name"]]
        result = {"companies": out, "total": len(out), "actor": self.actor_ref,
                  "period": next(({"from": r.get("periodFrom"), "to": r.get("periodTo")} for r in rows if r.get("periodTo")), None)}
        if not rows:
            run = self.last_run or {}
            if run.get("status") == "BUDGET_REFUSED":
                result["problem"] = "Today's Apify budget is used up. Try again tomorrow."
            elif (await self.run_output() or {}).get("ok") is False:
                result["problem"] = f"The file could not be read: {str(run.get('statusMessage') or 'unknown layout')[:300]}"
        return result

    @asynccontextmanager
    async def _stored(self, content: bytes | None, extension: str) -> AsyncIterator[dict[str, Any] | None]:
        if not content:
            yield None
            return
        key = f"{hashlib.sha256(content).hexdigest()[:32]}-{extension.lstrip('.')}"
        mime = {".xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                ".xls": "application/vnd.ms-excel", ".zip": "application/zip"}[extension]
        auth = {"Authorization": f"Bearer {self._token}"}
        async with httpx.AsyncClient(timeout=60) as client:
            made = await client.post(f"{self._base_url}/key-value-stores", params={"name": self.STORE}, headers=auth)
            store = ((made.json().get("data") or {}).get("id")) if made.status_code in range(200, 300) else None
            if not store:
                raise ApifyError(f"Apify store not available: HTTP {made.status_code}")
            url = f"{self._base_url}/key-value-stores/{store}/records/{key}"
            put = await client.put(url, content=content, headers={**auth, "Content-Type": mime})
            if put.status_code not in range(200, 300):
                raise ApifyError(f"Apify did not take the file: HTTP {put.status_code}")
            try:
                yield {"keyValueStoreId": store, "recordKeys": [key]}
            finally:
                try:
                    await client.delete(url, headers=auth)
                except httpx.HTTPError as exc:
                    logger.warning("Apify: uploaded customs file %s not deleted: %s", key, exc)

    @staticmethod
    def company(r: dict[str, Any]) -> dict[str, Any]:
        pair = r.get("rowType") == "exporter_client"
        sellers = ([{"name": r.get("exporterName"), "country": r.get("exporterCountry"), "shipments": r.get("shipments")},
                    *(r.get("clientOtherSuppliers") or [])] if pair else r.get("topShippers") or [])
        freq = _safe_float(r.get("frequencyDays"))
        forwarder = r.get("clientIsForwarder") if pair else r.get("isForwarder")
        return {"name": str(_first(r.get("clientName") if pair else r.get("consigneeName")) or "").strip(), "role": "buyer",
                "country": iso2(r.get("clientCountry") if pair else r.get("consigneeCountry")) or "US",
                "address": r.get("clientAddress") if pair else r.get("consigneeAddress"),
                "website": r.get("website"), "source": "customs_records",
                "shipments_12m": _safe_int(r.get("shipments") if pair else r.get("shipments12m")),
                "annual_volume_mt": _safe_float(r.get("totalMt") if pair else r.get("totalMt12m")),
                "typical_shipment_mt": _safe_float(r.get("typicalShipmentMt")),
                "frequency_days": round(freq) if freq else None, "last_import_date": r.get("lastShipmentDate"),
                "current_suppliers": [{"name": s["name"], "country": s.get("country"), "shipments": _safe_int(s.get("shipments"))}
                                      for s in sellers if isinstance(s, dict) and s.get("name")][:10],
                "flags": ["forwarder"] if forwarder else []}


class ApifyIndiaExportStatsConnector(_PendingActor):
    name = "apify_india_export_stats"
    actor_key = "INDIA_EXPORT_STATS"
    default_slug = "india-export-stats-ai"
    empty_key = "rows"
    row_cap = 1000
    run_timeout = 600.0

    async def quote(self, request: dict[str, Any]) -> dict[str, Any]:
        if self.configured and not (request.get("hs_codes") and request.get("countries")):
            return self._nothing_asked()
        rows = await self._rows({"sourceMode": "live", "hsCodes": request.get("hs_codes") or [],
                                 "countries": request.get("countries") or [], "frequency": "monthly"},
                                max_items=int(request.get("max_items") or 1000))
        if rows is None:
            return self._empty()
        out = [self.row(r) for r in rows]
        return {"rows": out, "total": len(out), "actor": self.actor_ref}

    @staticmethod
    def row(r: dict[str, Any]) -> dict[str, Any]:
        qty = _safe_float(r.get("quantityMt"))
        value = _safe_float(r.get("valueUsd"))
        uv = _safe_float(r.get("unitValueUsdPerMt")) or (round(value / qty, 2) if value and qty else None)
        return {"hs_code": _hs(r.get("hsCode")), "country": iso2(r.get("country")), "period": str(r.get("period") or ""),
                "value_usd": value, "quantity_mt": qty, "unit_value_usd_per_mt": uv, "provisional": bool(r.get("provisional")),
                "flags": list(r.get("flags") or [])}


DIRECTORY_CONNECTORS: tuple[type[_CompanyListActor], ...] = (
    ApifyTradeFairConnector, ApifyExporterRegistriesConnector, ApifyIndiaB2BConnector, ApifyApmcTradersConnector,
    ApifyAssociationMembersConnector, ApifyImporterListsConnector, ApifyBusinessDirectoryConnector,
    ApifyLocalBusinessConnector,
)
PENDING_CONNECTORS = PENDING_CONNECTORS + DIRECTORY_CONNECTORS + (ApifyImportRecordsConnector, ApifyIndiaExportStatsConnector)


class ApifyCountryRiskConnector(_PendingActor):
    """A.32 ``country-risk-feed-ai``: ECGC rating, escrow providers' countries, attestation rules."""

    name = "apify_country_risk"
    actor_key = "COUNTRY_RISK_FEED"
    default_slug = "country-risk-feed-ai"
    empty_key = "countries"
    row_cap = 300

    async def quote(self, request: dict[str, Any]) -> dict[str, Any]:
        rows = await self._rows({"sourceMode": "live", "countries": request.get("countries") or ["ALL"]}, max_items=300)
        if rows is None:
            return self._empty()
        out = [self.country(r) for r in rows]
        return {"countries": [c for c in out if c["country"]], "total": len(out), "actor": self.actor_ref}

    @staticmethod
    def country(r: dict[str, Any]) -> dict[str, Any]:
        att = r.get("attestation") if isinstance(r.get("attestation"), dict) else {}
        rating = str(_first(r.get("stRating"), r.get("ecgcRating")) or "").strip().upper() or None
        return {"country": iso2(r.get("country") or r.get("iso2")), "ecgc_rating": rating,
                "ecgc_rating_date": r.get("ecgcRatingDate"), "escrow_providers": [str(x) for x in r.get("escrowProviders") or []],
                "attestation_documents": [str(x) for x in att.get("documents") or []] if att.get("required") else [],
                "fetched_at": r.get("fetchedAt")}


# ── Radar profit inputs: incentives, US import duty, freight index ──────────

class ApifyExportIncentivesConnector(_PendingActor):
    """``export-incentives-ai``: RoDTEP (DGFT Appendix 4R) and duty drawback (CBIC) per ITC-HS code."""

    name = "apify_export_incentives"
    actor_key = "EXPORT_INCENTIVES"
    default_slug = "export-incentives-ai"
    empty_key = "incentives"
    row_cap = 200

    async def quote(self, request: dict[str, Any]) -> dict[str, Any]:
        codes = _hs_list(request.get("hs_codes"))
        if not codes:
            return self._nothing_asked() if self.configured else self._empty()
        rows = await self._rows({"sourceMode": "live", "hsCodes": codes}, max_items=200)
        if rows is None:
            return self._empty()
        out = [self.incentive(r) for r in rows]
        return {"incentives": out, "total": len(out), "actor": self.actor_ref}

    @staticmethod
    def incentive(r: dict[str, Any]) -> dict[str, Any]:
        rate = _safe_float(r.get("ratePct"))
        low = _safe_float(r.get("ratePctMin"))
        return {"hs_code": _hs(r.get("hsCode")), "scheme": str(r.get("scheme") or "").lower(),
                # Several 8-digit lines with different rates: the lowest is the one that is safe to count.
                "rate_pct": rate if rate is not None else low, "rate_max_pct": _first(rate, _safe_float(r.get("ratePctMax"))),
                "cap_inr_per_unit": _safe_float(r.get("capPerUnit")), "unit": str(r.get("unit") or "").lower() or None,
                "effective_to": r.get("effectiveTo"), "notification": r.get("notification"),
                "url": _first(r.get("notificationUrl"), r.get("url")), "flags": list(r.get("flags") or [])}


class ApifyUsTariffConnector(_PendingActor):
    """``import-tariff-lookup-ai``: the US duty on goods of Indian origin, MFN plus the additional duties."""

    name = "apify_us_tariff"
    actor_key = "IMPORT_TARIFF_LOOKUP"
    default_slug = "import-tariff-lookup-ai"
    empty_key = "tariffs"
    row_cap = 200

    async def quote(self, request: dict[str, Any]) -> dict[str, Any]:
        codes = _hs_list(request.get("hs_codes"))
        if not codes:
            return self._nothing_asked() if self.configured else self._empty()
        rows = await self._rows({"sourceMode": "live", "hsCodes": codes, "origins": ["IN"]}, max_items=200)
        if rows is None:
            return self._empty()
        out = [self.tariff(r) for r in rows]
        return {"tariffs": out, "total": len(out), "actor": self.actor_ref}

    @staticmethod
    def tariff(r: dict[str, Any]) -> dict[str, Any]:
        text = str(r.get("mfnRate") or "")
        specific = re.fullmatch(r"\s*([\d.]+)\s*¢\s*/\s*kg\s*", text)
        extra = [{"programme": d.get("programme"), "heading": d.get("heading"), "rate_pct": _safe_float(d.get("ratePct")),
                  "effective_from": d.get("effectiveFrom")}
                 for d in r.get("additionalDuties") or [] if isinstance(d, dict)]
        return {"hs_code": _hs(r.get("hsCode")), "description": str(r.get("description") or "").split(" › ")[-1],
                "mfn_pct": _safe_float(r.get("mfnRatePct")), "mfn_text": text or None,
                # A specific rate ("5¢/kg") in USD per MT: 1 ¢/kg = 10 USD/MT.
                "mfn_usd_per_mt": round(float(specific.group(1)) * 10.0, 2) if specific else None,
                "additional": extra, "total_pct": _first(_safe_float(r.get("totalAdValoremMax")),
                                                         _safe_float(r.get("totalAdValoremEstimate"))),
                "url": _first(r.get("url"), r.get("sourceUrl")), "flags": list(r.get("flags") or [])}


class ApifyFreightIndexConnector(_PendingActor):
    """``freight-rate-index-ai``: the KCCI weekly container index per region (USD per 40' box out of Busan).

    No public index covers the lanes out of India, so PortLess uses it as a benchmark for how high the
    market is, never as the freight of a deal."""

    name = "apify_freight_index"
    actor_key = "FREIGHT_RATE_INDEX"
    default_slug = "freight-rate-index-ai"
    empty_key = "lanes"
    row_cap = 200

    async def quote(self, request: dict[str, Any]) -> dict[str, Any]:
        rows = await self._rows({"sourceMode": "live", "indices": ["kcci"], "weeks": 2, "onlyNewWeeks": False}, max_items=200)
        if rows is None:
            return self._empty()
        latest: dict[str, dict[str, Any]] = {}
        for lane in (self.lane(r) for r in rows):
            if lane["usd_per_feu"] and (lane["lane"] not in latest or (lane["week"] or "") > (latest[lane["lane"]]["week"] or "")):
                latest[lane["lane"]] = lane
        return {"lanes": list(latest.values()), "total": len(latest), "actor": self.actor_ref}

    @staticmethod
    def lane(r: dict[str, Any]) -> dict[str, Any]:
        return {"lane": str(r.get("lane") or ""), "origin": r.get("origin"), "usd_per_feu": _safe_float(r.get("usdPerFeu")),
                "change_4w_pct": _safe_float(r.get("change4wPct")), "week": _first(r.get("weekOf"), r.get("publishedDate")),
                "url": _first(r.get("url"), r.get("sourceUrl"))}


PENDING_CONNECTORS = PENDING_CONNECTORS + (
    ApifyCountryRiskConnector, ApifyExportIncentivesConnector, ApifyUsTariffConnector, ApifyFreightIndexConnector,
)


__all__ = [c.__name__ for c in PENDING_CONNECTORS] + ["PENDING_CONNECTORS", "_safe_int"]
