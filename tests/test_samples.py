"""Fixed samples of every document and e-mail (C21): any change is seen before it goes out.

The approved wording is in ``tests/samples``. When a test here fails, read the difference: is it what you
wanted? Then write the new samples and commit them with the change:

    UPDATE_SAMPLES=1 python -m pytest -q tests/test_samples.py
"""
from __future__ import annotations

import os
import re
from datetime import UTC, date, datetime
from pathlib import Path
from types import SimpleNamespace as NS

import pytest

from shared.domain.enums import DocumentType
from shared.orchestration import notifications
from tests.test_trade_documents import FULL_EXPORTER, _full_trade, _gen, _html, deal  # noqa: F401

HERE = Path(__file__).parent / "samples"
DAY = datetime(2027, 3, 15, 9, 30, tzinfo=UTC)
_CHANGING = (  # dates of today and made-up numbers, by their shape: the format still counts
    (r"\b\d{1,2} (?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)[a-z]* \d{4}\b", "DD Mon YYYY"),
    (r"\b20\d\d-\d\d-\d\d\b", "YYYY-MM-DD"), (r"\b\d\d:\d\d(:\d\d)?\b", "HH:MM"),
    (r"\b([A-Z]{2,5})-(?:20\d{6}-)?(?=[0-9A-F]*\d)[0-9A-F]{6,12}\b", r"\1-NUMBER"), (r"\b[0-9a-f]{32,64}\b", "HASH"))


@pytest.fixture(autouse=True)
def _company(monkeypatch):
    for name in [n for n in os.environ if n.startswith("PORTLESS_")]:  # nothing of this machine's own settings
        monkeypatch.delenv(name)
    for name, value in {**FULL_EXPORTER, "PORTLESS_SENDER_NAME": "Asha Example", "PORTLESS_SENDER_TITLE": "Trade Manager",
                        "PORTLESS_WEBSITE": "portless.example", "PORTLESS_CONTACT_EMAIL": "desk@portless.example"}.items():
        monkeypatch.setenv(name, value)


def _same(name: str, text: str) -> None:
    text = "\n".join(line.rstrip() for line in text.splitlines()).strip() + "\n"
    text = re.sub(r"\n{3,}", "\n\n", text)
    text = re.sub(r"Generated \d{2} [A-Z][a-z]{2} \d{4}", "Generated DD Mon YYYY", text)  # the day of the test run
    path = HERE / name
    if os.getenv("UPDATE_SAMPLES"):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8", newline="\n")
        return
    assert path.exists(), f"no sample {name} yet: see the top of this file"
    assert text == path.read_text(encoding="utf-8"), f"{name} changed: see the top of this file"


def _fixed(html: str) -> str:
    for shape, word in _CHANGING:
        html = re.sub(shape, word, html)
    return html


# -- documents ---------------------------------------------------------------------------------

@pytest.mark.parametrize("doc_type", [t for t in DocumentType if t != DocumentType.PROFORMA_INVOICE], ids=lambda t: t.value)
async def test_shipping_and_money_documents(deal, tmp_path, monkeypatch, doc_type):  # noqa: F811
    for name, value in FULL_EXPORTER.items():  # the deal fixture clears them
        monkeypatch.setenv(name, value)
    await _full_trade(deal)
    extra = {"refund_amount": 500.0} if doc_type == DocumentType.CREDIT_NOTE else \
        {"no_of_packages": 396, "gross_weight_mt": 19.9} if doc_type == DocumentType.PACKING_LIST else {}
    _same(f"documents/{doc_type.value.lower()}.html", _fixed(_html(tmp_path, await _gen(doc_type, **extra))))


def test_proforma_invoice(deal, monkeypatch):  # noqa: F811
    from services.dealmaker.service import _render_pi
    for name, value in FULL_EXPORTER.items():
        monkeypatch.setenv(name, value)
    _same("documents/proforma_invoice.html", _render_pi(
        pi_id="PI-1", deal_id="D-DOC", deal=deal, buyer_name="Gulf Staples Trading LLC", buyer_address="Office 12, Al Khaleej Road, Dubai",
        buyer_vat_number="100234567800003", product_description="Basmati rice", quantity_mt=20.0, agreed_price=1250.0, currency="USD",
        total_value=25000.0, incoterm="CIF", port_of_destination="Jebel Ali, AE", payment_terms="100% into neutral escrow before production",
        validity_days=14, issued_at=DAY, expires_at=datetime(2027, 3, 29, tzinfo=UTC), qc_provider="qima", escrow_provider="tazapay",
        packing="25 kg PP bags, buyer's label"))


def test_purchase_order(monkeypatch):
    from services.dealmaker import service
    _same("documents/purchase_order.html", service.render_document(service._jinja_env, "po.html.j2", {
        "po_id": "PO-1", "deal_id": "D-DOC", "buyer_name": "PortLess", "supplier_name": "Cauvery Rice Mills Pvt Ltd",
        "supplier_address": "14 Mill Road, Thanjavur", "supplier_gstin": "33AAAAA0000A1Z5", "supplier_iec": "0400000001", "hs_code": "10063020",
        "product_description": "Basmati rice", "quantity_mt": 20.0, "agreed_price": 1000.0, "currency": "USD", "total_value": 20000.0,
        "incoterm": "FOB", "port_of_loading": "Tuticorin, IN", "payment_terms": "From escrow, in stages", "delivery_deadline": date(2027, 4, 5),
        "quality_spec": "Broken max 5%, moisture max 14%", "packing": "25 kg PP bags", "issued_at": DAY,
        "goods": [{"product": "Basmati rice", "hs_code": "10063020", "quantity_mt": 20.0, "unit_price": 1000.0, "amount": 20000.0}],
    }, exporter_fields=service._PO_EXPORTER_FIELDS, required={"supplier address": "x"}))


# -- e-mails -----------------------------------------------------------------------------------

STAGES = [NS(trigger=t, pct=p) for t, p in (("PO_ISSUED", .3), ("QC_PASSED", .4), ("CLEARED", .2), ("ACCEPTED", .1))]
ESCROW = NS(escrow_id="ESC-1", ext_ref="TZ-9", provider="tazapay", amount=25000.0, funded_amount=20000.0, shortfall=5000.0, currency="USD",
            checkout_url="https://pay.example/1", tranches=STAGES)
PI = NS(pi_id="PI-1", buyer_name="Gulf Staples", storage_uri="https://drive.example/pi", quantity_mt=20.0, agreed_price=1250.0, currency="USD",
        incoterm="CIF", total_value=25000.0, port_of_destination="Jebel Ali", payment_terms="100% into neutral escrow", expires_at=DAY,
        escrow_provider="tazapay")
PO = NS(po_id="PO-1", supplier_name="Cauvery Mills", storage_uri="https://drive.example/po", quantity_mt=20.0, agreed_price=1000.0, currency="USD",
        incoterm="FOB", total_value=20000.0, port_of_loading="Tuticorin", delivery_deadline="2027-04-05", payment_terms="From escrow, in stages",
        quality_spec="Broken max 5%", packing_spec="25 kg PP bags")
CTX = {
    "deal_id": "D-1", "pi": PI, "po": PO, "escrow": ESCROW, "pi_id": "PI-1", "po_id": "PO-1", "escrow_id": "ESC-1", "hs_code": "10063020",
    "product": "Basmati rice", "buyer_name": "Gulf Staples", "supplier_name": "Cauvery Mills", "name": "Gulf Staples", "quantity_mt": 20.0,
    "currency": "USD", "party_currency": "INR", "fx_rate": 96.0, "price": 1000.0, "supplier_price": 1000.0, "packing": "25 kg PP bags",
    "packing_special": True, "address_needed": True, "known": "Thanjavur", "hours": 24, "introduced": False, "inspection_types": ["DUPRO", "PSI"],
    "inspection_type": "DUPRO", "result": "PASS", "agency": "QIMA", "provider": "qima", "provider_order_number": "R-123", "ext_ref": "REF-9",
    "inspection_date": "2027-04-01", "packed_pct": 80, "lead_days": 2, "earliest": "2027-03-29", "loading_supervision": True, "carrier": "Maersk",
    "port_of_loading": "Tuticorin", "vessel": "MSC AURORA", "voyage": "FA612W", "etd": "2027-04-10", "eta": "2027-04-20", "bl_number": "MAEU123",
    "containers": ["MSCU1234565"], "seal_numbers": ["SEAL-1"], "seals": "SEAL-1", "amount": 10000.0, "funded_amount": 25000.0, "final_amount": 2500.0,
    "released_total": 17500.0, "remaining": 7500.0, "trigger": "QC_PASSED", "completed_total": 14000.0, "supplier_owed": 20000.0, "balance_due": 6000.0,
    "retained_until_acceptance": 2000.0, "deadline": "2027-05-01", "location": "Jebel Ali", "charge_usd": 300.0, "notes": "moisture 15 %",
    "reason": "the quantity changed", "refunded": 25000.0,
    "handover": {"form": "original", "originals": 3, "courier": "DHL", "tracking": "123", "sent_on": "2027-04-12"},
    "money_back": NS(kind="partly_bad", quantity_mt=2.0, ordered_mt=20.0, loaded_mt=20.0, amount=2500.0, supplier_amount=500.0, paid_by="escrow",
                     ref="RF-1", can_replace=True, reason="Moisture 16 %, broken grains 9 %", choice="lower_price"),
    "until": DAY, "still": 17500.0, "released": 7500.0, "produced_pct": 30,
    "clock": {"kind": "demurrage", "stage": "running", "days_used": 6.0, "free_days": 5.0, "days_left": -1.0}}
TO_SUPPLIER = {"order_confirmed_supplier", "po_issued", "supplier_order_request", "qc_readiness_request", "facility_address_request",
               "facility_address_reminder", "qc_booked", "po_reminder", "qc_readiness_reminder", "qc_rework_notice", "payout_sent", "goods_delivered", "supplier_deduction",
               "rework", "dupro_booked", "ship_space", "order_ended"}


def _mail(name: str, subject: str, body: str) -> None:
    # Plain text looks the same in Gmail, Outlook and on a phone: no tags, no tabs, nothing left empty.
    assert not re.search(r"</?[a-z][a-z0-9]*[ >]|\t|\bNone\b|\{\w*\}|\bnan\b", subject + "\n" + body), name
    assert "\n" not in subject and len(subject) <= 160, name
    _same(f"emails/{name}.txt", f"Subject: {subject}\n\n{body}")


@pytest.mark.parametrize("kind", sorted(notifications._TEMPLATES))
def test_order_emails(kind):
    ctx = {**CTX, **{"qc_passed": {"containers": "MSCU1234565"}, "deal_settled": {"balance_due": None}}.get(kind, {})}
    subject, body = notifications._TEMPLATES[kind](ctx)
    _mail(kind, subject, body)
    text = subject + body
    if kind in TO_SUPPLIER:
        assert "Gulf" not in text and "25,000" not in text and "1,250" not in text
    else:
        assert "Cauvery" not in text and "20,000.00" not in text.replace("USD 20,000.00 for escrow", "").replace("USD 20,000.00 received", "")


def test_emails_about_a_short_load():
    short = NS(kind="short_loaded", quantity_mt=0.2, ordered_mt=20.0, loaded_mt=19.8, amount=250.0, supplier_amount=200.0, paid_by="bank", ref=None)
    for kind in ("money_back", "supplier_deduction"):
        _mail(f"{kind}_short_loaded", *notifications._TEMPLATES[kind]({**CTX, "money_back": short}))
    _mail("claim_facts_no_quantity", *notifications._TEMPLATES["claim_facts"]({**CTX, "money_back": NS(quantity_mt=None)}))


def test_emails_about_goods_that_failed_again():
    def item(**kw):
        return NS(**{"kind": "failed_goods", "money_back_id": "MB-1", "quantity_mt": 20.0, "ordered_mt": 20.0, "loaded_mt": None, "amount": 2000.0,
                     "supplier_amount": 1500.0, "paid_by": "escrow", "ref": "RF-1", "can_replace": True, "choice": "lower_price",
                     "reason": "Moisture 16 %, broken grains 9 %", **kw})
    choice = notifications._TEMPLATES["failed_goods_choice"]
    _mail("failed_goods_choice_no_lower_price", *choice({**CTX, "money_back": item(amount=0.0, can_replace=False, reason=""), "released": 0.0,
                                                         "reminder": True}))
    for kind in ("money_back", "supplier_deduction"):
        _mail(f"{kind}_failed_goods", *notifications._TEMPLATES[kind]({**CTX, "money_back": item()}))
    _mail("money_back_cancelled", *notifications._TEMPLATES["money_back"]({**CTX, "money_back": item(choice="cancel", paid_by="bank")}))
    _mail("qc_failed_final", *notifications._TEMPLATES["qc_failed"]({**CTX, "final": True}))
    _mail("rework_decide", *notifications._TEMPLATES["rework"]({**CTX, "stage": "decide"}))
    _mail("ship_space_cancelled", *notifications._TEMPLATES["ship_space"]({**CTX, "cancelled": True}))


def test_emails_before_the_order():
    from services.sourcing.service import rfq_email_body
    from shared.orchestration import best_and_final, firm_offers, quote_reconfirm
    from shared.orchestration.outreach import draft
    order = NS(deal_id="D-1", hs_code="10063020", quantity_mt=20.0)
    buyer = NS(candidate_id="c1", legal_name="Gulf Staples", pitch_angle="", quantity_mt=None)
    _mail("introduction", *draft(order, buyer))
    _mail("introduction_follow_up", *draft(order, buyer, followup=True))
    _mail("request_for_quotation", "RFQ", rfq_email_body("Cauvery Mills", "We are sourcing 20 MT of basmati rice.", questions=["Crop year?"]))
    _mail("quotation_reconfirm", "Please reconfirm", quote_reconfirm.body("Cauvery Mills", 1000.0, DAY))
    _mail("best_and_final", "Best offer", best_and_final.body("Cauvery Mills", 980.0, 20.0, "basmati rice", "18 March 2027"))
    for side, name in (("buyer", "Gulf Staples"), ("supplier", "Cauvery Mills")):
        _mail(f"firm_offer_{side}", "Firm offer", firm_offers.firm_offer_body(side, name, product="basmati rice", quantity_mt=20.0, reason="incomplete"))
        _mail(f"firm_offer_reminder_{side}", "Reminder", firm_offers.reminder_body(name, DAY, side))


def test_no_sample_is_left_over():
    """A removed document or e-mail takes its sample with it."""
    kept = {p.stem for p in (HERE / "emails").glob("*.txt")}
    assert set(notifications._TEMPLATES) <= kept
    assert {t.value.lower() for t in DocumentType} | {"purchase_order", "proforma_invoice"} >= {p.stem for p in (HERE / "documents").glob("*.html")}
