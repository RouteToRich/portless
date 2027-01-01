"""Trade documents when something behind them fails, and the customs filing that needs a shipping bill."""
from __future__ import annotations

from datetime import datetime, timezone
from unittest.mock import AsyncMock

import pytest

from services.dealmaker import repository as dm_repo_mod
from services.docugen import service as docugen
from services.docugen.schemas import CustomsFilingRequest, DocumentRecord
from services.escrow_guard import repository as eg_repo_mod
from services.escrow_guard.schemas import EscrowHoldRecord, MoneyBack, TrancheSpec
from shared.documents import store
from shared.domain.enums import DocumentType
from tests.factories import make
from tests.test_trade_documents import _full_trade, _gen, _html, deal  # noqa: F401 — the shared trade

NOW = datetime.now(timezone.utc)


def _fails(*_a, **_k):
    raise RuntimeError("store down")


async def test_a_file_kept_in_the_database_is_read_back_from_there(deal, monkeypatch):  # noqa: F811
    kept: dict[str, tuple[bytes, str]] = {}

    async def keep(deal_id, filename, content, mime):
        uri = f"{store.PREFIX}{deal_id}/{filename}"
        kept[uri] = (content, mime)
        return uri

    async def read(uri):
        return kept[uri]
    monkeypatch.setattr(store, "keep", keep)
    monkeypatch.setattr(store, "read", read)
    doc = await _gen(DocumentType.PACKING_LIST)
    assert doc.storage_uri in kept
    content, mime, name = await docugen.get_document_file(doc.doc_id)
    assert mime == "text/html" and name == "D-DOC-PL.html"
    assert docugen._sha256(content.decode("utf-8")) == doc.content_hash


@pytest.mark.parametrize("provider, name", [
    (None, "the independent inspection agency"), ("bureau_veritas", "Bureau Veritas"), ("port_lab", "Port Lab"),
])
def test_the_inspection_agency_is_printed_by_its_name(provider, name):
    assert docugen._qc_name(provider) == name


async def test_papers_are_issued_when_a_side_service_is_down(deal, tmp_path, monkeypatch):  # noqa: F811
    """No catalogue → no estimated volume; no policy record → no policy line; no ledger → nothing shown as retained."""
    await _full_trade(deal)
    monkeypatch.setattr("shared.catalogue.line_for", _fails)
    monkeypatch.setattr("shared.orchestration.compliance.hs_policy_status", _fails)
    monkeypatch.setattr("services.escrow_guard.service.get_deal_ledger", _fails)
    packing = await _gen(DocumentType.PACKING_LIST, no_of_packages=396, gross_weight_mt=19.9)
    assert packing.status == "RENDERED" and "396" in _html(tmp_path, packing)
    bill = await docugen.get_repository().get((await _gen(DocumentType.SHIPPING_BILL)).doc_id)
    assert bill.context_snapshot["hs_policy"] == "None" and bill.context_snapshot["fob_value"] == "23438.25"
    advice = await docugen.get_repository().get((await _gen(DocumentType.REMITTANCE_ADVICE)).doc_id)
    assert (advice.context_snapshot["retained"], advice.context_snapshot["balance"]) == ("0.0", "2000.0")


async def test_an_fob_sale_declares_its_whole_value(deal):  # noqa: F811
    await _full_trade(deal)
    dm = dm_repo_mod._repository
    await dm.save_pi((await dm.get_pi("PI-1")).model_copy(update={"incoterm": "FOB"}))
    bill = await docugen.get_repository().get((await _gen(DocumentType.SHIPPING_BILL)).doc_id)
    said = bill.context_snapshot
    assert (said["fob_value"], said["freight_value"], said["insurance_value"]) == ("24750.0", "0.0", "0.0")


async def _hold(**changes) -> None:
    eg = eg_repo_mod._repository
    await eg.save_hold(make(EscrowHoldRecord, **{
        "escrow_id": "ESC-1", "deal_id": "D-DOC", "provider": "tazapay", "amount": 1000.0, "currency": "USD",
        "status": "FUNDED", "funded_at": NOW, "funded_amount": 1000.0, "created_at": NOW, "updated_at": NOW, **changes}))


async def test_the_statement_lists_each_payment_back_once(deal, tmp_path):  # noqa: F811
    def back(no, kind, amount, *, status="PAID", paid_by="escrow"):
        return make(MoneyBack, money_back_id=f"MB-{no}", kind=kind, status=status, amount=amount, paid_by=paid_by,
                    ref=f"R-{no}", paid_at=NOW, created_at=NOW, reason="")
    await _hold(
        tranches=[TrancheSpec(tranche_id="T1", trigger="PO_ISSUED", pct=.3, amount=None, status="RELEASED", released_at=NOW),
                  TrancheSpec(tranche_id="T2", trigger="QC_PASSED", pct=.7, amount=700.0, status="PENDING")],
        money_back=[back(1, "partly_bad", 100.0), back(2, "short_loaded", 50.0),
                    back(3, "partly_bad", 999.0, status="OFFERED"), back(4, "partly_bad", 888.0, paid_by="bank")],
        refunded_total=200.0)
    doc = await _gen(DocumentType.SETTLEMENT_STATEMENT)
    said = (await docugen.get_repository().get(doc.doc_id)).context_snapshot
    assert (said["released"], said["refunded"], said["balance"]) == ("300.0", "200.0", "500.0")
    html = _html(tmp_path, doc)
    assert "Returned to the buyer: part of the goods was bad" in html and "R-2" in html
    assert "Refunded to the buyer" in html and "999.00" not in html and "888.00" not in html and "700.00" not in html


async def test_a_statement_before_any_money_came_in_has_no_movement(deal, tmp_path):  # noqa: F811
    await _hold(funded_at=None, funded_amount=None, tranches=[])
    html = _html(tmp_path, await _gen(DocumentType.SETTLEMENT_STATEMENT))
    assert "Paid into escrow by the buyer" not in html and "Returned to the buyer" not in html


async def test_a_paper_that_cannot_be_made_is_kept_as_failed(deal, monkeypatch):  # noqa: F811
    monkeypatch.setattr(docugen, "render_document", _fails)
    with pytest.raises(docugen.DocuGenError, match="Failed to render SDF for deal D-DOC: store down"):
        await _gen(DocumentType.SDF)
    docs = (await docugen.list_deal_documents("D-DOC")).documents
    assert [(d.doc_type, d.status, d.storage_uri) for d in docs] == [(DocumentType.SDF, "FAILED", None)]
    monkeypatch.setitem(docugen._TEMPLATE_MAP, DocumentType.SDF, None)
    with pytest.raises(docugen.DocuGenError, match="No template registered"):
        await _gen(DocumentType.SDF)
    assert len((await docugen.list_deal_documents("D-DOC")).documents) == 1  # refused before a record exists


async def test_customs_is_filed_with_the_bill_that_was_named(deal, monkeypatch):  # noqa: F811
    monkeypatch.setattr(docugen.settings, "icegate_api_key", "k")
    repo = docugen.get_repository()
    for doc_id in ("SHIP-A", "SHIP-B"):
        await repo.save(make(DocumentRecord, doc_id=doc_id, deal_id="D-DOC", doc_type=DocumentType.SHIPPING_BILL,
                             status="RENDERED", created_at=NOW))
    filed = await docugen.file_customs(CustomsFilingRequest(deal_id="D-DOC", shipping_bill_doc_id="SHIP-A"))
    assert filed.status == "FILED" and filed.shipping_bill_number and filed.let_export_order
    assert len(await repo.list_by_deal("D-DOC")) == 2  # no third bill


async def test_customs_is_not_filed_without_a_shipping_bill(deal, monkeypatch):  # noqa: F811
    monkeypatch.setattr(docugen, "render_document", _fails)
    filed = await docugen.file_customs(CustomsFilingRequest(deal_id="D-DOC"))
    assert filed.status == "FAILED" and filed.message.startswith("Could not generate Shipping Bill")
    gone = AsyncMock(side_effect=[deal, docugen.DealNotFoundError("D-DOC")])
    monkeypatch.setattr(docugen, "_fetch_deal", gone)
    with pytest.raises(docugen.DealNotFoundError):
        await docugen.file_customs(CustomsFilingRequest(deal_id="D-DOC"))
