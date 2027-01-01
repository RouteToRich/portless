"""Reads the PDF files the other side sends and compares them with the order.

Code does the comparing, field by field, and only differences are reported. The text of a file is
data: it never reaches a model, decides nothing and is not kept. A scan without text and a photo
cannot be read here; the row then says that a person has to look.
"""
from __future__ import annotations

import asyncio
import io
import logging
import re
import time
from contextlib import nullcontext
from datetime import date, datetime
from typing import Any

from shared.orchestration import document_check as dc

logger = logging.getLogger(__name__)

MAX_PAGES, MAX_TEXT, MAX_SECONDS = 25, 60_000, 20.0
MAX_UNPACKED, MAX_READ_SECONDS = 2_000_000, 5.0

KINDS: tuple[tuple[str, str, str], ...] = (
    # (kind, name shown, words that name it); the first match in the head of the document wins
    ("shipping_bill", "Shipping bill", r"shipping\s+bill|let\s+export\s+order"),
    ("bill_of_lading", "Bill of lading", r"bill\s+of\s+lading|\bB/L\b|sea\s*waybill"),
    ("phytosanitary", "Phytosanitary certificate", r"phytosanitary"),
    ("fumigation", "Fumigation certificate", r"fumigation"),
    ("certificate_of_origin", "Certificate of origin", r"certificate\s+of\s+origin|country\s+of\s+origin\s+certificate"),
    ("test_report", "Test report", r"test\s+report|certificate\s+of\s+analysis|analysis\s+report|laborator"),
    ("inspection_report", "Inspection report", r"inspection\s+(?:report|certificate)"),
    ("packing_list", "Packing list", r"packing\s+list"),
    ("import_permit", "Import permit", r"import\s+(?:permit|licen[cs]e)"),
    ("invoice", "Invoice", r"\binvoice\b"),
    ("order", "Purchase order", r"purchase\s+order"),
)
NAMES = {k: name for k, name, _ in KINDS}
_WITH_BOXES = ("packing_list", "bill_of_lading", "shipping_bill")
_WITH_QUANTITY = (*_WITH_BOXES, "invoice", "order", "certificate_of_origin", "phytosanitary")
_HS = re.compile(r"\b(?:HSN?|ITC|CTH|RITC|tariff)\b[^\n\d]{0,30}(\d{4}(?:[ .]?\d{2}){0,3})\b", re.IGNORECASE)
_REF = re.compile(r"\b(P[OI]-[A-Z0-9]{6,20})\b")
_VALID = re.compile(r"\b(?:valid\s+(?:until|till|up\s*to|upto|to)|expiry(?:\s+date)?|expires(?:\s+on)?|date\s+of\s+expiry)\s*[:\-]?\s*"
                    r"(\d{4}-\d{2}-\d{2}|\d{1,2}[./-]\d{1,2}[./-]\d{4}|\d{1,2}[ -][A-Za-z]{3,9}[ -,]+\d{4})", re.IGNORECASE)
_PERCENT = re.compile(r"(\d+(?:\.\d+)?)\s*%")
_AT_LEAST = re.compile(r"\bmin|at\s+least|≥|>|above|purity|protein|curcumin|oil", re.IGNORECASE)
_AT_MOST = re.compile(r"\bmax|at\s+most|up\s+to|≤|<|below|moisture|impurit|foreign|broken|ash|defect", re.IGNORECASE)


def _limited() -> Any:
    """No part of a PDF may unpack beyond MAX_UNPACKED. pypdf 7 takes the limit as a configuration and
    refuses every file when the old constant was changed; pypdf 5 and 6 know only the constant."""
    import pypdf
    from pypdf import filters
    if hasattr(pypdf, "apply_configuration"):
        return pypdf.apply_configuration(zlib_maximum_output_length=MAX_UNPACKED, lzw_maximum_output_length=MAX_UNPACKED,
                                         run_length_maximum_output_length=MAX_UNPACKED)
    filters.ZLIB_MAX_OUTPUT_LENGTH = MAX_UNPACKED
    return nullcontext()


def pdf_text(data: bytes) -> str | None:
    """The text of a PDF; empty for a scan, None when the file cannot be opened."""
    from pypdf import PdfReader
    # A few kilobytes can unpack into work for minutes: no part may unpack beyond MAX_UNPACKED, and the
    # reading itself stops after MAX_READ_SECONDS (nested parts included). Such a file goes to a person.
    until = time.monotonic() + MAX_READ_SECONDS

    def in_time(*_: Any) -> None:
        if time.monotonic() > until:
            raise TimeoutError("too much work in one file")
    try:
        with _limited():
            reader = PdfReader(io.BytesIO(data), strict=False)
            if reader.is_encrypted and not reader.decrypt(""):
                return None
            parts: list[str] = []
            for page in reader.pages[:MAX_PAGES]:
                in_time()
                contents = page.get_contents()
                if contents is not None and len(contents.get_data()) > MAX_UNPACKED:
                    return None
                parts.append(page.extract_text(visitor_operand_before=in_time) or "")
                in_time()  # pypdf swallows the stop inside a nested part
                if sum(map(len, parts)) > MAX_TEXT:
                    break
    except Exception as exc:  # noqa: BLE001 - any broken file is "cannot be opened"
        logger.info("Portal reader: a PDF could not be opened (%s)", type(exc).__name__)
        return None
    text = re.sub(r"[0-9,]{25,}", " ", "\n".join(parts)[:MAX_TEXT])  # no real figure is that long
    return re.sub(r"[ \t]+", " ", text).strip()


def kind_of(text: str) -> str:
    """What the document calls itself: the name that comes first in it."""
    found = [(m.start(), k) for k, _, words in KINDS if (m := re.search(words, text[:3000], re.IGNORECASE))]
    return min(found)[1] if found else "other"


def _date(raw: str) -> date | None:
    raw = " ".join(re.sub(r"[-,./]", " ", raw).split())
    for fmt in ("%Y %m %d", "%d %m %Y", "%d %b %Y", "%d %B %Y"):
        try:
            return datetime.strptime(raw, fmt).date()
        except ValueError:
            continue
    return None


def _spec_limits(spec: dict[str, Any], text: str) -> tuple[list[dict[str, Any]], int]:
    """A test result against a limit agreed as a percentage ("moisture 12% max")."""
    out, ok = [], 0
    for key, value in spec.items():
        wanted = str(value)
        limit = _PERCENT.search(wanted)
        name = key.replace("_", " ")
        for word in ("pct", "percent", "max", "min"):
            name = re.sub(rf"\b{word}\b", "", name).strip()
        if limit is None or len(name) < 3:
            continue
        found = re.search(rf"\b{re.escape(name)}\b[^\n%]{{0,60}}?(\d+(?:\.\d+)?)\s*%", text, re.IGNORECASE)
        if found is None:
            continue
        got, bound, said = float(found.group(1)), float(limit.group(1)), f"{key} {wanted}".replace("_", " ")
        lower = bool(re.search(r"\bmin|at\s+least|≥|>|above", said, re.IGNORECASE))
        upper = bool(re.search(r"\bmax|at\s+most|up\s+to|≤|<|below", said, re.IGNORECASE))
        if not lower and not upper:
            lower, upper = bool(_AT_LEAST.search(said)), bool(_AT_MOST.search(said))
        if lower == upper:
            continue  # the agreed value does not say which way it counts
        if (lower and got < bound) or (upper and got > bound):
            out.append({"field": "spec", "name": name, "expected": wanted[:80], "found": f"{got:g}%"})
        else:
            ok += 1
    return out, ok


def compare(kind: str, text: str, order: dict[str, Any], *, today: date | None = None) -> tuple[list[dict[str, Any]], int]:
    """Pure: (differences, how many facts were found equal). What the document does not mention is no
    difference. ``staff_only`` ones are not for the sender's eyes."""
    diffs: list[dict[str, Any]] = []
    same = 0

    def judge(ok: bool, field: str, expected: Any, found: Any, **more: Any) -> None:
        nonlocal same
        if ok:
            same += 1
        else:
            diffs.append({"field": field, "expected": str(expected)[:120], "found": str(found)[:120], **more})

    words = dc._norm(text)
    hs = re.sub(r"\D", "", str(order.get("hs_code") or ""))[:6]
    codes = [re.sub(r"\D", "", c) for c in _HS.findall(text)]
    ours = [re.sub(r"\D", "", str(c))[:6] for c in order.get("hs_codes") or []] or [hs]
    if hs and codes:
        judge(any(c[:6] == h[: len(c[:6])] for c in codes for h in ours), "hs_code", ", ".join(dict.fromkeys(ours)), codes[0])
    product = [w for w in dc._norm(order.get("product")).split() if len(w) > 3]
    if any(w in words for w in product):
        same += 1

    qty = float(order.get("quantity_mt") or 0)
    if qty and kind in _WITH_QUANTITY:
        stated = [dc._num(m) or 0 for m in dc._MT.findall(text)] + [(dc._num(m) or 0) / 1000 for m in dc._KG.findall(text)]
        stated = [s for s in stated if s >= qty * 0.05]  # the weight of one bag is not the quantity
        if stated:
            fits = any(abs(s - qty) / qty * 100 <= dc._tolerance() for s in (*stated, sum(set(stated))))
            judge(fits, "quantity", f"{qty:g} MT", f"{max(stated):g} MT")

    total = float(order.get("total_usd") or 0)
    if total and kind == "invoice":
        amounts = [x for m in dc._USD.findall(text) if (x := dc._num(m))]
        if amounts:
            judge(any(abs(x - total) / total <= 0.01 for x in amounts), "total", f"USD {total:,.2f}", f"USD {max(amounts):,.2f}")

    ref = str(order.get("ref") or "")
    refs = [r for r in _REF.findall(text) if r[:3] == ref[:3]]
    if ref and refs:
        judge(ref in refs, "order_number", ref, refs[0])

    boxes = {str(c).replace(" ", "").upper() for c in order.get("containers") or []}
    seen = {c.replace(" ", "") for c in dc._CONTAINER.findall(text.upper())}
    if boxes and seen and kind in _WITH_BOXES:
        judge(boxes == seen, "containers", ", ".join(sorted(boxes)), ", ".join(sorted(seen)))
        seals = [str(s).upper() for s in order.get("seals") or []]
        missing = [s for s in seals if s not in text.upper()]
        if seals and re.search(r"\bseal", text, re.IGNORECASE):
            judge(not missing, "seals", ", ".join(seals), ", ".join(s for s in seals if s not in missing) or "-")

    if kind == "test_report":
        broken, held = _spec_limits(order.get("spec") or {}, text)
        diffs += broken
        same += held

    valid = _VALID.search(text)
    until = _date(valid.group(1)) if valid else None
    if until and kind != "invoice" and until < (today or date.today()):
        diffs.append({"field": "expired", "expected": "", "found": f"{until:%Y-%m-%d}"})

    for name in order.get("never_name") or []:
        core = [w for w in dc._norm(name).split() if len(w) > 3][:2]
        if core and all(w in words for w in core):
            diffs.append({"field": "names_other_side", "expected": "", "found": str(name)[:120], "staff_only": True})
    return diffs, same


def read(data: bytes, mime: str, order: dict[str, Any]) -> dict[str, Any]:
    """``status``: fits | differs | look (a person) | photo."""
    if mime != "application/pdf":
        return {"status": "photo"}
    text = pdf_text(data)
    if text is None:
        return {"status": "look", "why": "cannot_open"}
    if len(text) < 40:
        return {"status": "look", "why": "scan"}
    kind = kind_of(text)
    diffs, same = compare(kind, text, order)
    if diffs:
        return {"status": "differs", "kind": kind, "differences": diffs}
    return {"status": "fits", "kind": kind} if same else {"status": "look", "kind": kind, "why": "not_this_order"}


async def order_facts(page: Any) -> dict[str, Any]:
    """What a document of this sender must say. Only facts that sender knows, so telling it a
    difference tells it nothing new."""
    from shared.documents.facts import deal_facts
    from shared.orchestration import supplier_legs
    from shared.product_spec import agreed_spec

    from . import links
    f = await deal_facts(page.deal_id, page.deal)
    from shared.orchestration import order_lines
    out: dict[str, Any] = {"hs_code": f["hs_code"], "product": f["product"], "quantity_mt": f["quantity_mt"]}
    if order_lines.lines_of(page.deal):
        out.update(hs_codes=order_lines.codes(page.deal), product=order_lines.names(page.deal))
    if page.side == links.BUYER:
        pi = f["pi"]
        return {**out, "total_usd": getattr(pi, "total_value", None) if f["currency"] == "USD" else None,
                "ref": getattr(pi, "pi_id", None)}
    out["spec"] = agreed_spec(page.deal)
    if page.side == links.SUPPLIER:
        po, leg = f["po"], supplier_legs.leg(page.deal, page.leg_id) if page.leg_id else None
        if leg is not None:
            from services.dealmaker.repository import get_repository  # type: ignore[import]
            po = await get_repository().get_po(leg.po_id) if leg.po_id else None
            out["quantity_mt"] = leg.quantity_mt
        else:
            out.update(containers=f["container_numbers"], seals=f["seal_numbers"])
        if po is not None:
            out.update(total_usd=po.total_value if po.currency == "USD" else None, ref=po.po_id, quantity_mt=po.quantity_mt)
        return out
    out.update(quantity_mt=f["shipped_quantity_mt"], containers=f["container_numbers"], seals=f["seal_numbers"])
    if page.side == links.FREIGHT:
        # a bill of lading goes to the buyer, who must not learn who the supplier is
        out["never_name"] = [n for n in [f["supplier"].get("legal_name"), *[x.company_name for x in page.deal.supplier_legs]] if n]
    return out


async def examine(page: Any, data: bytes, mime: str) -> dict[str, Any]:
    """Never raises: a file that cannot be judged is kept and shown to a person."""
    try:
        order = await order_facts(page) if mime == "application/pdf" else {}
        return await asyncio.wait_for(asyncio.to_thread(read, data, mime, order), MAX_SECONDS)
    except Exception as exc:  # noqa: BLE001
        logger.warning("Portal reader: a file of %s was not read: %s", page.deal_id, type(exc).__name__)
        return {"status": "look", "why": "cannot_open"}


def open_points(files: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Files that still need something: they differ or a person must look, nobody has settled them, and
    no later file of the same kind fits."""
    out = []
    for i, f in enumerate(files):
        r = f.get("reading") or {}
        if r.get("status") not in ("differs", "look") or f.get("settled_by"):
            continue
        later = [x.get("reading") or {} for x in files[i + 1:] if x.get("by") == f.get("by")]
        if r.get("kind") and any(x.get("status") == "fits" and x.get("kind") == r["kind"] for x in later):
            continue
        out.append(f)
    return out
