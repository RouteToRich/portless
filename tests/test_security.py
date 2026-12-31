"""Security (C19): who gets in, tricks with paths, hostile names, files built to jam the server, exports.

Signatures of provider messages are in test_auth_middleware / test_webhooks files, tricks aimed at the
language model in test_prompt_injection, one organisation reading another's deal in test_org_isolation.
"""
from __future__ import annotations

import re
import time
import zlib
from email import message_from_string
from types import SimpleNamespace

import pytest
from fastapi.routing import APIRoute

from app import app
from services.portal import reader
from shared import csv_safe
from shared.auth import middleware
from shared.domain.enums import DocumentType
from tests.test_auth_middleware import _auth, _fresh_cache, client, repos  # noqa: F401
from tests.test_trade_documents import _full_trade, _gen, _html, deal  # noqa: F401

# -- every address of the app ------------------------------------------------------------------

OPEN = {  # what a stranger may call, and why
    "POST /shield-link/qc/webhook", "POST /shield-link/freight/webhook", "POST /shield-link/carrier/maersk/webhook",  # signed by the sender
    "POST /escrow-guard/webhooks/escrow-funded", "POST /escrow-guard/webhooks/payout", "POST /escrow-guard/webhooks/tazapay",
    "POST /escrow-guard/webhooks/escrow-com", "POST /email-processor/inbound/sendgrid", "POST /email-processor/inbound/mailgun",
    "POST /hitl-approval/webhooks/telegram", "GET /whatsapp/webhook", "POST /whatsapp/webhook",
    "GET /p/{deal_id}/{role}/{sig}", "POST /p/{deal_id}/{role}/{sig}/files", "POST /p/{deal_id}/{role}/{sig}/{action}",  # the signed link is the key
    "GET /p/{deal_id}/{role}/{sig}/doc/{doc}", "GET /escrow-guard/proof/{escrow_id}/{tranche_id}",
    "GET /trade-min/unsubscribe", "POST /trade-min/unsubscribe",
    "GET /request", "POST /request", "GET /request/confirm/{request_id}/{sig}", "POST /request/confirm/{request_id}/{sig}"}  # the request page


def _routes(routes):
    for r in routes:
        if isinstance(r, APIRoute):
            yield from (f"{m} {r.path}" for m in r.methods - {"HEAD", "OPTIONS"})
        elif hasattr(r, "original_router"):  # newer FastAPI keeps included routers whole
            yield from _routes(r.original_router.routes)


ROUTES = sorted(set(_routes(app.routes)))
LIVENESS = {r for r in ROUTES if re.fullmatch(r"GET (/[a-z-]+)?/health", r)}


def _call(client, route, headers=None):  # noqa: F811
    method, path = route.split(" ", 1)
    return client.request(method, re.sub(r"\{[^}]*\}", "x", path), headers=headers)


def test_a_stranger_gets_in_nowhere(client, monkeypatch):  # noqa: F811
    monkeypatch.setenv("RATE_LIMIT_PUBLIC_PER_MINUTE", "0")
    assert len(ROUTES) > 390 and OPEN <= set(ROUTES)
    let_in = [r for r in ROUTES if r not in OPEN | LIVENESS and _call(client, r).status_code != 401]
    assert let_in == []


def test_a_company_user_reaches_only_its_deal_list(client):  # noqa: F811
    allowed = OPEN | LIVENESS | {f"{m} {p}" for m, p in middleware._NON_PORTLESS_ALLOWED}
    org = _auth("tok-org")
    assert [r for r in ROUTES if r not in allowed and _call(client, r, org).status_code != 403] == []
    signed = [r for r in OPEN if r.startswith("POST") and "webhook" in r and "whatsapp" not in r]
    assert [r for r in signed if _call(client, r, org).status_code != 403] == []


@pytest.mark.parametrize("method, path", [
    ("GET", "/hitl-approval/approvals/health"), ("DELETE", "/trade-min/suppliers/health"), ("PUT", "/deals/compliance/dgft-denied/health"),
    ("GET", "/trade-min/buyers/x/escrow-guard/proof/x/profile"), ("GET", "/automation/view/whatsapp/webhook"),
    ("POST", "/automation/view/escrow-guard/webhooks/payout"), ("POST", "/trade-min/buyers/x/trade-min/unsubscribe"),
    ("GET", "/docsx"), ("POST", "/deals/health"), ("GET", "//deals"), ("GET", "/deals/%2e%2e/health/x"), ("GET", "/requestx"), ("GET", "/px"),
    ("POST", "/automation/view/scheduled/timer")])
def test_a_path_that_only_looks_public_is_not(client, method, path):  # noqa: F811
    assert client.request(method, path).status_code == 401


def test_behind_a_prefix_the_public_doors_are_the_same():
    def at(path, root):
        return middleware._route(SimpleNamespace(url=SimpleNamespace(path=path), scope={"root_path": root}))
    assert at("/api/portless/health", "/api/portless") == "/health" and at("/deals", "") == "/deals"
    assert at("/api/portlessx/health", "/api/portless") == "/api/portlessx/health"


def test_a_stranger_cannot_send_a_huge_body(client):  # noqa: F811
    r = client.post("/request", content=b"x", headers={"content-length": str(middleware.MAX_ANONYMOUS_BYTES + 1)})
    assert r.status_code == 413


@pytest.mark.parametrize("header", ["Basic dG9rLXN0YWZm", "Bearer", "Bearer ", "tok-staff", "Bearer null", "Bearer eyJhbGciOiJub25lIn0.e30."])
def test_a_made_up_sign_in_is_refused(client, header):  # noqa: F811
    assert client.get("/deals", headers={"Authorization": header}).status_code == 401
    assert client.get("/deals", headers={"X-User-Id": "USR-STAFF", "X-User-Email": "admin@portless.io"}).status_code == 401


# -- files -------------------------------------------------------------------------------------

def _pdf(*contents: bytes, forms: dict[bytes, bytes] | None = None) -> bytes:
    """A small PDF: one page per content stream; ``forms`` are drawings a page can call by name."""
    def stream(data: bytes, head: bytes = b"") -> bytes:
        packed = zlib.compress(data, 9)
        return b"<<" + head + b"/Length %d/Filter/FlateDecode>>stream\n" % len(packed) + packed + b"\nendstream"
    first = 4
    names = list(forms or {})
    refs = b"".join(b"/" + n + b" %d 0 R" % (first + i) for i, n in enumerate(names))
    use = b"/Resources<</Font<</F 3 0 R>>/XObject<<" + refs + b">>>>"
    body = [stream(d, b"/Type/XObject/Subtype/Form/BBox[0 0 9 9]" + use) for d in (forms or {}).values()]
    kids = []
    for data in contents:
        kids.append(b"%d 0 R" % (first + len(body)))
        body += [b"<</Type/Page/Parent 2 0 R/MediaBox[0 0 9 9]" + use + b"/Contents %d 0 R>>" % (first + len(body) + 1), stream(data)]
    objs = [b"<</Type/Catalog/Pages 2 0 R>>", b"<</Type/Pages/Count %d/Kids[%s]>>" % (len(kids), b" ".join(kids)),
            b"<</Type/Font/Subtype/Type1/BaseFont/Helvetica>>", *body]
    out, at = b"%PDF-1.4\n", []
    for i, o in enumerate(objs, 1):
        at.append(len(out))
        out += b"%d 0 obj" % i + o + b"endobj\n"
    table = b"".join(b"%010d 00000 n \n" % a for a in at)
    return (out + b"xref\n0 %d\n0000000000 65535 f \n" % (len(objs) + 1) + table
            + b"trailer<</Size %d/Root 1 0 R>>\nstartxref\n%d\n%%%%EOF" % (len(objs) + 1, len(out)))


def test_a_small_pdf_that_unpacks_into_hours_of_work_is_left_to_a_person(monkeypatch):
    monkeypatch.setattr(reader, "MAX_READ_SECONDS", 1.0)
    assert reader.pdf_text(_pdf(b"BT /F 1 Tf (Order D-1) Tj ET")) == "Order D-1"
    calls = {b"A%d" % i: (b"/A%d Do " % (i + 1)) * 30 for i in range(6)} | {b"A6": b"BT /F 1 Tf (x) Tj ET"}
    for bomb in (_pdf(b"q Q " * 5_000_000), _pdf(b"/A0 Do", forms=calls), _pdf(*[b"q Q " * 100_000] * 20)):
        assert len(bomb) < 60_000
        start = time.monotonic()
        assert reader.pdf_text(bomb) is None
        assert time.monotonic() - start < 6


@pytest.mark.parametrize("data", [b"<html><script>alert(1)</script>", b"<svg onload=alert(1)>", b"PK\x03\x04", b"MZ", b" %PDF-1.4", b""],
                         ids=["html", "svg", "zip", "exe", "shifted-pdf", "empty"])
def test_only_pictures_and_pdf_are_taken(data):
    from services.portal import files
    assert files.kind_of(data) is None


@pytest.mark.parametrize("name", ["../../app.py", "..\\..\\x.exe", "a\r\nSet-Cookie: x=1.pdf", "\u202efdp.exe", "/etc/passwd", "<script>.pdf", ""])
def test_a_file_name_is_only_a_name(name):
    from services.portal import files
    clean = files._clean(name, "application/pdf")
    assert re.fullmatch(r"[A-Za-z0-9 _.-]+\.pdf", clean) and "/" not in clean and not clean.startswith(".")


# -- names written by outsiders ----------------------------------------------------------------

EVIL = "<img src=x onerror=alert(1)>"


@pytest.mark.parametrize("doc_type", [t for t in DocumentType if t != DocumentType.PROFORMA_INVOICE], ids=lambda t: t.value)
async def test_a_company_name_never_becomes_code_in_a_document(deal, tmp_path, doc_type):  # noqa: F811
    for p in deal.parties:
        p.legal_name, p.address = f"{p.role.value} {EVIL}", f"Street {EVIL}"
    await _full_trade(deal)
    html = _html(tmp_path, await _gen(doc_type, refund_amount=500.0 if doc_type == DocumentType.CREDIT_NOTE else None))
    assert "<img" not in html


def test_nor_in_the_evidence_pack():
    from shared.orchestration import evidence
    row = {"legal_name": EVIL, "evidence_url": "javascript:alert(1)", "doc_id": EVIL}
    html = evidence.render_evidence_html({"deal_id": EVIL, "parties": [row], "screening": [row], "documents": [row], "deal": {"status": EVIL}})
    assert "<img" not in html and "href='javascript" not in html


@pytest.mark.parametrize("field", ["subject", "to_address"])
def test_a_line_break_adds_no_mail_header(field):
    from services.email_gateway import sender
    from services.email_gateway.schemas import SendEmailRequest
    values = {"to_address": "a@b.test", "subject": "Order", "body": "x", "email_id": "", "negotiation_id": "", "round_no": 0}
    try:
        raw = sender._build_mime(SendEmailRequest(**{**values, field: values[field] + "\r\nBcc: thief@x.test"}), "").as_string()
    except ValueError:  # refused outright (HeaderParseError is one)
        return
    except Exception as exc:  # noqa: BLE001
        assert "header" in str(exc).lower()
        return
    assert message_from_string(raw)["Bcc"] is None


# -- exports -----------------------------------------------------------------------------------

@pytest.mark.parametrize("value, written", [
    ("=HYPERLINK(1)", "'=HYPERLINK(1)"), ("@SUM(A1)", "'@SUM(A1)"), ("+cmd|' /C calc'!A0", "'+cmd|' /C calc'!A0"), ("-2+3+cmd", "'-2+3+cmd"),
    (" =1+1", "' =1+1"), ("\t=1", "'\t=1"), ("+971 4 123-4567", "+971 4 123-4567"), ("-120.50", "-120.50"), ("=1", "'=1"), ("Gulf = Foods", "Gulf = Foods"),
    ("", ""), (None, None), (-5, -5)], ids=str)
def test_a_cell_is_never_a_formula(value, written):
    assert csv_safe.cell(value) == written


def test_the_exports_use_it():
    from services.escrow_guard import journal
    from services.trade_min import directory_bulk
    from services.trade_min.schemas import CounterpartyRecord
    from tests.factories import make
    assert ",'=1+1," in directory_bulk.to_csv([make(CounterpartyRecord, id="b1", role="buyer", name="=1+1", relationship=None, validation=None)])
    entry = make(journal.JournalEntry, seq=1, at=None, event="payout", debit="a", credit="b", amount=5.0, currency="USD", ref="=2+2", memo="@x")
    book = make(journal.DealJournal, deal_id="D-1", entries=[entry])
    assert "'=2+2,'@x" in journal.journal_csv(book) and ",'=2+2," in journal.accounting_csv([book], "zoho")
