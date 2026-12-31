"""WhatsApp for parties who asked for it: a short message with their private page when there is news.

A party agrees on its own page, for its own number, and can stop there or by answering STOP. The
message carries no price and no document, only "news on your order" and the link. A decision is
never taken from a WhatsApp text: what people write there goes to a person, and they are answered
with their page, where a press is exact.
"""
from __future__ import annotations

import logging
import re
from typing import Any

from shared.connectors import whatsapp as wa

from . import i18n, links
from .links import Page

logger = logging.getLogger(__name__)

NEWS = {
    "pi_issued": "your invoice is ready to read and accept", "pi_reminder": "your invoice is waiting for your answer",
    "escrow_opened": "the payment details are ready", "escrow_reminder": "the payment is still open",
    "funding_shortfall": "a part of the payment is still open", "escrow_funded": "your payment has arrived",
    "supplier_order_request": "a firm order is waiting for your confirmation",
    "leg_order_request": "a firm order is waiting for your confirmation",
    "po_issued": "the purchase order is ready to accept", "po_reminder": "the purchase order is waiting for you",
    "qc_readiness_request": "please give the date the goods are ready",
    "qc_readiness_reminder": "please give the date the goods are ready",
    "facility_address_request": "please give the address for the inspection",
    "facility_address_reminder": "please give the address for the inspection",
    "qc_booked": "the inspection is booked", "qc_passed": "the goods passed the inspection",
    "qc_rework_notice": "the inspection needs your attention",
    "freight_booked": "the goods are booked on a ship", "bill_of_lading": "the bill of lading is issued",
    "shipment_moved": "the ship or the arrival date changed",
    "bill_released": "the bill of lading is released to you",
    "cargo_cleared": "the goods have arrived", "goods_delivered": "the goods are delivered",
    "free_days_warning": "the container's free days are running out",
    "inspection_window_open": "please check the goods and tell us if they are fine",
    "claim_facts": "please send photos and the quantity of the bad goods",
    "claim_offer": "our offer for the bad goods is waiting for your answer",
    "failed_goods_choice": "the goods did not pass the inspection: please choose what happens next",
    "rework": "the inspection needs your attention", "dupro_booked": "the inspection is booked",
    "money_back": "a part of your payment is on its way back to you",
    "payout_sent": "a payment to you is on its way", "deal_completed": "the order is complete",
    "yearly_agreement": "your yearly agreement is ready to read and accept",
}
"""Kinds of e-mail that are worth a message; the others stay e-mail only."""
_STOP = re.compile(r"^\W*(stop|unsubscribe|cancel|opt\s*out)\W*$", re.IGNORECASE)


def enabled() -> bool:
    from shared import public_url
    return wa.ready() and public_url.is_public_https(public_url.base())


async def agree(page: Page, number: str, country: str | None) -> None:
    from shared import audit_log, phone_check
    checked = phone_check.check(number, country)
    if checked["status"] != "valid" or checked["kind"] == "landline":
        raise ValueError("Please give a mobile number with its country code, for example +971 50 123 4567.")
    await links.change(page.deal_id, page.role, set_={"whatsapp": {
        "number": checked["e164"], "email": page.email, "agreed_at": links.now().isoformat()}})
    await audit_log.record("whatsapp.agreed", page.email, page.deal_id, {"role": page.role})


async def withdraw(deal_id: str, role: str) -> None:
    from shared import audit_log
    before = (await links.state(deal_id, role)).get("whatsapp") or {}
    if before:
        await links.change(deal_id, role, set_={"whatsapp": None})
        await audit_log.record("whatsapp.stopped", before.get("email"), deal_id, {"role": role})


async def tell(deal_id: str, side: str, kind: str, address: str | None) -> bool:
    """News for the party an e-mail just went to. Never raises: the e-mail is the real notice."""
    if kind not in NEWS or not enabled():
        return False
    try:
        from services.deals.service import get_deal  # type: ignore[import]
        from shared.orchestration import kill_switch
        deal = await get_deal(deal_id)
        role = await links.role_of(deal, side, address)
        kept = await links.state(deal_id, role) if role else {}
        consent, lang = kept.get("whatsapp"), kept.get("lang")
        lang = lang if lang in wa.template_languages() else None
        # agreed by the company that has the page now, not by one it replaced
        if not role or not consent or consent["email"] != await links.recipient(deal, role) or await kill_switch.is_paused():
            return False
        url = await links.link(deal, role)
        assert url is not None
        try:
            await wa.send_template(consent["number"], [deal_id, i18n.t(NEWS[kind], lang or "en"), url], lang)
            await links.change(deal_id, role, set_={"whatsapp_sent_at": links.now().isoformat(), "whatsapp_error": None})
            return True
        except Exception as exc:  # noqa: BLE001
            await links.change(deal_id, role, set_={"whatsapp_error": str(exc)[:300]})
            raise
    except Exception as exc:  # noqa: BLE001
        logger.warning("WhatsApp: %s to the %s of %s not sent: %s", kind, side, deal_id, exc)
        return False


# -- incoming -----------------------------------------------------------------

async def handle(payload: dict[str, Any]) -> list[str]:
    """One webhook call (already proved to come from Meta): what was done with each part."""
    done = []
    for entry in payload.get("entry") or []:
        for part in entry.get("changes") or []:
            value = part.get("value") or {}
            for message in value.get("messages") or []:
                done.append(await _message(message))
            for status in value.get("statuses") or []:
                if status.get("status") == "failed":
                    done.append(await _failed(status))
    return done


async def _failed(status: dict[str, Any]) -> str:
    why = str(((status.get("errors") or [{}])[0]).get("title") or "not delivered")[:200]
    for row in await links.states_with_phone(f"+{status.get('recipient_id')}"):
        await links.change(row["deal_id"], row["role"], set_={"whatsapp_error": why})
    return "failed_noted"


async def _message(message: dict[str, Any]) -> str:
    from shared.leader_lock import again_in, once
    seen = f"whatsapp:{message.get('id')}"
    if not await once(seen, 8 * 86400):  # Meta repeats a call for up to seven days
        return "repeated"
    try:
        return await _read(message)
    except Exception:
        await again_in(seen)  # the repeated call gets another chance
        raise


async def _read(message: dict[str, Any]) -> str:
    from shared.leader_lock import once
    number = f"+{message.get('from')}"
    text = str((message.get("text") or {}).get("body") or (message.get("button") or {}).get("text") or "").strip()[:2000]
    rows = await links.states_with_phone(number)
    if not rows:
        logger.info("WhatsApp: a message from a number no party has given")
        return "unknown_number"
    if _STOP.match(text):
        for row in rows:
            await withdraw(row["deal_id"], row["role"])
        await _answer(number, i18n.t("You will get no more WhatsApp messages from us. Our e-mails go on as before.", rows[0].get("lang")))
        return "stopped"
    row = max(rows, key=lambda r: (r.get("whatsapp") or {}).get("agreed_at") or "")
    from services.deals.service import get_deal  # type: ignore[import]

    from .actions import _to_a_person
    deal, consent = await get_deal(row["deal_id"]), row["whatsapp"]
    if consent["email"] != await links.recipient(deal, row["role"]):
        return "replaced_party"
    page = Page(deal=deal, role=row["role"], email=consent["email"], path="")
    await _to_a_person(page, f"WhatsApp message from the {page.side}",
                       text or f"[{message.get('type') or 'file'}: open it in WhatsApp, or ask for it on the private page]",
                       key=f"wa-{message.get('id')}")
    if await once(f"whatsapp-answer:{number}", 6 * 3600):
        url = await links.link(deal, row["role"])
        await _answer(number, i18n.t("Thank you, a person reads your message and answers by e-mail. To accept, confirm or "
                                     "send files, please use your private page: {url}", row.get("lang"), url=url))
    return "to_a_person"


async def _answer(number: str, text: str) -> None:
    try:
        await wa.send_text(number, text)
    except Exception as exc:  # noqa: BLE001
        logger.warning("WhatsApp: answer not sent: %s", exc)
