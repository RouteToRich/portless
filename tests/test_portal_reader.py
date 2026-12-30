"""Files the other side sends: read, compared with the order, told to the sender, settled by staff."""
from __future__ import annotations

import base64
from datetime import date
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from services.portal import files, links, reader
from shared.auth.dependencies import require_portless
from tests.factories import run
from tests.test_private_pages import BUYER, JPG, SELLER, _deal, _link, _po, _url, world  # noqa: F401

STAFF = SimpleNamespace(user_id="u-ops", email="ops@portless.test", name="Ops", org_id="portless", is_portless=True)
ORDER = {"hs_code": "10063020", "product": "Basmati rice", "quantity_mt": 100.0, "total_usd": 77700.0, "ref": "PO-1A2B3C",
         "containers": ["MSKU1234565", "MSKU7654321"], "seals": ["SL9001"], "spec": {"moisture_max": "12%", "purity": "95%"}}
TODAY = date(2027, 1, 10)


def pdf(*lines: str) -> bytes:
    """A real one-page PDF with these lines."""
    said = b" T* ".join(b"(" + x.replace("\\", r"\\").replace("(", r"\(").replace(")", r"\)").encode("latin-1") + b") Tj" for x in lines)
    stream = b"BT /F1 11 Tf 14 TL 40 780 Td " + said + b" ET"
    parts = [b"<</Type/Catalog/Pages 2 0 R>>", b"<</Type/Pages/Kids[3 0 R]/Count 1>>",
             b"<</Type/Page/Parent 2 0 R/MediaBox[0 0 595 842]/Contents 4 0 R/Resources<</Font<</F1 5 0 R>>>>>>",
             b"<</Length %d>>stream\n" % len(stream) + stream + b"\nendstream", b"<</Type/Font/Subtype/Type1/BaseFont/Helvetica>>"]
    out, at = b"%PDF-1.4\n", []
    for n, p in enumerate(parts, 1):
        at.append(len(out))
        out += b"%d 0 obj" % n + p + b"endobj\n"
    table = len(out)
    out += b"xref\n0 6\n0000000000 65535 f \n" + b"".join(b"%010d 00000 n \n" % a for a in at)
    return out + b"trailer<</Size 6/Root 1 0 R>>\nstartxref\n%d\n%%%%EOF" % table


def _fields(kind, text, order=ORDER):
    diffs, _ = reader.compare(kind, text, order, today=TODAY)
    return {d["field"]: d for d in diffs}


# -- reading --------------------------------------------------------------------

@pytest.mark.parametrize("text, kind", [
    ("COMMERCIAL INVOICE for goods. Bill of Lading to follow", "invoice"), ("Packing List\nInvoice no 7", "packing_list"),
    ("PHYTOSANITARY CERTIFICATE", "phytosanitary"), ("Certificate of Analysis", "test_report"), ("Dear Sir", "other"),
    ("SHIPPING BILL FOR EXPORT", "shipping_bill"), ("Import licence", "import_permit")])
def test_a_document_is_what_it_calls_itself_first(text, kind):
    assert reader.kind_of(text) == kind


def test_a_document_that_fits():
    text = "Invoice PO-1A2B3C Basmati Rice HS Code: 1006.30.20 Quantity 100 MT Total USD 77,700.00"
    diffs, same = reader.compare("invoice", text, ORDER, today=TODAY)
    assert diffs == [] and same >= 4


def test_every_difference_is_named_with_both_values():
    got = _fields("invoice", "Invoice PO-9X8Y7Z HS code 09041100 Quantity 80 MT, Total USD 90,000.00")
    assert set(got) == {"hs_code", "quantity", "total", "order_number"}
    assert got["quantity"]["expected"] == "100 MT" and got["quantity"]["found"] == "80 MT"
    assert files.sentence(got["total"]) == "Total: the document says USD 90,000.00, the order says USD 77,700.00."


def test_what_is_not_mentioned_is_no_difference():
    assert _fields("invoice", "Invoice. Thank you for your business.") == {}
    assert _fields("packing_list", "Packing list: bags of 25 kg each") == {}  # one bag is not the quantity
    assert _fields("test_report", "Test report. Quantity 1 MT sample") == {}


def test_part_weights_that_add_up_are_the_quantity():
    assert _fields("packing_list", "Packing list: container one 48 MT, container two 52 MT") == {}


def test_containers_and_seals_must_be_the_loaded_ones():
    assert _fields("packing_list", "MSKU1234565 MSKU7654321 seal SL9001") == {}
    got = _fields("bill_of_lading", "MSKU1234565 only. Seal XX1")
    assert set(got) == {"containers", "seals"} and got["seals"]["found"] == "-"
    assert _fields("invoice", "MSKU0000000") == {}  # an invoice is not checked for boxes


def test_test_results_against_the_agreed_limits():
    assert _fields("test_report", "Moisture 11.5 %  Purity 96%") == {}
    got = _fields("test_report", "Moisture: 13.2 %")
    assert got["spec"]["found"] == "13.2%" and "moisture" in files.sentence(got["spec"])
    assert _fields("test_report", "Purity 90%")["spec"]["expected"] == "95%"
    assert _fields("test_report", "Colour 5%", {"spec": {"colour": "4%", "grade": "A", "ph": "7%"}}) == {}  # no direction said


def test_a_lapsed_certificate():
    got = _fields("phytosanitary", "Phytosanitary certificate, valid until 05/01/2027")
    assert files.sentence(got["expired"]) == "Its validity ended on 2027-01-05."
    assert _fields("phytosanitary", "valid until 5 February 2027") == {}
    assert _fields("phytosanitary", "valid until 45/13/2027") == {}
    assert _fields("invoice", "expiry date: 01.01.2020") == {}


def test_the_supplier_named_on_a_paper_for_the_buyer_is_for_staff_only():
    got = _fields("bill_of_lading", "Shipper: Rice Mill Secret", {"never_name": ["Rice Mill Secret Pvt", ""]})
    assert got["names_other_side"]["staff_only"] is True
    assert "names the supplier" in files.sentence(got["names_other_side"])


def test_read_says_when_a_person_must_look(monkeypatch):
    assert reader.read(JPG, "image/jpeg", ORDER) == {"status": "photo"}
    assert reader.read(b"%PDF-broken", "application/pdf", ORDER) == {"status": "look", "why": "cannot_open"}
    assert reader.read(pdf(""), "application/pdf", ORDER) == {"status": "look", "why": "scan"}
    other = reader.read(pdf("A long letter about something else entirely, with no figures in it"), "application/pdf", ORDER)
    assert other == {"status": "look", "kind": "other", "why": "not_this_order"}
    good = reader.read(pdf("Invoice for Basmati Rice", "Quantity 100 MT", "Total USD 77,700.00"), "application/pdf", ORDER)
    assert good == {"status": "fits", "kind": "invoice"}
    monkeypatch.setattr(reader, "MAX_TEXT", 5)
    assert len(reader.pdf_text(pdf("abcdefghij", "klm")) or "") <= 5


async def test_a_reader_that_fails_or_hangs_keeps_the_file(monkeypatch):
    page = SimpleNamespace(deal_id="D-1")
    monkeypatch.setattr(reader, "order_facts", AsyncMock(side_effect=RuntimeError("no deal")))
    assert await reader.examine(page, b"%PDF-", "application/pdf") == {"status": "look", "why": "cannot_open"}
    import time
    monkeypatch.setattr(reader, "MAX_SECONDS", 0.01)
    monkeypatch.setattr(reader, "read", lambda *_: time.sleep(0.2))
    assert (await reader.examine(page, JPG, "image/jpeg"))["status"] == "look"


def test_open_points_close_by_a_person_or_a_better_file():
    def f(i, status, kind="invoice", by="a", **kw):
        return {"id": i, "by": by, "reading": {"status": status, "kind": kind}, **kw}
    ids = lambda rows: [x["id"] for x in reader.open_points(rows)]  # noqa: E731
    assert ids([f("1", "differs"), f("2", "fits"), f("3", "photo")]) == []
    assert ids([f("1", "differs"), f("2", "fits", "packing_list")]) == ["1"]
    assert ids([f("1", "differs"), f("2", "fits", by="b")]) == ["1"]
    assert ids([f("1", "look", settled_by="ops"), {"id": "2", "by": "a"}]) == []
    assert ids([f("1", "fits"), f("2", "differs")]) == ["2"]


# -- on the page ------------------------------------------------------------------

@pytest.fixture
def mail(monkeypatch):
    sent = []

    async def send_email(req):
        sent.append(req)
        return SimpleNamespace(outcome=SimpleNamespace(value="sent"))
    monkeypatch.setattr("services.email_gateway.sender.send_email", send_email)
    monkeypatch.setattr("services.shield_link.qc.store_report", AsyncMock(return_value="file:///kept"))
    return sent


def _send(w, role, *lines, name="paper.pdf"):
    return w.client.post(f"{_url(w, role)}/files?name={name}", content=pdf(*lines))


def test_the_supplier_sees_the_difference_at_once_and_corrects_it(world, mail):
    _po(world)
    r = _send(world, "supplier", "Commercial Invoice for Basmati rice", "Quantity 90 MT", "Total USD 77,700.00")
    assert r.json() == {"saved": True, "differs": True}
    page = world.client.get(_url(world, "supplier") + "?done=file_differs").text
    assert "the document says 90 MT, the order says 100 MT" in page
    assert _send(world, "supplier", "Commercial Invoice for Basmati rice", "Quantity 100 MT", "Total USD 77,700.00").json()["differs"] is False
    page = world.client.get(_url(world, "supplier")).text
    assert "the document says 90 MT" not in page and "matches the order" in page


def test_a_file_never_tells_one_side_about_the_other(world, mail):
    _po(world)
    _send(world, "supplier", "Invoice for Basmati rice", "Total USD 100,000.00")
    text = world.client.get(_url(world, "supplier")).text
    assert "USD 77,700.00" in text and "Gulf Foods" not in text
    _send(world, "buyer", "Invoice for Basmati rice", "Total USD 77,700.00")
    text = world.client.get(_url(world, "buyer")).text
    assert "the order says USD 100,000.00" in text and "Rice Mill" not in text


async def test_facts_per_sender(world):
    from services.deals.schemas import SupplierLeg
    from services.portal.links import Page
    from tests.factories import make
    deal = await world.deals.get("D-1")
    page = lambda d, role, mail_: Page(deal=d, role=role, email=mail_, path="")  # noqa: E731
    buyer = await reader.order_facts(page(deal, "buyer", BUYER))
    assert buyer["total_usd"] == 100000.0 and buyer["ref"] == "PI-1" and "containers" not in buyer
    supplier = await reader.order_facts(page(deal, "supplier", SELLER))
    assert "total_usd" not in supplier and supplier["containers"] == []  # no purchase order yet
    leg = make(SupplierLeg, leg_id="L1", supplier_id="S", company_name="Mill One", email="one@mill.test", quantity_mt=40.0, po_id=None,
               status="confirmed")
    composed = await _deal(world, "PO_ISSUED", supplier_legs=[leg])
    facts = await reader.order_facts(page(composed, "leg-L1", "one@mill.test"))
    assert facts["quantity_mt"] == 40.0 and "containers" not in facts
    forwarder = await reader.order_facts(page(composed, "freight-F1", "x@fwd.test"))
    assert "Rice Mill Secret" in forwarder["never_name"] and "Mill One" in forwarder["never_name"]
    assert "never_name" not in await reader.order_facts(page(composed, "customs", "x@cha.test"))


# -- staff ------------------------------------------------------------------------

def test_staff_ask_for_a_correction_or_accept_it(world, mail):
    world.app.dependency_overrides[require_portless] = lambda: STAFF
    _po(world)
    _send(world, "supplier", "Invoice for Basmati rice", "Total USD 90,000.00")
    pages = {p["role"]: p for p in world.client.get("/portal/deals/D-1").json()["pages"]}
    [row] = pages["supplier"]["files"]
    assert row["open"] and row["kind"] == "Invoice" and row["status"] == "differs" and row["via"] == "page"
    assert row["differences"] == ["Total: the document says USD 90,000.00, the order says USD 77,700.00."]
    base = f"/portal/deals/D-1/supplier/files/{row['id']}"
    done = world.client.post(base + "/ask-correction")
    assert done.json() == {"sent": True, "to": SELLER}
    assert "USD 90,000.00" in mail[-1].body and mail[-1].to_address == SELLER and "/p/D-1/supplier/" in mail[-1].body
    assert world.client.post(base + "/settle").json() == {"settled": True}
    pages = {p["role"]: p for p in world.client.get("/portal/deals/D-1").json()["pages"]}
    assert not pages["supplier"]["files"][0]["open"] and pages["supplier"]["files"][0]["settled_by"] == STAFF.email
    assert {"private_page.file_settled", "private_page.correction_asked"} <= set(world.audit)
    for what in ("settle", "ask-correction"):
        assert world.client.post(f"/portal/deals/D-1/supplier/files/none/{what}").status_code == 404
    assert world.client.post("/portal/deals/D-0/supplier/files/x/ask-correction").status_code == 404


def test_no_correction_is_asked_of_a_replaced_company_or_for_a_good_file(world, mail):
    world.app.dependency_overrides[require_portless] = lambda: STAFF
    _po(world)
    _send(world, "supplier", "Invoice for Basmati rice", "Total USD 77,700.00")
    [row] = run(links.state("D-1", "supplier"))["files"]
    path = f"/portal/deals/D-1/supplier/files/{row['id']}/ask-correction"
    assert world.client.post(path).status_code == 409
    run(links.change_file("D-1", "supplier", row["id"], {"by": "old@supplier.test"}))
    assert "no longer" in world.client.post(path).json()["detail"] and mail == []


async def test_the_supplier_name_is_taken_out_without_repeating_it(world, mail):
    row = {"id": "f1", "name": "bl.pdf", "by": SELLER, "at": "2027-01-01T00:00:00+00:00", "reading": {
        "status": "differs", "differences": [{"field": "names_other_side", "expected": "", "found": "Rice Mill Secret", "staff_only": True}]}}
    await links.change("D-1", "supplier", push={"files": row})
    await files.ask_correction("D-1", "supplier", "f1", "ops")
    assert "leave the supplier's name out" in mail[0].body and "Rice Mill Secret" not in mail[0].body


# -- by e-mail ----------------------------------------------------------------------

def _attached(data: bytes, name="invoice.pdf"):
    return SimpleNamespace(filename=name, content_b64=base64.b64encode(data).decode())


async def test_attachments_of_a_known_sender_are_compared_too(world, mail):
    await _deal(world, "PO_ISSUED")
    paper = _attached(pdf("Commercial Invoice for Basmati rice", "Quantity 90 MT"))
    logo, word, big = _attached(JPG, "logo.jpg"), _attached(b"PK\x03\x04", "x.docx"), _attached(b"%PDF-" + b"0" * files.MAX_BYTES)
    assert await files.from_email("D-1", SELLER.upper(), [logo, word, big, paper, SimpleNamespace(filename="e", content_b64=None)]) == 1
    [row] = (await links.state("D-1", "supplier"))["files"]
    assert row["via"] == "e-mail" and row["reading"]["status"] == "differs"
    assert await files.from_email("D-1", "stranger@x.test", [paper]) == 0
    assert await files.from_email(None, SELLER, [paper]) == 0
    assert await files.from_email("D-404", SELLER, [paper]) == 0  # never raises
    assert await files.from_email("D-1", SELLER, []) == 0


async def test_one_file_changes_in_mongo_too(monkeypatch):
    from mongomock_motor import AsyncMongoMockClient
    col = AsyncMongoMockClient()["t"]["party_pages"]
    monkeypatch.setattr(links, "_collection", lambda: col)
    for i in ("a", "b"):
        await links.change("D-1", "buyer", push={"files": {"id": i, "by": BUYER}})
    await links.change("D-2", "buyer", set_={"lang": "ar"})
    assert await links.change_file("D-1", "buyer", "b", {"settled_by": "ops"})
    assert not await links.change_file("D-1", "buyer", "zz", {"settled_by": "ops"})
    rows = (await links.state("D-1", "buyer"))["files"]
    assert "settled_by" not in rows[0] and rows[1]["settled_by"] == "ops"
    assert await links.with_files() == {"D-1"}
    assert _link  # the same helpers build the links
