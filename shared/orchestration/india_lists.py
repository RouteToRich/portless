"""India's own warning lists, read from the Ministry of Home Affairs by the program (C16).

An Indian exporter may not deal with anyone listed under the Unlawful Activities (Prevention) Act.
The ministry publishes three lists on mha.gov.in and no file made for programs:

* **organisations** - the First Schedule, a PDF linked from the counter-terrorism division's page;
* **associations** - unlawful associations (section 3), a page of titles;
* **individuals** - the Fourth Schedule, a page of titles in parts of ten.

``daily`` (deal watcher, ``INDIA_LISTS_ENABLED``) reads them. A list that comes back empty or much
shorter than the stored one is not believed: the old copy stays and the problem is shown.

``match`` compares a company or person: the whole name, and for an organisation of three words or more
also inside a longer name (front organisations). A match is a question for a person, never a proof:
common names occur. Used by the trade check (``compliance``) and the scan's company check
(``trade_min.validation``). DGFT publishes no list any more, see ``denied_list``.
"""
from __future__ import annotations

import io
import logging
import os
import re
from datetime import datetime, timedelta, timezone
from html import unescape
from typing import Any

logger = logging.getLogger(__name__)

_SITE = "https://mha.gov.in"
_PAGES = {"organisations": "/counter-terrorism-counter-radicalization-division",
          "associations": "/unlawful-associations-section3-unlawful-activities-prevention-act-1967",
          "individuals": "/individuals-terrorists-fourth-schedule-unlawful-activities-prevention-act"}
LABELS = {"organisations": "banned terrorist organisations", "associations": "unlawful associations",
          "individuals": "listed terrorists"}
_TITLE = re.compile(r'class="documentRecordTitle">(.*?)</div>', re.S)
_TAIL = re.compile(r",?\s*(?:and\s+)?\b(?:all\s+(?:its|their)\s+\w+|and\s+its\s+(?:associates|affiliates|front)).*$", re.I | re.S)
_MAX_PAGES = 40
_STALE_DAYS = 14
_memory: dict[str, dict[str, Any]] = {}
_last: dict[str, str] = {}


def enabled() -> bool:
    return os.getenv("INDIA_LISTS_ENABLED", "true").strip().lower() not in ("0", "false", "no", "off")


def _text(html: str) -> str:
    return " ".join(unescape(re.sub(r"<[^>]+>", " ", html)).split())


def titles(page: str) -> list[str]:
    """Pure: the entries of a ministry page."""
    return [t for t in (_text(x).strip(" .") for x in _TITLE.findall(page or "")) if t]


def schedule_link(page: str) -> str | None:
    """Pure: the PDF of the First Schedule on the division's page."""
    at = re.search(r"Terrorist\s+Organi[sz]ations\s+Listed\s+in\s+The\s+First\s+Schedule", page or "", re.I)
    href = re.search(r'href="([^"]+\.pdf)"', page[at.end():at.end() + 4000], re.I) if at else None
    if href is None:
        return None
    return href.group(1) if href.group(1).startswith("https://") else _SITE + "/" + href.group(1).lstrip("/")


def schedule_names(text: str) -> list[str]:
    """Pure: the numbered names in the text of the First Schedule."""
    parts = re.split(r"(?m)^\s*\d{1,3}\s*\.\s+", text or "")[1:]
    names = [_TAIL.sub("", " ".join(p.replace("*", " ").split())).strip(" .,") for p in parts]
    return [n for n in names if n and "listed in the schedule" not in n.lower()]


def _plain(name: str) -> str:
    from shared.orchestration.denied_list import _norm_name
    return _norm_name(re.sub(r"['’‘]", "", name).replace("-", " "))


def keys(entry: str, kind: str) -> list[str]:
    """Pure: the names one entry stands for (aliases after "@", "/" or "or"), ready to compare. A
    single common word ("Doctor", "Hamza") is no name to compare with."""
    split = r"@" if kind == "individuals" else r"/|\bor\b"
    out = []
    for part in re.split(split, re.sub(r"\([^)]*\)?", " ", _TAIL.sub("", entry))):
        key = _plain(part)
        if len(key.split()) >= 2 and len(key) >= 7 and key not in out:
            out.append(key)
    return out


def match(name: str | None, lists: dict[str, dict[str, Any]]) -> dict[str, str] | None:
    """Pure: the first entry this name may be."""
    key = _plain(name or "")
    if len(key) < 7:
        return None
    for kind, stored in lists.items():
        for e in stored.get("entries", []):
            for k in e["keys"]:
                if k == key or kind != "individuals" and len(k.split()) >= 3 and f" {k} " in f" {key} ":
                    return {"list": kind, "label": LABELS[kind], "entry": e["name"]}
    return None


# -- reading -------------------------------------------------------------------

async def _fetch(client: Any, kind: str) -> list[str]:
    async def page(path: str) -> str:
        r = await client.get(path if path.startswith("https://") else _SITE + path)
        r.raise_for_status()
        return r.text

    first = await page(_PAGES[kind])
    if kind == "organisations":
        link = schedule_link(first)
        if link is None:
            raise ValueError("the page no longer links the list")
        r = await client.get(link)
        r.raise_for_status()
        from pypdf import PdfReader
        return schedule_names("\n".join(p.extract_text() or "" for p in PdfReader(io.BytesIO(r.content)).pages))
    names = titles(first)
    for n in range(1, _MAX_PAGES):
        more = [t for t in titles(await page(f"{_PAGES[kind]}?page={n}")) if t not in names]
        if not more:
            break
        names += more
    return names


async def run(*, transport: Any = None, now: datetime | None = None) -> dict[str, Any]:
    """Read the three lists; each on its own, so one bad page does not cost the others."""
    import httpx
    now = now or datetime.now(timezone.utc)
    before, out = await stored(), {"read": {}, "failed": {}}
    async with httpx.AsyncClient(timeout=30.0, transport=transport, follow_redirects=True) as client:
        for kind in _PAGES:
            old = before.get(kind) or {}
            try:
                names = await _fetch(client, kind)
                if len(names) < max(1, 0.7 * len(old.get("entries", []))):
                    raise ValueError(f"only {len(names)} entries came back, {len(old.get('entries', []))} are stored")
                row = {"entries": [{"name": n[:300], "keys": keys(n, kind)} for n in names], "read_at": now.isoformat(), "problem": None}
                out["read"][kind] = len(names)
            except Exception as exc:  # noqa: BLE001 - the stored copy stays in use
                logger.warning("IndiaLists: %s not read: %s", kind, exc)
                row = {"entries": [], "read_at": None, **old, "problem": str(exc)[:200] or type(exc).__name__}
                out["failed"][kind] = row["problem"]
            await _store(kind, row)
    return out


async def daily(now: datetime | None = None) -> dict[str, Any] | None:
    if not enabled():
        return None
    now = now or datetime.now(timezone.utc)
    if _last.get("day") == now.date().isoformat():
        return None
    _last["day"] = now.date().isoformat()
    return await run(now=now)


# -- store ---------------------------------------------------------------------

def _collection() -> Any:
    from shared.mongo import collection
    return collection("india_watch_lists")


async def _store(kind: str, row: dict[str, Any]) -> None:
    col = _collection()
    if col is None:
        _memory[kind] = row
    else:
        await col.replace_one({"_id": kind}, {"_id": kind, **row}, upsert=True)


async def stored() -> dict[str, dict[str, Any]]:
    col = _collection()
    if col is None:
        return dict(_memory)
    return {d["_id"]: {k: v for k, v in d.items() if k != "_id"} async for d in col.find({})}


async def status(now: datetime | None = None) -> dict[str, Any]:
    now, lists = now or datetime.now(timezone.utc), await stored()
    oldest = (now - timedelta(days=_STALE_DAYS)).isoformat()
    rows = [{"key": k, "label": LABELS[k], "count": len((lists.get(k) or {}).get("entries", [])),
             "read_at": (lists.get(k) or {}).get("read_at"), "problem": (lists.get(k) or {}).get("problem")} for k in _PAGES]
    return {"lists": rows, "current": all(r["count"] and str(r["read_at"]) >= oldest for r in rows)}


def reset_for_tests() -> None:
    _memory.clear()
    _last.clear()
