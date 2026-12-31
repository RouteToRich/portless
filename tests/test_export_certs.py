"""Export certificates before the shipment sails: phytosanitary, APEDA RCAC (basmati), origin."""
from __future__ import annotations

from types import SimpleNamespace

import pytest

from shared.orchestration import export_certs as ec


@pytest.fixture(autouse=True)
def _on(monkeypatch):
    monkeypatch.setenv("EXPORT_CERTS_REQUIRED", "true")
    monkeypatch.setattr(ec, "_collection", lambda: None)
    ec.reset_for_tests()
    yield
    ec.reset_for_tests()


@pytest.mark.parametrize("hs,kinds", [
    ("10063020", ["certificate_of_origin", "phytosanitary", "apeda_rcac"]),   # basmati
    ("10063090", ["certificate_of_origin", "phytosanitary"]),                 # other rice
    ("09042211", ["certificate_of_origin", "phytosanitary"]),                 # chilli
    ("29054500", ["certificate_of_origin"]),                                  # glycerine
])
def test_required(hs, kinds):
    assert ec.required(hs) == kinds


async def test_recording_clears_the_missing_list():
    deal = SimpleNamespace(deal_id="D1", hs_code="10063020")
    assert (await ec.status(deal))["missing"] == ["certificate_of_origin", "phytosanitary", "apeda_rcac", "insurance", "eway_bill"]
    await ec.record("D1", "apeda_rcac", number="RCAC-2026-0099", issued_on="2026-11-10", issuer="APEDA",
                    evidence=None, by="ops")
    await ec.record("D1", "phytosanitary", number="PSC/12/2026", issued_on=None, issuer="PQ Mumbai", evidence=None, by="ops")
    assert (await ec.status(deal))["missing"] == ["certificate_of_origin", "insurance", "eway_bill"]
    with pytest.raises(ValueError):
        await ec.record("D1", "visa", number="x123", issued_on=None, issuer=None, evidence=None, by="ops")


async def test_shipment_check_raises_the_missing_certificates(monkeypatch):
    from shared.orchestration import compliance
    rec = compliance.ComplianceRecord(deal_id="D1", loading=compliance.LoadingRecord(
        container_numbers=["C1"], seal_numbers=["S1"], loaded_quantity_mt=25.0, hs_code="10063020",
        inspector_ref="Q", photos=["p"], source="inspector"))

    async def get_record(deal_id, **k):
        return rec

    async def save_record(r):
        return r

    async def pi_po(deal_id):
        return None, None
    monkeypatch.setattr(compliance, "get_record", get_record)
    monkeypatch.setattr(compliance, "save_record", save_record)
    monkeypatch.setattr(compliance, "_pi_po", pi_po)
    result = await compliance.check_shipment(SimpleNamespace(deal_id="D1", hs_code="10063020"))
    codes = {f.code for f in result.findings}
    assert {"shipment_cert_apeda_rcac", "shipment_cert_phytosanitary", "shipment_cert_certificate_of_origin"} <= codes
    assert "shipment_cert_eway_bill" in codes and "shipment_cert_insurance" not in codes  # insured once the ship is known


def _pi(monkeypatch, incoterm, packing=None):
    from shared.orchestration import compliance

    async def pi_po(deal_id):
        return SimpleNamespace(incoterm=incoterm), None

    async def buyer_packing(deal_id):
        if isinstance(packing, Exception):
            raise packing
        return packing
    monkeypatch.setattr(compliance, "_pi_po", pi_po)
    monkeypatch.setattr("services.shield_link.service._buyer_packing", buyer_packing)


@pytest.mark.parametrize("incoterm, packing, country, kinds", [
    ("CIF Jebel Ali", None, "IN", ["insurance", "eway_bill"]), ("FOB", None, "IN", ["eway_bill"]), ("DAP", {"palletised": True}, "VN", ["insurance", "fumigation"]),
    ("FOB", {"fumigation": True}, "VN", ["fumigation"]), ("FOB", RuntimeError("down"), "VN", [])],
    ids=["cif", "fob", "pallets", "fumigation", "unreadable"])
async def test_papers_that_follow_from_the_order(monkeypatch, incoterm, packing, country, kinds):
    _pi(monkeypatch, incoterm, packing)
    supplier = SimpleNamespace(role="supplier", country=country)
    assert await ec._for_this_order(SimpleNamespace(deal_id="D1", parties=[supplier])) == kinds


async def _put(kind, **kw):
    return await ec.record("D1", kind, **{"number": None, "issued_on": None, "issuer": None, "evidence": None, "by": "co", **kw})


async def test_a_paper_that_does_not_apply_needs_a_reason(monkeypatch):
    _pi(monkeypatch, "FOB")
    deal = SimpleNamespace(deal_id="D1", hs_code="29054500")
    with pytest.raises(ValueError, match="say why"):
        await _put("eway_bill", not_needed="no")
    await _put("eway_bill", not_needed="Unbranded grain travels without one")
    assert (await ec.status(deal))["missing"] == ["certificate_of_origin"]


@pytest.mark.parametrize("kind, wrong", [
    ("eway_bill", {"number": "12345"}), ("fumigation", {}), ("fumigation", {"number": "F-100", "issued_on": "yesterday"}),
    ("fumigation", {"number": "F-100", "issued_on": "2026-12-02", "valid_until": "2026-12-01"})], ids=["eway", "none", "day", "order"])
async def test_wrong_entries(kind, wrong):
    with pytest.raises(ValueError):
        await _put(kind, **wrong)
    assert await ec.recorded("D1") == []


async def test_the_insurance_number_is_kept_in_one_place(monkeypatch):
    from shared.orchestration import cargo_insurance
    seen = []

    async def declare(deal_id, **kw):
        seen.append(kw["certificate_no"])
    monkeypatch.setattr(cargo_insurance, "record_declaration", declare)
    await _put("insurance", number="POL-77", issuer="NIA")
    assert seen == ["POL-77"]
    _pi(monkeypatch, "CIF")
    deal = SimpleNamespace(deal_id="D2", hs_code="29054500", insurance={"declaration": {"certificate_no": "POL-9", "insurer": "X"}})
    row = next(r for r in (await ec.status(deal))["required"] if r["kind"] == "insurance")
    assert row["certificate"]["number"] == "POL-9"


async def test_recording_a_paper_asks_the_shipment_check_again(monkeypatch):
    from shared.orchestration import compliance
    asked = []

    async def check(deal):
        asked.append(deal.deal_id)
    monkeypatch.setattr(compliance, "check_shipment", check)
    for shipment in (None, "done"):
        async def get_record(deal_id, _s=shipment):
            return SimpleNamespace(shipment=_s)
        monkeypatch.setattr(compliance, "get_record", get_record)
        await compliance.recheck_shipment(SimpleNamespace(deal_id="D1"))
    assert asked == ["D1"]
