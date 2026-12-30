"""The public page where a company asks for an offer (``/request``), and what becomes of it.

Anyone can open it, so nothing it says is believed: the mailbox is proven first by a link sent to it,
then the usual checks run (country, export rules, do-not-contact, sanctions and address check). A
request that passes them all becomes a prospect with this buyer already interested, and the
suppliers are asked. Anything open goes to a person with the reason; a forbidden country or product,
or a failed check, stops there.

Against misuse: a limit per address, a hidden field and a signed time stamp against robots, one open
request per mailbox and product, a daily number of e-mails and of paid checks. What was never
confirmed is deleted after ``KEEP_DAYS``.
"""
from __future__ import annotations

import hashlib
import hmac
import logging
import os
import re
import time
from datetime import datetime, timedelta
from typing import Any
from uuid import uuid4

from . import i18n, links
from .actions import Form, Refused

logger = logging.getLogger(__name__)

PATH = "/request"
KEEP_DAYS, OTHER = 14, "other"
_COLLECTION = "buyer_requests"
_EMAIL = re.compile(r"^[^@\s<>\"',;]{1,64}@[a-z0-9.-]{1,90}\.[a-z]{2,24}$")
_memory: dict[str, dict[str, Any]] = {}

OPEN = ("new", "confirmed", "check")
"""new: the mailbox is not proven yet. confirmed: being checked. check: a person decides.
Then: started | refused."""


def _limit(name: str, default: int) -> int:
    try:
        return max(0, int(os.getenv(name, str(default))))
    except ValueError:
        return default


def enabled() -> bool:
    return os.getenv("BUYER_REQUEST_PAGE_ENABLED", "true").strip().lower() not in ("0", "false", "no", "off")


def address() -> str | None:
    """The page's full address, to put on a website or in a message."""
    from shared import public_url
    base = public_url.base()
    return base + PATH if enabled() and public_url.is_public_https(base) else None


# -- store -------------------------------------------------------------------

def _collection() -> Any | None:
    from shared.mongo import collection
    return collection(_COLLECTION)


async def _find(query: dict[str, Any]) -> list[dict[str, Any]]:
    col = _collection()
    if col is None:
        return [dict(r) for r in _memory.values() if all(r.get(k) == v for k, v in query.items())]
    return [r async for r in col.find(query)]


async def get(request_id: str) -> dict[str, Any] | None:
    return next(iter(await _find({"request_id": request_id})), None)


async def _change(request_id: str, fields: dict[str, Any], only: tuple[str, ...]) -> bool:
    """Only while the request still has one of these statuses, so two people cannot both decide."""
    col = _collection()
    if col is None:
        row = _memory.get(request_id)
        if row is None or row["status"] not in only:
            return False
        row.update(fields)
        return True
    return (await col.update_one({"_id": request_id, "status": {"$in": list(only)}}, {"$set": fields})).matched_count > 0


async def list_all() -> list[dict[str, Any]]:
    """For staff: open ones first, newest first."""
    rows = sorted(await _find({}), key=lambda r: r["created_at"], reverse=True)
    return [{k: v for k, v in r.items() if k != "_id"} for r in sorted(rows, key=lambda r: r["status"] not in OPEN)][:200]


async def _today() -> list[dict[str, Any]]:
    since = (links.now() - timedelta(hours=24)).isoformat()
    return [r for r in await _find({}) if r["created_at"] >= since]


# -- the form ----------------------------------------------------------------

async def _mac(text: str) -> str:
    return hmac.new(await links._secret(), text.encode(), hashlib.sha256).hexdigest()[:40]


async def stamp() -> str:
    now = str(int(time.time()))
    return f"{now}.{await _mac(f'request-form:{now}')}"


async def _by_a_person(form: Form) -> bool:
    """Filled in between three seconds and a day after the page was opened, the hidden field empty."""
    at, _, mac = form.get("started", "").partition(".")
    if form.get("fax") or not at.isdigit() or not hmac.compare_digest(mac, await _mac(f"request-form:{at}")):
        return False
    return 3 <= time.time() - int(at) <= 86_400


def products() -> list[dict[str, str]]:
    from shared import catalogue
    lang = i18n.current()
    return [{"id": x.product_id, "name": x.local_names.get(lang) or x.name} for x in catalogue.active_lines()]


def countries() -> list[tuple[str, str]]:
    """Every country a buyer can be in; whether we may trade there is checked afterwards."""
    from shared.country_names import NAMES
    first: dict[str, str] = {}
    for name, code in NAMES.items():
        first.setdefault(code, name)
    first.update({"AE": "united arab emirates", "GB": "united kingdom", "US": "united states", "KP": "north korea"})
    small = {"and", "of", "the"}
    titled = [(code, " ".join(w if w in small else w.capitalize() for w in name.split())) for code, name in first.items()]
    return sorted(((c, n) for c, n in titled if c != "IN"), key=lambda x: x[1])


def _line(form: Form, name: str, most: int, *, least: int = 0, why: str = "") -> str:
    value = " ".join(form.get(name, "").split())[:most]
    if len(value) < least:
        raise Refused(why)
    return value


def _number(form: Form, name: str, most: float) -> float | None:
    raw = form.get(name, "").replace(",", "").strip()
    if not raw:
        return None
    try:
        value = float(raw)
    except ValueError:
        value = 0.0
    return value if 0 < value <= most else 0.0


def read(form: Form) -> dict[str, Any]:
    """The request as a row, or ``Refused`` with what to correct."""
    from shared import catalogue
    lines = {x.product_id: x for x in catalogue.active_lines()}
    choice = form.get("product", "")
    line = lines.get(choice)
    details = _line(form, "details", 300)
    if line is None and (lines and choice != OTHER or len(details) < 3):
        raise Refused("Please tell us which product you need.")
    quantity = _number(form, "quantity_mt", 100_000)
    if not quantity:
        raise Refused("Please give the quantity in tonnes, for example 25.")
    target = _number(form, "target_price", 1_000_000)
    if target == 0.0:
        raise Refused("Please give the target price as a number, or leave it empty.")
    country = form.get("country", "")
    if country not in dict(countries()):
        raise Refused("Please choose the country the goods go to.")
    email = form.get("email", "").strip().lower()
    if not _EMAIL.match(email):
        raise Refused("Please check the e-mail address.")
    if form.get("agree") != "yes":
        raise Refused("Please tick the box so that we may write to you.")
    return {"product_id": line.product_id if line else None, "product": line.name if line else details,
            "hs_code": line.hs_code if line else None, "details": details, "quantity_mt": quantity, "country": country,
            "port": _line(form, "port", 60, least=2, why="Please give the port."), "when": _line(form, "when", 80),
            "target_price": target, "company": _line(form, "company", 120, least=2, why="Please give the name of your company."),
            "name": _line(form, "name", 80, least=2, why="Please write your name."), "email": email,
            "phone": _line(form, "phone", 24), "website": _line(form, "website", 120)}


async def submit(form: Form) -> None:
    """Keep the request and send the link that proves the mailbox. A robot is told the same as a person."""
    from shared.orchestration import kill_switch
    row = read(form)
    if not await _by_a_person(form):
        logger.info("Buyer request ignored: not filled in by a person")
        return
    if await kill_switch.is_paused():
        raise Refused("We have paused our system for a moment. Nothing was recorded; please try again later "
                      "or answer our e-mail.")
    today = await _today()
    if any((r["email"], r["product"]) == (row["email"], row["product"]) for r in today):
        return  # sent twice: the first link counts
    if len(today) >= _limit("BUYER_REQUEST_MAILS_PER_DAY", 50):
        raise Refused("We have received many requests today. Please try again tomorrow.")
    row.update(request_id=f"RQ-{uuid4().hex[:10].upper()}", status="new", lang=i18n.current(), reasons=[],
               created_at=links.now().isoformat(), deal_id=None, decided_by=None, mail_sent=False)
    col = _collection()
    if col is None:
        _memory[row["request_id"]] = row
    else:
        await col.insert_one({"_id": row["request_id"], **row})
    row["mail_sent"] = await _send_link(row)
    await _change(row["request_id"], {"mail_sent": row["mail_sent"]}, OPEN)


async def confirm_path(request_id: str) -> str:
    return f"{PATH}/confirm/{request_id}/{await _mac(f'buyer-request:{request_id}')}"


async def _send_link(row: dict[str, Any]) -> bool:
    from services.email_gateway.schemas import SendEmailRequest  # type: ignore[import]
    from services.email_gateway.sender import send_email  # type: ignore[import]
    from shared import company_profile, public_url
    base = public_url.base()
    if not public_url.is_public_https(base):
        return False
    page = base + await confirm_path(row["request_id"])

    def text(lang: str) -> str:
        said = i18n.t("You asked us for an offer: {product}, {quantity} MT to {port}. Please open this page and confirm, then we "
                      "start:", lang, product=row["product"], quantity=f"{row['quantity_mt']:g}", port=row["port"])
        return f"{said}\n{page}\n" + i18n.t("If this was not you, please ignore this e-mail and we will not write again.", lang)

    body = (text(row["lang"]) + "\n\n" if row["lang"] != "en" else "") + text("en") + company_profile.signature()
    try:
        sent = await send_email(SendEmailRequest(
            to_address=row["email"], subject=i18n.t("Please confirm your request", row["lang"]), body=body,
            email_id=row["request_id"].replace("-", "")))
        return bool(sent.outcome.value == "sent")
    except Exception as exc:  # noqa: BLE001 - staff see that the link did not go out
        logger.warning("Buyer request %s: link not sent: %s", row["request_id"], exc)
        return False


async def open_link(request_id: str, sig: str) -> dict[str, Any] | None:
    row = await get(request_id)
    if row is None or not hmac.compare_digest(sig, (await confirm_path(request_id)).rsplit("/", 1)[1]):
        return None
    return row


async def confirm(request_id: str) -> None:
    """The mailbox is proven; the checks run after the answer."""
    from shared.background import spawn
    if await _change(request_id, {"status": "confirmed", "confirmed_at": links.now().isoformat()}, ("new",)):
        spawn(process(request_id))


# -- the checks --------------------------------------------------------------

async def _record(row: dict[str, Any], hs: str | None) -> Any:
    from services.trade_min.directory import get_directory, record_key  # type: ignore[import]
    from services.trade_min.schemas import CounterpartyRecord  # type: ignore[import]
    now = links.now()
    return await (await get_directory()).upsert(CounterpartyRecord(
        id=record_key("buyer", row["company"], row["website"] or None), role="buyer", name=row["company"], country=row["country"],
        email=row["email"], phone=row["phone"] or None, website=row["website"] or None, source="request_page", sources=["request_page"],
        hs_codes=[hs] if hs else [], markets=[row["country"]], stated_quantity_mt=row["quantity_mt"], stated_quantity_source="request_page",
        stated_at=now.date().isoformat(), first_seen_at=now, last_seen_at=now, last_outcome=f"asked for an offer: {row['product']}"))


async def _checked(row: dict[str, Any], hs: str | None) -> tuple[str, str]:
    """(verified | unverified | failed, why) for the company; a fresh check costs a paid run."""
    from services.trade_min.directory import get_directory  # type: ignore[import]
    from services.trade_min.validation import validate_record  # type: ignore[import]
    from shared.leader_lock import once
    rec = await _record(row, hs)
    v = rec.validation
    if v is None or v.status == "unverified":
        cap = _limit("BUYER_REQUEST_CHECKS_PER_DAY", 10)
        slots = [f"buyer-request-check:{links.now():%Y%m%d}:{i}" for i in range(cap)]
        for slot in slots:
            if await once(slot, 90_000):
                break
        else:
            return "unverified", "the paid company checks of today are used up"
        rec = await validate_record(rec)
        await (await get_directory()).replace(rec)
        v = rec.validation
    return (v.status, "; ".join(v.reasons)) if v else ("unverified", "the company check gave no answer")


async def check(row: dict[str, Any], hs: str | None) -> tuple[list[str], list[str]]:
    """(reasons to refuse, reasons a person has to look). The paid check runs last and only when needed."""
    from services.deals.repository import get_repository  # type: ignore[import]
    from services.trade_min.relationships import _FREE_MAIL, blocked_contacts  # type: ignore[import]
    from shared import country_profiles
    from shared.orchestration import compliance
    from shared.prompt_injection import looks_like_injection
    refuse: list[str] = []
    ask: list[str] = []
    domain = row["email"].rpartition("@")[2]
    for f in (compliance.check_destination(row["country"]), await compliance.check_hs(hs) if hs else None):
        if f is not None and f.severity == "block":
            refuse.append(f.message)
        elif f is not None and f.severity == "review":
            ask.append(f.message)
    if not country_profiles.escrow_serves(row["country"]):
        refuse.append(f"no escrow provider we use accepts a buyer in {row['country']}")
    if refuse:
        return refuse, ask
    if hs is None:
        ask.append("the product is not in the catalogue: choose the HS code")
    if domain in _FREE_MAIL:
        ask.append(f"a free mailbox ({domain}), so the company is not proven")
    if {row["email"], domain} & await blocked_contacts():
        ask.append("this company declined or asked not to be contacted before")
    if looks_like_injection(" ".join(str(row[k]) for k in ("details", "company", "name", "when", "port"))):
        ask.append("the text looks like instructions to a program")
    for d in await get_repository().list_active(limit=5000):
        if str(getattr(d.status, "value", d.status)) in ("DRAFT", "MATCHING") and hs and d.hs_code[:6] == hs[:6] and any(
                (c.email or "").lower() == row["email"] for c in d.buyer_candidates):
            ask.append(f"this buyer is already in the prospect {d.deal_id}")
    status, why = await _checked(row, hs)
    if status == "failed":
        refuse.append(f"the company check failed: {why}")
    elif status != "verified":
        ask.append(f"the company is not verified: {why}")
    return refuse, ask


async def process(request_id: str) -> None:
    """Check a confirmed request; start the prospect or leave it to a person. Never raises."""
    row = await get(request_id)
    if row is None or row["status"] != "confirmed":
        return
    try:
        refuse, ask = await check(row, row["hs_code"])
        if refuse:
            await _change(request_id, {"status": "refused", "reasons": refuse, "decided_by": "system"}, ("confirmed",))
        elif ask:
            await _change(request_id, {"status": "check", "reasons": ask}, ("confirmed",))
        else:
            await start(request_id, by="request_page")
            return
    except Exception as exc:  # noqa: BLE001
        logger.error("Buyer request %s: checks failed: %s", request_id, exc, exc_info=True)
        ask, refuse = [f"the checks did not finish: {type(exc).__name__}"], []
        await _change(request_id, {"status": "check", "reasons": ask}, ("confirmed",))
    if not refuse:
        from shared import telegram
        await telegram.send_message(f"PortLess · {row['company']} ({row['country']}) asks for {row['quantity_mt']:g} MT of "
                                    f"{row['product']}. Please look: {'; '.join(ask)}. See Prospects, Requests from buyers.")


async def start(request_id: str, *, by: str, hs_code: str | None = None, org_id: str | None = None) -> str:
    """Open the prospect with this buyer as interested. A forbidden country or product never starts."""
    from services.deals import service as deals  # type: ignore[import]
    from services.deals.repository import get_repository  # type: ignore[import]
    from services.deals.schemas import (  # type: ignore[import]
        BuyerCandidate,
        BuyerRequirement,
        CreateDealRequest,
        UpdateStatusRequest,
    )
    from shared import country_profiles
    from shared.config import settings
    from shared.domain.enums import DealStatus
    from shared.orchestration import compliance, kill_switch
    await kill_switch.assert_running("Starting a prospect")
    row = await get(request_id)
    if row is None:
        raise LookupError("no such request")
    hs = re.sub(r"\D", "", hs_code or row["hs_code"] or "")
    if not 4 <= len(hs) <= 10:
        raise ValueError("choose the HS code of the product first")
    found = [f for f in (compliance.check_destination(row["country"]), await compliance.check_hs(hs)) if f and f.severity == "block"]
    if found or not country_profiles.escrow_serves(row["country"]):
        raise ValueError("not allowed: " + ("; ".join(f.message for f in found) or "no escrow provider accepts this buyer's country"))
    rec = await _record(row, hs)
    if rec.validation and rec.validation.status == "failed":
        raise ValueError("the company check failed: " + "; ".join(rec.validation.reasons))
    before = row["status"]
    if not await _change(request_id, {"status": "starting", "starting_at": links.now().isoformat(), "decided_by": by, "hs_code": hs}, OPEN):
        raise ValueError("this request was already decided")
    try:
        deal = await deals.create_deal(CreateDealRequest(operator_id=by, hs_code=hs, market=row["country"]),
                                       org_id or settings.auto_deal_org_id)
        await get_repository().set_fields(deal.deal_id, {
            "quantity_mt": row["quantity_mt"],
            **({"buyer_target_price_usd": row["target_price"]} if row["target_price"] else {})})
        now = links.now()
        await deals.add_buyer_candidate(deal.deal_id, BuyerCandidate(
            candidate_id=request_id, legal_name=row["company"], country=row["country"], email=row["email"], reply_address=row["email"],
            phone=row["phone"] or None, website=row["website"] or None, source="request_page", quantity_mt=row["quantity_mt"],
            validation_status=rec.validation.status if rec.validation else None, status="interested", replied_at=now,
            reply_preview=f"asked on the request page: {row['product']}, {row['quantity_mt']:g} MT to {row['port']}",
            requirement=BuyerRequirement(
                grade=row["details"] or None, quantity_mt=row["quantity_mt"], quantity_confirmed=True, delivery_window=row["when"] or None,
                incoterm="CIF", destination_port=row["port"], target_price_usd_per_mt=row["target_price"],
                target_price_incoterm="CIF" if row["target_price"] else None, target_price_basis="stated" if row["target_price"] else None,
                source="request_page", confidence=1.0, updated_at=now)))
        await deals.update_status(deal.deal_id, UpdateStatusRequest(
            target_status=DealStatus.MATCHING, reason=f"{row['company']} asked for an offer on the request page (started by {by})"))
    except Exception:
        await _change(request_id, {"status": "check" if before != "new" else "new"}, ("starting",))
        raise
    await _change(request_id, {"status": "started", "deal_id": deal.deal_id, "decided_at": now.isoformat()}, ("starting",))
    from shared.audit_log import record
    await record("buyer_request.started", by, deal.deal_id, {"request_id": request_id, "hs_code": hs})
    return str(deal.deal_id)


async def refuse(request_id: str, reason: str, *, by: str) -> None:
    if not await _change(request_id, {"status": "refused", "reasons": [reason], "decided_by": by, "decided_at": links.now().isoformat()},
                         (*OPEN, "starting")):
        raise ValueError("this request was already decided")


async def waiting(now: datetime | None = None) -> list[dict[str, Any]]:
    """What a person has to look at: open questions, a check that was cut off, a link that could not be sent."""
    cut_off = ((now or links.now()) - timedelta(minutes=15)).isoformat()
    return [r for r in await list_all() if r["status"] == "check"
            or r["status"] == "confirmed" and r.get("confirmed_at", "") < cut_off
            or r["status"] == "starting" and r["starting_at"] < cut_off
            or r["status"] == "new" and not r["mail_sent"]]


async def clean_up(now: datetime | None = None) -> int:
    """Requests nobody confirmed, and refused ones, are deleted after ``KEEP_DAYS``."""
    before = ((now or links.now()) - timedelta(days=KEEP_DAYS)).isoformat()
    col = _collection()
    if col is None:
        gone = [k for k, r in _memory.items() if r["status"] in ("new", "refused") and r["created_at"] < before]
        for k in gone:
            del _memory[k]
        return len(gone)
    return int((await col.delete_many({"status": {"$in": ["new", "refused"]}, "created_at": {"$lt": before}})).deleted_count)


async def erase(addresses: set[str]) -> int:
    """Personal data erased on request: every request of these mailboxes goes (the deal keeps its own record)."""
    col = _collection()
    if col is None:
        gone = [k for k, r in _memory.items() if r["email"] in addresses]
        for k in gone:
            del _memory[k]
        return len(gone)
    return int((await col.delete_many({"email": {"$in": sorted(addresses)}})).deleted_count)


def reset_for_tests() -> None:
    _memory.clear()
