"""Prices in a counterparty's own words, written out as USD or INR per metric ton.

Trade e-mails name prices per kg, per quintal or per pound, as a total for the lot, with
European or spaced thousands, or in a currency PortLess does not trade in. Every reader of
prices (negotiation replies, RFQ quotes, buyer requirements, PI acceptances) works on a
figure per metric ton, so the text is written out once, here, before it is read:

  "USD 1.22 per kg"            → "USD 1220 per MT"
  "Rs. 8,640 per quintal"      → "Rs. 86400 per MT"
  "1.225,00 USD/MT"            → "1225.00 USD/MT"
  "USD 1 225"                  → "USD 1225"
  "18,000 USD for 20 MT"       → "900 USD per MT"
  "USD 24,500 total"           → per MT when the quantity is known, else left out
  "AED 4,500 per tonne"        → left out: a person reads it

A figure that cannot be turned into a price per metric ton is left out rather than guessed,
so the e-mail goes to a person. Pure text work: no model, no rate look-up.
"""
from __future__ import annotations

import re

_CUR = r"(?:US\$|USD|\$|₹|INR|Rs\.?|rupees?|dollars?)"
_NUM = r"\d[\d,]*(?:\.\d+)?"
_MT = r"(?:MTs?|M/T|TM|metric\s+ton(?:ne)?s?|ton(?:ne)?s?)"
FOREIGN = (r"(?:AED|EUR|GBP|SAR|QAR|OMR|KWD|BHD|JPY|CNY|RMB|SGD|MYR|IDR|VND|THB|PHP|BDT|LKR|PKR|NPR|AUD|NZD|CHF|"
           r"ZAR|KES|NGN|GHS|TZS|EGP|RUB|BRL|MXN|Dhs?\.?|dirhams?|riyals?|euros?|pounds?\s+sterling|€|£|¥)")

_EURO_THOUSANDS = re.compile(r"(?<![\d.,])(\d{1,3}(?:\.\d{3})+),(\d{1,2})(?!\d)")
_DOT_THOUSANDS_BEFORE = re.compile(rf"({_CUR}\s*)(\d{{1,3}}(?:\.\d{{3}})+)(?![\d,.]*\d)(?=\s*(?:/|per|por|par|pro|the)?\s*{_MT}\b)", re.IGNORECASE)
_DOT_THOUSANDS_AFTER = re.compile(rf"(?<![\d.,])(\d{{1,3}}(?:\.\d{{3}})+)(?=\s*{_CUR}\s*(?:/|per|por|par|pro)\s*{_MT}\b)", re.IGNORECASE)
_SPACED = re.compile(rf"(?<![\d.,])(\d{{1,3}}(?:[ \u00a0\u202f]\d{{3}})+)(?=(?:[.,]\d{{1,2}})?(?!\d)\s*(?:{_CUR}|/|per\b))", re.IGNORECASE)
_SPACED_AFTER_CUR = re.compile(rf"({_CUR}\s*)(\d{{1,3}}(?:[ \u00a0\u202f]\d{{3}})+)(?!\d)", re.IGNORECASE)
_FOREIGN_FIGURE = re.compile(rf"(?:\b{FOREIGN}|[€£¥])\s*{_NUM}(?:\s*(?:/|per)\s*[A-Za-z]+(?:\s+tons?)?)?"
                             rf"|{_NUM}\s*{FOREIGN}(?![A-Za-z])(?:\s*(?:/|per)\s*[A-Za-z]+(?:\s+tons?)?)?", re.IGNORECASE)

_UNITS: list[tuple[str, float]] = [
    (r"(?:kgs?|kilos?|kilogram(?:me)?s?)", 1000.0),
    (r"(?:quintals?|qtls?|100\s*kgs?)", 10.0),
    (r"(?:lbs?|pounds?)", 2204.62),
]
_PER_UNIT = [(re.compile(rf"(?P<cur>{_CUR}\s*)?(?<![\d.,])(?P<num>{_NUM})(?P<after>\s*{_CUR})?\s*(?:/|per|a|each)\s*{unit}\b", re.IGNORECASE), factor)
             for unit, factor in _UNITS]

_QUANTITY = re.compile(rf"\b(\d[\d,]*(?:\.\d+)?)\s*{_MT}\b(?!\s*(?:per|/|a)\s*month)", re.IGNORECASE)
_FOR_LOT = re.compile(
    rf"(?P<cur>{_CUR}\s*)?(?<![\d.,])(?P<num>{_NUM})(?P<after>\s*{_CUR})?(?![\d.,]*\d|\s*(?:/|per)\b)\s*"
    rf"(?:\(?(?:in\s+)?total\)?\s*)?for\s+(?:all\s+|the\s+)?(?P<qty>{_NUM})\s*{_MT}\b", re.IGNORECASE)
_TOTAL_AFTER = re.compile(
    rf"(?P<cur>{_CUR}\s*)?(?<![\d.,])(?P<num>{_NUM})(?P<after>\s*{_CUR})?(?!\s*(?:/|per)\b)\s*"
    r"(?:in\s+total|total|altogether|in\s+all|lump\s*sum|(?:for|on)\s+the\s+(?:whole\s+|entire\s+|full\s+)?(?:lot|order|shipment|container|quantity))\b",
    re.IGNORECASE)
_TOTAL_BEFORE = re.compile(
    rf"\b(?P<word>(?:grand\s+)?total(?:\s+(?:value|amount|price|sum|of|is|comes\s+to))*\s*[:=]?\s*)(?P<cur>{_CUR}\s*)?(?P<num>{_NUM})(?P<after>\s*{_CUR})?"
    rf"(?![\d.,]*\d|\s*(?:/|per\b|{_MT}\b|kgs?\b|bags?\b|containers?\b|boxes\b|days?\b|%|x\b))",
    re.IGNORECASE)
_EURO_CENTS = re.compile(r"(?<![\d.,])(\d{1,6}),(\d{2})(?![\d,])")
# "USD 1,200 for 20 MT" is a price per tonne; "USD 18,000 for 20 MT" is what the lot costs.
_LOT_FROM_USD = 10_000.0
LEFT_OUT = "[amount for a person to read]"


def _f(text: str) -> float:
    return float(text.replace(",", ""))


def _plain(value: float) -> str:
    return f"{value:.2f}".rstrip("0").rstrip(".")


_CODES = {"dh": "AED", "dhs": "AED", "dirham": "AED", "dirhams": "AED", "riyal": "SAR", "riyals": "SAR", "euro": "EUR", "euros": "EUR",
          "€": "EUR", "£": "GBP", "pounds sterling": "GBP", "¥": "JPY", "rmb": "CNY"}


def foreign_amounts(text: str | None) -> list[tuple[str, float]]:
    """Amounts named in another currency, per metric ton where a unit is given: ``[("AED", 4500.0)]``."""
    out: list[tuple[str, float]] = []
    for m in _FOREIGN_FIGURE.finditer(per_mt(text, keep_unknown=True)):
        code = re.search(rf"{FOREIGN}", m.group(0), re.IGNORECASE)
        number = re.search(_NUM, m.group(0))
        if code and number:
            name = code.group(0).lower().rstrip(".")
            out.append((_CODES.get(name, name.upper()), _f(number.group(0))))
    return out


def names_foreign_currency(text: str | None) -> bool:
    """The sender names an amount in a currency other than USD or INR."""
    return bool(_FOREIGN_FIGURE.search(text or ""))


def numbers(text: str) -> str:
    """European and spaced thousands written plainly; nothing else changes."""
    t = _EURO_THOUSANDS.sub(lambda m: m.group(1).replace(".", "") + "." + m.group(2), text)
    t = _EURO_CENTS.sub(r"\1.\2", t)
    t = _DOT_THOUSANDS_BEFORE.sub(lambda m: m.group(1) + m.group(2).replace(".", ""), t)
    t = _DOT_THOUSANDS_AFTER.sub(lambda m: m.group(1).replace(".", ""), t)
    t = _SPACED_AFTER_CUR.sub(lambda m: m.group(1) + re.sub(r"\s", "", m.group(2)), t)
    return _SPACED.sub(lambda m: re.sub(r"\s", "", m.group(1)), t)


def per_mt(text: str | None, *, quantity_mt: float | None = None, keep_unknown: bool = False) -> str:
    """``text`` with every price per metric ton. ``quantity_mt`` = the order's quantity, used for a
    total when the text names none. ``keep_unknown`` leaves a figure that cannot be converted in the
    text (a check that must notice any differing figure) instead of taking it out."""
    if not text:
        return ""
    t = numbers(text)
    if not keep_unknown:
        t = _FOREIGN_FIGURE.sub(LEFT_OUT, t)

    def unit(factor: float):
        return lambda m: f"{m.group('cur') or ''}{_plain(_f(m.group('num')) * factor)}{m.group('after') or ''} per MT"

    for pattern, factor in _PER_UNIT:
        t = pattern.sub(unit(factor), t)

    named = _QUANTITY.search(t)
    known = _f(named.group(1)) if named else quantity_mt

    def for_lot(m: re.Match[str]) -> str:
        amount, qty = _f(m.group("num")), _f(m.group("qty"))
        if amount < _LOT_FROM_USD and "total" not in m.group(0).lower() or not qty:
            return m.group(0)
        return f"{m.group('cur') or ''}{_plain(amount / qty)}{m.group('after') or ''} per MT for {m.group('qty')} MT"

    def total(m: re.Match[str]) -> str:
        if known:
            return f"{m.group('cur') or ''}{_plain(_f(m.group('num')) / known)}{m.group('after') or ''} per MT"
        return m.group(0) if keep_unknown else LEFT_OUT

    t = _FOR_LOT.sub(for_lot, t)
    t = _TOTAL_AFTER.sub(total, t)
    return _TOTAL_BEFORE.sub(total, t)
