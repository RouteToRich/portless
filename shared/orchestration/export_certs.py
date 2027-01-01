"""Export certificates the shipment needs before it sails (DEF-17 APEDA, todo: phytosanitary
certificate, certificate of origin).

Required per deal (``required(deal)``):

* **phytosanitary** — plant products (HS chapters 06–14: produce, spices, grain, oilseeds);
* **apeda_rcac** — APEDA registration of the export contract (RCAC), required for **basmati**
  (HS 1006 30 20 / 1006 30 21 / 1006 30 29 — APEDA-notified) before shipment;
* **certificate_of_origin** — issued by the authorised body (the system only issues the
  application): asked by most importers and needed for any preferential duty;
* anything the catalogue lists for the product (``ProductLine.export_certificates``);
* what this order asks for (``_for_this_order``): **insurance** when PortLess insures the voyage (CIF, CIP
  and the D-terms; the declaration of ``cargo_insurance`` counts), **fumigation** when the buyer wants it or
  the goods stand on pallets (ISPM 15), **eway_bill** for the truck to the port when the supplier is in India.

A paper that does not apply is put aside with a reason by a compliance officer (``not_needed``): many
unbranded grains and fresh goods, for example, travel without an e-way bill.

Staff record each issued certificate (``POST /deals/{id}/export-certificates``: kind, number,
issue date, issuer, evidence — audited). The shipment check (``compliance.check_shipment``,
before freight and the QC-stage tranche) raises ``shipment_cert_<kind>`` (review) for each one
still missing. ``EXPORT_CERTS_REQUIRED`` (default on; pinned off in the test suite and the
automation catalogue, like the other pre-shipment requirements).
"""
from __future__ import annotations

import logging
import os
import re
from datetime import date, datetime, timezone
from typing import Any

logger = logging.getLogger(__name__)

KINDS = {
    "phytosanitary": "Phytosanitary certificate (Plant Quarantine)",
    "apeda_rcac": "APEDA registration of the export contract (RCAC)",
    "certificate_of_origin": "Certificate of origin (authorised body)",
    "fumigation": "Fumigation certificate",
    "health": "Health / quality certificate",
    "preferential_coo": "Preferential certificate of origin under the trade agreement",
    "attestation": "Invoice / certificate of origin attested (chamber or embassy)",
    "consular_invoice": "Consular invoice",
    "insurance": "Marine insurance certificate",
    "eway_bill": "E-way bill for the truck to the port (GST)",
}


def agreement_for(hs_code: str | None, market: str | None) -> Any | None:
    """The trade agreement whose certificate of origin this shipment should carry: the one the lower duty
    comes from; before the portal was read for the product, the market's agreement that covers most goods.
    None when the goods pay no duty there anyway or the portal lists no lower rate."""
    from shared import trade_agreements
    from shared.orchestration import destination_rules
    if not hs_code or not market:
        return None
    pref = destination_rules.preferential(hs_code, market)
    if pref:
        return trade_agreements.certificate(market, agreement=pref.get("agreement"))
    if destination_rules.read(hs_code, market):
        return None
    return trade_agreements.certificate(market)


def country_kinds(market: str | None, hs_code: str | None = None) -> list[str]:
    """What the destination asks of the exporter (country profile, todo 24): the trade agreement's
    certificate of origin form, attestation / legalisation, a consular invoice. Documents the
    importer files itself (e.g. FDA prior notice) are listed for the buyer, never required here."""
    if not market:
        return []
    try:
        from shared import country_profiles
        p = country_profiles.get(market)
    except Exception:  # noqa: BLE001
        p = None
    out: list[str] = []
    if (p is not None and p.coo_form) or agreement_for(hs_code, market):
        out.append("preferential_coo")
    for doc in (p.documents if p is not None else []):
        d = doc.lower()
        if "importer" in d:
            continue
        if ("attest" in d or "legalis" in d or "legaliz" in d) and "attestation" not in out:
            out.append("attestation")
        if "consular invoice" in d and "consular_invoice" not in out:
            out.append("consular_invoice")
    return out


AFTER_BOOKING = ("insurance",)
"""Papers that need the ship's name: asked between the booking and the departure, not before the booking."""
_BASMATI = ("10063020", "10063021", "10063029")
_memory: list[dict[str, Any]] = []


def enabled() -> bool:
    return os.getenv("EXPORT_CERTS_REQUIRED", "true").strip().lower() in ("1", "true", "yes", "on")


def required(hs_code: str | None, market: str | None = None) -> list[str]:
    hs = "".join(ch for ch in (hs_code or "") if ch.isdigit())
    out = ["certificate_of_origin"]
    out += [k for k in country_kinds(market, hs_code) if k not in out]
    if hs[:2] and 6 <= int(hs[:2]) <= 14:
        out.append("phytosanitary")
    if hs.startswith(_BASMATI) or hs[:8] in _BASMATI:
        out.append("apeda_rcac")
    try:
        from shared import catalogue
        line = catalogue.line_for(hs_code or "")
        for kind in getattr(line, "export_certificates", None) or []:
            if kind in KINDS and kind not in out:
                out.append(kind)
    except Exception:  # noqa: BLE001
        pass
    return out


def _collection() -> Any:
    try:
        from shared.mongo import collection
        return collection("export_certificates")
    except Exception:  # noqa: BLE001
        return None


async def _for_this_order(deal: Any) -> list[str]:
    """Papers that follow from the agreed terms, the packing and where the supplier is."""
    from shared.orchestration import cargo_insurance, compliance, landed_cost, packing
    out = []
    pi, _ = await compliance._pi_po(deal.deal_id)
    if landed_cost.term(getattr(pi, "incoterm", None) or "CIF") in cargo_insurance.INSURED_BY_SELLER:
        out.append("insurance")
    try:
        from services.shield_link.service import _buyer_packing  # type: ignore[import]
        spec = await _buyer_packing(deal.deal_id)
    except Exception as exc:  # noqa: BLE001
        logger.warning("ExportCerts: packing of %s unreadable: %s", deal.deal_id, exc)
        spec = None
    wants = spec if isinstance(spec, dict) else spec.model_dump() if spec is not None else {}
    if wants.get("fumigation") or wants.get("palletised"):
        out.append("fumigation")
    supplier = next((p for p in getattr(deal, "parties", None) or []
                     if str(getattr(p.role, "value", p.role)).lower() == "supplier"), None)
    if (getattr(supplier, "country", None) or "IN").upper() == "IN":
        out.append("eway_bill")
    return out


async def record(deal_id: str, kind: str, *, number: str | None, issued_on: str | None, issuer: str | None,
                 evidence: str | None, by: str, valid_until: str | None = None, not_needed: str | None = None) -> dict[str, Any]:
    if kind not in KINDS:
        raise ValueError(f"kind must be one of {', '.join(KINDS)}")
    number = (number or "").strip()
    if not_needed is not None:
        if len(not_needed.strip()) < 10:
            raise ValueError("say why this shipment does not need the paper")
        number = ""
    elif len(number) < 3:
        raise ValueError("the certificate number is required")
    elif kind == "eway_bill" and not re.fullmatch(r"\d{12}", re.sub(r"[\s-]", "", number)):
        raise ValueError("an e-way bill number has 12 digits")
    for value in (issued_on, valid_until):
        if value:
            try:
                date.fromisoformat(value)
            except ValueError as exc:
                raise ValueError(f"{value} is not a date (2027-01-31)") from exc
    if issued_on and valid_until and valid_until < issued_on:
        raise ValueError("it cannot end before it was issued")
    row = {"deal_id": deal_id, "kind": kind, "number": number, "issued_on": issued_on, "issuer": issuer,
           "valid_until": valid_until, "not_needed": (not_needed or "").strip()[:300] or None,
           "evidence": evidence, "recorded_by": by, "recorded_at": datetime.now(timezone.utc).isoformat()}
    if kind == "insurance" and number:  # one place for the policy number: the invoice prints it from there
        from shared.orchestration import cargo_insurance
        await cargo_insurance.record_declaration(deal_id, certificate_no=number, insurer=issuer, sum_insured_usd=None, by=by)
    col = _collection()
    if col is None:
        _memory[:] = [r for r in _memory if not (r["deal_id"] == deal_id and r["kind"] == kind)] + [row]
    else:
        await col.replace_one({"_id": f"{deal_id}:{kind}"}, {"_id": f"{deal_id}:{kind}", **row}, upsert=True)
    return row


async def forget(deal_id: str, kind: str) -> None:
    """The paper no longer fits this shipment (the goods moved to another ship)."""
    _memory[:] = [r for r in _memory if not (r["deal_id"] == deal_id and r["kind"] == kind)]
    col = _collection()
    if col is not None:
        await col.delete_one({"_id": f"{deal_id}:{kind}"})


async def recorded(deal_id: str) -> list[dict[str, Any]]:
    col = _collection()
    if col is None:
        return [r for r in _memory if r["deal_id"] == deal_id]
    try:
        out = []
        async for d in col.find({"deal_id": deal_id}):
            d.pop("_id", None)
            out.append(d)
        return out
    except Exception as exc:  # noqa: BLE001
        logger.warning("ExportCerts: %s unreadable: %s", deal_id, exc)
        return []


async def status(deal: Any) -> dict[str, Any]:
    from shared.orchestration import order_lines
    products = order_lines.codes(deal)
    need = list(dict.fromkeys(k for c in products for k in required(c, getattr(deal, "market", None))))
    need += [k for k in await _for_this_order(deal) if k not in need]
    have = {r["kind"]: r for r in await recorded(deal.deal_id)}
    declared = (getattr(deal, "insurance", None) or {}).get("declaration") or {}
    if declared.get("certificate_no"):
        have["insurance"] = {**have.get("insurance", {}), "number": declared["certificate_no"], "issuer": declared.get("insurer"),
                             "not_needed": None}
    preferential = have.get("preferential_coo") or {}
    if preferential.get("number") and "certificate_of_origin" not in have:  # it proves the origin too: one certificate is enough
        have["certificate_of_origin"] = {**preferential, "kind": "certificate_of_origin"}
    agreement = next(filter(None, (agreement_for(c, getattr(deal, "market", None)) for c in products)), None)
    labels = {**KINDS, **({"preferential_coo": f"{agreement.certificate} (the buyer pays the lower duty only with it"
                           + ("; we may declare the origin ourselves)" if agreement.self_declared else ")")} if agreement else {})}
    return {"deal_id": deal.deal_id, "required": [{"kind": k, "label": labels[k], "certificate": have.get(k)} for k in need],
            "missing": [k for k in need if k not in have], "enforced": enabled(), "after_booking": list(AFTER_BOOKING)}


def reset_for_tests() -> None:
    _memory.clear()
