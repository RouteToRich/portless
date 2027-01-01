"""Trade compliance — what may be traded, with whom, and what actually ships.

PortLess is the exporter of record (its IEC / GSTIN on the shipping bill) even
though it never touches the cargo, so it carries the legal risk of whatever is
in the container. Counterparty sanctions screening (``enrichment``) answers
"who"; this module answers the rest, in two checks:

**1. Trade check** (``check_trade``) — at ``deal.created`` and again right
before the Proforma Invoice:

- ``hs_policy``     India's export policy for the HS code (ITC-HS Schedule 2 +
                    the SCOMET dual-use list): prohibited / SCOMET → block,
                    restricted / state-trading / possible dual-use → review,
                    never verified → review once (APPROVE records it Free).
- ``destination``   embargoed destination → block, high-risk → review.
- ``screening``     a party whose sanctions screening never ran is not
                    "clear" (review, ``COMPLIANCE_UNCHECKED_SCREENING``).
- ``supplier``      DGFT denied-entity list → block; company younger than
                    ``COMPLIANCE_MIN_COMPANY_AGE_YEARS`` → review.
- ``related``       buyer and supplier share a company domain / phone /
                    address / name → review (round-tripping).
- ``price``         agreed buyer price or supplier price far from the market
                    (price book, this deal's own prices excluded), or a buyer /
                    supplier spread above ``COMPLIANCE_MAX_SPREAD_RATIO`` →
                    review (over / under-invoicing).

**2. Shipment check** (``check_shipment``) — after QC passes: the inspector
supervises the container stuffing and seals it; container + seal numbers,
loaded quantity and the declared HS code are compared with the PI / PO. Only
then are the QC-stage tranche and the freight booking gated. A bill-of-lading
seal number reported later (``check_seal``) must match the loading seal.

Plus ``check_payer`` at escrow funding — the money must come from the buyer.

Findings hold the deal through ``hold_flags``: every money / commitment gate
of a deal with an open hold is created at L0 with the flags (``_create_gate``
in continuations), whatever the autonomy policy says. A block never reaches a
gate — it raises ``deal.exception``.

The HS and country lists below are a SEED, not the law: DGFT notifications
change (rice, wheat, sugar, onions move in and out of restriction), so every
HS code needs an operator's one-time confirmation against the current ITC-HS
Schedule 2 and SCOMET list (``PUT /deals/compliance/hs-policy/{hs}``).

Storage: Mongo ``compliance_checks`` / ``compliance_hs_policy`` when
``MONGO_URI`` is set, else in memory.
"""
from __future__ import annotations

import logging
import os
import re
from datetime import datetime, timedelta, timezone
from typing import Any, Literal

from pydantic import BaseModel, Field

from shared.record_merge import Remembering, load, merged, remember, save_document

logger = logging.getLogger(__name__)

Severity = Literal["block", "review", "info"]

_CHECKS = "compliance_checks"
_HS_POLICY = "compliance_hs_policy"


# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------

def _flag(name: str, default: bool) -> bool:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    return raw.strip().lower() not in ("0", "false", "no", "off")


def _float(name: str, default: float) -> float:
    try:
        return float(os.getenv(name) or default)
    except ValueError:
        return default


def enabled() -> bool:
    """Trade check on (default). Off only for dev/test — readiness fails it in production."""
    return _flag("COMPLIANCE_ENABLED", True)


def loading_check_required() -> bool:
    """Supervised loading + seal before freight / the QC tranche (default on)."""
    return _flag("COMPLIANCE_LOADING_CHECK_REQUIRED", True)


def _codes(name: str, default: set[str]) -> set[str]:
    raw = os.getenv(name)
    if raw is None:
        return set(default)
    return {c.strip().upper() for c in raw.split(",") if c.strip()}


# ---------------------------------------------------------------------------
# Seed lists (see module docstring — confirm against DGFT before trading)
# ---------------------------------------------------------------------------

# HS prefix → (status, note). Longest prefix wins.
HS_POLICY_SEED: dict[str, tuple[str, str]] = {
    # Prohibited for export
    "0106": ("prohibited", "live wild animals — Wildlife (Protection) Act / CITES"),
    "0507": ("prohibited", "ivory, tortoise-shell, horns — Wildlife Act / CITES"),
    "4403": ("prohibited", "wood in the rough / logs — export prohibited"),
    # SCOMET / munitions list — needs a SCOMET authorisation per shipment
    "2844": ("scomet", "radioactive elements and isotopes — SCOMET Category 0"),
    "2845": ("scomet", "isotopes / heavy water — SCOMET Category 0"),
    "3601": ("scomet", "propellent powders — munitions list"),
    "3602": ("scomet", "prepared explosives — munitions list"),
    "3603": ("scomet", "detonators / fuses — munitions list"),
    "8401": ("scomet", "nuclear reactors and parts — SCOMET Category 0"),
    "8710": ("scomet", "tanks and armoured fighting vehicles — munitions list"),
    "8806": ("scomet", "unmanned aircraft — SCOMET Category 5B / munitions list"),
    "93": ("scomet", "arms and ammunition — munitions list"),
    # Possible dual use — depends on the exact item / grade
    "2812": ("dual_use", "halides of non-metals — possible CWC / SCOMET precursor"),
    "2920": ("dual_use", "esters of inorganic acids — possible CWC precursor"),
    "2921": ("dual_use", "amine-function compounds — possible CWC precursor"),
    "2930": ("dual_use", "organo-sulphur compounds — possible CWC precursor"),
    "8456": ("dual_use", "laser / plasma machine tools — possible SCOMET Category 3"),
    "8526": ("dual_use", "radar / radio navigation — possible SCOMET item"),
    "9013": ("dual_use", "lasers — possible SCOMET item"),
    # Narcotic / psychotropic — NDPS export authorisation
    "121130": ("restricted", "coca leaf — NDPS Act"),
    "130211": ("restricted", "opium — NDPS Act"),
    "2939": ("restricted", "alkaloids — NDPS / precursor licensing"),
    # Commodities frequently under export restriction — check the current notification
    "0201": ("restricted", "bovine meat — beef prohibited, buffalo meat needs APEDA"),
    "0202": ("restricted", "frozen bovine meat — beef prohibited, buffalo meat needs APEDA"),
    "0703": ("restricted", "onions — export restrictions / MEP notified from time to time"),
    "07031010": ("restricted", "fresh onions — export bans and minimum export prices notified from time to time"),
    "0712": ("unverified", "dried vegetables (incl. dehydrated onion) — usually free; confirm the current notification"),
    "10063020": ("restricted", "basmati rice — free, but an APEDA RCAC contract registration is needed; MEP notified at times"),
    "10063090": ("restricted", "non-basmati rice — export prohibitions / duty / MEP notified from time to time"),
    "1001": ("restricted", "wheat — export restricted by DGFT notification"),
    "1006": ("restricted", "rice — non-basmati export restrictions / duty notified from time to time"),
    "1101": ("restricted", "wheat flour — export restricted by DGFT notification"),
    "1701": ("restricted", "sugar — export restricted / quota notified from time to time"),
    "2601": ("state_trading", "iron ore — high-grade ore canalised through state trading"),
    "7102": ("restricted", "diamonds — Kimberley Process certificate required"),
}

_STATUS_SEVERITY: dict[str, Severity] = {
    "prohibited": "block", "scomet": "block",
    "restricted": "review", "state_trading": "review", "dual_use": "review",
    "unverified": "review", "free": "info", "licensed": "info",
}

BLOCKED_COUNTRIES_DEFAULT = {"KP", "IR", "SY", "CU"}
"""Comprehensive UN / US / EU embargoes."""
REVIEW_COUNTRIES_DEFAULT = {
    "RU", "BY", "MM", "VE", "AF", "SD", "SS", "YE", "LY", "SO", "CF", "CD", "IQ",
    "LB", "ML", "NI", "HT", "ZW", "PK",
}
"""Sectoral sanctions, FATF high-risk / increased monitoring, India-specific
trade restrictions (PK). Trade is possible but needs a human look."""

_COUNTRY_NAMES = {
    "NORTH KOREA": "KP", "IRAN": "IR", "SYRIA": "SY", "CUBA": "CU", "RUSSIA": "RU",
    "BELARUS": "BY", "MYANMAR": "MM", "VENEZUELA": "VE", "AFGHANISTAN": "AF",
    "PAKISTAN": "PK", "SUDAN": "SD", "YEMEN": "YE", "LIBYA": "LY",
}


# ---------------------------------------------------------------------------
# Records
# ---------------------------------------------------------------------------

class Finding(BaseModel):
    code: str
    severity: Severity
    message: str
    data: dict[str, Any] = Field(default_factory=dict)


class CheckResult(BaseModel):
    stage: str
    status: Literal["clear", "review", "block"]
    findings: list[Finding] = Field(default_factory=list)
    checked_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))

    @property
    def blocks(self) -> list[Finding]:
        return [f for f in self.findings if f.severity == "block"]

    @property
    def reviews(self) -> list[Finding]:
        return [f for f in self.findings if f.severity == "review"]

    def summary(self) -> str:
        parts = [f"{f.code}: {f.message}" for f in self.findings if f.severity != "info"]
        return "; ".join(parts) or "no findings"


class LoadingRecord(BaseModel):
    """What the inspector saw going into the container (stuffing supervision)."""
    container_numbers: list[str] = Field(default_factory=list)
    seal_numbers: list[str] = Field(default_factory=list)
    loaded_quantity_mt: float | None = None
    lines: list[dict[str, Any]] = Field(default_factory=list)
    """Several products in one order: ``line_no`` and ``loaded_mt`` of each."""
    hs_code: str | None = None
    goods_description: str | None = None
    inspector_ref: str | None = None
    photos: list[str] = Field(default_factory=list)
    container_surveys: list[dict[str, Any]] = Field(default_factory=list)
    """Empty-container survey per box before stuffing: ``container``, ``status`` (passed /
    rejected), ``defects``, ``photos``, ``surveyor``, ``reefer_pti`` (reefer pre-trip inspection)."""
    source: str = "operator"
    recorded_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))


SURVEY_CHECKS = ("CSC safety-approval plate valid", "no holes or light inside with the doors shut", "dry floor and walls",
                 "clean, odour-free, no residue of the previous cargo, no loose nails", "doors, gaskets and locking bars intact",
                 "liner / kraft paper / desiccant where the packing spec asks", "reefer: pre-trip inspection and set temperature")


def container_survey_required() -> bool:
    """CONTAINER_SURVEY_REQUIRED (default on; pinned off in the suite / automation): every stuffed box
    needs a passed empty-container survey before the QC tranche and the freight booking."""
    return os.getenv("CONTAINER_SURVEY_REQUIRED", "true").strip().lower() not in ("0", "false", "no", "off")


def survey_problems(loading: "LoadingRecord | None") -> list[str]:
    """Pure: each stuffed container without a passed survey (``<box>: missing`` / ``<box>: rejected``)."""
    if loading is None:
        return []
    by_box = {str(s.get("container") or "").strip().upper(): s for s in loading.container_surveys or []}
    out = []
    for box in loading.container_numbers:
        s = by_box.get(box)
        if s is None:
            out.append(f"{box}: missing")
        elif str(s.get("status") or "").lower() != "passed":
            out.append(f"{box}: {s.get('status') or 'not passed'}")
    return out


class HoldClearance(BaseModel):
    code: str
    cleared_by: str
    reason: str
    evidence_ref: str | None = None
    seal_numbers: list[str] = Field(default_factory=list)
    cleared_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))


class ComplianceRecord(Remembering):
    WHOLE = frozenset(["trade", "shipment", "payer", "loading"])
    deal_id: str
    trade: CheckResult | None = None
    shipment: CheckResult | None = None
    payer: CheckResult | None = None
    loading: LoadingRecord | None = None
    bl_seal_numbers: list[str] = Field(default_factory=list)
    holds: list[str] = Field(default_factory=list)
    """Open flags that force every money / commitment gate of the deal to L0."""
    cleared_holds: list[str] = Field(default_factory=list)
    """Flags an operator explicitly accepted (the gate's APPROVE)."""
    accepted_seal_numbers: list[str] = Field(default_factory=list)
    """Carrier-reported seals an operator confirmed as a false alarm."""
    hold_clearances: list[HoldClearance] = Field(default_factory=list)
    """Audit trail of block-level holds an operator cleared as false alarms."""
    updated_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))


class HsPolicyEntry(BaseModel):
    hs_code: str
    status: Literal["free", "licensed", "restricted", "prohibited", "scomet", "state_trading", "dual_use"]
    note: str | None = None
    licence_ref: str | None = None
    confirmed_by: str | None = None
    confirmed_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))
    needs_reconfirm: bool = False
    """Set by the regulatory watch when a DGFT / CBIC notice names this code."""
    change_note: str | None = None


# ---------------------------------------------------------------------------
# Storage
# ---------------------------------------------------------------------------

_mem_checks: dict[str, ComplianceRecord] = {}
_mem_policy: dict[str, HsPolicyEntry] = {}


def reset_for_tests() -> None:
    _mem_checks.clear()
    _mem_policy.clear()


def _collection(name: str):
    try:
        from shared.config import settings
        if not settings.mongo_uri:
            return None
        from shared.mongo import get_client
        client: Any = get_client(settings.mongo_uri)
        return client[settings.mongo_db_name][name]
    except Exception as exc:  # noqa: BLE001
        logger.warning("Compliance: Mongo unavailable (%s) — in-memory only", exc)
        return None


async def get_record(deal_id: str, *, strict: bool = False) -> ComplianceRecord:
    """The deal's compliance record. ``strict`` raises when the store cannot be
    read instead of falling back to this process's memory."""
    col = _collection(_CHECKS)
    if col is not None:
        try:
            doc = await col.find_one({"deal_id": deal_id}, {"_id": 0})
            if doc:
                return load(ComplianceRecord, doc)
        except Exception as exc:  # noqa: BLE001
            logger.warning("Compliance: read failed for %s: %s", deal_id, exc)
            if strict:
                raise
    # A copy to work on; no record yet counts as read empty, so two first checks keep both findings.
    return (_mem_checks.get(deal_id) or remember(ComplianceRecord(deal_id=deal_id))).model_copy(deep=True)


async def save_record(rec: ComplianceRecord) -> ComplianceRecord:
    rec.updated_at = datetime.now(timezone.utc)
    kept = remember(merged(rec, _mem_checks.get(rec.deal_id)).model_copy(deep=True))
    _mem_checks[rec.deal_id] = kept.model_copy(deep=True)
    col = _collection(_CHECKS)
    if col is not None:
        try:
            await save_document(col, "deal_id", rec, mode="python")
            stored = load(ComplianceRecord, await col.find_one({"deal_id": rec.deal_id}))
            _mem_checks[rec.deal_id] = stored.model_copy(deep=True)
            return stored
        except Exception as exc:  # noqa: BLE001
            logger.warning("Compliance: write failed for %s: %s", rec.deal_id, exc)
    remember(rec)
    return kept


async def get_hs_policy(hs_code: str) -> HsPolicyEntry | None:
    hs = _hs(hs_code)
    col = _collection(_HS_POLICY)
    if col is not None:
        try:
            doc = await col.find_one({"hs_code": hs}, {"_id": 0})
            if doc:
                return HsPolicyEntry(**doc)
        except Exception as exc:  # noqa: BLE001
            logger.warning("Compliance: HS policy read failed for %s: %s", hs, exc)
    return _mem_policy.get(hs)


async def set_hs_policy(entry: HsPolicyEntry) -> HsPolicyEntry:
    entry.hs_code = _hs(entry.hs_code)
    _mem_policy[entry.hs_code] = entry
    col = _collection(_HS_POLICY)
    if col is not None:
        try:
            await col.replace_one({"hs_code": entry.hs_code}, entry.model_dump(mode="python"), upsert=True)
        except Exception as exc:  # noqa: BLE001
            logger.warning("Compliance: HS policy write failed for %s: %s", entry.hs_code, exc)
    logger.info("Compliance: HS %s confirmed as %s by %s", entry.hs_code, entry.status, entry.confirmed_by)
    return entry


async def list_hs_policy() -> list[HsPolicyEntry]:
    col = _collection(_HS_POLICY)
    if col is not None:
        try:
            return [HsPolicyEntry(**d) async for d in col.find({}, {"_id": 0})]
        except Exception as exc:  # noqa: BLE001
            logger.warning("Compliance: HS policy list failed: %s", exc)
    return list(_mem_policy.values())


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _hs(code: Any) -> str:
    return re.sub(r"\D", "", str(code or ""))


def _country(value: Any) -> str:
    v = str(value or "").strip().upper()
    if len(v) == 2:
        return v
    return _COUNTRY_NAMES.get(v, v)


def _role(p) -> str:
    r = getattr(p, "role", "")
    return str(getattr(r, "value", r) or "").lower()


def _party(deal, role: str):
    return next((p for p in (getattr(deal, "parties", None) or []) if _role(p) == role), None)


def _status(findings: list[Finding]) -> Literal["clear", "review", "block"]:
    if any(f.severity == "block" for f in findings):
        return "block"
    if any(f.severity == "review" for f in findings):
        return "review"
    return "clear"


def _digits(s: Any) -> str:
    return re.sub(r"\D", "", str(s or ""))


_NAME_NOISE = {
    "pvt", "private", "ltd", "limited", "llc", "inc", "gmbh", "co", "company", "corp",
    "corporation", "the", "and", "group", "international", "intl", "trading", "traders",
    "exports", "export", "imports", "import", "industries", "india", "sa", "srl", "bv", "ag",
}


def _name_core(name: Any) -> set[str]:
    words = re.findall(r"[a-z0-9]+", str(name or "").lower())
    return {w for w in words if len(w) > 2 and w not in _NAME_NOISE}


# ---------------------------------------------------------------------------
# Individual checks
# ---------------------------------------------------------------------------

def hs_policy_max_age_days() -> int:
    """HS_POLICY_MAX_AGE_DAYS (30): a confirmation older than this counts as unverified — DGFT bans
    or restricts goods at short notice (onion, non-basmati rice, wheat, sugar)."""
    try:
        return max(1, int(os.getenv("HS_POLICY_MAX_AGE_DAYS", "30")))
    except ValueError:
        return 30


def _stale(entry: HsPolicyEntry, now: datetime | None = None) -> bool:
    at = entry.confirmed_at if entry.confirmed_at.tzinfo else entry.confirmed_at.replace(tzinfo=timezone.utc)
    return (now or datetime.now(timezone.utc)) - at > timedelta(days=hs_policy_max_age_days())


async def hs_policy_due() -> list[dict[str, Any]]:
    """Confirmed codes due for re-confirmation (stale or named by a new notice): digest and radar."""
    rows: list[HsPolicyEntry] = list(_mem_policy.values())
    col = _collection(_HS_POLICY)
    if col is not None:
        try:
            rows = [HsPolicyEntry(**d) async for d in col.find({}, {"_id": 0})]
        except Exception as exc:  # noqa: BLE001
            logger.warning("Compliance: HS policy list unreadable: %s", exc)
    return [{"hs_code": e.hs_code, "status": e.status, "confirmed_at": e.confirmed_at.isoformat(),
             "reason": "named by a new notice" if e.needs_reconfirm else "older than the re-confirmation period"}
            for e in rows if e.needs_reconfirm or _stale(e)]


async def mark_reconfirm(hs_code: str, note: str) -> bool:
    """The regulatory watch saw a notice naming this code: its confirmation must be renewed."""
    hs = _hs(hs_code)
    entry = None
    for code in dict.fromkeys((hs, hs[:6], hs[:4])):  # an 8-digit notice re-opens the 6-digit confirmation
        entry = await get_hs_policy(code) if len(code) >= 4 else None
        if entry is not None:
            break
    if entry is None:
        return False
    entry = entry.model_copy(update={"needs_reconfirm": True, "change_note": note[:300]})
    _mem_policy[entry.hs_code] = entry
    col = _collection(_HS_POLICY)
    if col is not None:
        try:
            await col.replace_one({"hs_code": entry.hs_code}, entry.model_dump(mode="python"), upsert=True)
        except Exception as exc:  # noqa: BLE001
            logger.warning("Compliance: re-confirm flag not stored for %s: %s", hs_code, exc)
    return True


async def hs_policy_status(hs_code: str) -> tuple[str, str]:
    """(status, note) — operator confirmation first, then the seed, else ``unverified``."""
    hs = _hs(hs_code)
    confirmed = await get_hs_policy(hs)
    if confirmed is None:
        # An operator confirmation of a 4/6-digit parent covers the longer code.
        for n in (6, 4):
            if len(hs) > n:
                confirmed = await get_hs_policy(hs[:n])
                if confirmed:
                    break
    if confirmed is not None:
        if confirmed.needs_reconfirm:
            return "unverified", (f"a new DGFT / CBIC notice names this code — re-confirm the export policy"
                                  + (f" ({confirmed.change_note})" if confirmed.change_note else ""))
        if _stale(confirmed):
            return "unverified", (f"confirmed {confirmed.status} on {confirmed.confirmed_at:%Y-%m-%d}, more than "
                                  f"{hs_policy_max_age_days()} days ago — re-confirm against the current DGFT schedule")
        return confirmed.status, (confirmed.note or f"confirmed by {confirmed.confirmed_by or 'operator'}")
    for n in range(len(hs), 1, -1):
        hit = HS_POLICY_SEED.get(hs[:n])
        if hit:
            return hit
    return "unverified", "export policy for this HS code not confirmed against ITC-HS Schedule 2 / SCOMET"


def exact_product(hs_code: str) -> tuple[str, str | None]:
    """The exact code to check (todo 15.3 "export policy per exact product"): the catalogue
    line's single 8-digit ITC-HS code when it has one, else the code given; and the line's form
    (fresh / dried / processed), which changes the policy for many agri goods."""
    try:
        from shared import catalogue
        line = catalogue.line_for(hs_code)
        if line is not None:
            codes = [c for c in (line.hs8_codes or []) if c[:6] == _hs(hs_code)[:6]]
            return (codes[0] if len(codes) == 1 else _hs(hs_code)), (line.form or None)
    except Exception:  # noqa: BLE001
        pass
    return _hs(hs_code), None


async def check_hs(hs_code: str) -> Finding:
    exact, form = exact_product(hs_code)
    status, note = await hs_policy_status(exact)
    label = f"HS {exact}" + (f" ({form})" if form else "")
    return Finding(code=f"hs_{status}", severity=_STATUS_SEVERITY.get(status, "review"),
                   message=f"{label}: {note}", data={"hs_code": exact, "status": status, "form": form})


def check_destination(country: Any) -> Finding | None:
    cc = _country(country)
    if not cc:
        return Finding(code="destination_unknown", severity="review", message="destination country unknown")
    if cc in _codes("COMPLIANCE_BLOCKED_COUNTRIES", BLOCKED_COUNTRIES_DEFAULT):
        return Finding(code="destination_embargoed", severity="block",
                       message=f"destination {cc} is under a comprehensive embargo", data={"country": cc})
    if cc in _codes("COMPLIANCE_REVIEW_COUNTRIES", REVIEW_COUNTRIES_DEFAULT):
        return Finding(code="destination_high_risk", severity="review",
                       message=f"destination {cc} is sanctioned / high-risk — check end use and payment route",
                       data={"country": cc})
    from shared import country_profiles
    tier = country_profiles.tier(cc)
    if tier == "blocked":
        return Finding(code="destination_blocked_tier", severity="block",
                       message=f"destination {cc} is a blocked market in its country profile", data={"country": cc})
    if tier == "review":
        return Finding(code="destination_review_tier", severity="review",
                       message=f"destination {cc} is a review market — a compliance officer and a money approver "
                               "decide", data={"country": cc, "money_approver_required": True})
    return None


def registrations_required() -> bool:
    """REGISTRATIONS_REQUIRED (default on; pinned off in tests / catalogue): the product's own
    registrations and a current IEC / LUT before the PI."""
    return os.getenv("REGISTRATIONS_REQUIRED", "true").strip().lower() not in ("0", "false", "no", "off")


async def check_registrations(deal) -> list[Finding]:
    """PortLess's registrations this product needs (commodity board, FSSAI) and the IEC / LUT:
    missing or lapsed → block; lapsing within the warning window → info."""
    if not registrations_required():
        return []
    from shared import registrations
    out = []
    for r in await registrations.check_for(deal.hs_code):
        if r["status"] == "missing":
            out.append(Finding(code=f"registration_missing_{r['kind']}", severity="block",
                               message=f"{r['label']} is not recorded — record it before the PI", data=r))
        elif r["status"] == "expired":
            out.append(Finding(code=f"registration_expired_{r['kind']}", severity="block",
                               message=f"{r['label']} {r.get('number')} lapsed on {r.get('expires_on')}", data=r))
        elif r["status"] == "expiring":
            out.append(Finding(code=f"registration_expiring_{r['kind']}", severity="info",
                               message=f"{r['label']} lapses in {r.get('days_left')} day(s)", data=r))
    return out


def check_buyer_permits(deal) -> list[Finding]:
    """Import permits the buyer itself must hold (catalogue ``import_requirements`` entries that
    start with ``buyer:``): the PI waits until the permit number is recorded on the deal."""
    try:
        from shared import catalogue
        needs = [r.split(":", 1)[1].strip() for r in catalogue.import_requirements_for(deal.hs_code, getattr(deal, "market", "") or "")
                 if r.lower().startswith("buyer:")]
    except Exception:  # noqa: BLE001
        needs = []
    have = {k.lower() for k in (getattr(deal, "buyer_permits", None) or {})}
    missing = [n for n in needs if n.lower() not in have]
    if not missing:
        return []
    return [Finding(code="buyer_import_permit_missing", severity="review",
                    message="the buyer must hold: " + "; ".join(missing) + " — record its number and validity before the PI",
                    data={"missing": missing})]


def check_party_countries(deal) -> list[Finding]:
    out = []
    for role in ("buyer", "supplier"):
        p = _party(deal, role)
        if p is None:
            continue
        f = check_destination(getattr(p, "country", None))
        if f and f.code != "destination_unknown":
            out.append(f.model_copy(update={
                "code": f"{role}_country_{f.code.split('_', 1)[1]}",
                "message": f"{role} {getattr(p, 'legal_name', '?')} is in {f.data.get('country')}",
            }))
    return out


def check_screening(deal) -> list[Finding]:
    mode = (os.getenv("COMPLIANCE_UNCHECKED_SCREENING") or "review").strip().lower()
    out = []
    for role in ("buyer", "supplier"):
        p = _party(deal, role)
        if p is None:
            continue
        verdict = (getattr(p, "sanctions_status", None) or "unchecked").lower()
        if verdict == "unchecked" and mode in ("review", "block"):
            out.append(Finding(code=f"{role}_screening_unchecked", severity=mode,  # type: ignore[arg-type]
                               message=f"{role} {getattr(p, 'legal_name', '?')} was never sanctions-screened"))
        elif verdict == "block":
            out.append(_sanctioned(role, p))
    return out


def _sanctioned(role: str, party: Any) -> Finding:
    reason = getattr(party, "sanctions_reason", None)
    return Finding(code=f"{role}_sanctions_block", severity="block",
                   message=f"{role} {getattr(party, 'legal_name', '?')} is on a sanctions list" + (f": {reason}" if reason else ""))


async def hold_sanctioned(deal) -> list[str]:
    """A screening of a running deal came back "block": from now on no order is placed and no money
    leaves (refunds stay open). Returns the holds added."""
    if not enabled():
        return []
    found = [f for f in check_screening(deal) if f.severity == "block" and f.code.endswith("_sanctions_block")]
    if found:
        rec = await get_record(deal.deal_id)
        rec.holds = sorted(set(rec.holds) | {f.code for f in found})
        await save_record(rec)
    return [f.code for f in found]


def check_related_parties(deal) -> Finding | None:
    from agents.negotiation_agent.email_safety import FREEMAIL, domain
    b, s = _party(deal, "buyer"), _party(deal, "supplier")
    if b is None or s is None:
        return None
    reasons = []

    def _dom(p) -> set[str]:
        out = set()
        d = domain(getattr(p, "email", None) or "")
        if d and d not in FREEMAIL:
            out.add(d)
        site = re.sub(r"^https?://", "", str(getattr(p, "website", None) or "").lower()).split("/")[0]
        site = site[4:] if site.startswith("www.") else site
        if site:
            out.add(site)
        return out

    shared_dom = _dom(b) & _dom(s)
    if shared_dom:
        reasons.append(f"same company domain {', '.join(sorted(shared_dom))}")
    pb, ps = _digits(getattr(b, "phone", None))[-9:], _digits(getattr(s, "phone", None))[-9:]
    if len(pb) >= 7 and pb == ps:
        reasons.append("same phone number")
    ab = re.sub(r"\W+", " ", str(getattr(b, "address", None) or "").lower()).strip()
    if ab and len(ab) > 10 and ab == re.sub(r"\W+", " ", str(getattr(s, "address", None) or "").lower()).strip():
        reasons.append("same address")
    nb, ns = _name_core(getattr(b, "legal_name", "")), _name_core(getattr(s, "legal_name", ""))
    if nb and ns and (nb <= ns or ns <= nb):
        reasons.append("same company name")
    if not reasons:
        return None
    return Finding(code="related_parties", severity="review",
                   message="buyer and supplier look related (" + "; ".join(reasons) + ") — possible round-tripping",
                   data={"reasons": reasons})


async def _dgft_list_findings(deal) -> list[Finding]:
    """The deal's supplier against the loaded DGFT denied list (denied_list.py): an IEC match
    blocks, a name match asks a person; no list (or a stale one) is a review — never a silent
    "not denied"."""
    supplier = next((p for p in getattr(deal, "parties", None) or []
                     if str(getattr(getattr(p, "role", ""), "value", getattr(p, "role", ""))).lower() == "supplier"), None)
    if supplier is None:
        return []
    from shared.orchestration import denied_list
    res = await denied_list.check(getattr(supplier, "legal_name", None), getattr(supplier, "iec", None))
    name = getattr(supplier, "legal_name", None) or "the supplier"
    if res.get("on_denied_list"):
        match = res.get("match") or {}
        if match.get("by") == "iec":
            return [Finding(code="supplier_dgft_denied", severity="block",
                            message=f"{name}'s IEC is on DGFT's denied-entity list ({match.get('order_ref') or 'no order ref'})")]
        return [Finding(code="supplier_dgft_name_match", severity="review",
                        message=f"{name} matches '{match.get('name')}' on DGFT's denied-entity list — confirm it is not the same firm")]
    if os.getenv("COMPLIANCE_DGFT_LIST", "review").strip().lower() == "allow":
        return []  # an operator chose to trade without the list (pinned in tests)
    if res.get("unchecked"):
        return [Finding(code="dgft_list_not_loaded", severity="review",
                        message=f"{name} is not checked at DGFT yet — look its exporter code "
                                f"{getattr(supplier, 'iec', None) or '(ask for it)'} up on dgft.gov.in (View Any IEC) and record the answer")]
    if res.get("list_stale"):
        return [Finding(code="dgft_list_stale", severity="review",
                        message=f"the DGFT denied-entity list is {res.get('list_age_days')} days old — load the current one")]
    return []


async def check_india_lists(deal) -> list[Finding]:
    """Buyer and suppliers against the Home Ministry's lists (india_lists.py): a match asks a person."""
    from shared.orchestration import india_lists, supplier_legs
    who = [(str(getattr(p.role, "value", p.role)).lower(), p.legal_name) for p in getattr(deal, "parties", None) or []]
    who += [("supplier", x.company_name) for x in supplier_legs.active_legs(deal)]
    try:
        lists = await india_lists.stored()
    except Exception as exc:  # noqa: BLE001 - reported as unread, never as clear
        logger.warning("Compliance: India's lists unreadable: %s", exc)
        lists = {}
    if not any(x.get("entries") for x in lists.values()):
        return [Finding(code="india_lists_not_read", severity="info",
                        message="India's own warning lists (Home Ministry) are not read yet — not compared")] if india_lists.enabled() else []
    out: dict[str, Finding] = {}
    for role, name in who:
        hit = india_lists.match(name, lists)
        if hit:  # the company is part of the code: accepting one match never accepts another company's
            code = f"india_list_{role}_{re.sub(r'[^a-z0-9]+', '_', name.lower()).strip('_')[:40]}"
            out[code] = Finding(code=code, severity="review", data=hit,
                                message=f"{name} looks like '{hit['entry']}' on India's list of {hit['label']} — "
                                        "confirm it is not the same before any deal")
    return list(out.values())


async def check_supplier_record(deal) -> list[Finding]:
    """DGFT denied-entity list and company age from the winning supplier's verified quote."""
    out: list[Finding] = []
    try:
        out.extend(await _dgft_list_findings(deal))
    except Exception as exc:  # noqa: BLE001 - an unreadable list is reported by its own status, never a crash
        logger.debug("Compliance: DGFT list check failed for %s: %s", deal.deal_id, exc)
    sup_id = getattr(deal, "winning_supplier_id", None)
    if not sup_id:
        return out
    try:
        from services.sourcing.service import list_quotes  # type: ignore[import]
        quotes = [q for q in await list_quotes(deal_id=deal.deal_id) if q.supplier_id == sup_id and q.verification]
    except Exception as exc:  # noqa: BLE001
        logger.debug("Compliance: supplier quotes unavailable for %s: %s", deal.deal_id, exc)
        return out
    if not quotes:
        return out
    v = quotes[-1].verification
    if getattr(v, "dgft_denied", False) and not any(f.code == "supplier_dgft_denied" for f in out):
        out.append(Finding(code="supplier_dgft_denied", severity="block",
                           message=f"supplier {sup_id} is on DGFT's denied-entity list"))
    age = float(getattr(v, "business_age_years", 0.0) or 0.0)
    min_age = _float("COMPLIANCE_MIN_COMPANY_AGE_YEARS", 1.0)
    if 0.0 < age < min_age:
        out.append(Finding(code="supplier_new_company", severity="review",
                           message=f"supplier {sup_id} incorporated {age:.1f} years ago (< {min_age:g})",
                           data={"age_years": age}))
    return out


async def check_prices(deal, *, buyer_price: float | None, supplier_price: float | None) -> list[Finding]:
    """Over / under-invoicing signals: prices far from what the market pays, or
    a spread no real trade earns."""
    out: list[Finding] = []
    max_dev = _float("COMPLIANCE_PRICE_DEVIATION_PCT", 40.0) / 100.0
    max_ratio = _float("COMPLIANCE_MAX_SPREAD_RATIO", 1.8)
    try:
        from shared import pricebook
        priors = await pricebook.public_priors(deal.hs_code, deal.market)
        sides: tuple[tuple[Literal["buyer", "supplier"], float | None], ...] = (("buyer", buyer_price), ("supplier", supplier_price))
        for side, price in sides:
            if not price or price <= 0:
                continue
            obs = [o for o in await pricebook.observations(deal.hs_code, side) if o.deal_id != deal.deal_id]
            est = pricebook.estimate_from(obs, hs_code=deal.hs_code, side=side, market=deal.market,
                                          prior=priors.get(side), prior_source=priors.get("source"))
            if not est.median or est.confidence == "none":
                continue
            dev = (price - est.median) / est.median
            if abs(dev) > max_dev:
                out.append(Finding(
                    code=f"{side}_price_off_market", severity="review",
                    message=(f"{side} price ${price:,.2f}/MT is {dev:+.0%} from the market estimate "
                             f"${est.median:,.2f}/MT ({est.confidence}) — check for over / under-invoicing"),
                    data={"price": price, "market_median": est.median, "deviation": round(dev, 4),
                          "confidence": est.confidence},
                ))
    except Exception as exc:  # noqa: BLE001
        logger.debug("Compliance: price check skipped for %s: %s", getattr(deal, "deal_id", "?"), exc)
    if buyer_price and supplier_price and supplier_price > 0 and buyer_price / supplier_price > max_ratio:
        out.append(Finding(
            code="spread_too_wide", severity="review",
            message=(f"buyer pays {buyer_price / supplier_price:.2f}× the supplier price "
                     f"(limit {max_ratio:g}×) — a spread that wide is a money-laundering signal"),
            data={"ratio": round(buyer_price / supplier_price, 3)},
        ))
    return out


async def _prices_of(deal, buyer_price: float | None, supplier_price: float | None) -> list[Finding]:
    """The price check, for each product of the order at its own price."""
    from shared.orchestration import order_lines
    lines = order_lines.lines_of(deal)
    if not lines:
        return await check_prices(deal, buyer_price=buyer_price, supplier_price=supplier_price)
    sell, buy = order_lines.priced(lines, "buyer", buyer_price), order_lines.priced(lines, "supplier", supplier_price)
    views = {p.hs_code: p for p in order_lines.views(deal)}
    out: list[Finding] = []
    for x, s, b in zip(lines, sell, buy):
        out += [f.model_copy(update={"message": f"{x.product}: {f.message}"}) for f in await check_prices(
            views.get(x.hs_code, deal), buyer_price=s["unit_price"], supplier_price=b["unit_price"])]
    return out


# ---------------------------------------------------------------------------
# Check 1 — trade
# ---------------------------------------------------------------------------

async def check_trade(
    deal, *, stage: str, buyer_price: float | None = None, supplier_price: float | None = None,
    persist: bool = True,
) -> CheckResult:
    """Product, destination, parties, prices. Accepted holds stay accepted."""
    from shared.orchestration import order_lines
    products = order_lines.views(deal)
    findings: list[Finding] = [await check_hs(p.hs_code) for p in products]
    dest = check_destination(getattr(deal, "market", None))
    if dest:
        findings.append(dest)
    findings += check_party_countries(deal)
    if stage == "deal_created":
        # A denied exporter is stopped before the first e-mail; a list nobody loaded waits for the later check.
        findings += [f for f in await _dgft_list_findings(deal) if f.severity == "block"]
    else:
        findings += check_screening(deal)
        rel = check_related_parties(deal)
        if rel:
            findings.append(rel)
        from shared.orchestration import supplier_legs
        findings += supplier_legs.compliance_findings(deal)
        findings += await check_supplier_record(deal)
        findings += await check_india_lists(deal)
        findings += await _prices_of(deal, buyer_price, supplier_price)
        for p in products:
            findings += [f for f in (*await check_registrations(p), *check_buyer_permits(p))
                         if (f.code, f.message) not in {(x.code, x.message) for x in findings}]
    rec = await get_record(deal.deal_id)
    for f in findings:  # what an operator already accepted is not asked again
        if f.severity == "review" and f.code in rec.cleared_holds:
            f.severity = "info"
            f.message += " (accepted by operator)"
    result = CheckResult(stage=stage, status=_status(findings), findings=findings)
    if persist:
        rec.trade = result
        open_codes = {f.code for f in result.findings if f.severity in ("review", "block")}
        rec.holds = sorted((set(rec.holds) - _trade_holds(rec.holds)) | open_codes)
        await save_record(rec)
    logger.info("Compliance[%s]: deal %s → %s (%s)", stage, deal.deal_id, result.status, result.summary())
    return result


def _trade_holds(holds: list[str]) -> set[str]:
    """Trade-check holds are recomputed on every trade check; others stay."""
    keep_prefixes = ("shipment_", "loading_", "seal_", "container_", "payer_")
    return {h for h in holds if not h.startswith(keep_prefixes)}


_BLOCK_CODES = frozenset({
    "loading_not_verified", "seal_mismatch", "container_mismatch", "shipment_hs_mismatch", "buyer_sanctions_block", "supplier_sanctions_block", "supplier_dgft_denied", "destination_blocked_tier",
    *(f"hs_{status}" for status, severity in _STATUS_SEVERITY.items() if severity == "block"),
})


def _is_block_code(code: str, rec: ComplianceRecord) -> bool:
    """True for a block-level finding. The checks' own stored severity also
    counts, because some are configurable (``COMPLIANCE_UNCHECKED_SCREENING``)."""
    if code in _BLOCK_CODES or code.endswith("_embargoed"):
        return True
    return any(f.code == code and f.severity == "block"
               for check in (rec.trade, rec.shipment, rec.payer) if check is not None
               for f in check.findings)


async def accept_findings(deal_id: str, codes: list[str], *, by: str | None = None, hs_code: str | None = None) -> None:
    """Operator APPROVE of a compliance gate: the review findings are accepted
    (not asked again for this deal) and a never-verified HS code is recorded Free.

    Block-level findings are never accepted here. An approval covers one gate,
    so the hold stays open and the deal's later gates keep stopping for a human.
    """
    rec = await get_record(deal_id)
    blocked = {c for c in codes if _is_block_code(c, rec)}
    if blocked:
        logger.warning("Compliance: deal %s block-level holds stay open after approval: %s",
                       deal_id, ", ".join(sorted(blocked)))
    codes = [c for c in codes if c not in blocked]
    rec.cleared_holds = sorted(set(rec.cleared_holds) | set(codes))
    rec.holds = [h for h in rec.holds if h not in codes]
    await save_record(rec)
    if hs_code and "hs_unverified" in codes:
        asked = [str(f.data.get("hs_code")) for f in (rec.trade.findings if rec.trade else [])
                 if f.code == "hs_unverified" and f.data.get("hs_code")]
        for code in (asked if len(asked) > 1 else [hs_code]):  # an order of several products asks for each
            await set_hs_policy(HsPolicyEntry(hs_code=code, status="free", confirmed_by=by or "operator",
                                              note="confirmed Free at a trade-compliance gate"))


MONEY_RELEASE_ACTIONS = frozenset({
    "RELEASE_ESCROW_TRANCHE", "RELEASE_SUPPLIER_PAYOUT", "CONFIRM_BUYER_ACCEPTANCE",
})
ORDER_ACTIONS = frozenset({"ISSUE_PO", "RESERVE_SHIP_SPACE", "BOOK_FREIGHT", "FILE_CUSTOMS", "APPROVE_TRANSPORT_DOCUMENT"})
"""Orders and papers that would commit PortLess to a trade the law stopped."""

HELD_ACTIONS = MONEY_RELEASE_ACTIONS | ORDER_ACTIONS
"""Gates that cannot be approved while a block-level hold is open."""

STORE_UNAVAILABLE_BLOCK = "compliance_store_unavailable"

_CLEARABLE_BLOCK_CODES = frozenset({"seal_mismatch"})
"""Blocks an operator may clear as a false alarm. The others clear themselves
when the facts are corrected (a new loading record, a re-run trade check)."""


async def open_blocks(deal_id: str) -> list[str]:
    """Block-level holds that stop money leaving. Fails closed: if the record
    cannot be read, the release is refused rather than assumed safe."""
    try:
        rec = await get_record(deal_id, strict=True)
    except Exception:  # noqa: BLE001
        logger.exception("Compliance: cannot read holds for %s — refusing money release", deal_id)
        return [STORE_UNAVAILABLE_BLOCK]
    return [h for h in rec.holds if _is_block_code(h, rec)]


class HoldNotOpenError(Exception):
    """The hold to clear is not open on this deal."""


class HoldNotClearableError(Exception):
    """This block-level hold cannot be cleared by an operator."""


async def clear_block(
    deal_id: str, code: str, *, by: str, reason: str, evidence_ref: str | None = None,
) -> ComplianceRecord:
    """Clear a block-level hold an operator has confirmed is a false alarm,
    keeping who, why and on what evidence in ``hold_clearances``.

    For a seal mismatch the carrier's seal numbers seen so far become accepted,
    so a repeat of the same report does not re-raise it. A new unknown seal does.
    """
    if code not in _CLEARABLE_BLOCK_CODES:
        raise HoldNotClearableError(code)
    rec = await get_record(deal_id, strict=True)
    if code not in rec.holds:
        raise HoldNotOpenError(code)
    loaded = set(rec.loading.seal_numbers) if rec.loading else set()
    newly_accepted = sorted(set(rec.bl_seal_numbers) - loaded)
    rec.accepted_seal_numbers = sorted(set(rec.accepted_seal_numbers) | set(newly_accepted))
    rec.holds = [h for h in rec.holds if h != code]
    rec.hold_clearances.append(HoldClearance(
        code=code, cleared_by=by, reason=reason, evidence_ref=evidence_ref, seal_numbers=newly_accepted,
    ))
    await save_record(rec)
    logger.warning("Compliance: deal %s hold %s cleared by %s: %s", deal_id, code, by, reason)
    from shared import audit_log
    await audit_log.record("compliance.hold_cleared", by, deal_id,
                           {"code": code, "reason": reason, "evidence_ref": evidence_ref})
    return rec


async def hold_flags(deal_id: str | None) -> list[str]:
    """Open compliance flags for the deal (empty when none / unavailable)."""
    if not deal_id:
        return []
    try:
        rec = await get_record(deal_id)
        return [f"compliance:{h}" for h in rec.holds]
    except Exception as exc:  # noqa: BLE001
        logger.warning("Compliance: hold lookup failed for %s: %s", deal_id, exc)
        return []


# ---------------------------------------------------------------------------
# Payer — the money must come from the buyer
# ---------------------------------------------------------------------------

async def check_payer(deal, payer: dict[str, Any]) -> CheckResult:
    findings: list[Finding] = []
    name = (payer.get("payer_name") or "").strip()
    country = payer.get("payer_country")
    buyer = _party(deal, "buyer")
    if not name:
        findings.append(Finding(code="payer_unknown", severity="review",
                                message="escrow provider did not report who paid — confirm the buyer paid"))
    elif buyer is not None:
        nb, np_ = _name_core(getattr(buyer, "legal_name", "")), _name_core(name)
        if not (nb and np_ and (nb & np_)):
            findings.append(Finding(code="payer_not_buyer", severity="review",
                                    message=f"escrow funded by '{name}', not the buyer "
                                            f"'{getattr(buyer, 'legal_name', '?')}' — third-party payment",
                                    data={"payer_name": name}))
    if country:
        f = check_destination(country)
        if f and f.code != "destination_unknown":
            findings.append(f.model_copy(update={"code": f"payer_country_{f.code.split('_', 1)[1]}",
                                                 "message": f"payment came from {_country(country)}"}))
        if buyer is not None and getattr(buyer, "country", None) and _country(country) != _country(buyer.country):
            findings.append(Finding(code="payer_country_mismatch", severity="review",
                                    message=f"payment from {_country(country)}, buyer is in {_country(buyer.country)}"))
    rec = await get_record(deal.deal_id)
    for f in findings:
        if f.severity == "review" and f.code in rec.cleared_holds:
            f.severity = "info"
    result = CheckResult(stage="escrow_funded", status=_status(findings), findings=findings)
    rec.payer = result
    rec.holds = sorted({h for h in rec.holds if not h.startswith("payer_")}
                       | {f.code for f in findings if f.severity in ("review", "block")})
    await save_record(rec)
    return result


# ---------------------------------------------------------------------------
# Check 2 — shipment (supervised loading + seal + document consistency)
# ---------------------------------------------------------------------------

async def record_loading(deal_id: str, loading: LoadingRecord) -> ComplianceRecord:
    rec = await get_record(deal_id)
    loading.container_numbers = [c.strip().upper() for c in loading.container_numbers if c and c.strip()]
    loading.seal_numbers = [s.strip().upper() for s in loading.seal_numbers if s and s.strip()]
    loading.container_surveys = [{**s, "container": str(s.get("container") or "").strip().upper()}
                                 for s in loading.container_surveys or [] if isinstance(s, dict)]
    rec.loading = loading
    saved = await save_record(rec)
    rejected = [s["container"] for s in loading.container_surveys if str(s.get("status") or "").lower() == "rejected"]
    if rejected:
        try:
            from shared.orchestration.continuations import _publish_exception
            await _publish_exception(deal_id, "CONTAINER:rejected",
                                     f"container(s) {', '.join(rejected)} failed the empty-container survey — ask the "
                                     "carrier for a replacement; stuffing waits",
                                     {"category": "FREIGHT_DELAY", "containers": rejected,
                                      "action_required": "request_replacement_container"})
        except Exception:  # noqa: BLE001
            pass
    return saved


async def forget_loading(deal_id: str) -> None:
    """Another supplier takes over: container and seals of the old goods prove nothing."""
    rec = await get_record(deal_id)
    if rec.loading is not None:
        rec.loading = None
        await save_record(rec)


async def _pi_po(deal_id: str):
    pi = po = None
    try:
        from services.dealmaker.repository import get_repository as _dm  # type: ignore[import]
        repo = _dm()
        pi = await repo.get_pi_by_deal(deal_id) if hasattr(repo, "get_pi_by_deal") else None
        po = await repo.get_po_by_deal(deal_id)
    except Exception as exc:  # noqa: BLE001
        logger.debug("Compliance: PI/PO lookup failed for %s: %s", deal_id, exc)
    return pi, po


def _products_loaded(deal, loading: LoadingRecord, tol: float) -> list[Finding]:
    """Each product of the order against what the inspector saw go in."""
    from shared.orchestration import order_lines
    lines = order_lines.lines_of(deal)
    if not lines:
        return []
    seen = order_lines.loaded_by_line(loading)
    if not seen:
        return [Finding(code="shipment_products_unknown", severity="review",
                        message="the order has several products and the loaded tonnes of each are not recorded: the "
                                "invoice, the customs papers and the buyer's money back need them")]
    off = [f"{x.product}: {seen.get(x.line_no, 0):g} of {x.quantity_mt:g} MT" for x in lines
           if abs(seen.get(x.line_no, 0.0) - x.quantity_mt) > x.quantity_mt * tol]
    return [Finding(code="shipment_product_mismatch", severity="review", message="loaded " + "; ".join(off),
                    data={"products": off})] if off else []


async def check_shipment(deal) -> CheckResult:
    """Supervised loading present, and the container matches the paperwork."""
    rec = await get_record(deal.deal_id)
    loading = rec.loading
    findings: list[Finding] = []
    tol = _float("COMPLIANCE_QTY_TOLERANCE_PCT", 5.0) / 100.0
    if loading is None or not loading.seal_numbers or not loading.container_numbers:
        findings.append(Finding(code="loading_not_verified", severity="block",
                                message="no supervised loading on record (container + seal numbers) — "
                                        "freight and the QC tranche wait for it"))
    else:
        from shared.orchestration import order_lines
        ours = order_lines.codes(deal)
        if loading.hs_code and _hs(loading.hs_code)[:4] not in [_hs(c)[:4] for c in ours]:
            findings.append(Finding(code="shipment_hs_mismatch", severity="block",
                                    message=f"inspector recorded HS {loading.hs_code}, the deal is HS {', '.join(ours)}",
                                    data={"loaded_hs": loading.hs_code}))
        pi, po = await _pi_po(deal.deal_id)
        ordered = getattr(po, "quantity_mt", None) or getattr(pi, "quantity_mt", None)
        from shared.orchestration import supplier_legs
        if supplier_legs.is_multi(deal):
            # the total loaded against the PI, and each leg against its own PO
            ordered = getattr(pi, "quantity_mt", None) or sum(x.quantity_mt for x in supplier_legs.active_legs(deal))
            findings += supplier_legs.shipment_findings(deal, tol)
            po = None
        if loading.loaded_quantity_mt is None:
            findings.append(Finding(code="shipment_qty_unknown", severity="review",
                                    message="inspector did not record the loaded quantity"))
        elif ordered and abs(loading.loaded_quantity_mt - ordered) > ordered * tol:
            findings.append(Finding(code="shipment_qty_mismatch", severity="review",
                                    message=(f"{loading.loaded_quantity_mt:g} MT loaded, "
                                             f"{ordered:g} MT ordered (tolerance {tol:.0%})"),
                                    data={"loaded": loading.loaded_quantity_mt, "ordered": ordered}))
        findings += _products_loaded(deal, loading, tol)
        if pi is not None and po is not None and pi.quantity_mt and po.quantity_mt \
                and abs(pi.quantity_mt - po.quantity_mt) > pi.quantity_mt * tol:
            findings.append(Finding(code="shipment_pi_po_mismatch", severity="review",
                                    message=f"PI says {pi.quantity_mt:g} MT, PO says {po.quantity_mt:g} MT"))
        if not loading.photos:
            findings.append(Finding(code="shipment_no_photos", severity="review",
                                    message="no stuffing / seal photos from the inspector"))
        problems = survey_problems(loading) if container_survey_required() else []
        if problems:
            findings.append(Finding(code="shipment_container_survey", severity="block",
                                    message="empty-container survey not passed for " + "; ".join(problems)
                                            + " — a fit-for-food box is checked before stuffing",
                                    data={"containers": problems}))
    from shared.orchestration import export_certs
    if export_certs.enabled():
        for kind in (await export_certs.status(deal))["missing"]:
            if kind in export_certs.AFTER_BOOKING:
                continue
            # Basmati may not leave India without APEDA's contract registration: nobody can accept that away.
            findings.append(Finding(code=f"shipment_cert_{kind}", severity="block" if kind == "apeda_rcac" else "review",
                                    message=f"{export_certs.KINDS[kind]} not recorded — record its number before the "
                                            "shipment sails (POST /deals/{id}/export-certificates)"))
    for f in findings:
        if f.severity == "review" and f.code in rec.cleared_holds:
            f.severity = "info"
    result = CheckResult(stage="shipment", status=_status(findings), findings=findings)
    rec.shipment = result
    rec.holds = sorted({h for h in rec.holds if not h.startswith(("shipment_", "loading_"))}
                       | {f.code for f in findings if f.severity in ("review", "block")})
    await save_record(rec)
    logger.info("Compliance[shipment]: deal %s → %s (%s)", deal.deal_id, result.status, result.summary())
    return result


async def recheck_shipment(deal) -> None:
    """A paper was recorded: the shipment check that asked for it forgets the question."""
    if (await get_record(deal.deal_id)).shipment is not None:
        await check_shipment(deal)


async def check_containers(deal_id: str, numbers: list[str]) -> list[str]:
    """Containers on the bill of lading that the inspector did not load. The hold goes once a
    corrected draft names only the loaded ones."""
    named = {n.strip().upper() for n in numbers if n and n.strip()}
    rec = await get_record(deal_id)
    loaded = {c.strip().upper() for c in rec.loading.container_numbers} if rec.loading else set()
    wrong = sorted(named - loaded) if loaded else []
    if bool(wrong) != ("container_mismatch" in rec.holds):
        rec.holds = sorted((set(rec.holds) - {"container_mismatch"}) | ({"container_mismatch"} if wrong else set()))
        await save_record(rec)
        if wrong:
            logger.error("Compliance: deal %s - bill of lading names %s, inspector loaded %s", deal_id, wrong, sorted(loaded))
    return wrong


async def check_seal(deal_id: str, bl_seal_numbers: list[str]) -> Finding | None:
    """Bill-of-lading seal(s) reported by the carrier must be the seal(s) the
    inspector applied. A mismatch means the container was opened."""
    seals = {s.strip().upper() for s in bl_seal_numbers if s and s.strip()}
    if not seals:
        return None
    rec = await get_record(deal_id)
    rec.bl_seal_numbers = sorted(set(rec.bl_seal_numbers) | seals)
    loaded = set(rec.loading.seal_numbers) if rec.loading else set()
    finding = None
    if loaded and not seals <= loaded | set(rec.accepted_seal_numbers):
        finding = Finding(code="seal_mismatch", severity="block",
                          message=(f"carrier reports seal(s) {', '.join(sorted(seals))}, inspector applied "
                                   f"{', '.join(sorted(loaded))} — container may have been opened"),
                          data={"bl": sorted(seals), "loaded": sorted(loaded)})
        rec.holds = sorted(set(rec.holds) | {"seal_mismatch"})
    await save_record(rec)
    return finding
