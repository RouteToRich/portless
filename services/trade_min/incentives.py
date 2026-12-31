"""Export incentives per HS code — RoDTEP and duty drawback as income in the radar's profit.

India refunds part of the taxes embedded in exported goods: RoDTEP (DGFT, Appendix 4R,
a % of FOB with a cap per unit) and the all-industry duty drawback (CBIC schedule, a % of
FOB). Apparel (chapters 61, 62) and made-ups (63) earn **RoSCTL** (Ministry of Textiles schedule, %
of FOB with a cap) instead of RoDTEP — never both on the same item. For a merchant exporter they are often 1–3 % of FOB — enough to move a deal over
the margin floor — but eligibility depends on the product, the exporter and how the
goods are procured, so a rate counts as income only once staff have confirmed it
(``eligible_confirmed``, with who confirmed it). Rates are entered from the official
schedules (``PUT /trade-min/incentives/{hs}``); nothing is guessed.

Stored in Mongo ``export_incentives`` next to the opportunities, else in memory.
"""
from __future__ import annotations

import logging
from datetime import date, datetime, timezone
from typing import Any

from pydantic import BaseModel, Field, model_validator

from shared.reading import once_per_reading

logger = logging.getLogger(__name__)

_COLLECTION = "export_incentives"
_memory: dict[str, "ExportIncentive"] = {}


class ExportIncentive(BaseModel):
    hs_code: str = Field(min_length=4, max_length=10)
    """6- or 8-digit ITC-HS code (a shorter code covers the longer ones)."""
    rodtep_pct: float = Field(default=0.0, ge=0.0, le=20.0)
    rodtep_cap_usd_per_mt: float | None = Field(default=None, ge=0.0)
    """RoDTEP cap per unit, converted to USD per MT (Appendix 4R caps are per kg / unit)."""
    drawback_pct: float = Field(default=0.0, ge=0.0, le=20.0)
    drawback_cap_usd_per_mt: float | None = Field(default=None, ge=0.0)
    rosctl_pct: float = Field(default=0.0, ge=0.0, le=20.0)
    """RoSCTL — apparel / made-ups (HS 61, 62, 63) instead of RoDTEP."""
    rosctl_cap_usd_per_mt: float | None = Field(default=None, ge=0.0)
    rodtep_valid_until: date | None = None
    """Last day the notified RoDTEP rate applies. After it the rate is not income until the DGFT extends it."""
    eligible_confirmed: bool = False
    """Only a confirmed entry is counted as income in the profit."""
    confirmed_by: str | None = None
    source: str | None = None
    """Where the rate comes from: e.g. "DGFT Appendix 4R, notification 12/2026"."""
    note: str | None = None
    updated_at: datetime | None = None

    @model_validator(mode="after")
    def _one_tax_refund(self) -> "ExportIncentive":
        if self.rodtep_pct and self.rosctl_pct:
            raise ValueError("RoDTEP and RoSCTL are never claimed on the same item — set one")
        hs = "".join(ch for ch in self.hs_code if ch.isdigit())
        if self.rosctl_pct and hs[:2] not in ROSCTL_CHAPTERS:
            raise ValueError("RoSCTL covers apparel and made-ups only (HS chapters 61, 62, 63)")
        return self


ROSCTL_CHAPTERS = ("61", "62", "63")


def schemes(entry: ExportIncentive | None) -> list[str]:
    """The schemes the Shipping Bill must declare for this entry (``rodtep`` / ``rosctl`` / ``drawback``)."""
    if entry is None:
        return []
    return [k for k, pct in (("rodtep", entry.rodtep_pct), ("rosctl", entry.rosctl_pct),
                             ("drawback", entry.drawback_pct)) if pct]


def total_pct(entry: ExportIncentive | None) -> float:
    return float(entry.rodtep_pct + entry.rosctl_pct + entry.drawback_pct) if entry else 0.0


def reset_for_tests() -> None:
    _memory.clear()


def _digits(hs: str) -> str:
    return "".join(ch for ch in str(hs or "") if ch.isdigit())


async def _collection():
    try:
        from .repository import MongoOpportunityRepository, get_repository
        repo = await get_repository()
        if isinstance(repo, MongoOpportunityRepository):
            return repo._col.database[_COLLECTION]  # type: ignore[attr-defined]
    except Exception as exc:  # noqa: BLE001
        logger.debug("Incentives: no Mongo collection: %s", exc)
    return None


async def set_entry(entry: ExportIncentive) -> ExportIncentive:
    entry.hs_code = _digits(entry.hs_code)
    entry.updated_at = datetime.now(timezone.utc)
    _memory[entry.hs_code] = entry
    col = await _collection()
    if col is not None:
        doc = entry.model_dump(mode="json")
        doc["_id"] = entry.hs_code
        await col.replace_one({"_id": entry.hs_code}, doc, upsert=True)
    return entry


@once_per_reading
async def list_entries() -> list[ExportIncentive]:
    col = await _collection()
    if col is not None:
        try:
            docs = await col.find({}).to_list(length=2000)
            out = []
            for d in docs:
                d.pop("_id", None)
                out.append(ExportIncentive.model_validate(d))
            return sorted(out, key=lambda e: e.hs_code)
        except Exception as exc:  # noqa: BLE001
            logger.debug("Incentives: read failed: %s", exc)
    return sorted(_memory.values(), key=lambda e: e.hs_code)


def lapsed(entry: ExportIncentive, on: date | None = None) -> bool:
    return entry.rodtep_valid_until is not None and (on or datetime.now(timezone.utc).date()) > entry.rodtep_valid_until


async def entry_for(hs_code: str, *, as_stored: bool = False) -> ExportIncentive | None:
    """The most specific entry covering the code (8 → 6 → 4 digits), with a lapsed RoDTEP rate at 0 so no
    price or declaration counts on it. ``as_stored`` keeps the rate, for goods that shipped before it lapsed."""
    hs = _digits(hs_code)
    entries = {e.hs_code: e for e in await list_entries()}
    for n in (8, 6, 4):
        if len(hs) >= n and hs[:n] in entries:
            entry = entries[hs[:n]]
            return entry if as_stored or not lapsed(entry) else entry.model_copy(update={"rodtep_pct": 0.0})
    return None


def _inr_cap_usd_per_mt(cap: float | None, unit: str | None) -> float | None:
    """A cap in INR per kg / tonne as USD per MT (None for another unit)."""
    if not cap:
        return None
    from shared.connectors import mandi
    per_mt = {"kg": 1000.0, "kgs": 1000.0, "mt": 1.0, "tonne": 1.0, "ton": 1.0}.get((unit or "").lower())
    rate = mandi._usd_inr()  # noqa: SLF001 - the shared USD/INR reference
    return round(cap * per_mt / rate, 2) if per_mt and rate else None


async def propose(hs_code: str, rows: list[dict[str, Any]]) -> ExportIncentive | None:
    """The rates the ``export-incentives-ai`` actor read from the DGFT / CBIC schedules → an entry waiting
    for confirmation. A confirmed entry whose rates still match keeps its confirmation (its end date moves
    with the schedule); one whose rate changed has to be confirmed again. Nothing usable → None."""
    by = {r["scheme"]: r for r in rows if r.get("rate_pct") is not None}
    if not by:
        return None
    rod, dbk, ros = by.get("rodtep"), by.get("drawback"), by.get("rosctl")
    if ros and _digits(hs_code)[:2] in ROSCTL_CHAPTERS:
        rod = None  # never both on one item
    else:
        ros = None

    def rate(r: dict[str, Any] | None) -> float:
        return float(r["rate_pct"]) if r else 0.0

    def cap(r: dict[str, Any] | None) -> float | None:
        return _inr_cap_usd_per_mt(r.get("cap_inr_per_unit"), r.get("unit")) if r else None

    until = date.fromisoformat(str(rod["effective_to"])[:10]) if rod and rod.get("effective_to") else None
    old = await entry_for(hs_code, as_stored=True)
    if old is not None and old.eligible_confirmed:
        def same(have: float, r: dict[str, Any] | None) -> bool:
            top = float((r or {}).get("rate_max_pct") or rate(r))
            return rate(r) - 1e-9 <= have <= top + 1e-9
        if same(old.rodtep_pct, rod) and same(old.drawback_pct, dbk) and same(old.rosctl_pct, ros):
            return await set_entry(old.model_copy(update={"rodtep_valid_until": until}))
    varies = [s for s, r in by.items() if r.get("rate_max_pct") and r["rate_max_pct"] > r["rate_pct"]]
    return await set_entry(ExportIncentive(
        hs_code=_digits(hs_code), rodtep_pct=rate(rod), rodtep_cap_usd_per_mt=cap(rod), rodtep_valid_until=until,
        drawback_pct=rate(dbk), drawback_cap_usd_per_mt=cap(dbk), rosctl_pct=rate(ros), rosctl_cap_usd_per_mt=cap(ros),
        eligible_confirmed=False,
        source="; ".join(f"{s} {r.get('notification') or 'schedule'}" for s, r in sorted(by.items())),
        note=(f"{', '.join(varies)}: the rate differs between 8-digit codes, the lowest is used" if varies else None)))


def potential_per_mt(entry: ExportIncentive | None, fob_usd_per_mt: float | None) -> tuple[float | None, str | None]:
    """What an unconfirmed entry would add per MT once staff confirm it (None when confirmed or empty)."""
    if entry is None or entry.eligible_confirmed:
        return None, None
    return income_per_mt(entry.model_copy(update={"eligible_confirmed": True}), fob_usd_per_mt)


def income_per_mt(entry: ExportIncentive | None, fob_usd_per_mt: float | None) -> tuple[float | None, str | None]:
    """(USD per MT, basis) — None unless the entry is confirmed and a FOB price exists."""
    if entry is None or not fob_usd_per_mt or fob_usd_per_mt <= 0:
        return None, None
    if not entry.eligible_confirmed:
        return None, f"HS {entry.hs_code} rates on file but eligibility not confirmed — not counted"
    rodtep = fob_usd_per_mt * entry.rodtep_pct / 100.0
    if entry.rodtep_cap_usd_per_mt is not None:
        rodtep = min(rodtep, entry.rodtep_cap_usd_per_mt)
    drawback = fob_usd_per_mt * entry.drawback_pct / 100.0
    if entry.drawback_cap_usd_per_mt is not None:
        drawback = min(drawback, entry.drawback_cap_usd_per_mt)
    rosctl = fob_usd_per_mt * entry.rosctl_pct / 100.0
    if entry.rosctl_cap_usd_per_mt is not None:
        rosctl = min(rosctl, entry.rosctl_cap_usd_per_mt)
    total = round(rodtep + rosctl + drawback, 2)
    if total <= 0:
        return None, None
    parts = []
    if rodtep:
        parts.append(f"RoDTEP {entry.rodtep_pct:g}%"
                     + (f" (until {entry.rodtep_valid_until.isoformat()})" if entry.rodtep_valid_until else ""))
    if rosctl:
        parts.append(f"RoSCTL {entry.rosctl_pct:g}%")
    if drawback:
        parts.append(f"drawback {entry.drawback_pct:g}%")
    return total, f"{' + '.join(parts)} of FOB (HS {entry.hs_code}; {entry.source or 'official schedule'})"


def income_per_mt_value(income_at_fob: float | None, fob: float, base_fob: float | None) -> float:
    """The income per MT scaled to another FOB price (it is a % of FOB), 0 when none."""
    if not income_at_fob or not base_fob:
        return 0.0
    return income_at_fob * fob / base_fob
