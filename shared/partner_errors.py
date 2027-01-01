"""One picture of what fails between PortLess and the outside (tracker C35).

Every call to a partner is counted per hour, in the database, so the picture is the same on every running copy of
the app (``failure_monitor`` counts in memory: on Vercel each copy sees only its own calls). Counted:

* **calls over the internet**: ``install()`` wraps httpx's real network transport once, so no connector can be
  forgotten. Simulators and test doubles use other transports and are never counted.
* **e-mail** sending, and what ``failure_monitor.record`` gets: LLM answers and refused webhook signatures.

``failed`` = no answer, a server error, a refused sign-in or "too many requests". ``rejected`` = the partner answered
but did not accept what we asked (HTTP 400, 404, 422 …); it is shown and does not count as a failure. Only the kind
of error is kept (``HTTP 503``, ``ConnectTimeout``), never an address, a body or a key.

Mongo ``partner_calls`` (one row per hour and partner, kept ``PARTNER_ERRORS_KEEP_DAYS``, 30); memory without Mongo.
``GET /health/errors`` (staff), System Health, and a Telegram message when a partner we depend on fails.
"""
from __future__ import annotations

import asyncio
import logging
import os
from datetime import datetime, timedelta, timezone
from typing import Any

logger = logging.getLogger(__name__)

COUNTS = ("ok", "failed", "rejected")
KINDS = {"http": "", "llm": "AI answers", "webhook": "message signatures", "mail": "e-mail"}
# Ending of the host → the name staff know, and whether an order depends on it (→ Telegram).
_HOSTS: tuple[tuple[str, str, bool], ...] = (
    ("tazapay.com", "Tazapay", True), ("escrow.com", "Escrow.com", True), ("escrow-sandbox.com", "Escrow.com", False),
    ("payoneer.com", "Payoneer", True), ("stripe.com", "Stripe", False), ("qima.com", "QIMA", True),
    ("maersk.com", "Maersk", True), ("redkik.com", "Redkik", True), ("cogoport.com", "Cogoport", True),
    ("freightos.com", "Freightos", True), ("icegate.gov.in", "ICEGATE", True), ("apify.com", "Apify", True),
    ("telegram.org", "Telegram", True), ("facebook.com", "WhatsApp", True), ("googleapis.com", "Google Drive", True),
    ("apisetu.gov.in", "API Setu (GST, company register)", True), ("data.gov.in", "Indian market prices", False),
    ("comtradeapi.un.org", "UN Comtrade", False), ("tavily.com", "Tavily", False), ("news.google.com", "Google News", False),
    ("ecb.europa.eu", "ECB exchange rates", False), ("mha.gov.in", "India's warning lists", False),
)
_pending: dict[tuple[str, str, str], dict[str, Any]] = {}
_memory: dict[tuple[str, str, str], dict[str, Any]] = {}
_flushing = False


def _num(name: str, default: float) -> float:
    try:
        return float(os.getenv(name, "") or default)
    except ValueError:
        return default


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _hour(at: datetime) -> str:
    return at.strftime("%Y-%m-%dT%H")


def _collection() -> Any | None:
    from shared.mongo import collection
    return collection("partner_calls")


def _gateway_hosts() -> set[str]:
    from urllib.parse import urlparse
    return {h for n in ("LLM_GATEWAY_URL", "AUTH_GATEWAY_URL") if (h := urlparse(os.getenv(n, "")).hostname)}


def partner_of(host: str) -> tuple[str, bool]:
    host = host.lower()
    if host in _gateway_hosts():
        return "RouteToRich gateway", True
    for end, name, needed in _HOSTS:
        if host == end or host.endswith("." + end):
            return name, needed
    return host.removeprefix("www."), False


# ── counting ────────────────────────────────────────────────────────────────

def _add(book: dict[tuple[str, str, str], dict[str, Any]], key: tuple[str, str, str], row: dict[str, Any]) -> None:
    mine = book.setdefault(key, {c: 0 for c in COUNTS})
    for c in COUNTS:
        mine[c] += row.get(c, 0)
    mine.update({k: v for k, v in row.items() if k not in COUNTS and v})


def record(kind: str, name: str, outcome: str, error: str = "", *, at: datetime | None = None) -> None:
    """Count one call: ``ok`` / ``failed`` / ``rejected``. Never raises, never waits."""
    try:
        at = at or _now()
        key, stamp = (_hour(at), kind, name or "?"), at.isoformat()
        row: dict[str, Any] = {outcome: 1}
        if outcome != "failed":
            row["last_ok_at"] = stamp  # it answered, also when it did not accept what we asked
        if outcome != "ok":
            word = "last_error" if outcome == "failed" else "last_rejected"
            row.update({word: error[:120], f"{word}_at": stamp})
        if _collection() is None:
            _add(_memory, key, row)
            return
        _add(_pending, key, row)
        _start_flush()
    except Exception as exc:  # noqa: BLE001
        logger.debug("PartnerErrors: not counted: %s", type(exc).__name__)


def _start_flush() -> None:
    global _flushing
    if _flushing:
        return
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return  # counted in memory until the next call inside the app
    from shared.background import spawn
    _flushing = True
    spawn(_flush_soon())


async def _flush_soon() -> None:
    """A scan makes hundreds of calls: they are written together."""
    global _flushing
    try:
        await asyncio.sleep(0.05)
    finally:
        _flushing = False
    await flush()


async def flush() -> None:
    col = _collection()
    if col is None:
        return
    rows = dict(_pending)
    _pending.clear()
    for (hour, kind, name), row in rows.items():
        try:
            facts = {k: v for k, v in row.items() if k not in COUNTS}
            await col.update_one({"_id": f"{hour}|{kind}|{name}"},
                                 {"$inc": {c: row[c] for c in COUNTS}, "$set": {"hour": hour, "kind": kind, "name": name, **facts}},
                                 upsert=True)
        except Exception as exc:  # noqa: BLE001 - counting must never hurt the work it counts
            logger.debug("PartnerErrors: not stored: %s", type(exc).__name__)


def _outcome(status: int, name: str) -> tuple[str, str]:
    if status >= 500 or status in (403, 407, 408, 429) or (status == 401 and name != "RouteToRich gateway"):
        return "failed", f"HTTP {status}"  # the gateway's 401 is a person's expired sign-in
    return ("rejected", f"HTTP {status}") if status >= 400 else ("ok", "")


def install() -> None:
    """Count every real network call of this process (once)."""
    import httpx
    original = httpx.AsyncHTTPTransport.handle_async_request
    if getattr(original, "_counted", False):
        return

    async def counted(self: Any, request: Any) -> Any:
        host = request.url.host
        local = host in ("localhost", "127.0.0.1", "::1")
        name = "" if local else partner_of(host)[0]
        try:
            response = await original(self, request)
        except Exception as exc:
            if not local:
                record("http", name, "failed", type(exc).__name__)
            raise
        if not local:
            record("http", name, *_outcome(response.status_code, name))
        return response

    counted._counted = True  # type: ignore[attr-defined]
    counted._original = original  # type: ignore[attr-defined]
    httpx.AsyncHTTPTransport.handle_async_request = counted  # type: ignore[method-assign]


def uninstall() -> None:
    import httpx
    original = getattr(httpx.AsyncHTTPTransport.handle_async_request, "_original", None)
    if original is not None:
        httpx.AsyncHTTPTransport.handle_async_request = original  # type: ignore[method-assign]


# ── reading ─────────────────────────────────────────────────────────────────

async def _rows(since: datetime) -> list[dict[str, Any]]:
    first = _hour(since)
    col = _collection()
    if col is None:
        return [{"hour": h, "kind": k, "name": n, **row} for (h, k, n), row in _memory.items() if h >= first]
    await flush()
    return [d async for d in col.find({"hour": {"$gte": first}}, {"_id": 0})]


def _pct(failed: int, total: int) -> float:
    return round(100.0 * failed / total, 1) if total else 0.0


def _sum(rows: list[dict[str, Any]]) -> dict[str, Any]:
    n = {c: sum(int(r.get(c) or 0) for r in rows) for c in COUNTS}
    total = sum(n.values())
    return {"calls": total, "failed": n["failed"], "rejected": n["rejected"], "failed_pct": _pct(n["failed"], total)}


async def report(days: int = 7, now: datetime | None = None) -> dict[str, Any]:
    """Per partner: the last 24 hours, each of the last days, and the last error. Worst first."""
    now = now or _now()
    days = max(1, min(int(days), 30))
    dates = [(now - timedelta(days=i)).strftime("%Y-%m-%d") for i in range(days - 1, -1, -1)]
    start = datetime.strptime(dates[0], "%Y-%m-%d").replace(tzinfo=timezone.utc)
    groups: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for r in await _rows(min(start, now - timedelta(hours=24))):
        groups.setdefault((r["kind"], r["name"]), []).append(r)
    day_ago = _hour(now - timedelta(hours=23))
    out = []
    for (kind, name), rows in groups.items():
        bad = max((r for r in rows if r.get("last_error_at")), key=lambda r: r["last_error_at"], default={})
        no = max((r for r in rows if r.get("last_rejected_at")), key=lambda r: r["last_rejected_at"], default={})
        good = max((r["last_ok_at"] for r in rows if r.get("last_ok_at")), default=None)
        out.append({"kind": kind, "name": name, "about": KINDS.get(kind, kind),
                    "last_24h": _sum([r for r in rows if r["hour"] >= day_ago]),
                    "days": [{"day": d, **_sum([r for r in rows if r["hour"].startswith(d)])} for d in dates],
                    "last_error": bad.get("last_error") or no.get("last_rejected"),
                    "last_error_at": bad.get("last_error_at") or no.get("last_rejected_at"), "last_ok_at": good,
                    "failing_now": bool(bad) and (good is None or bad["last_error_at"] > good) and bool(
                        sum(int(r.get("failed") or 0) for r in rows if r["hour"] >= day_ago))})
    out.sort(key=lambda p: (not p["failing_now"], -p["last_24h"]["failed"], -p["last_24h"]["calls"], p["name"]))
    return {"days": days, "partners": out}


async def alerts(now: datetime | None = None) -> list[str]:
    """Partners an order depends on, AI answers and webhooks that fail now (this hour and the one before)."""
    now = now or _now()
    groups: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for r in await _rows(now - timedelta(hours=1)):
        groups.setdefault((r["kind"], r["name"]), []).append(r)
    needed = {name for _, name, yes in _HOSTS if yes} | {"RouteToRich gateway"}
    out = []
    for (kind, name), rows in sorted(groups.items()):
        s = _sum(rows)
        why = next((r["last_error"] for r in sorted(rows, key=lambda r: r.get("last_error_at") or "", reverse=True)
                    if r.get("last_error")), "")
        most = s["failed"] >= _num("PARTNER_FAILURES_ALERT", 3) and s["failed_pct"] > 50
        if kind == "llm" and s["calls"] >= _num("LLM_FAILURE_MIN_CALLS", 5) and s["failed_pct"] > _num("LLM_FAILURE_RATE_PCT", 50):
            out.append(f"LLM CALLS FAILING: {name} — {s['failed']} of {s['calls']} in the last two hours "
                       "(drafts fall back to templates; check the LLM gateway)")
        elif kind == "webhook" and s["failed"] >= _num("WEBHOOK_REFUSED_ALERT", 5):
            out.append(f"WEBHOOKS REFUSED: {name} — {s['failed']} signature(s) refused in the last two hours "
                       "(wrong *_WEBHOOK_SECRET drops payments / results, or probing)")
        elif most and name in needed | {"Sending e-mail"}:  # the mailbox watcher itself tells when reading fails
            out.append(f"PARTNER FAILING: {name} — {s['failed']} of {s['calls']} calls failed in the last two hours ({why}); "
                       "see System Health")
    return out


async def tidy(now: datetime | None = None) -> None:
    """Drop rows older than we keep."""
    col = _collection()
    if col is not None:
        await col.delete_many({"hour": {"$lt": _hour((now or _now()) - timedelta(days=_num("PARTNER_ERRORS_KEEP_DAYS", 30)))}})


def reset_for_tests() -> None:
    global _flushing
    _pending.clear()
    _memory.clear()
    _flushing = False
