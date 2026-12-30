"""The private pages in the reader's language.

The English sentence is the key; ``lang/<code>.json`` holds the translation. A sentence without a
translation shows in English, never as a code. Contracts, invoices and figures stay as they are: the
English document is the one that counts, and the page says so. Adding a language is one more file.
"""
from __future__ import annotations

import json
import re
from contextvars import ContextVar
from datetime import date, datetime
from functools import cache
from pathlib import Path
from typing import Any

from markupsafe import Markup, escape

LANGUAGES = {"en": "English", "ar": "العربية", "hi": "हिन्दी", "ta": "தமிழ்"}
_RIGHT_TO_LEFT = ("ar",)
_DIR = Path(__file__).parent / "lang"
_current: ContextVar[str] = ContextVar("portal_language", default="en")


def use(lang: str | None) -> str:
    """The language for the rest of this request."""
    lang = lang if lang in LANGUAGES else "en"
    _current.set(lang)
    return lang


def current() -> str:
    return _current.get()


def direction(lang: str | None = None) -> str:
    return "rtl" if (lang or current()) in _RIGHT_TO_LEFT else "ltr"


@cache
def table(lang: str) -> dict[str, str]:
    path = _DIR / f"{lang}.json"
    return json.loads(path.read_text(encoding="utf-8")) if path.is_file() else {}


def t(text: str, lang: str | None = None, **values: Any) -> str:
    out = table(lang or current()).get(text, text)
    return out.format(**values) if values else out


def bold(text: str, **values: Any) -> Markup:
    """For templates: the sentence escaped, its values in bold."""
    return Markup(str(escape(t(text))).format(**{k: Markup("<b>{}</b>").format(v) for k, v in values.items()}))


def day(value: Any) -> str:
    """``12 Jan 2027`` from a date, a datetime or ISO text; anything else as it is."""
    if not value:
        return ""
    if isinstance(value, str):
        try:
            value = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return value[:40]
    assert isinstance(value, date)
    return f"{value.day} {t(f'{value:%b}')} {value.year}"


def from_browser(header: str | None) -> str | None:
    """The first language of the browser we have, by its own order of preference."""
    ranked = []
    for i, part in enumerate((header or "")[:300].split(",")):
        m = re.fullmatch(r"\s*([a-zA-Z]{2,3})(?:-[\w-]+)?\s*(?:;\s*q=([01](?:\.\d{1,3})?))?\s*", part)
        if m and m.group(1).lower() in LANGUAGES:
            ranked.append((-float(m.group(2) or 1), i, m.group(1).lower()))
    return min(ranked)[2] if ranked else None
