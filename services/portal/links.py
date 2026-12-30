"""The private page of one party of one deal: its link, and what we keep about it.

``{public address}/p/{deal}/{role}/{signature}``, role ``buyer`` | ``supplier`` | ``leg-<leg id>`` |
``customs`` (the customs agent) | ``freight-<forwarder id>``.
There is no sign-in: whoever holds the link acts for that company, exactly like whoever can read its
mailbox. So the link goes only to that mailbox, and the signature covers the deal, the role, the
address it was sent to and a version number. A replaced supplier or a corrected address ends the old
link by itself; staff end one by raising the version (``revoke``).

The signing key is made once and kept in the database (``PARTY_PAGE_SECRET`` overrides it), so
nothing has to be configured. Without a public address no link is made and every e-mail reads as before.
"""
from __future__ import annotations

import hashlib
import hmac
import logging
import os
import re
import secrets
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

from shared import public_url

logger = logging.getLogger(__name__)

PREFIX = "/p/"
BUYER, SUPPLIER, LEG = "buyer", "supplier", "leg-"
CUSTOMS, FREIGHT = "customs", "freight"
_FORWARDER = f"{FREIGHT}-"
_COLLECTION = "party_pages"
_ROLE = re.compile(r"^(buyer|supplier|customs|(?:leg|freight)-[A-Za-z0-9_-]{1,60})$")
_memory: dict[str, dict[str, Any]] = {}


@dataclass(frozen=True)
class Page:
    """An accepted link: who is looking at which deal."""
    deal: Any
    role: str
    email: str
    path: str

    @property
    def deal_id(self) -> str:
        return str(self.deal.deal_id)

    @property
    def side(self) -> str:
        return side_of(self.role)

    @property
    def leg_id(self) -> str | None:
        return self.role[len(LEG):] if self.role.startswith(LEG) else None

    @property
    def forwarder_id(self) -> str | None:
        return self.role[len(_FORWARDER):] if self.role.startswith(_FORWARDER) else None


def side_of(role: str) -> str:
    """buyer | supplier | customs | freight"""
    if role.startswith(_FORWARDER):
        return FREIGHT
    return role if role in (BUYER, CUSTOMS) else SUPPLIER


def now() -> datetime:
    return datetime.now(timezone.utc)


# -- store -------------------------------------------------------------------

def _collection() -> Any | None:
    from shared.mongo import collection
    return collection(_COLLECTION)


async def _read(key: str) -> dict[str, Any]:
    col = _collection()
    return dict((_memory.get(key) if col is None else await col.find_one({"_id": key})) or {})


async def state(deal_id: str, role: str) -> dict[str, Any]:
    return await _read(f"{deal_id}:{role}")


async def change(deal_id: str, role: str, *, set_: dict[str, Any] | None = None, inc: dict[str, int] | None = None,
                 push: dict[str, Any] | None = None) -> None:
    """One atomic write, so two uploads at the same moment both stay."""
    key, base = f"{deal_id}:{role}", {"deal_id": deal_id, "role": role}
    col = _collection()
    if col is None:
        row = _memory.setdefault(key, {})
        row.update({**base, **(set_ or {})})
        for k, n in (inc or {}).items():
            row[k] = row.get(k, 0) + n
        for k, v in (push or {}).items():
            row.setdefault(k, []).append(v)
        return
    update: dict[str, Any] = {"$set": {**base, **(set_ or {})}}
    if inc:
        update["$inc"] = inc
    if push:
        update["$push"] = push
    await col.update_one({"_id": key}, update, upsert=True)


async def change_file(deal_id: str, role: str, file_id: str, fields: dict[str, Any]) -> bool:
    """Set fields on one sent file, leaving the others alone."""
    key, col = f"{deal_id}:{role}", _collection()
    if col is None:
        row = next((f for f in _memory.get(key, {}).get("files", []) if f["id"] == file_id), None)
        if row is not None:
            row.update(fields)
        return row is not None
    done = await col.update_one({"_id": key, "files.id": file_id}, {"$set": {f"files.$.{k}": v for k, v in fields.items()}})
    return done.matched_count > 0


async def states(deal_id: str) -> list[dict[str, Any]]:
    col = _collection()
    if col is None:
        return [dict(v) for v in _memory.values() if v.get("deal_id") == deal_id]
    return [d async for d in col.find({"deal_id": deal_id})]


async def with_files() -> set[str]:
    """The deals somebody sent a file for."""
    col = _collection()
    if col is None:
        return {str(v["deal_id"]) for v in _memory.values() if v.get("files")}
    return {str(x) for x in await col.distinct("deal_id", {"files.0": {"$exists": True}})}


async def states_with_phone(e164: str) -> list[dict[str, Any]]:
    """Every page whose party agreed to WhatsApp messages on this number."""
    col = _collection()
    if col is None:
        return [dict(v) for v in _memory.values() if (v.get("whatsapp") or {}).get("number") == e164]
    return [d async for d in col.find({"whatsapp.number": e164})]


async def states_with_consent_of(emails: set[str]) -> list[dict[str, Any]]:
    """Every page where one of these addresses agreed to WhatsApp messages."""
    col = _collection()
    if col is None:
        return [dict(v) for v in _memory.values() if (v.get("whatsapp") or {}).get("email") in emails]
    return [d async for d in col.find({"whatsapp.email": {"$in": sorted(emails)}})]


async def _secret() -> bytes:
    own = os.getenv("PARTY_PAGE_SECRET", "").strip()
    if own:
        return own.encode()
    col = _collection()
    if col is None:
        return str(_memory.setdefault("secret", {"value": secrets.token_urlsafe(48)})["value"]).encode()
    row = await col.find_one({"_id": "secret"})
    if row is None:  # two instances may start together: the first one's key stays
        await col.update_one({"_id": "secret"}, {"$setOnInsert": {"value": secrets.token_urlsafe(48)}}, upsert=True)
        row = await col.find_one({"_id": "secret"})
    return str(row["value"]).encode()


# -- who the page belongs to --------------------------------------------------

async def _session(deal_id: str) -> Any | None:
    from agents.negotiation_agent.repository import get_repository  # type: ignore[import]
    return await get_repository().get_session_by_deal(deal_id)


def party(deal: Any, side: str) -> Any | None:
    return next((p for p in deal.parties if str(getattr(p.role, "value", p.role)).lower() == side), None)


def roles(deal: Any) -> list[str]:
    """The pages this deal has: with several suppliers, one per supplier."""
    from shared.orchestration import supplier_legs
    legs = supplier_legs.active_legs(deal) if deal.supplier_legs else []
    out = [BUYER, *([f"{LEG}{x.leg_id}" for x in legs] if legs else [SUPPLIER])]
    if deal.cha.get("agent_email"):
        out.append(CUSTOMS)
    return out + [f"{_FORWARDER}{r['forwarder_id']}" for r in deal.freight_rfq.get("requests") or []]


async def recipient(deal: Any, role: str) -> str | None:
    """The address the page of this role is for, now."""
    if role not in roles(deal):
        return None
    if role.startswith(LEG):
        from shared.orchestration import supplier_legs
        email = getattr(supplier_legs.leg(deal, role[len(LEG):]), "email", None)
    elif role == CUSTOMS:
        email = deal.cha.get("agent_email")
    elif role.startswith(_FORWARDER):
        email = next(r["email"] for r in deal.freight_rfq["requests"] if r["forwarder_id"] == role[len(_FORWARDER):])
    else:
        session = await _session(deal.deal_id)
        email = getattr(session, "buyer_email" if role == BUYER else "seller_email", None) if session else None
        email = email or getattr(party(deal, role), "email", None)
    email = str(email or "").strip().lower()
    return email if "@" in email else None


async def role_of(deal: Any, side: str | None, address: str | None) -> str | None:
    """Which page of the deal (of any side when ``side`` is None) belongs to this address, if any."""
    for role in roles(deal):
        if side in (None, side_of(role)) and await recipient(deal, role) == str(address or "").strip().lower():
            return role
    return None


async def _sign(deal_id: str, role: str, email: str) -> str:
    version = int((await state(deal_id, role)).get("version", 0))
    text = f"party-page:{deal_id}:{role}:{email}:{version}"
    return hmac.new(await _secret(), text.encode(), hashlib.sha256).hexdigest()[:40]


async def url(deal_id: str, role: str, email: str | None) -> str | None:
    """The page's address for this mailbox. It opens only while the mailbox is still the page's own."""
    base = public_url.base()
    if not public_url.is_public_https(base) or not email:
        return None
    return f"{base}{PREFIX}{deal_id}/{role}/{await _sign(deal_id, role, email.strip().lower())}"


async def link(deal: Any, role: str) -> str | None:
    """The full address of the page, or None when it cannot be reached or has no owner."""
    return await url(deal.deal_id, role, await recipient(deal, role))


_DOES = {
    BUYER: "Your private page for this order, where you can read and accept the invoice, pay, and follow the shipment:",
    SUPPLIER: "Your private page for this order, where you can confirm the order, give the ready date and address, and send "
              "photos and documents:",
    CUSTOMS: "Your private page for this shipment, where you can download the papers, send us the checklist, and enter the "
             "Shipping Bill:",
    FREIGHT: "Your private page for this shipment, where you can enter your rates and, once we book with you, the booking:",
}
_KEEP = "It needs no password, so please share it only inside your company."


async def line_for(deal_id: str, side: str, address: str | None, news: str | None = None) -> str:
    """The paragraph for an e-mail, empty when there is no link. A party that reads its page in
    another language gets the news of this e-mail in that language too, above the English one."""
    from services.deals.service import get_deal  # type: ignore[import]

    from . import i18n
    try:
        deal = await get_deal(deal_id)
        role = await role_of(deal, side, address)
        page = await link(deal, role) if role else None
        lang = (await state(deal_id, role)).get("lang") if role else None
    except Exception as exc:  # noqa: BLE001 - the e-mail goes out without a link
        logger.warning("Private page: no link for the %s of %s (%s)", side, deal_id, type(exc).__name__)
        return ""
    if not page:
        return ""
    para = f"\n\n{_DOES[side]}\n{page}\n{_KEEP}"
    if lang and lang != "en":
        told = f"{i18n.t('News on your order {order}: {news}', lang, order=deal_id, news=i18n.t(news, lang))}\n" if news else ""
        para += f"\n\n{told}{i18n.t(_DOES[side], lang)}\n{page}\n{i18n.t(_KEEP, lang)}"
    return para


async def paragraph(deal_id: str, role: str, email: str) -> str:
    """The same for a customs agent or forwarder who is only now being given the job."""
    page = await url(deal_id, role, email)
    return f"\n\n{_DOES[side_of(role)]}\n{page}\n{_KEEP}" if page else ""


async def add_to_body(body: str, deal_id: str, side: str, address: str | None, news: str | None = None) -> str:
    """The e-mail with the page paragraph just above its signature."""
    return with_paragraph(body, await line_for(deal_id, side, address, news))


def with_paragraph(body: str, para: str) -> str:
    if not para:
        return body
    from shared import company_profile
    signature = company_profile.signature()
    if signature and body.endswith(signature):
        return body[: -len(signature)].rstrip() + para + signature
    return body.rstrip() + para


async def open_page(deal_id: str, role: str, sig: str) -> Page | None:
    """The page a link opens, or None for any link that is wrong, replaced or withdrawn."""
    if not _ROLE.match(role) or not re.fullmatch(r"[0-9a-f]{40}", sig):
        return None
    from services.deals.service import DealNotFoundError, get_deal  # type: ignore[import]
    try:
        deal = await get_deal(deal_id)
    except DealNotFoundError:
        return None
    email = await recipient(deal, role)
    if email is None or not hmac.compare_digest(sig, await _sign(deal_id, role, email)):
        return None
    return Page(deal=deal, role=role, email=email, path=f"{PREFIX}{deal_id}/{role}/{sig}")


async def revoke(deal_id: str, role: str) -> None:
    """Every link sent so far stops working; the next e-mail carries a new one."""
    await change(deal_id, role, inc={"version": 1})


def reset_for_tests() -> None:
    _memory.clear()
