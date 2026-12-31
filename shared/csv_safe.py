"""Spreadsheet programs run a cell that starts with "=", "+", "-" or "@" as a formula. Names, notes and
references in our exports come from outside, so such a cell gets a leading apostrophe and stays text.
Plain numbers and phone numbers stay as they are.
"""
from __future__ import annotations

import re
from collections.abc import Iterable
from typing import Any

_NUMBER = re.compile(r"[+-]?[\d\s().,/-]*\d[\d\s().,/-]*")


def cell(value: Any) -> Any:
    if not isinstance(value, str) or not value.lstrip()[:1] or value.lstrip()[0] not in "=+-@":
        return "'" + value if isinstance(value, str) and value[:1] in ("\t", "\r") else value
    return value if _NUMBER.fullmatch(value) and value.lstrip()[0] in "+-" else "'" + value


def row(values: Iterable[Any]) -> list[Any]:
    return [cell(v) for v in values]
