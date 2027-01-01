"""Email Processor service — processes inbound emails and advances negotiations.

Processing pipeline for each inbound email:

  1. Deduplicate by message_id (idempotent re-delivery from webhooks)
  2. Persist RECEIVED record immediately (crash-safe audit trace)
  3. Map to negotiation session (mapper.map_email — header / subject / override)
  4. Extract counter-price from body text (regex patterns)
  5a. price found + negotiation mapped  → call run_round(), status=PROCESSED
  5b. price missing                     → status=NEEDS_OPERATOR, create HITL
  5c. mapping unmatched                 → status=UNMATCHED, log warning
  6. Persist final status on the InboundEmailRecord
"""
from __future__ import annotations

import logging
import re
import uuid
from datetime import datetime, timezone

from .config import settings
from .mapper import map_email
from .repository import get_repository
from .schemas import (
    InboundEmailRecord,
    InboundEmailStatus,
    InboundRawEmail,
    MappingConfidence,
    ProcessingResult,
)

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Price extraction
# ---------------------------------------------------------------------------
# Patterns ordered from most specific (explicit currency) to most general.
# Each captures the numeric amount in group 1.
_PRICE_PATTERNS = [
    re.compile(r"[₹$]\s*([\d,]+(?:\.\d{1,2})?)\s*(?:/\s*(?:MT|kg|unit|pc|pcs|piece|ton|lb))?", re.IGNORECASE),
    re.compile(r"([\d,]+(?:\.\d{1,2})?)\s*(?:USD|usd|INR|inr|Rs\.?|rupees?)\b"),
    re.compile(r"(?:price|offer|quote|bid|ask|propose|counter)[^\d$₹]{0,20}([\d,]+(?:\.\d{1,2})?)", re.IGNORECASE),
    re.compile(r"([\d,]+(?:\.\d{1,2})?)\s*(?:per\s+(?:MT|kg|unit|piece|pc|pcs|ton))", re.IGNORECASE),
    # Internal marker injected by the manual submission endpoint
    re.compile(r"\[PRICE:([\d.]+)\s*(?:USD)?\]"),
]

# A price token is INR-denominated when a rupee marker sits immediately next to
# the number on either side — "₹90,901.91", "90901.91 INR", "Rs. 90,901".
# The supplier-facing negotiation agent quotes in INR by design (it converts the
# USD ask at the live USD/INR rate), so its replies echo a rupee figure. Without
# this the rupee amount is read as USD (~96× too high) and the negotiation's
# price-plausibility guard vetoes every supplier reply.
_INR_CONTEXT = re.compile(r"[₹]|\b(?:INR|inr|Rs\.?|rupees?)\b")


_DOLLAR_OR_RUPEE = re.compile(r"[₹$]|\b(?:USD|INR|Rs|rupees?|dollars?)\b", re.IGNORECASE)


def _looks_like_inr(body: str, match: re.Match[str]) -> bool:
    """True if a rupee marker sits within a few chars of the matched number."""
    start, end = match.span(1)
    left = body[max(0, start - 6):start]
    right = body[end:end + 8]
    return bool(_INR_CONTEXT.search(left) or _INR_CONTEXT.search(right))


def _is_self_echo(from_address: str) -> bool:
    """True if *from_address* is PortLess's own configured outbound sender.

    Reads GMAIL_SENDER_ADDRESS from the Email Gateway's own settings (the
    single source of truth for "who PortLess sends as") rather than
    duplicating the address here. Compared case-insensitively and only when
    both sides are non-empty — an empty configured sender (dev/CI, no real
    mailbox wired up) must never make every inbound email match.
    """
    if not from_address:
        return False
    try:
        from services.email_gateway.config import settings as gateway_settings  # type: ignore[import]
        sender = gateway_settings.gmail_sender_address
    except Exception as exc:  # noqa: BLE001
        logger.debug("Could not read email_gateway sender address: %s", exc)
        return False
    if not sender:
        return False
    return from_address.strip().casefold() == sender.strip().casefold()


async def _usd_inr_rate() -> float:
    """Live USD/INR rate via the negotiation agent's shared helper; falls back to
    its configured static rate. Never raises — a rate is always returned."""
    try:
        from agents.negotiation_agent.market_intel import get_usd_inr_rate  # type: ignore[import]
        rate = await get_usd_inr_rate()
        if rate and rate > 0:
            return float(rate)
    except Exception as exc:  # noqa: BLE001
        logger.debug("USD/INR rate lookup failed (%s) — using static fallback", exc)
    try:
        from agents.negotiation_agent.config import settings as neg_settings  # type: ignore[import]
        return float(neg_settings.fallback_usd_inr_rate)
    except Exception:  # noqa: BLE001
        return 96.0


# Words that mark a figure as the sender's OWN counter rather than an echo of
# ours ("your price of USD 1,316 is too high — we can counter at USD 1,200").
_COUNTER_CONTEXT = re.compile(
    r"\b(?:counter(?:[- ]?offer)?|(?:can|could|will|would)\s+(?:do|go|pay|offer|accept|proceed|agree)|"
    r"willing\s+to\s+(?:pay|go|accept)|propos\w*|proceed\s+at|accept\s+at|agree\s+(?:at|to)|revised|improve\w*|"
    r"our\s+(?:offer|target|budget|counter|best)|budget\s+(?:is|of)|best\s+(?:price|offer)\s+(?:is|of)|"
    r"we\s+offer|i\s+offer|offer\s+you)\b",
    re.IGNORECASE,
)


async def _extract_price(body: str, ignore_price: float | None = None, quantity_mt: float | None = None) -> float | None:
    """Extract the counter price from an email body, normalised to USD.

    Every price in the new part of the reply is a candidate (quoted history is
    dropped first). A figure equal to ``ignore_price`` — our own last offer to
    this party, which counterparties usually repeat ("your USD 1,316.43 is above
    our budget") — is skipped when the reply holds another figure, and a figure
    introduced as their counter ("we can counter at …", "we can offer …") beats
    the rest. Otherwise the first figure in the text wins.

    Amounts denominated in INR (₹/INR/Rs near the number) are converted to USD
    at the current rate before the USD plausibility bounds are applied, so a
    rupee-quoted supplier reply doesn't read as a ~96× USD figure.
    """
    try:
        from agents.negotiation_agent.guards import _new_reply_text  # type: ignore[import]
        text = _new_reply_text(body) or body
    except Exception:  # noqa: BLE001
        text = body
    if "[PRICE:" in body:  # the manual endpoint's marker is authoritative
        text = body
    else:
        # per kg / quintal / lb, a total for the lot, European thousands → per metric ton;
        # another currency → left out, so a person reads it (shared/price_reader.py)
        from shared import price_reader
        foreign = price_reader.names_foreign_currency(text)
        text = price_reader.per_mt(text, quantity_mt=quantity_mt)
        if foreign and not _DOLLAR_OR_RUPEE.search(text):
            return None

    rate: float | None = None
    found: dict[int, tuple[float, bool]] = {}  # number start → (USD value, counter context)
    for pattern in _PRICE_PATTERNS:
        for m in pattern.finditer(text):
            start = m.start(1)
            if start in found:
                continue
            try:
                value = float(m.group(1).replace(",", ""))
            except ValueError:
                continue
            if _looks_like_inr(text, m):
                rate = rate or await _usd_inr_rate()
                usd = round(value / rate, 4)
                logger.info("Extracted INR price ₹%s → $%.4f USD (rate %.2f)", value, usd, rate)
                value = usd
            if not settings.price_extraction_min <= value <= settings.price_extraction_max:
                continue
            before = text[max(0, m.start() - 45):start]
            found[start] = (value, bool(_COUNTER_CONTEXT.search(before)) or "[PRICE:" in m.group(0))
    if not found:
        return None
    ordered = [found[k] for k in sorted(found)]
    if ignore_price:
        others = [c for c in ordered if abs(c[0] - ignore_price) > 0.01]
        if others:
            ordered = others
    countered = [v for v, ctx in ordered if ctx]
    return countered[0] if countered else ordered[0][0]


# ---------------------------------------------------------------------------
# Main processing entry point
# ---------------------------------------------------------------------------

MAX_BODY_CHARS = 100_000


def _shortened(raw: InboundRawEmail) -> InboundRawEmail:
    """A database record holds 16 MB, and nobody writes a 100,000-character reply: the rest is pasted
    data. The newest text stands at the top of a mail, so the start is kept."""
    if len(raw.body_text or "") <= MAX_BODY_CHARS and len(raw.body_html or "") <= MAX_BODY_CHARS:
        return raw
    text = raw.body_text or ""
    if len(text) > MAX_BODY_CHARS:
        text = text[:MAX_BODY_CHARS] + f"\n[... shortened by PortLess: the mail had {len(raw.body_text):,} characters]"
    return raw.model_copy(update={"body_text": text, "body_html": (raw.body_html or "")[:MAX_BODY_CHARS]})


async def _learn_relations(raw: InboundRawEmail, inbound_id: str) -> None:
    """What the company says about its business (company_relations.py). An extra: it never fails the mail."""
    try:
        from agents.negotiation_agent.guards import _new_reply_text  # type: ignore[import]
        from services.trade_min import company_relations  # type: ignore[import]
        from shared.orchestration import auto_mail
        if auto_mail.classify(from_address=raw.from_address, subject=raw.subject, headers=raw.raw_headers, body=raw.body_text or "") is None:
            await company_relations.learn_from_mail(raw.from_address, _new_reply_text(raw.body_text or ""), message_id=inbound_id)
    except Exception as exc:  # noqa: BLE001
        logger.info("Relations not read from %s: %s", inbound_id, type(exc).__name__)


async def process_inbound(
    raw: InboundRawEmail,
    negotiation_id_override: str | None = None,
    party_override: str | None = None,
    counter_price_override: float | None = None,
) -> ProcessingResult:
    """Process one inbound email end-to-end, then remember it in knowledge-service
    (RAG) with the deal and party the mapping found."""
    raw = _shortened(raw)
    result = await _process_inbound(raw, negotiation_id_override, party_override, counter_price_override)
    if result.message != "Duplicate — already processed":
        try:
            from shared.orchestration.memory import remember_email
            record = await get_repository().get(result.inbound_id)
            await remember_email(
                direction="inbound", from_address=raw.from_address, to_address=raw.to_address,
                subject=raw.subject, body=raw.body_text or "", message_id=raw.message_id or result.inbound_id,
                deal_id=getattr(record, "deal_id", None), party=getattr(record, "party", None),
            )
        except Exception:  # noqa: BLE001 — memory never fails inbound processing
            logger.debug("Inbound memory skipped for %s", result.inbound_id)
        from shared.background import spawn
        spawn(_learn_relations(raw, result.inbound_id))
    return result


async def cut_off(before: datetime) -> list[InboundEmailRecord]:
    """Mails kept but not read to the end: the server stopped in between."""
    rows = await get_repository().list_all(status=InboundEmailStatus.RECEIVED, limit=50)
    rows += await get_repository().list_all(status=InboundEmailStatus.MAPPED, limit=50)
    return [r for r in rows if (r.updated_at if r.updated_at.tzinfo else r.updated_at.replace(tzinfo=timezone.utc)) < before]


async def read_again(record: InboundEmailRecord) -> None:
    """Only a mail not yet matched to a deal is read again from the start. After that its price or
    answer may have been used already, so a person looks at it."""
    if record.status == InboundEmailStatus.RECEIVED:
        raw = InboundRawEmail(**{k: getattr(record, k) for k in InboundRawEmail.model_fields})
        await _process_inbound(raw, party_override=record.party_hint, resume=record)
        return
    await get_repository().save(record.model_copy(update={
        "status": InboundEmailStatus.NEEDS_OPERATOR, "updated_at": datetime.now(timezone.utc),
        "error": "the server stopped while reading this mail"}))
    from shared.bus import get_publisher
    from shared.domain.events import DomainEvent, EventTopic
    await get_publisher().publish(DomainEvent(topic=EventTopic.DEAL_EXCEPTION, deal_id=record.deal_id or "", payload={
        "source": "recovery", "stage": "INBOUND_MAIL:cut_off", "inbound_id": record.inbound_id,
        "error": f"the {record.party or 'counterparty'}'s e-mail \"{record.subject}\" was not read to the end — read it and act on it",
        "action_required": "read_the_mail"}))


async def _process_inbound(
    raw: InboundRawEmail,
    negotiation_id_override: str | None = None,
    party_override: str | None = None,
    counter_price_override: float | None = None,
    resume: InboundEmailRecord | None = None,
) -> ProcessingResult:
    """Process one inbound email end-to-end.  Safe to call multiple times
    for the same message_id (idempotent via deduplication)."""
    repo = get_repository()
    now = datetime.now(timezone.utc)
    inbound_id = f"IN-{uuid.uuid4().hex[:10].upper()}"

    # ── Deduplicate by message_id ──────────────────────────────────────────
    if raw.message_id and resume is None:
        existing = await repo.find_by_message_id(raw.message_id)
        if existing:
            logger.info(
                "Duplicate inbound email message_id=%s — already stored as %s",
                raw.message_id, existing.inbound_id,
            )
            return ProcessingResult(
                inbound_id=existing.inbound_id,
                status=existing.status,
                negotiation_id=existing.negotiation_id,
                message="Duplicate — already processed",
            )

    # ── Persist initial record immediately (crash-safe) ───────────────────
    record = resume or InboundEmailRecord(
        inbound_id=inbound_id,
        from_address=raw.from_address,
        to_address=raw.to_address,
        subject=raw.subject,
        body_text=raw.body_text,
        body_html=raw.body_html,
        message_id=raw.message_id,
        in_reply_to=raw.in_reply_to,
        references=raw.references,
        attachments=raw.attachments,
        source=raw.source,
        status=InboundEmailStatus.RECEIVED,
        received_at=raw.received_at,
        party_hint=party_override,
        raw_headers=raw.raw_headers,
        created_at=now,
        updated_at=now,
    )
    inbound_id = record.inbound_id
    await repo.save(record)

    # ── Reject self-echo before anything else touches it ──────────────────
    # A shared send+poll mailbox (or an auto-forward/label rule that files
    # PortLess's own sent mail into the polled folder) can hand the exact
    # email PortLess just sent right back to this function as if it were a
    # genuine reply — from_address equals our own outbound sender. Treating
    # that as real input starts a self-feeding loop: draft -> send -> echo
    # back in -> draft again, without either counterparty ever replying.
    # Checked case-insensitively (email local-parts/domains are effectively
    # case-insensitive in practice) before mapping/price-extraction/run_round
    # ever run, so no round is ever advanced off our own mail.
    if _is_self_echo(raw.from_address):
        record = record.model_copy(update={
            "status": InboundEmailStatus.SELF_ECHO,
            "error": (
                f"from_address {raw.from_address!r} matches PortLess's own "
                "outbound sender — treated as a self-echo, not a reply"
            ),
            "updated_at": datetime.now(timezone.utc),
        })
        await repo.save(record)
        logger.warning(
            "Inbound %s is a self-echo (from=%s) — discarding, no round advanced",
            inbound_id, raw.from_address,
        )
        return ProcessingResult(
            inbound_id=inbound_id,
            status=InboundEmailStatus.SELF_ECHO,
            message="Self-echo: from_address matches our own outbound sender.",
        )

    # ── Auto-replies and bounces are not replies (DEF-16) ──────────────────
    from shared.orchestration import auto_mail
    kind = auto_mail.classify(from_address=raw.from_address, subject=raw.subject,
                              headers=raw.raw_headers, body=raw.body_text or "")
    if kind:
        status = InboundEmailStatus.BOUNCE if kind == "bounce" else InboundEmailStatus.AUTO_REPLY
        note = "automatic reply — not the counterparty's answer"
        if kind == "bounce":
            dead = auto_mail.failed_recipient(headers=raw.raw_headers, body=raw.body_text or "",
                                              own=(raw.to_address,))
            marked = await auto_mail.mark_bounced(dead or "", raw.subject or "delivery failed")
            note = f"delivery failure for {dead or 'an unknown address'} — {marked} candidate(s) marked bounced"
        record = record.model_copy(update={"status": status, "error": note, "updated_at": datetime.now(timezone.utc)})
        await repo.save(record)
        logger.info("Inbound %s is a %s (from=%s): %s", inbound_id, kind, raw.from_address, note)
        return ProcessingResult(inbound_id=inbound_id, status=status, message=note)

    # ── Third-party threads: customs broker, Indian missions, government enquiry portals ──
    from services.portal import files  # type: ignore[import]
    third = await _third_party_thread(record, raw)
    if third is not None:
        from shared.orchestration import cha, freight_procurement
        await files.from_email(cha.parse_token(raw.subject) or freight_procurement.parse_token(raw.subject),
                               raw.from_address, raw.attachments)
        return third

    # ── Map to negotiation session ─────────────────────────────────────────
    mapping = await map_email(
        from_address=raw.from_address,
        subject=raw.subject,
        in_reply_to=raw.in_reply_to,
        references=raw.references,
        negotiation_id_override=negotiation_id_override,
        party_override=party_override,
    )

    # ── The LOI → ICPO → FCO broker chain: never answered by the system (loi.py) ──
    from shared.orchestration import loi as loi_mod
    chain = loi_mod.broker_chain_pattern(raw.body_text)
    if chain and (mapping.negotiation_id or getattr(mapping, "outreach_deal_id", None)):
        hitl_id = await _create_price_hitl(
            record, summary=(f"{raw.from_address} wrote with the commodity broker-chain pattern ({', '.join(chain)}) — "
                             "do not send bank details, proof of funds or company documents; confirm the buyer directly. "
                             f"Preview: {(raw.body_text or '')[:200]}"),
            risk_flags=["broker_chain_pattern", *[f"chain_{c}" for c in chain]])
        record = record.model_copy(update={"status": InboundEmailStatus.NEEDS_OPERATOR, "hitl_approval_id": hitl_id,
                                           "error": "broker-chain pattern", "updated_at": datetime.now(timezone.utc)})
        await repo.save(record)
        return ProcessingResult(inbound_id=inbound_id, status=InboundEmailStatus.NEEDS_OPERATOR,
                                negotiation_id=mapping.negotiation_id, message="broker-chain pattern held for a person")

    # ── Buyer answering an outreach introduction (buyer funnel) ────────────
    if getattr(mapping, "outreach_deal_id", None) and not mapping.negotiation_id:
        return await _handle_outreach_reply(record, raw, mapping)

    # ── A supplier leg of a composed deal answering on its own thread ──────
    if getattr(mapping, "leg_id", None) and not mapping.negotiation_id:
        await files.from_email(mapping.leg_deal_id, raw.from_address, raw.attachments)
        return await _handle_leg_reply(record, raw, mapping)

    # ── Supplier quote replying to an RFQ e-mail (sourcing stage) ──────────
    if getattr(mapping, "rfq_id", None) and not mapping.negotiation_id:
        return await _handle_rfq_reply(record, raw, mapping, counter_price_override)

    if not mapping.negotiation_id and mapping.closed_negotiation_id:
        return await _closed_negotiation_reply(record, mapping)

    if not mapping.negotiation_id:
        record = record.model_copy(update={
            "status": InboundEmailStatus.UNMATCHED,
            "mapping_confidence": mapping.confidence,
            "error": mapping.reason,
            "updated_at": datetime.now(timezone.utc),
        })
        await repo.save(record)
        logger.warning("Inbound %s unmatched: %s", inbound_id, mapping.reason)
        return ProcessingResult(
            inbound_id=inbound_id,
            status=InboundEmailStatus.UNMATCHED,
            message=mapping.reason,
        )

    # ── Update record with mapping result ─────────────────────────────────
    deal_id: str | None = None
    try:
        from agents.negotiation_agent.repository import get_repository as neg_repo  # type: ignore[import]
        session = await neg_repo().get_session(mapping.negotiation_id)
        deal_id = session.deal_id if session else None
    except Exception as exc:
        logger.debug("Could not fetch deal_id for negotiation %s: %s", mapping.negotiation_id, exc)

    record = record.model_copy(update={
        "status": InboundEmailStatus.MAPPED,
        "negotiation_id": mapping.negotiation_id,
        "deal_id": deal_id,
        "party": mapping.party,
        "mapping_confidence": mapping.confidence,
        "updated_at": datetime.now(timezone.utc),
    })
    await repo.save(record)

    # ── Who really sent it? ────────────────────────────────────────────────
    # Many negotiations run at once. A reply only moves this one when we know
    # which side it is from AND the sender is a known address of that side.
    # Anything else — a forwarded thread, a third party, the OTHER side writing
    # on this thread, a colleague on a free-mail address — is held for an
    # operator, and never enters the drafting agents' history (so no buyer is
    # ever answered with a supplier's words, or vice versa).
    if mapping.party not in ("buyer", "supplier") or mapping.sender_check not in ("verified", "operator"):
        return await _hold_unverified_sender(record, mapping)
    copied = await _other_side_copied(mapping, raw)
    if copied:
        return await _hold_shared_thread(record, mapping, copied)

    # Record inbound email in negotiation agent's own email_history audit log
    try:
        from agents.negotiation_agent.service import record_inbound_email  # type: ignore[import]
        from agents.negotiation_agent.repository import get_repository as neg_repo  # type: ignore[import]
        neg_session = await neg_repo().get_session(mapping.negotiation_id)
        await record_inbound_email(
            negotiation_id=mapping.negotiation_id,
            deal_id=deal_id or "",
            round_no=neg_session.round_no if neg_session else 0,
            party=mapping.party,
            from_address=raw.from_address,
            subject=raw.subject,
            body=raw.body_text,
        )
    except Exception as exc:
        logger.debug("record_inbound_email (non-fatal): %s", exc)

    # Certificates, invoices and reports attached to it are compared with the order.
    await files.from_email(deal_id, raw.from_address, raw.attachments)

    # The deal's own supplier, verified: its facility address (where the goods are
    # inspected) is read from whatever it writes, at any stage.
    if mapping.party == "supplier" and deal_id:
        from shared.orchestration import supplier_address
        await supplier_address.capture(deal_id, raw.body_text or "", by=f"supplier e-mail {inbound_id}")

    # ── Post-agreement reply (PI acceptance etc.) — never a negotiation round ──
    if mapping.session_status == "AGREED":
        return await _handle_post_agreement_reply(record, raw, mapping)

    # ── Extract counter-price ──────────────────────────────────────────────
    our_last_offer = lot_mt = None
    try:
        from agents.negotiation_agent.repository import get_repository as _neg_repo  # type: ignore[import]
        _session = await _neg_repo().get_session(mapping.negotiation_id)
        if _session is not None:
            lot_mt = _session.quantity_mt
            our_last_offer = (_session.last_offer_to_buyer if mapping.party == "buyer"
                              else _session.last_offer_to_supplier)
    except Exception as exc:  # noqa: BLE001
        logger.debug("last-offer lookup (non-fatal): %s", exc)
    price = counter_price_override or await _extract_price(
        raw.body_text, ignore_price=our_last_offer, quantity_mt=lot_mt)
    if not counter_price_override:
        price = await _price_of_list(mapping, raw.body_text or "", price, our_last_offer)
    if price is None:
        price = await _price_of_bare_acceptance(mapping.negotiation_id, mapping.party, raw.body_text)

    if price is None:
        # A question the deal's facts answer (payment steps, certificates, packing …) gets a
        # drafted answer behind SEND_NEGOTIATION_EMAIL instead of waiting for a person.
        from shared.orchestration import question_agent
        email_id = await question_agent.answer(mapping.negotiation_id, mapping.party, raw.from_address,
                                               raw.subject, raw.body_text or "")
        if email_id:
            record = record.model_copy(update={
                "status": InboundEmailStatus.PROCESSED, "processed_at": datetime.now(timezone.utc),
                "updated_at": datetime.now(timezone.utc),
            })
            await repo.save(record)
            return ProcessingResult(
                inbound_id=inbound_id, status=InboundEmailStatus.PROCESSED,
                negotiation_id=mapping.negotiation_id,
                message=f"Question answered from the deal facts — draft {email_id} waits at its gate.",
            )
        record = record.model_copy(update={
            "status": InboundEmailStatus.NEEDS_OPERATOR,
            "updated_at": datetime.now(timezone.utc),
        })
        await repo.save(record)
        hitl_id = await _create_price_hitl(record)
        record = record.model_copy(update={
            "hitl_approval_id": hitl_id,
            "updated_at": datetime.now(timezone.utc),
        })
        await repo.save(record)
        logger.info(
            "Inbound %s mapped to %s but no price found — HITL %s created",
            inbound_id, mapping.negotiation_id, hitl_id,
        )
        return ProcessingResult(
            inbound_id=inbound_id,
            status=InboundEmailStatus.NEEDS_OPERATOR,
            negotiation_id=mapping.negotiation_id,
            message=f"Price extraction failed. HITL approval {hitl_id} created for operator.",
        )

    record = record.model_copy(update={
        "extracted_price": price,
        "updated_at": datetime.now(timezone.utc),
    })
    await repo.save(record)

    # ── Advance the negotiation ────────────────────────────────────────────
    try:
        from agents.negotiation_agent.service import run_round  # type: ignore[import]
        from agents.negotiation_agent.schemas import RoundRequest  # type: ignore[import]

        neg_response = await run_round(
            mapping.negotiation_id,
            RoundRequest(
                counter_price=price,
                party=mapping.party,
                channel="email",
                inbound_message=raw.body_text,
                attachment_refs=[a.filename for a in raw.attachments] or None,
            ),
        )

        record = record.model_copy(update={
            "status": InboundEmailStatus.PROCESSED,
            "processed_at": datetime.now(timezone.utc),
            "updated_at": datetime.now(timezone.utc),
        })
        await repo.save(record)
        logger.info(
            "Inbound %s → negotiation %s round %d price=%.4f neg_status=%s",
            inbound_id, mapping.negotiation_id, neg_response.round_no,
            price, neg_response.status,
        )
        return ProcessingResult(
            inbound_id=inbound_id,
            status=InboundEmailStatus.PROCESSED,
            negotiation_id=mapping.negotiation_id,
            round_no=neg_response.round_no,
            message=f"Round {neg_response.round_no} advanced. Negotiation status: {neg_response.status}",
        )
    except Exception as exc:
        logger.error("run_round failed for negotiation %s: %s", mapping.negotiation_id, exc)
        record = record.model_copy(update={
            "status": InboundEmailStatus.NEEDS_OPERATOR,
            "error": str(exc),
            "updated_at": datetime.now(timezone.utc),
        })
        await repo.save(record)
        hitl_id = await _create_price_hitl(record)
        record = record.model_copy(update={
            "hitl_approval_id": hitl_id,
            "updated_at": datetime.now(timezone.utc),
        })
        await repo.save(record)
        return ProcessingResult(
            inbound_id=inbound_id,
            status=InboundEmailStatus.NEEDS_OPERATOR,
            negotiation_id=mapping.negotiation_id,
            message=f"run_round() failed: {exc}",
        )


async def _price_of_list(mapping, body: str, price: float | None, our_last_offer: float | None) -> float | None:
    """An order of several products: the figure we read may be the price of one of them. Our own average
    repeated is that average; a price for every product gives the new average; the rest is for a person."""
    from agents.negotiation_agent.repository import get_repository as sessions  # type: ignore[import]
    from services.deals.repository import get_repository as deals  # type: ignore[import]
    from shared.orchestration import order_lines
    try:
        store = deals()
    except RuntimeError:
        return price  # this service runs alone, without the deals store: the figure stays as read
    try:
        session = await sessions().get_session(mapping.negotiation_id)
        deal = await store.get(session.deal_id) if session is not None else None
        if not order_lines.lines_of(deal):
            return price
        new = await order_lines.take_reply(deal.deal_id, mapping.party, order_lines.own_lines(body))
    except Exception as exc:  # noqa: BLE001
        logger.warning("EmailProcessor: products of negotiation %s not read: %s", mapping.negotiation_id, exc)
        return None
    if new:
        return new
    return price if price and our_last_offer and abs(price - our_last_offer) <= 0.01 else None


async def _price_of_bare_acceptance(negotiation_id: str, party: str, body: str) -> float | None:
    """"We accept your offer" names no price: it accepts the last price we put
    to that party. Returns it, so the round runs and the agreement reaches its
    CONFIRM_NEGOTIATION_AGREEMENT gate. None for anything that is not an
    acceptance, or when we never offered that party a price."""
    try:
        from agents.negotiation_agent.graph import _INTENT_UNAVAILABLE, classify_inbound_intent  # type: ignore[import]
        from agents.negotiation_agent.guards import is_explicit_acceptance  # type: ignore[import]
        from agents.negotiation_agent.repository import get_repository as neg_repo  # type: ignore[import]

        session = await neg_repo().get_session(negotiation_id)
        offered = None
        if session is not None:
            offered = session.last_offer_to_buyer if party == "buyer" else session.last_offer_to_supplier
        if not offered:
            return None
        from shared.prompt_injection import looks_like_injection
        if looks_like_injection(body):
            return None  # instructions aimed at the model: an operator reads it
        from agents.negotiation_agent.guards import acceptance_price_consistent  # type: ignore[import]
        if not acceptance_price_consistent(body, float(offered)):
            return None  # it names another amount (e.g. in the buyer's own currency): a person reads it
        verdict = await classify_inbound_intent(party, body, offered)
        intent = verdict["intent"]
        accepted = is_explicit_acceptance(body) if intent == _INTENT_UNAVAILABLE else intent == "ACCEPT"
        return float(offered) if accepted else None
    except Exception as exc:  # noqa: BLE001 — an operator reads it instead
        logger.warning("Bare-acceptance check failed for negotiation %s: %s", negotiation_id, exc)
        return None


_SENDER_REASON = {
    "other_party": "the sender is a known address of the OTHER side of this negotiation",
    "ambiguous": "the sender matches both the buyer and the supplier",
    "unknown": "the sender is not a known address of either side",
}


async def _third_party_thread(record: InboundEmailRecord, raw: InboundRawEmail) -> ProcessingResult | None:
    """Replies that are not a buyer / supplier negotiation: the customs broker on ``[CHA:<deal>]``
    (cha.py), the insurer on ``[INS:<deal>]`` (cargo_cover.py), an Indian mission on ``[MISSION:<id>]`` and buyer enquiries from Trade Connect / the
    Indian Business Portal (gov_leads.py). None when the e-mail is none of them."""
    from shared.orchestration import cargo_cover, cha, freight_procurement, gov_leads, shared_booking
    handled: dict | None = None
    deal_id = cha.parse_token(raw.subject)
    frt_deal = freight_procurement.parse_token(raw.subject)
    try:
        if deal_id:
            handled = {"kind": "cha", "deal_id": deal_id,
                       **(await cha.handle_reply(deal_id, raw.from_address, raw.body_text))}
        elif frt_deal:
            handled = {"kind": "freight_quote", "deal_id": frt_deal,
                       **(await freight_procurement.handle_reply(frt_deal, raw.from_address, raw.body_text))}
        elif (group := shared_booking.parse_token(raw.subject)):
            handled = {"kind": "shared_freight_quote", "deal_id": None,
                       **(await shared_booking.handle_reply(group, raw.from_address, raw.body_text))}
        elif (ins_deal := cargo_cover.parse_token(raw.subject)):
            handled = {"kind": "insurer", "deal_id": ins_deal,
                       **(await cargo_cover.handle_reply(ins_deal, raw.from_address, raw.body_text))}
        elif (rid := gov_leads.parse_token(raw.subject)):
            handled = {"kind": "mission", **(await gov_leads.handle_mission_reply(rid, raw.from_address, raw.body_text))}
        else:
            res = await gov_leads.handle_inbound(raw.from_address, raw.subject, raw.body_text)
            handled = {"kind": "portal_enquiry", "handled": True, **res} if res else None
    except Exception as exc:  # noqa: BLE001
        logger.warning("Inbound %s: third-party thread handling failed: %s", record.inbound_id, exc)
        handled = {"kind": "third_party", "handled": False, "reason": str(exc)[:200]}
    if handled is None:
        return None
    ok = bool(handled.get("handled"))
    status = InboundEmailStatus.PROCESSED if ok else InboundEmailStatus.NEEDS_OPERATOR
    note = f"{handled['kind']}: " + ("handled" if ok else handled.get("reason", "needs a person"))
    record = record.model_copy(update={"status": status, "deal_id": handled.get("deal_id") or record.deal_id,
                                       "error": None if ok else note, "updated_at": datetime.now(timezone.utc)})
    await get_repository().save(record)
    return ProcessingResult(inbound_id=record.inbound_id, status=status, message=note)


async def _hold_unverified_sender(record: InboundEmailRecord, mapping) -> ProcessingResult:
    """Park a reply whose sender could not be tied to the right side. Nothing
    advances; an operator confirms who it is from and resubmits it through
    ``POST /email-processor/inbound/manual`` with ``negotiation_id`` + ``party``."""
    repo = get_repository()
    check = mapping.sender_check or "unknown"
    if mapping.party not in ("buyer", "supplier"):
        why = "it could not be determined whether it is from the buyer or the supplier"
    else:
        why = f"it looks like the {mapping.party}'s reply, but {_SENDER_REASON.get(check, check)}"
    error = f"Sender {record.from_address} not verified for negotiation {mapping.negotiation_id}: {why}"
    hitl_id = await _create_price_hitl(
        record,
        summary=(f"Reply from {record.from_address} on negotiation {mapping.negotiation_id} was NOT processed: "
                 f"{why}. Confirm who sent it, then resubmit it with the negotiation id and party. "
                 f"Preview: {record.body_text[:200]}"),
        risk_flags=["sender_not_verified", f"sender_{check}"],
    )
    record = record.model_copy(update={
        "status": InboundEmailStatus.NEEDS_OPERATOR,
        "error": error,
        "hitl_approval_id": hitl_id,
        "updated_at": datetime.now(timezone.utc),
    })
    await repo.save(record)
    logger.warning("Inbound %s held: %s", record.inbound_id, error)
    return ProcessingResult(
        inbound_id=record.inbound_id,
        status=InboundEmailStatus.NEEDS_OPERATOR,
        negotiation_id=mapping.negotiation_id,
        message=error,
    )


async def _closed_negotiation_reply(record: InboundEmailRecord, mapping) -> ProcessingResult:
    """A reply on a negotiation that already ended. It reopens nothing by itself, but a buyer who
    comes back is worth a person's look, so it never disappears in the unmatched mail."""
    from agents.negotiation_agent.repository import get_repository as neg_repo  # type: ignore[import]
    session = await neg_repo().get_session(mapping.closed_negotiation_id)
    note = f"the negotiation {mapping.closed_negotiation_id} has already ended ({session.status if session else 'unknown'})"
    record = record.model_copy(update={"negotiation_id": mapping.closed_negotiation_id, "deal_id": session.deal_id if session else None,
                                       "party": mapping.party})
    hitl_id = await _create_price_hitl(
        record,
        summary=(f"{record.from_address} wrote although {note}. Nothing was reopened. If there is still a trade in it, "
                 f"start a new prospect or answer by hand. Preview: {record.body_text[:200]}"),
        risk_flags=["negotiation_closed"] + ([] if mapping.sender_check == "verified" else ["sender_not_verified"]))
    record = record.model_copy(update={"status": InboundEmailStatus.NEEDS_OPERATOR, "error": note, "hitl_approval_id": hitl_id,
                                       "updated_at": datetime.now(timezone.utc)})
    await get_repository().save(record)
    return ProcessingResult(inbound_id=record.inbound_id, status=InboundEmailStatus.NEEDS_OPERATOR, message=note)


def _copied_addresses(raw: InboundRawEmail) -> list[str]:
    """Every address in To / Cc of the e-mail, from an IMAP / Mailgun header map or a raw header block."""
    from email.parser import HeaderParser
    from email.utils import getaddresses
    values = [raw.to_address or ""]
    for name, value in (raw.raw_headers or {}).items():
        if name.strip().lower() in ("cc", "to"):
            values.append(str(value))
        elif name == "raw_block":
            block = HeaderParser().parsestr(str(value))
            values += [*(block.get_all("Cc") or []), *(block.get_all("To") or [])]
    return [address.lower() for _, address in getaddresses(values) if "@" in address]


async def _other_side_copied(mapping, raw: InboundRawEmail) -> str | None:
    """The address of the OTHER side when the sender copied it: the two now know each other."""
    addresses = _copied_addresses(raw)
    if len(addresses) < 2 and not (raw.raw_headers or {}):
        return None
    try:
        from agents.negotiation_agent.email_safety import OTHER, owner_of, party_addresses  # type: ignore[import]
        from agents.negotiation_agent.repository import get_repository as neg_repo  # type: ignore[import]
        session = await neg_repo().get_session(mapping.negotiation_id)
        if session is None:
            return None
        deal = None
        try:
            from services.deals.service import get_deal  # type: ignore[import]
            deal = await get_deal(session.deal_id)
        except Exception:  # noqa: BLE001 — the session's own addresses still count
            deal = None
        known = party_addresses(session, deal)
        return next((a for a in addresses if owner_of(a, known) == OTHER.get(mapping.party)), None)
    except Exception as exc:  # noqa: BLE001
        logger.warning("Copied addresses on negotiation %s not checked: %s", mapping.negotiation_id, exc)
        return None


async def _hold_shared_thread(record: InboundEmailRecord, mapping, copied: str) -> ProcessingResult:
    """The buyer copied the supplier (or the other way round). An automatic answer would go to a
    thread both sides read, so nothing is drafted until a person has read it."""
    other = "supplier" if mapping.party == "buyer" else "buyer"
    note = f"the {mapping.party} copied the {other} ({copied}) on its reply"
    hitl_id = await _create_price_hitl(
        record,
        summary=(f"Reply from {record.from_address}: {note}, so both sides may now know each other. Nothing was "
                 f"answered. Read it and write to each side separately. Preview: {record.body_text[:200]}"),
        risk_flags=["other_party_copied", "counterparty_leak"])
    record = record.model_copy(update={"status": InboundEmailStatus.NEEDS_OPERATOR, "error": note, "hitl_approval_id": hitl_id,
                                       "updated_at": datetime.now(timezone.utc)})
    await get_repository().save(record)
    return ProcessingResult(inbound_id=record.inbound_id, status=InboundEmailStatus.NEEDS_OPERATOR,
                            negotiation_id=mapping.negotiation_id, message=note)


# ---------------------------------------------------------------------------
# Outreach replies (buyer funnel)
# ---------------------------------------------------------------------------

async def _handle_outreach_reply(record: InboundEmailRecord, raw: InboundRawEmail, mapping) -> ProcessingResult:
    repo = get_repository()
    deal_id, candidate_id = mapping.outreach_deal_id, mapping.outreach_candidate_id
    record = record.model_copy(update={
        "status": InboundEmailStatus.MAPPED, "deal_id": deal_id, "party": "buyer",
        "mapping_confidence": mapping.confidence, "updated_at": datetime.now(timezone.utc),
    })
    await repo.save(record)
    try:
        from shared.orchestration import outreach
        verdict = await outreach.handle_reply(deal_id, candidate_id, raw.from_address, raw.body_text)
    except Exception as exc:  # noqa: BLE001
        logger.error("Outreach reply %s: handling failed: %s", record.inbound_id, exc)
        verdict = {"verdict": "unclear", "error": str(exc)}

    if verdict.get("verdict") == "interested":
        try:
            from services.deals.repository import get_repository as _deals  # type: ignore[import]
            from shared.orchestration import loi as loi_mod
            _deal = await _deals().get(deal_id)
            cand = next((c for c in (getattr(_deal, "buyer_candidates", None) or []) if c.candidate_id == candidate_id), None)
            await loi_mod.capture_from_reply(deal_id, cand, raw.from_address, raw.body_text)
        except Exception as exc:  # noqa: BLE001
            logger.debug("Outreach reply %s: LOI capture skipped: %s", record.inbound_id, exc)
    if verdict.get("verdict") in ("interested", "declined") and verdict.get("matched", True):
        record = record.model_copy(update={
            "status": InboundEmailStatus.PROCESSED, "processed_at": datetime.now(timezone.utc),
            "updated_at": datetime.now(timezone.utc),
        })
        await repo.save(record)
        return ProcessingResult(
            inbound_id=record.inbound_id, status=InboundEmailStatus.PROCESSED,
            message=f"Buyer reply classified as {verdict['verdict']} for deal {deal_id}"
                    + (" — buyer set, negotiation opens" if verdict.get("buyer_set") else "")
                    + (" — no interested buyer left" if verdict.get("exhausted") else ""),
        )

    if verdict.get("sender_mismatch"):
        summary = (f"{record.from_address} answered the outreach to candidate {candidate_id} of deal {deal_id}, "
                   "but is not the address we wrote to — confirm who this is before treating it as that "
                   f"buyer's reply. Preview: {record.body_text[:200]}")
        flags = ["outreach_reply", "sender_not_verified"]
    else:
        summary = (f"Buyer {record.from_address} replied to the outreach for deal {deal_id} but the "
                   f"intent is unclear — read it and mark the buyer interested / skip. Preview: {record.body_text[:200]}")
        flags = ["outreach_reply", "intent_unclear"]
    hitl_id = await _create_price_hitl(record, summary=summary, risk_flags=flags)
    record = record.model_copy(update={
        "status": InboundEmailStatus.NEEDS_OPERATOR, "hitl_approval_id": hitl_id,
        "updated_at": datetime.now(timezone.utc),
    })
    await repo.save(record)
    return ProcessingResult(
        inbound_id=record.inbound_id, status=InboundEmailStatus.NEEDS_OPERATOR,
        message=f"Outreach reply stored for operator review (approval {hitl_id}).",
    )


async def _handle_leg_reply(record: InboundEmailRecord, raw: InboundRawEmail, mapping) -> ProcessingResult:
    """[LEG:<deal>:<leg>] reply → composition.handle_leg_reply (confirm / decline / PO ack)."""
    repo = get_repository()
    deal_id, leg_id = mapping.leg_deal_id, mapping.leg_id
    record = record.model_copy(update={
        "status": InboundEmailStatus.MAPPED, "deal_id": deal_id, "party": "supplier",
        "mapping_confidence": mapping.confidence, "updated_at": datetime.now(timezone.utc),
    })
    await repo.save(record)
    try:
        from shared.orchestration import composition
        out = await composition.handle_leg_reply(deal_id, leg_id, raw.from_address, raw.body_text, record.inbound_id)
    except Exception as exc:  # noqa: BLE001
        logger.error("Leg reply %s: handling failed: %s", record.inbound_id, exc)
        out = {"handled": False, "reason": str(exc)}
    status = InboundEmailStatus.PROCESSED if out.get("handled") else InboundEmailStatus.NEEDS_OPERATOR
    record = record.model_copy(update={"status": status, "updated_at": datetime.now(timezone.utc),
                                       **({"processed_at": datetime.now(timezone.utc)} if out.get("handled") else {})})
    await repo.save(record)
    return ProcessingResult(inbound_id=record.inbound_id, status=status,
                            message=f"Leg {leg_id} reply for deal {deal_id}: {out.get('verdict') or out.get('reason')}")


# ---------------------------------------------------------------------------
# RFQ replies (sourcing stage) — supplier quote by e-mail
# ---------------------------------------------------------------------------
# RFQs go out by e-mail with an [RFQ:<id>] subject token (sourcing
# _dispatch_by_email). The supplier's reply lands here: the price is extracted
# the same way as a negotiation counter-offer and handed to
# sourcing.receive_quote_by_email, which verifies the supplier (GSTN / DGFT),
# re-scores it and moves the deal MATCHING → NEGOTIATING. No price → the
# operator reads it (PARSE_INBOUND_EMAIL).

async def _handle_rfq_reply(
    record: InboundEmailRecord,
    raw: InboundRawEmail,
    mapping,
    counter_price_override: float | None,
) -> ProcessingResult:
    repo = get_repository()
    rfq_id = mapping.rfq_id
    deal_id: str | None = None
    try:
        from services.sourcing.service import get_rfq  # type: ignore[import]
        rfq = await get_rfq(rfq_id)
        deal_id = rfq.deal_id
    except Exception as exc:  # noqa: BLE001
        logger.warning("RFQ reply %s: RFQ %s lookup failed: %s", record.inbound_id, rfq_id, exc)

    record = record.model_copy(update={
        "status": InboundEmailStatus.MAPPED,
        "deal_id": deal_id,
        "party": "supplier",
        "mapping_confidence": mapping.confidence,
        "updated_at": datetime.now(timezone.utc),
    })
    await repo.save(record)

    price = counter_price_override or await _extract_price(
        raw.body_text, quantity_mt=getattr(rfq, "quantity_mt", None) if deal_id else None)
    if price is None and deal_id is not None:
        # "We confirm the price stands" in answer to our reconfirmation request.
        try:
            from shared.orchestration import quote_reconfirm
            if await quote_reconfirm.confirm_from_reply(rfq, record.from_address, raw.body_text):
                record = record.model_copy(update={"status": InboundEmailStatus.PROCESSED,
                                                   "processed_at": datetime.now(timezone.utc),
                                                   "updated_at": datetime.now(timezone.utc)})
                await repo.save(record)
                return ProcessingResult(inbound_id=record.inbound_id, status=InboundEmailStatus.PROCESSED,
                                        message=f"Quote reconfirmed by the supplier on RFQ {rfq_id}.")
        except Exception as exc:  # noqa: BLE001 - an operator reads it instead
            logger.warning("RFQ reply %s: reconfirmation not applied: %s", record.inbound_id, exc)
    if price is None or deal_id is None:
        hitl_id = await _create_price_hitl(
            record,
            summary=(
                f"Supplier quote reply to RFQ {rfq_id} from {record.from_address} — "
                f"{'RFQ not found' if deal_id is None else 'no price could be extracted'}. "
                f"Preview: {record.body_text[:200]}"
            ),
            risk_flags=["rfq_reply", "price_extraction_failed" if deal_id else "rfq_not_found"],
        )
        record = record.model_copy(update={
            "status": InboundEmailStatus.NEEDS_OPERATOR,
            "hitl_approval_id": hitl_id,
            "updated_at": datetime.now(timezone.utc),
        })
        await repo.save(record)
        return ProcessingResult(
            inbound_id=record.inbound_id,
            status=InboundEmailStatus.NEEDS_OPERATOR,
            message=f"RFQ {rfq_id} reply stored for operator review (approval {hitl_id}).",
        )

    try:
        from services.sourcing.service import receive_quote_by_email  # type: ignore[import]
        quote = await receive_quote_by_email(
            rfq_id, record.from_address, price, body_text=raw.body_text,
        )
        record = record.model_copy(update={
            "status": InboundEmailStatus.PROCESSED,
            "extracted_price": price,
            "processed_at": datetime.now(timezone.utc),
            "updated_at": datetime.now(timezone.utc),
        })
        await repo.save(record)
        try:
            from shared.orchestration import firm_offers
            from shared.orchestration.outreach import composition_enabled
            if composition_enabled() and deal_id:
                from services.deals.service import get_deal as _gd  # type: ignore[import]
                _deal = await _gd(deal_id)
                offer = next((o for o in _deal.supplier_offers if o.supplier_id == quote.supplier_id), None)
                await firm_offers.capture_from_reply(_deal, "supplier", quote.supplier_id, raw.body_text, base={
                    "company_name": getattr(offer, "company_name", ""), "email": record.from_address,
                    "grade": getattr(offer, "grade", None), "price_usd_per_mt": price,
                    "quantity_mt": getattr(offer, "capacity_mt_per_month", None),
                    "min_quantity_mt": getattr(offer, "moq_mt", None), "incoterm": getattr(offer, "incoterm", None) or "FOB",
                    "port": getattr(offer, "port_of_loading", None), "port_km": getattr(offer, "port_km", None),
                    "verified": (bool(offer.gst_verified) and bool(offer.iec_active))
                    if offer is not None and (offer.gst_verified is not None or offer.iec_active is not None) else None,
                })
        except Exception as exc:  # noqa: BLE001 — the quote is recorded whatever happens here
            logger.warning("RFQ reply %s: firm offer not captured: %s", record.inbound_id, exc)
        logger.info(
            "Inbound %s → quote %s for RFQ %s (supplier %s, %.2f USD/MT, decision=%s)",
            record.inbound_id, quote.quote_id, rfq_id, quote.supplier_id, price, quote.re_scored_decision,
        )
        return ProcessingResult(
            inbound_id=record.inbound_id,
            status=InboundEmailStatus.PROCESSED,
            message=f"Quote {quote.quote_id} recorded for RFQ {rfq_id} (decision {quote.re_scored_decision}).",
        )
    except Exception as exc:  # noqa: BLE001
        logger.error("RFQ reply %s: receive_quote failed: %s", record.inbound_id, exc)
        hitl_id = await _create_price_hitl(
            record,
            summary=f"Supplier quote for RFQ {rfq_id} could not be recorded ({exc}). Preview: {record.body_text[:200]}",
            risk_flags=["rfq_reply", "quote_intake_failed"],
        )
        record = record.model_copy(update={
            "status": InboundEmailStatus.NEEDS_OPERATOR,
            "extracted_price": price,
            "hitl_approval_id": hitl_id,
            "error": str(exc),
            "updated_at": datetime.now(timezone.utc),
        })
        await repo.save(record)
        return ProcessingResult(
            inbound_id=record.inbound_id,
            status=InboundEmailStatus.NEEDS_OPERATOR,
            message=f"Quote intake failed: {exc}",
        )


# ---------------------------------------------------------------------------
# Post-agreement replies (deal-stage handling)
# ---------------------------------------------------------------------------
# Once a negotiation is AGREED the thread stays alive: the buyer receives the
# Proforma Invoice and the escrow funding instructions on it, the supplier
# receives the PO and the inspection booking. Their replies map back here
# via the same [NEG:...] token but must never feed run_round() (there is no
# round to run). The one reply we can act on automatically is the buyer
# accepting the PI — detected with the same conservative acceptance guard the
# negotiation agent uses, then gated behind CONFIRM_PI_ACCEPTANCE (policy
# level, default L0). Everything else becomes a PARSE_INBOUND_EMAIL approval
# so a human reads it.

async def _handle_post_agreement_reply(
    record: InboundEmailRecord,
    raw: InboundRawEmail,
    mapping,
) -> ProcessingResult:
    repo = get_repository()
    deal_status: str | None = None
    pi = None
    if record.deal_id:
        try:
            from services.deals.service import get_deal  # type: ignore[import]
            deal = await get_deal(record.deal_id)
            deal_status = deal.status.value if hasattr(deal.status, "value") else str(deal.status)
        except Exception as exc:  # noqa: BLE001
            logger.warning("Post-agreement reply: deal %s lookup failed: %s", record.deal_id, exc)
        try:
            from services.dealmaker.repository import get_repository as _dm_repo  # type: ignore[import]
            pi = await _dm_repo().get_pi_by_deal(record.deal_id)
        except Exception as exc:  # noqa: BLE001
            logger.debug("Post-agreement reply: PI lookup failed: %s", exc)

    try:
        from agents.negotiation_agent.guards import is_explicit_acceptance  # type: ignore[import]
        accepted = is_explicit_acceptance(raw.body_text)
    except Exception:  # noqa: BLE001
        accepted = False

    pi_expired = False
    if pi is not None and pi.status == "SENT":
        from services.dealmaker.service import is_pi_expired  # type: ignore[import]
        pi_expired = is_pi_expired(pi)

    mismatched_price: float | None = None
    if accepted and pi is not None and pi.status == "SENT":
        mismatched_price = await _pi_price_mismatch(raw.body_text or "", pi)

    if (
        mapping.party == "buyer"
        and deal_status == "PI_SENT"
        and pi is not None
        and pi.status == "SENT"
        and accepted
        and not pi_expired
    ):
        hitl_id = await _create_pi_acceptance_hitl(record, pi, mismatched_price=mismatched_price)
        if not hitl_id:  # the yes of a buyer must not get lost
            record = record.model_copy(update={"status": InboundEmailStatus.NEEDS_OPERATOR, "updated_at": datetime.now(timezone.utc)})
            await repo.save(record)
            return ProcessingResult(
                inbound_id=record.inbound_id, status=InboundEmailStatus.NEEDS_OPERATOR, negotiation_id=record.negotiation_id,
                message=f"The buyer accepts PI {pi.pi_id}, but the approval could not be created: confirm it by hand.")
        record = record.model_copy(update={
            "status": InboundEmailStatus.PROCESSED,
            "hitl_approval_id": hitl_id,
            "processed_at": datetime.now(timezone.utc),
            "updated_at": datetime.now(timezone.utc),
        })
        await repo.save(record)
        logger.info(
            "Inbound %s reads as buyer acceptance of PI %s — CONFIRM_PI_ACCEPTANCE %s created",
            record.inbound_id, pi.pi_id, hitl_id,
        )
        return ProcessingResult(
            inbound_id=record.inbound_id,
            status=InboundEmailStatus.PROCESSED,
            negotiation_id=record.negotiation_id,
            message=f"Buyer acceptance of PI {pi.pi_id} detected; approval {hitl_id} created.",
        )

    # Payment chase (todo 23.2): a buyer who has not funded yet asks how to pay — answered from the
    # escrow record behind SEND_NEGOTIATION_EMAIL (question_agent "funding").
    if mapping.party == "buyer" and deal_status in ("PI_ACCEPTED", "ESCROW_PENDING") and not accepted:
        from shared.orchestration import question_agent
        if "funding" in question_agent.topics(raw.body_text):
            email_id = await question_agent.answer(mapping.negotiation_id, "buyer", raw.from_address,
                                                   raw.subject, raw.body_text or "")
            if email_id:
                record = record.model_copy(update={"status": InboundEmailStatus.PROCESSED,
                                                   "processed_at": datetime.now(timezone.utc),
                                                   "updated_at": datetime.now(timezone.utc)})
                await repo.save(record)
                return ProcessingResult(inbound_id=record.inbound_id, status=InboundEmailStatus.PROCESSED,
                                        negotiation_id=record.negotiation_id,
                                        message=f"Payment question answered from the escrow record (draft {email_id})")

    # After delivery: the buyer's acceptance of the goods releases the final
    # escrow tranche (via the CONFIRM_BUYER_ACCEPTANCE gate); a complaint
    # blocks the auto-release immediately and goes to a human.
    if mapping.party == "buyer" and deal_status in ("CLEARED", "PAID") and record.deal_id:
        outcome = await _handle_delivery_reply(record, raw, accepted)
        if outcome is not None:
            return outcome

    # The supplier answers the firm order request (before the PI) or
    # acknowledges the Purchase Order (before the inspection is booked).
    replaced_supplier = False
    if mapping.party == "supplier" and record.deal_id and deal_status:
        try:
            from shared.orchestration import supplier_commitment
            message = await supplier_commitment.handle_supplier_reply(
                record.deal_id, deal_status, raw.body_text or "", record.inbound_id,
                from_address=record.from_address,
            )
            if message is None:
                replaced_supplier = await supplier_commitment.sent_by_replaced_supplier(
                    record.deal_id, record.from_address)
        except Exception as exc:  # noqa: BLE001 — a person reads it instead
            logger.warning("Supplier reply %s: commitment handling failed: %s", record.inbound_id, exc)
            message = None
        if message:
            record = record.model_copy(update={
                "status": InboundEmailStatus.PROCESSED,
                "processed_at": datetime.now(timezone.utc),
                "updated_at": datetime.now(timezone.utc),
            })
            await repo.save(record)
            return ProcessingResult(
                inbound_id=record.inbound_id, status=InboundEmailStatus.PROCESSED,
                negotiation_id=record.negotiation_id, message=message,
            )

    hitl_id = await _create_price_hitl(
        record,
        summary=(
            f"Post-agreement reply from {record.party or 'counterparty'} "
            f"{record.from_address} (deal {deal_status or 'unknown'}) — read and act. "
            + (f"PI {pi.pi_id} has expired: extend it before an acceptance can be recorded. " if pi_expired else "")
            + ("This supplier no longer holds the order request: the order moved to a standby supplier. "
               if replaced_supplier else "")
            + f"Preview: {record.body_text[:200]}"
        ),
        risk_flags=["post_agreement_reply", *(["pi_expired"] if pi_expired else []),
                    *(["supplier_replaced"] if replaced_supplier else [])],
    )
    record = record.model_copy(update={
        "status": InboundEmailStatus.NEEDS_OPERATOR,
        "hitl_approval_id": hitl_id,
        "updated_at": datetime.now(timezone.utc),
    })
    await repo.save(record)
    return ProcessingResult(
        inbound_id=record.inbound_id,
        status=InboundEmailStatus.NEEDS_OPERATOR,
        negotiation_id=record.negotiation_id,
        message=f"Post-agreement reply stored for operator review (approval {hitl_id}).",
    )


_DISPUTE_PATTERN = re.compile(
    r"\b(damaged|dispute|reject(?:ed|ing)? the (?:goods|shipment|cargo)|short[- ]?shipment|"
    r"quality (?:issue|problem|complaint)|not (?:acceptable|as per|according to)|"
    r"wrong (?:goods|product|grade)|claims?|damages?|broken|torn|leak(?:ed|ing|s)?|spoil(?:ed|t)|mou?ld(?:y)?|"
    r"wet|contaminated|infested|missing|short(?:age)?|defects?|defective|off[- ]spec)\b",
    re.IGNORECASE,
)
_NO_PROBLEM = re.compile(
    r"\b(?:no|not|nothing|none|never|without(?: any)?|free (?:of|from))\b(?:\s+(?:any|is|was|were|are|been|bags?|a|found|visible|or))*"
    r"\s+(?:damaged?|damages|broken|torn|claims?|missing|shortages?|defects?|defective|leaks?|leaking|wet|spoiled|mou?ldy?)"
    r"(?:\s+(?:or|and|,)\s+(?:damaged?|broken|torn|missing|wet|defective|leaking))*\b", re.IGNORECASE)


def _reports_a_problem(text: str) -> bool:
    """The buyer's own words (not the quoted mail) name something wrong with the goods."""
    from agents.negotiation_agent.guards import _new_reply_text
    return bool(_DISPUTE_PATTERN.search(_NO_PROBLEM.sub(" ", _new_reply_text(text or "") or (text or ""))))


async def _handled(record: InboundEmailRecord, message: str) -> ProcessingResult:
    now = datetime.now(timezone.utc)
    record = record.model_copy(update={"status": InboundEmailStatus.PROCESSED, "processed_at": now, "updated_at": now})
    await get_repository().save(record)
    return ProcessingResult(inbound_id=record.inbound_id, status=InboundEmailStatus.PROCESSED,
                            negotiation_id=record.negotiation_id, message=message)


async def _handle_delivery_reply(record: InboundEmailRecord, raw: InboundRawEmail, accepted: bool):
    """Buyer reply after CLEARED: acceptance → CONFIRM_BUYER_ACCEPTANCE gate;
    complaint → escrow dispute (blocks the inspection-window auto-release) +
    operator review. Returns None when neither applies (caller falls back)."""
    repo = get_repository()
    try:
        from services.escrow_guard.repository import get_repository as _eg_repo  # type: ignore[import]
        hold = await _eg_repo().get_hold_by_deal(record.deal_id or "")
    except Exception as exc:  # noqa: BLE001
        logger.warning("Delivery reply: escrow lookup failed for %s: %s", record.deal_id, exc)
        return None
    if hold is None:
        return None
    pending_final = [t for t in (hold.tranches or []) if t.trigger == "ACCEPTED" and t.status == "PENDING"]
    from agents.negotiation_agent.guards import _new_reply_text
    from services.escrow_guard import money_back  # type: ignore[import]
    words = _new_reply_text(raw.body_text or "") or (raw.body_text or "")
    claim = money_back.claim_of(hold)
    if claim is not None and claim.status == "NEEDS_FACTS":
        qty = claim.quantity_mt or money_back.bad_quantity(words, claim.loaded_mt or 0.0)
        # the photos of this e-mail are already kept (files.from_email)
        if (qty and not claim.quantity_mt and await money_back.set_quantity(hold, qty)) or await money_back.advance(hold.deal_id):
            return await _handled(record, "The buyer's answer about the bad part of the goods is taken over.")
    if not pending_final or hold.disputed:
        return None
    final_amount = round(sum((t.amount or 0.0) for t in pending_final), 2)

    if _reports_a_problem(raw.body_text or ""):
        held = True
        try:
            if await money_back.complain(hold, f"Buyer e-mail: {words[:300]}", record.from_address) == "claim":
                return await _handled(record, "Part of the goods is bad: the rest of the money is held, an offer is prepared.")
        except Exception as exc:  # noqa: BLE001
            logger.error("Delivery reply: could not raise dispute on %s: %s", hold.escrow_id, exc)
            held = False
        hitl_id = await _create_price_hitl(
            record,
            summary=(f"Buyer {record.from_address} reports a problem with the delivered goods — "
                     f"final tranche {final_amount:,.2f} {hold.currency} "
                     f"{'is on hold' if held else 'could NOT be put on hold: open a dispute on the escrow now'}. Preview: {record.body_text[:200]}"),
            risk_flags=["buyer_complaint", "escrow_disputed" if held else "escrow_not_held"],
        )
        record = record.model_copy(update={
            "status": InboundEmailStatus.NEEDS_OPERATOR, "hitl_approval_id": hitl_id,
            "updated_at": datetime.now(timezone.utc),
        })
        await repo.save(record)
        return ProcessingResult(
            inbound_id=record.inbound_id, status=InboundEmailStatus.NEEDS_OPERATOR,
            negotiation_id=record.negotiation_id,
            message=f"Buyer complaint — escrow {hold.escrow_id} {'disputed' if held else 'NOT held'}, approval {hitl_id} created.",
        )

    if not accepted:
        return None
    try:
        from services.hitl_approval.service import create_approval  # type: ignore[import]
        from services.hitl_approval.schemas import CreateApprovalRequest  # type: ignore[import]
        from services.escrow_guard.service import not_delivered_flags
        from shared.orchestration.autonomy_policy import resolve_gate
        early = not_delivered_flags(hold)
        spec = resolve_gate("CONFIRM_BUYER_ACCEPTANCE", amount=final_amount, conditions_ok=not early)
        approval = await create_approval(CreateApprovalRequest(
            deal_id=record.deal_id or "",
            action="CONFIRM_BUYER_ACCEPTANCE",
            summary=(f"Buyer {record.from_address} accepts the delivered goods — release the final "
                     f"tranche {final_amount:,.2f} {hold.currency} of escrow {hold.escrow_id}. "
                     f"Preview: {record.body_text[:200]}"),
            financial_impact_usd=final_amount,
            risk_flags=["money_movement", "buyer_acceptance_detected", *early],
            autonomy_level="L0" if early else spec.level,
            expires_at=spec.expires_at_iso(),
            default_on_timeout=spec.default_on_timeout,
            callback_payload={
                "deal_id": record.deal_id, "escrow_id": hold.escrow_id,
                "accepted_by": record.from_address, "notes": raw.body_text[:500],
                "inbound_id": record.inbound_id,
            },
            idempotency_key=f"buyer-accept-{hold.escrow_id}",
        ))
        hitl_id = approval.approval_id
    except Exception as exc:  # noqa: BLE001
        logger.error("Delivery reply: CONFIRM_BUYER_ACCEPTANCE creation failed: %s", exc)
        return None
    record = record.model_copy(update={
        "status": InboundEmailStatus.PROCESSED, "hitl_approval_id": hitl_id,
        "processed_at": datetime.now(timezone.utc), "updated_at": datetime.now(timezone.utc),
    })
    await repo.save(record)
    logger.info("Inbound %s reads as buyer goods acceptance — CONFIRM_BUYER_ACCEPTANCE %s", record.inbound_id, hitl_id)
    return ProcessingResult(
        inbound_id=record.inbound_id, status=InboundEmailStatus.PROCESSED,
        negotiation_id=record.negotiation_id,
        message=f"Buyer acceptance of the goods detected; approval {hitl_id} created.",
    )


# "USD 1,180" / "US$ 1,180" / "INR 98,000" — the currency in front of the figure,
# which the negotiation price patterns (built for counters) do not all cover.
_CURRENCY_FIRST = re.compile(r"(?:USD|US\$|INR|Rs\.?)\s*([\d,]+(?:\.\d{1,2})?)", re.IGNORECASE)


async def _pi_price_mismatch(body: str, pi) -> float | None:
    """A price the buyer names in its acceptance that is neither the PI's unit
    price nor its total — "we accept the PI at USD 1,180" for a PI at 1,225.

    Returns the first such figure (USD), or None when every figure matches the
    PI (or none is named: a bare acceptance accepts the PI as issued). Only the
    new part of the reply counts; quoted history is dropped.
    """
    try:
        from agents.negotiation_agent.guards import _new_reply_text  # type: ignore[import]
        text = _new_reply_text(body) or body
    except Exception:  # noqa: BLE001
        text = body
    unit = float(getattr(pi, "agreed_price", 0) or 0)
    total = float(getattr(pi, "total_value", 0) or 0)
    references = [r for r in (unit, total) if r > 0]
    if not references:
        return None
    from shared import price_reader
    text = price_reader.per_mt(text, quantity_mt=float(getattr(pi, "quantity_mt", 0) or 0) or None, keep_unknown=True)

    rate: float | None = None
    seen: set[int] = set()
    figures: list[tuple[int, float]] = []
    for pattern in (*_PRICE_PATTERNS, _CURRENCY_FIRST):
        for m in pattern.finditer(text):
            start = m.start(1)
            if start in seen:
                continue
            seen.add(start)
            try:
                value = float(m.group(1).replace(",", ""))
            except ValueError:
                continue
            if value <= 0:
                continue
            if _looks_like_inr(text, m) or re.match(r"(?:INR|Rs)", m.group(0), re.IGNORECASE):
                rate = rate or await _usd_inr_rate()
                # A rupee figure is a conversion, so allow 1 % for the rate used.
                usd = value / rate
                if any(abs(usd - r) <= r * 0.01 for r in references):
                    continue
                figures.append((start, round(usd, 2)))
                continue
            if any(abs(value - r) <= max(0.01, r * 0.0005) for r in references):
                continue
            figures.append((start, value))
    if not figures:
        return None
    return sorted(figures)[0][1]


async def _create_pi_acceptance_hitl(record: InboundEmailRecord, pi,
                                     mismatched_price: float | None = None) -> str:
    """CONFIRM_PI_ACCEPTANCE for a buyer's e-mailed acceptance. When the e-mail
    names a price that is not the PI's, the gate is forced to L0 with flag
    ``pi_price_mismatch`` and the summary names both prices — APPROVE would
    record the PI as issued, so a person confirms the price with the buyer first."""
    try:
        from services.hitl_approval.service import create_approval  # type: ignore[import]
        from services.hitl_approval.schemas import CreateApprovalRequest  # type: ignore[import]
        from shared.orchestration.autonomy_policy import resolve_level

        mismatch_note = ""
        if mismatched_price is not None:
            unit = float(getattr(pi, "agreed_price", 0) or 0)
            mismatch_note = (
                f"PRICE MISMATCH: the e-mail names {pi.currency} {mismatched_price:,.2f}, the PI is "
                f"{pi.currency} {unit:,.2f} per MT / {pi.currency} {float(pi.total_value):,.2f} total — "
                "confirm the price with the buyer before approving (approval records the PI as issued). "
            )
        req = CreateApprovalRequest(
            deal_id=record.deal_id or "",
            action="CONFIRM_PI_ACCEPTANCE",
            summary=(
                f"Buyer {record.from_address} appears to accept PI {pi.pi_id} "
                f"({pi.currency} {pi.total_value:,.2f}). {mismatch_note}Preview: {record.body_text[:200]}"
            ),
            financial_impact_usd=float(pi.total_value),
            risk_flags=["buyer_acceptance_detected",
                        *(["pi_price_mismatch"] if mismatched_price is not None else [])],
            autonomy_level=("L0" if mismatched_price is not None
                            else resolve_level("CONFIRM_PI_ACCEPTANCE")),
            callback_payload={
                "pi_id": pi.pi_id,
                "deal_id": record.deal_id,
                "accepted_by": record.from_address,
                "buyer_email": record.from_address,
                "notes": f"Accepted by email reply (inbound {record.inbound_id}): {record.subject}",
                "inbound_id": record.inbound_id,
            },
            idempotency_key=f"pi-accept-{pi.pi_id}",
        )
        approval = await create_approval(req)
        return approval.approval_id
    except Exception as exc:  # noqa: BLE001
        logger.error("CONFIRM_PI_ACCEPTANCE creation failed for %s: %s", record.inbound_id, exc)
        return ""


# ---------------------------------------------------------------------------
# HITL helper
# ---------------------------------------------------------------------------

async def _create_price_hitl(
    record: InboundEmailRecord,
    summary: str | None = None,
    risk_flags: list[str] | None = None,
) -> str:
    """Create a HITL approval so an operator can read the email and supply
    what the pipeline could not extract (price / intent)."""
    try:
        from services.hitl_approval.service import create_approval  # type: ignore[import]
        from services.hitl_approval.schemas import CreateApprovalRequest  # type: ignore[import]

        req = CreateApprovalRequest(
            deal_id=record.deal_id or record.negotiation_id or record.inbound_id,
            action="PARSE_INBOUND_EMAIL",
            summary=summary or (
                f"Inbound email from {record.from_address} — price could not be "
                f"extracted automatically. Preview: {record.body_text[:200]}"
            ),
            risk_flags=risk_flags or ["price_extraction_failed"],
            autonomy_level="L0",
            callback_payload={
                "inbound_id": record.inbound_id,
                "negotiation_id": record.negotiation_id,
                "party": record.party,
                "from_address": record.from_address,
                "body_preview": record.body_text[:500],
            },
            idempotency_key=record.inbound_id,
        )
        approval = await create_approval(req)
        return approval.approval_id
    except Exception as exc:
        logger.error("HITL creation failed for inbound %s: %s", record.inbound_id, exc)
        return ""


# ---------------------------------------------------------------------------
# Query helpers
# ---------------------------------------------------------------------------

async def get_inbound(inbound_id: str) -> InboundEmailRecord:
    record = await get_repository().get(inbound_id)
    if not record:
        raise ValueError(f"Inbound email not found: {inbound_id}")
    return record


async def list_inbound(
    status: InboundEmailStatus | None = None,
    negotiation_id: str | None = None,
    limit: int = 100,
) -> list[InboundEmailRecord]:
    return await get_repository().list_all(
        status=status, negotiation_id=negotiation_id, limit=limit
    )
