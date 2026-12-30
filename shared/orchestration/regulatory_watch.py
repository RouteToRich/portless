"""Regulatory watch — DGFT and CBIC updates checked daily, not by memory (todo 3.4).

Once a day (deal watcher, leader-locked; ``REGULATORY_WATCH_ENABLED``, pinned off in tests) the
watcher reads the pages in ``REGULATORY_WATCH_URLS`` — by default DGFT notifications, public
notices and trade notices, and CBIC customs (export duty) notifications — and keeps every new
item (link text + URL, Mongo ``regulatory_items``). A new item that names a catalogue product (its
name or a synonym) or one of its HS codes (4 / 6 / 8 digits) is a **hit**:

- the HS policy confirmation of that code is marked "re-confirm" (``compliance.mark_reconfirm``),
  so the trade check reviews it again before outreach, the PI and the PO;
- open deals of that code get a ``REGULATORY:<hs>`` exception (the PI / PO wait for a person);
- Telegram is paged and the digest lists it.

The DGFT denied-entity list page (``REGULATORY_DENIED_LIST_URL``) is read too: a link dated after
the loaded list (``denied_list.meta``) warns that a newer list is published.

**With actor A.29** (``trade-regulation-watch-ai``)
the daily run also takes its rows — number, date, type, PDF text and the HS codes / products found in
the text, not only the title — with ``since`` = the last run; each is matched and acted on the same
way. Until then staff record a notification by hand (``POST /deals/compliance/regulatory-items``) with
the same effect; ``GET /deals/compliance/regulatory-items?hs=`` lists what was seen.

Pages are parsed for links only (``<a href>…</a>``); a page that cannot be read is reported, never
fatal. Field names and page layouts change — the watcher reports what it read, not more.
"""
from __future__ import annotations

import hashlib
import logging
import os
import re
from datetime import datetime, timedelta, timezone
from html import unescape
from typing import Any

logger = logging.getLogger(__name__)

DEFAULT_URLS = (
    "dgft_notifications|https://www.dgft.gov.in/CP/?opt=notification",
    "dgft_public_notices|https://www.dgft.gov.in/CP/?opt=public-notice",
    "dgft_trade_notices|https://www.dgft.gov.in/CP/?opt=trade-notice",
    "cbic_customs|https://taxinformation.cbic.gov.in/content-page/explore-notification",
)
_LINK = re.compile(r"<a\b[^>]*href=[\"']([^\"']+)[\"'][^>]*>(.*?)</a>", re.IGNORECASE | re.DOTALL)
_TAG = re.compile(r"<[^>]+>")
_CODE = re.compile(r"(?<!\d)(\d{4}(?:[\s.]?\d{2}){0,2})(?!\d)")
_DATE = re.compile(r"\b(20\d{2}-\d{2}-\d{2}|\d{2}[./-]\d{2}[./-]20\d{2})\b")
_seen: dict[str, dict[str, Any]] = {}


def _iso_date(raw: str) -> str | None:
    """"2026-11-02" or "02.11.2026" / "02/11/2026" (day first, as DGFT writes) → ISO date."""
    for fmt in ("%Y-%m-%d", "%d.%m.%Y", "%d/%m/%Y", "%d-%m-%Y"):
        try:
            return datetime.strptime(raw, fmt).date().isoformat()
        except ValueError:
            continue
    return None


def enabled() -> bool:
    return os.getenv("REGULATORY_WATCH_ENABLED", "true").strip().lower() not in ("0", "false", "no", "off")


def sources() -> list[tuple[str, str]]:
    raw = os.getenv("REGULATORY_WATCH_URLS", "").strip()
    items = [x for x in (raw.split(",") if raw else DEFAULT_URLS) if x.strip()]
    out = []
    for item in items:
        name, _, url = item.partition("|")
        out.append((name.strip(), url.strip()) if url else (url or name, name.strip()))
    return out


def links(html: str, base: str = "") -> list[dict[str, str]]:
    """Pure: every link with visible text on a page."""
    out = []
    for href, text in _LINK.findall(html or ""):
        title = " ".join(unescape(_TAG.sub(" ", text)).split())
        if len(title) < 6:
            continue
        if href.startswith("/") and base:
            m = re.match(r"(https?://[^/]+)", base)
            href = (m.group(1) if m else "") + href
        out.append({"title": title, "url": href})
    return out


def match(title: str, lines: list[Any]) -> dict[str, list[str]]:
    """Pure: catalogue HS codes and product names a notice title names."""
    t = " " + " ".join(title.lower().split()) + " "
    codes_in_title = {re.sub(r"[\s.]", "", c) for c in _CODE.findall(title)}
    hs, products = [], []
    for line in lines:
        code = "".join(ch for ch in str(getattr(line, "hs_code", "")) if ch.isdigit())
        all_codes = {code, *[c for c in (getattr(line, "hs8_codes", None) or [])]}
        if any(c and any(x.startswith(c[:4]) and c.startswith(x[:len(c)][:len(x)]) for x in codes_in_title)
               for c in all_codes):
            hs.append(code)
            continue
        for name in [getattr(line, "name", ""), *(getattr(line, "synonyms", None) or [])]:
            n = " ".join(str(name or "").lower().split())
            if n and re.search(r"(?<![a-z])" + re.escape(n) + r"s?(?![a-z])", t):
                products.append(getattr(line, "name", n))
                hs.append(code)
                break
    return {"hs_codes": sorted(set(hs)), "products": sorted(set(products))}


def _collection() -> Any:
    try:
        from shared.mongo import collection
        return collection("regulatory_items")
    except Exception:  # noqa: BLE001
        return None


def _item_id(text: str) -> str:
    return hashlib.sha1(text.encode(), usedforsecurity=False).hexdigest()


async def _known_ids(ids: list[str]) -> set[str]:
    """Which of a page's links were seen before: one read, a page has hundreds."""
    known = {i for i in ids if i in _seen}
    col = _collection()
    if col is not None and len(known) < len(ids):
        try:
            known |= {d["_id"] async for d in col.find({"_id": {"$in": ids}}, {"_id": 1})}
        except Exception:  # noqa: BLE001
            pass
    return known


async def _store_new(items: list[dict[str, Any]]) -> None:
    """Items no product matches, written together."""
    _seen.update({i["_id"]: i for i in items})
    col = _collection()
    if col is not None and items:
        try:
            await col.insert_many(items, ordered=False)
        except Exception as exc:  # noqa: BLE001 - also: another instance stored some of them
            logger.debug("RegulatoryWatch: items not stored: %s", exc)


async def _known(item_id: str) -> bool:
    if item_id in _seen:
        return True
    col = _collection()
    if col is not None:
        try:
            return await col.find_one({"_id": item_id}) is not None
        except Exception:  # noqa: BLE001
            return False
    return False


async def _store(item: dict[str, Any]) -> None:
    _seen[item["_id"]] = item
    col = _collection()
    if col is not None:
        try:
            await col.replace_one({"_id": item["_id"]}, item, upsert=True)
        except Exception as exc:  # noqa: BLE001
            logger.debug("RegulatoryWatch: item not stored: %s", exc)


async def _act_on_hit(item: dict[str, Any]) -> list[str]:
    from shared.orchestration import compliance
    from shared.orchestration.continuations import _publish_exception
    note = f"{item['source']}: {item['title'][:200]} ({item['url']})"
    deals_held: list[str] = []
    for hs in item["hs_codes"]:
        await compliance.mark_reconfirm(hs, note)
    try:
        from services.deals.repository import get_repository  # type: ignore[import]
        deals = await get_repository().list_active(limit=5000)
    except Exception:  # noqa: BLE001
        deals = []
    for d in deals:
        status = str(getattr(getattr(d, "status", ""), "value", getattr(d, "status", "")))
        if status in ("PAID", "CANCELLED", "REFUNDED", "NEGOTIATION_FAILED", "IN_TRANSIT", "CLEARED"):
            continue
        if any(str(getattr(d, "hs_code", "")).startswith(h[:6]) for h in item["hs_codes"]):
            await _publish_exception(d.deal_id, f"REGULATORY:{item['hs_codes'][0]}",
                                     f"a new notice may change the export policy — {note}",
                                     {"category": "UNKNOWN", "notice": item, "action_required": "reconfirm_export_policy"})
            deals_held.append(d.deal_id)
    try:
        from shared import telegram
        await telegram.send_message(f"Regulatory notice for {', '.join(item['hs_codes'])}: {item['title'][:160]}\n"
                                    f"{item['url']}\n{len(deals_held)} open deal(s) held for re-confirmation")
    except Exception:  # noqa: BLE001
        pass
    return deals_held


async def run(*, transport: Any = None, now: datetime | None = None) -> dict[str, Any]:
    """Read every source once; store new items; act on hits. Never raises."""
    now = now or datetime.now(timezone.utc)
    from shared import catalogue
    lines = catalogue.active_lines()
    out: dict[str, Any] = {"read": [], "failed": [], "new": 0, "hits": []}
    import httpx
    async with httpx.AsyncClient(timeout=20.0, transport=transport, follow_redirects=True) as client:
        for name, url in sources():
            try:
                resp = await client.get(url)
                resp.raise_for_status()
                page = resp.text
            except Exception as exc:  # noqa: BLE001
                out["failed"].append({"source": name, "error": str(exc)[:200]})
                continue
            out["read"].append(name)
            found = {_item_id(f"{name}|{link['url']}|{link['title']}"): link for link in links(page, url)}
            known = await _known_ids(list(found))
            quiet: list[dict[str, Any]] = []
            for item_id, link in found.items():
                if item_id in known:
                    continue
                m = match(link["title"], lines)
                item = {"_id": item_id, "source": name, **link, **m, "seen_at": now.isoformat(),
                        "hit": bool(m["hs_codes"])}
                out["new"] += 1
                if not item["hit"]:
                    quiet.append(item)
                else:
                    await _store(item)
                    item["deals_held"] = await _act_on_hit(item)
                    await _store(item)
                    out["hits"].append({k: item[k] for k in ("source", "title", "url", "hs_codes", "products")})
            await _store_new(quiet)
        out["denied_list"] = await _denied_list_newer(client)
    return out


async def _denied_list_newer(client: Any) -> dict[str, Any] | None:
    """A DGFT denied-entity list newer than the loaded one is published?"""
    url = os.getenv("REGULATORY_DENIED_LIST_URL", "").strip()
    if not url:
        return None
    try:
        resp = await client.get(url)
        resp.raise_for_status()
    except Exception as exc:  # noqa: BLE001
        return {"error": str(exc)[:200]}
    newest = max((d for d in (_iso_date(x) for x in _DATE.findall(resp.text)) if d), default=None)
    loaded = None
    try:
        from shared.orchestration import denied_list
        loaded = (await denied_list.status()).get("loaded_at")
    except Exception:  # noqa: BLE001
        loaded = None
    newer = bool(newest and (not loaded or newest > str(loaded)[:10]))
    if newer:
        try:
            from shared import telegram
            await telegram.send_message(f"A newer DGFT denied-entity list ({newest}) is published — load it "
                                        "(PUT /deals/compliance/dgft-denied)")
        except Exception:  # noqa: BLE001
            pass
    return {"published": newest, "loaded": loaded, "newer": newer}


async def _ingest(item: dict[str, Any], lines: list[Any], now: datetime) -> dict[str, Any] | None:
    """Store one structured item (actor row or staff entry) and act on a hit; None when seen before."""
    item_id = item.get("hash") or _item_id(f"{item.get('source')}|{item.get('number')}|{item.get('title')}")
    if await _known(item_id):
        return None
    text = " ".join([item.get("title") or "", " ".join(item.get("hs_codes") or []), " ".join(item.get("products") or []),
                     (item.get("text") or "")[:2000]])
    m = match(text, lines)
    row = {"_id": item_id, "source": item.get("source") or "actor", "title": item.get("title") or "",
           "url": item.get("url") or "", "number": item.get("number"), "date": item.get("date"),
           "type": item.get("type"), "effective_from": item.get("effective_from"), **m,
           "seen_at": now.isoformat(), "hit": bool(m["hs_codes"]), "entered_by": item.get("entered_by")}
    await _store(row)
    if row["hit"]:
        row["deals_held"] = await _act_on_hit(row)
        await _store(row)
    return row


async def run_actor(*, now: datetime | None = None) -> dict[str, Any]:
    """A.29 rows since the last run (nothing while the actor is switched off)."""
    now = now or datetime.now(timezone.utc)
    from shared import catalogue
    from shared.connectors.registry import get_connector
    out: dict[str, Any] = {"new": 0, "hits": []}
    codes = sorted({str(getattr(line, "hs_code", ""))[:4] for line in catalogue.active_lines() if getattr(line, "hs_code", "")})
    try:
        res = await get_connector("apify_regulation_watch").quote({"since": _last_run.get("actor_since"), "hs_codes": codes})
    except Exception as exc:  # noqa: BLE001
        return {**out, "error": str(exc)[:200]}
    if res.get("stub"):
        return {**out, "stub": True}
    lines = catalogue.active_lines()
    for item in res.get("items", []):
        row = await _ingest(item, lines, now)
        if row:
            out["new"] += 1
            if row["hit"]:
                out["hits"].append({k: row[k] for k in ("source", "title", "url", "hs_codes", "products")})
    _last_run["actor_since"] = now.date().isoformat()
    return out


async def record_manual(*, title: str, url: str | None, number: str | None, date: str | None,
                        hs_codes: list[str] | None, products: list[str] | None, by: str) -> dict[str, Any]:
    """Staff record a DGFT / CBIC notification by hand — the same effect as one the watcher found."""
    if not (title or "").strip():
        raise ValueError("the notification title is required")
    from shared import catalogue
    item = {"source": "staff", "title": title.strip(), "url": url or "", "number": number, "date": date,
            "hs_codes": ["".join(ch for ch in h if ch.isdigit()) for h in hs_codes or []], "products": products or [],
            "entered_by": by, "hash": _item_id(f"staff|{number}|{title}")}
    row = await _ingest(item, catalogue.active_lines(), datetime.now(timezone.utc))
    if row is None:
        raise ValueError("this notification is already recorded")
    try:
        from shared import audit_log
        await audit_log.record("regulatory_item_recorded", by, row["_id"], {"title": row["title"], "hs_codes": row["hs_codes"]})
    except Exception:  # noqa: BLE001
        pass
    return row


async def items(hs: str | None = None, limit: int = 200) -> list[dict[str, Any]]:
    rows = list(_seen.values())
    col = _collection()
    if col is not None:
        try:
            rows = [d async for d in col.find({}).sort("seen_at", -1).limit(2000)]
        except Exception:  # noqa: BLE001
            pass
    code = "".join(ch for ch in str(hs or "") if ch.isdigit())
    if code:
        rows = [r for r in rows if any(c.startswith(code[:4]) or code.startswith(c[:4]) for c in r.get("hs_codes") or [])]
    out = []
    for r in sorted(rows, key=lambda r: r.get("seen_at", ""), reverse=True)[:limit]:
        r = dict(r)
        r["item_id"] = r.pop("_id", None)
        out.append(r)
    return out


_last_run: dict[str, str] = {}


async def daily(now: datetime | None = None, *, transport: Any = None) -> dict[str, Any] | None:
    """Deal watcher hook: at most once a UTC day."""
    if not enabled():
        return None
    now = now or datetime.now(timezone.utc)
    day = now.date().isoformat()
    if _last_run.get("day") == day:
        return None
    _last_run["day"] = day
    out = await run(transport=transport, now=now)
    actor = await run_actor(now=now)
    out["actor"] = actor
    out["hits"] = out.get("hits", []) + actor.get("hits", [])
    return out


async def recent_hits(now: datetime | None = None, days: int = 7) -> list[dict[str, Any]]:
    """Hits of the last ``days`` (digest)."""
    since = ((now or datetime.now(timezone.utc)) - timedelta(days=days)).isoformat()
    rows = [i for i in _seen.values() if i.get("hit") and i.get("seen_at", "") >= since]
    col = _collection()
    if col is not None:
        try:
            rows = [d async for d in col.find({"hit": True, "seen_at": {"$gte": since}})]
        except Exception:  # noqa: BLE001
            pass
    return sorted(rows, key=lambda i: i.get("seen_at", ""), reverse=True)


def reset_for_tests() -> None:
    _seen.clear()
    _last_run.clear()
