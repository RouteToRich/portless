"""Negotiation Agent service layer.

Orchestrates:
  1. start_negotiation() — initialise session, load trade context, run first graph tick
  2. run_round()         — ingest inbound counter-offer, run one graph pass
  3. get_negotiation()   — read session state
  4. list_rounds()       — retrieve round history
  5. list_email_history()  — email audit trail for a negotiation
  6. send_approved_email() — called by HITL callback when operator approves;
                             delegates SMTP transport to the Email Sender service
  7. reject_email()        — called by HITL callback when operator rejects
  8. finalize_agreement()  — called by the CONFIRM_NEGOTIATION_AGREEMENT HITL
                             callback on APPROVE; the ONLY path to status AGREED
  9. reject_agreement()    — same callback on REJECT; reopens the negotiation

Email transport (IMAP fetch + SMTP send) lives in services/email_gateway/;
inbound processing lives in services/email_processor/. This flow calls the
Email Gateway to deliver approved drafts.
"""
from __future__ import annotations

import asyncio
import logging
import re
import uuid
from datetime import datetime, timezone
from decimal import Decimal
from typing import Any

from shared.bus.publisher import get_publisher
from shared.domain.events import DomainEvent, EventTopic

from .config import settings
from .email_history import (
    history_time,
    EmailDirection,
    EmailHistoryRecord,
    EmailStatus,
    ISSUED_STATUSES,
    get_email_repository,
)
from .graph import NegotiationGraphState, build_negotiation_graph
from .guards import compute_net_margin
from .market_intel import fetch_both, get_usd_inr_rate
from .trade_context import trade_context_for_product
from .repository import NegotiationRepository, get_repository
from .schemas import (
    CostEnvelope,
    NegotiationPolicy,
    NegotiationResponse,
    NegotiationRound,
    NegotiationSession,
    NegotiationStatus,
    RoundRequest,
    StartNegotiationRequest,
)

logger = logging.getLogger(__name__)

_SMTP_FROM = "portless-trade@portless.io"


# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------

async def _safe_call(coro: object) -> object:
    try:
        return await coro  # type: ignore[arg-type]
    except Exception as exc:
        return exc


def _session_to_response(session: NegotiationSession, reasoning: str = "", **extra: object) -> NegotiationResponse:
    return NegotiationResponse(
        negotiation_id=session.negotiation_id,
        deal_id=session.deal_id,
        status=session.status,
        round_no=session.round_no,
        current_bid=session.current_bid,
        current_ask=session.current_ask,
        agreed_price=session.agreed_price,
        margin_at_current=session.margin_at_current,
        hitl_required=session.hitl_required,
        qc_provider=session.qc_provider,
        reasoning=reasoning or None,
        **extra,
    )


# ---------------------------------------------------------------------------
# QC provider costing — the buyer's opted inspector is a real price component
# ---------------------------------------------------------------------------

_DEFAULT_QC_QUANTITY_MT = 25.0
"""Fallback shipment size (~one 40' FCL) for converting a lump-sum inspection
fee into a per-unit cost when the caller supplied no quantity."""


async def _quote_qc_cost_per_unit(
    provider: str | None,
    quantity_mt: float | None,
    deal_id: str = "",
    hs_code: str = "",
) -> tuple[str, float] | None:
    """Quote the per-unit QC inspection cost via Shield-Link.

    Returns ``(resolved_provider, qc_cost_per_unit_usd)``. Never raises —
    pricing must not block on the QC quote; on any failure it falls back to
    the static catalog fee, and returns None only if even that is unavailable.
    """
    from shared.connectors.qc_providers import (
        QC_PROVIDER_CATALOG,
        bookable_qc_provider,
        cheapest_qc_provider,
    )

    qty = quantity_mt or _DEFAULT_QC_QUANTITY_MT
    # A provider that is not enabled (QC_PROVIDERS_ENABLED) is never booked,
    # so it is never priced either: the enabled one stands in.
    resolved = bookable_qc_provider(provider) if provider else None
    # Unopted → price on the cheapest catalog provider: that is who would be
    # booked if the buyer never picks one (see shield_link's fallback rule),
    # so the floor and the eventual booking always price the same inspector.
    key = resolved or cheapest_qc_provider()
    try:
        from services.shield_link.schemas import QcQuoteRequest  # type: ignore[import]
        from services.shield_link.service import quote_qc  # type: ignore[import]
        quote = await quote_qc(QcQuoteRequest(
            provider=key, deal_id=deal_id or None,
            hs_code=hs_code or None, quantity_mt=qty,
        ))
        per_unit = quote.qc_cost_per_unit_usd or round(quote.fee_usd / qty, 4)
        return quote.provider, per_unit
    except Exception as exc:
        logger.warning("QC quote via Shield-Link failed (%s) — using catalog fallback", exc)
    meta = QC_PROVIDER_CATALOG.get(key)
    if meta is None:
        return None
    return key, round(float(meta["indicative_fee_usd"]) / qty, 4)


async def _seed_qc_costing(payload: StartNegotiationRequest) -> tuple[str | None, CostEnvelope | None]:
    """Bake the QC inspection cost into the envelope before the first offer.

    A caller-supplied non-zero qc_cost is kept as-is. Otherwise the (opted or
    default) provider is quoted and its per-unit cost written into the
    envelope, so the very first CIF price floor already covers inspection.
    Returns ``(buyer_opted_provider_or_None, envelope)``.
    """
    from shared.connectors.qc_providers import resolve_qc_provider

    opted = resolve_qc_provider(payload.qc_provider)
    envelope = payload.cost_envelope
    if envelope is not None and float(envelope.qc_cost) > 0:
        return opted, envelope
    quoted = await _quote_qc_cost_per_unit(
        opted, payload.quantity_mt, payload.deal_id, payload.product_code,
    )
    if quoted is None:
        return opted, envelope
    _, per_unit = quoted
    envelope = (envelope or CostEnvelope()).model_copy(
        update={"qc_cost": Decimal(str(per_unit))}
    )
    return opted, envelope


async def _seed_logistics_cost(payload: StartNegotiationRequest) -> float | None:
    """Quote the lane's per-unit ocean-freight cost via Shield-Link.

    Buyer prices are CIF and supplier quotes Ex-Works, so the freight cost is
    part of PortLess's margin and must be in the floor from round 0. A
    caller-supplied value wins; the feature can be disabled via
    NEGOTIATION_FREIGHT_COST_ENABLED=false. Never raises — on any failure the
    legacy behavior (logistics 0, margin overstated) applies with a loud log.
    """
    if payload.logistics_cost_usd is not None:
        return payload.logistics_cost_usd
    if not settings.freight_cost_enabled:
        return None
    try:
        from services.shield_link.schemas import FreightQuoteRequest  # type: ignore[import]
        from services.shield_link.service import quote_freight  # type: ignore[import]
        quote = await quote_freight(FreightQuoteRequest(
            deal_id=payload.deal_id,
            origin_port=payload.origin_port,
            destination_port=payload.destination_port or payload.buyer_country_code,
            quantity_mt=payload.quantity_mt or _DEFAULT_QC_QUANTITY_MT,
            hs_code=payload.product_code,
        ))
        per_unit = quote.logistics_cost_per_unit_usd
        if per_unit is None and quote.rate_usd_per_container:
            per_unit = round(quote.total_freight_usd / _DEFAULT_QC_QUANTITY_MT, 4)
        return per_unit
    except Exception as exc:
        logger.warning(
            "Freight quote via Shield-Link failed (%s) — logistics_cost stays 0; "
            "negotiation margins will be OVERSTATED by the freight cost", exc,
        )
        return None


async def _apply_buyer_qc_choice(session: NegotiationSession, provider: str) -> None:
    """Persist the buyer's opted QC provider and re-price the envelope.

    The floor recomputes from the new qc_cost on the next graph pass, so a
    costlier inspector automatically tightens (raises) the buyer price floor
    — the existing near-floor HITL guard then flags any squeeze.
    """
    quoted = await _quote_qc_cost_per_unit(
        provider, session.quantity_mt, session.deal_id, session.product_code,
    )
    # The provider actually priced (and later booked): a choice that is not
    # enabled (QC_PROVIDERS_ENABLED) is recorded as the enabled stand-in.
    session.qc_provider = quoted[0] if quoted is not None else provider
    if quoted is not None:
        _, per_unit = quoted
        envelope = session.cost_envelope or CostEnvelope()
        session.cost_envelope = envelope.model_copy(
            update={"qc_cost": Decimal(str(per_unit))}
        )
    logger.info(
        "Negotiation %s: buyer opted QC provider %s (qc_cost/unit=%s)",
        session.negotiation_id, provider,
        session.cost_envelope.qc_cost if session.cost_envelope else "n/a",
    )


def _graph_state_to_status(routing: str, hitl_required: bool = False) -> NegotiationStatus:
    if routing == "NEGOTIATION_AGREED":
        # A detected agreement is provisional: the session parks at HITL_PENDING
        # behind a CONFIRM_NEGOTIATION_AGREEMENT approval, and only the operator's
        # APPROVE (via finalize_agreement) moves it to AGREED. Neither the LLM nor
        # the deterministic guards ever close a deal on their own.
        return "HITL_PENDING"
    if routing == "NEGOTIATION_FAILED":
        return "FAILED"
    if routing == "HITL_APPROVAL":
        return "HITL_PENDING"
    # An agent drafted an outbound message this pass; it is L0-gated for approval.
    # Reflect HITL_PENDING when the draft was flagged (near-floor / first-outbound),
    # otherwise ROUND (active round, awaiting the next reply).
    return "HITL_PENDING" if hitl_required else "ROUND"


# ---------------------------------------------------------------------------
# Conversation history — party-scoped transcript fed to the drafting agents
# ---------------------------------------------------------------------------

_HISTORY_MAX_MESSAGES = 10
_HISTORY_BODY_CHARS = 400


def _format_history(records: list[EmailHistoryRecord], party: str) -> str:
    """Build a compact, party-scoped transcript of *actually communicated* emails.

    Only messages the counterpart truly saw are included — outbound that reached
    ``SENT`` / ``MODIFIED_SENT`` and inbound that is ``RECEIVED``. Unsent drafts
    (``DRAFT`` / ``PENDING_APPROVAL`` / ``REJECTED`` / ``FAILED``) are excluded so
    the agent never "continues" from a message that was never sent. Scoping by
    ``party`` keeps the buyer thread out of the supplier agent's context and
    vice-versa, so neither side's price can leak across.
    """
    relevant = [
        r for r in records
        if r.party == party and (
            (r.direction == EmailDirection.INBOUND and r.status == EmailStatus.RECEIVED)
            or (
                r.direction == EmailDirection.OUTBOUND
                and r.status in ISSUED_STATUSES
            )
        )
    ]
    relevant.sort(key=lambda r: r.created_at)
    relevant = relevant[-_HISTORY_MAX_MESSAGES:]

    lines: list[str] = []
    for r in relevant:
        who = f"PortLess → {party}" if r.direction == EmailDirection.OUTBOUND else f"{party} → PortLess"
        body = " ".join((r.body or "").split())
        if len(body) > _HISTORY_BODY_CHARS:
            body = body[:_HISTORY_BODY_CHARS] + "…"
        lines.append(f"[round {r.round_no}] {who}: {body}")
    return "\n".join(lines)


async def _build_conversation_history(negotiation_id: str) -> dict[str, str]:
    """Return party-scoped conversation transcripts for the drafting agents.

    Sourced from the ``email_history`` audit log so each agent can continue its
    thread coherently (reference prior offers, avoid re-conceding). Best-effort —
    returns empty strings on any error so drafting never breaks.
    """
    try:
        records = await get_email_repository().list_by_negotiation(negotiation_id)
    except Exception as exc:
        logger.warning("Could not load conversation history for %s: %s", negotiation_id, exc)
        return {"buyer": "", "supplier": ""}
    return {
        "buyer": _format_history(records, "buyer"),
        "supplier": _format_history(records, "supplier"),
    }


_EX_WORKS = re.compile(r"\b(?:ex[- ]?works|exw|ex[- ]?factory|ex[- ]?mill|ex[- ]?godown|at our (?:factory|mill|warehouse))\b",
                       re.IGNORECASE)
_FOB = re.compile(r"\b(?:fob|free on board)\b", re.IGNORECASE)


def supplier_basis_from(text: str | None, current: str = "FOB") -> str:
    """The supplier's price basis as its own e-mail states it (FOB unless it says ex-works)."""
    t = text or ""
    if _EX_WORKS.search(t) and not _FOB.search(t):
        return "EXW"
    if _FOB.search(t):
        return "FOB"
    return current


def _key_set(*names: str) -> bool:
    import os
    return any(os.getenv(n, "").strip() for n in names)


def _capture_buyer_packing(session: NegotiationSession, message: str | None) -> NegotiationSession:
    """Merge the packing the buyer wrote into the session (shared/orchestration/packing.py)."""
    from shared.orchestration import packing
    from .guards import _new_reply_text
    found = packing.parse_packing(_new_reply_text(message or "") or message)
    if found is not None:
        session.packing = packing.merge(session.packing, found).model_dump(mode="json")
        logger.info("Negotiation %s: buyer packing — %s", session.negotiation_id, packing.describe(session.packing))
    return session


async def _seed_packing_from_outreach(session: NegotiationSession) -> NegotiationSession:
    """The buyer may have stated its packing already, replying to our introduction."""
    try:
        from shared.orchestration import packing
        from .briefing import _load_deal, _selected_candidate
        deal = await _load_deal(session.deal_id)
        cand = _selected_candidate(deal, getattr(session, "buyer_email", None)) if deal else None
        text = getattr(getattr(cand, "requirement", None), "packaging", None) if cand else None
        if text:
            spec = packing.parse_packing(text) or packing.PackingSpec(notes=str(text)[:300], raw=str(text))
            spec.source = "buyer's reply to our introduction"
            session.packing = spec.model_dump(mode="json")
    except Exception as exc:  # noqa: BLE001
        logger.debug("Negotiation %s: outreach packing unavailable: %s", session.negotiation_id, exc)
    return session


async def _incentive_pct(hs_code: str | None) -> float:
    """RoDTEP + drawback % for the product, only once eligibility is confirmed. Never raises."""
    try:
        from services.trade_min import incentives  # type: ignore[import]
        entry = await incentives.entry_for(hs_code or "")
        if entry is not None and entry.eligible_confirmed:
            return float(entry.rodtep_pct or 0.0) + float(getattr(entry, "rosctl_pct", 0.0) or 0.0) + float(entry.drawback_pct or 0.0)
    except Exception as exc:  # noqa: BLE001
        logger.debug("Cost sheet: incentives for %s unavailable: %s", hs_code, exc)
    return 0.0


async def refresh_cost_sheet(session: NegotiationSession) -> NegotiationSession:
    """Work out every PortLess cost for this deal before anything is drafted.
    Never raises — on failure the session keeps its previous sheet."""
    from shared.orchestration import trade_costs
    try:
        address = None
        market = session.buyer_country_code
        inspection_types: list[str] | None = None
        supplier_currency: str | None = None
        sale_incoterm: str | None = None
        products: list[Any] = []
        from shared.orchestration import order_lines
        try:
            from services.deals.service import get_deal  # type: ignore[import]
            deal = await get_deal(session.deal_id)
            products = order_lines.lines_of(deal)
            market = getattr(deal, "market", None) or market
            from shared.orchestration import inspection_plan
            inspection_types = inspection_plan.normalise(deal.inspection_types) if getattr(
                deal, "inspection_types", None) else inspection_plan.default_types()
            supplier = next((p for p in (deal.parties or [])
                             if (getattr(p.role, "value", p.role) or "").lower() == "supplier"), None)
            address = getattr(supplier, "address", None) if supplier else None
            from shared.currency import party_currency
            supplier_currency = party_currency(getattr(supplier, "country", None) if supplier else "IN")
            chosen = next((c for c in (getattr(deal, "buyer_candidates", None) or [])
                           if getattr(c, "status", None) == "selected"), None)
            req = getattr(chosen, "requirement", None) if chosen else None
            sale_incoterm = getattr(req, "incoterm", None) if req else None
        except Exception as exc:  # noqa: BLE001
            logger.debug("Cost sheet: deal lookup for %s failed: %s", session.deal_id, exc)
        fee_pct = None
        try:
            from services.escrow_guard.config import settings as eg_settings  # type: ignore[import]
            from services.escrow_guard.service import _provider_fee_pct  # type: ignore[import]
            fee_pct = await _provider_fee_pct(eg_settings.escrow_default_provider)
        except Exception as exc:  # noqa: BLE001
            logger.debug("Cost sheet: escrow fee lookup failed: %s", exc)
        rate = None
        try:
            rate = await get_usd_inr_rate()
        except Exception:  # noqa: BLE001
            rate = None
        qc = float(session.cost_envelope.qc_cost) if session.cost_envelope and session.cost_envelope.qc_cost else None
        sheet = trade_costs.build(
            quantity_mt=session.quantity_mt, market=market,
            freight_usd_per_mt=session.logistics_cost_usd,
            freight_is_quote=_key_set("COGOPORT_API_KEY", "FREIGHTOS_API_KEY"),
            qc_usd_per_mt=qc,
            qc_is_quote=_key_set("SGS_API_KEY", "QIMA_API_KEY", "BUREAU_VERITAS_API_KEY", "INTERTEK_API_KEY", "TUV_SUD_API_KEY"),
            supplier_address=address, supplier_price_basis=session.supplier_price_basis,
            escrow_fee_pct=fee_pct, usd_inr_rate=rate,
            packing=session.packing, packing_in_supplier_price=session.packing_in_supplier_price,
            inspection_types=inspection_types, hs_code=getattr(session, "product_code", None),
            supplier_currency=supplier_currency, sale_incoterm=sale_incoterm, order_lines=products,
            incentive_pct=(await order_lines.weighted_pct(products, _incentive_pct) if products
                           else await _incentive_pct(session.product_code)),
        )
        session.cost_sheet = sheet.model_dump(mode="json")
        try:
            from shared.orchestration import container_choice
            try:  # real per-size quotes when a forwarder API is configured (skipped otherwise)
                from services.trade_min import freight_lanes  # type: ignore[import]
                from shared import catalogue
                kind = (catalogue.container_for(session.product_code or "")[1] or "dry").lower()
                await freight_lanes.refresh_all(market or "", session.product_code or "", kind,
                                                float(session.quantity_mt or 20.0))
            except Exception as exc:  # noqa: BLE001
                logger.debug("Cost sheet: lane quotes for %s not refreshed: %s", session.negotiation_id, exc)
            from shared.orchestration import cbm as cbm_mod
            measured = cbm_mod.shipment(session.packing, float(session.quantity_mt or 20.0))
            session.cost_sheet["container_choice"] = await container_choice.choose(
                market, session.product_code, float(session.quantity_mt or 20.0),
                cbm=measured["cbm"] if measured["cbm_source"] == "packages" else order_lines.volume(products),
                gross_kg=measured["gross_kg"])
        except Exception as exc:  # noqa: BLE001 - the sheet stands without it
            logger.debug("Cost sheet: container choice for %s failed: %s", session.negotiation_id, exc)
    except Exception as exc:  # noqa: BLE001
        logger.warning("Cost sheet for negotiation %s not refreshed: %s", session.negotiation_id, exc)
    return session


async def _market_check_for(session: NegotiationSession) -> dict[str, Any] | None:
    """The deal's pre-trade market check (latest news, judged once per product
    and market and cached) — background for the drafts, never a price source."""
    try:
        from shared.orchestration import market_check
        check = await market_check.for_deal(session.deal_id, session.product_code, session.buyer_country_code)
        return check.model_dump(mode="json") if check else None
    except Exception as exc:  # noqa: BLE001
        logger.debug("Market check for %s unavailable: %s", session.deal_id, exc)
        return None


async def _awaiting_reply_from(negotiation_id: str, party: str) -> bool:
    """True when our latest e-mail to *party* (sent, or drafted and waiting for
    approval) is newer than anything they wrote back — i.e. they owe us a reply
    and a fresh e-mail to them would be a second one in a row."""
    try:
        records = await get_email_repository().list_by_negotiation(negotiation_id)
    except Exception as exc:  # noqa: BLE001
        logger.warning("Could not load e-mail records for %s: %s", negotiation_id, exc)
        return False
    live_out = (*ISSUED_STATUSES, EmailStatus.PENDING_APPROVAL, EmailStatus.DRAFT)
    thread = [
        r for r in records
        if r.party == party and (
            (r.direction == EmailDirection.OUTBOUND and r.status in live_out)
            or (r.direction == EmailDirection.INBOUND and r.status == EmailStatus.RECEIVED)
        )
    ]
    if not thread:
        return False
    latest = max(thread, key=history_time)
    return latest.direction == EmailDirection.OUTBOUND


_PLACEHOLDER_PATTERN = re.compile(r"\[[A-Za-z][A-Za-z0-9 _/.-]{0,40}\]")


_FUNDS_HELD_CLAIM = re.compile(
    r"\b(?:funds?|money|payment)\b[^.!?\n]{0,60}?\b(?:already|now)\b[^.!?\n]{0,30}?"
    r"\b(?:deposited|secured|received|held|funded|in escrow)\b"
    r"|\b(?:funds?|money|payment)\b[^.!?\n]{0,30}?\b(?:has|have)\s+been\s+(?:deposited|secured|received|funded)\b",
    re.IGNORECASE,
)
_FUTURE_CONDITION = re.compile(r"\b(?:only after|after|once|when|until|as soon as)\b", re.IGNORECASE)


def claims_funds_already_held(body: str | None) -> bool:
    """True when a negotiation draft says escrow money is already there. It
    never is at this stage. "Only after the money is deposited" is fine: a
    condition before the claim makes it a promise, not a statement of fact."""
    for match in _FUNDS_HELD_CLAIM.finditer(body or ""):
        sentence_start = max((body or "").rfind(c, 0, match.start()) for c in ".!?\n") + 1
        if not _FUTURE_CONDITION.search((body or "")[sentence_start:match.start()]):
            return True
    return False


_I = re.IGNORECASE
_STAGE_ORDER_ERRORS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"\b(?:inspector|inspection(?: agency| company)?)\b[^.!?\n]{0,80}?\b(?:selected|chosen|booked|arranged|"
                r"confirmed|appointed|scheduled)\b[^.!?\n]{0,80}?\b(?:proforma|PI)\b", _I),
     "the Proforma Invoice does not wait for the inspector"),
    (re.compile(r"\b(?:proforma(?: invoice)?|PI)\b[^.!?\n]{0,60}?\b(?:after|once|when|as soon as|until)\b[^.!?\n]{0,60}?"
                r"\b(?:inspector|inspection)\b", _I),
     "the Proforma Invoice does not wait for the inspection"),
    (re.compile(r"\b(?:purchase order|PO)\b[^.!?\n]{0,60}?\b(?:before|without|ahead of)\b[^.!?\n]{0,40}?"
                r"\b(?:escrow|funding|deposit|payment)\b", _I),
     "the Purchase Order goes out only after the escrow is funded"),
    (re.compile(r"\b(?:inspect(?:ion|or)?|QC)\b[^.!?\n]{0,60}?\bbefore\b[^.!?\n]{0,40}?\b(?:escrow|funding|deposit)\b", _I),
     "the inspection is booked only after the escrow is funded"),
)


def stage_order_errors(body: str | None) -> list[str]:
    """Sentences that put the order steps in the wrong order (agreement → Proforma Invoice →
    escrow funded → Purchase Order → inspection → shipment), e.g. "as soon as we have the
    inspector selected, we will send the proforma invoice"."""
    return [why for pattern, why in _STAGE_ORDER_ERRORS if pattern.search(body or "")]


def draft_risk_flags(body: str, degraded: bool = False) -> list[str]:
    """Deterministic draft-quality flags shown on the HITL approval.

    - degraded_llm_fallback: the body is a canned template (LLM unavailable),
      not a real draft — the operator should treat it as a stub.
    - unresolved_placeholders: the LLM left bracketed tokens like
      "[Buyer Name]" in the body; sending it as-is would look broken.
    """
    flags = ["email_content_review"]
    if degraded:
        flags.append("degraded_llm_fallback")
    if _PLACEHOLDER_PATTERN.search(body or ""):
        flags.append("unresolved_placeholders")
    if claims_funds_already_held(body):
        flags.append("premature_funds_claim")
    if stage_order_errors(body):
        flags.append("stage_order_wrong")
    if mentions_ddp(body):
        flags.append("ddp_requested")
    return flags


_DDP = re.compile(r"\b(?:DDP|delivered duty paid)\b", re.IGNORECASE)


def mentions_ddp(body: str | None) -> bool:
    """The draft talks about DDP — PortLess never sells DDP (it would be importer of record abroad,
    paying duty and VAT there); a person checks the e-mail offers DAP or CIF instead."""
    return bool(_DDP.search(body or ""))


def _resolve_gate_level(action: str) -> str:
    """Autonomy level for a negotiation gate from the shared per-action policy
    (shared/orchestration/autonomy_policy.py). Falls back to L0 — always ask —
    if the policy module is unavailable for any reason."""
    try:
        from shared.orchestration.autonomy_policy import resolve_level
        return resolve_level(action)
    except Exception as exc:  # noqa: BLE001
        logger.warning("Autonomy policy unavailable for %s (%s) — defaulting to L0", action, exc)
        return "L0"


_FORCE_L0_FLAGS = (
    "degraded_llm_fallback", "unresolved_placeholders", "price_out_of_band",
    "counterparty_leak", "no_real_address", "premature_funds_claim", "false_target_claim",
    "unverified_market_claim", "internal_terms", "market_check_avoid", "stage_order_wrong",
    "ddp_requested",
)


def _email_gate_level(session: NegotiationSession, flags: list[str]) -> str:
    """Autonomy level for one SEND_NEGOTIATION_EMAIL approval.

    Policy decides (default L0), with two hard overrides that no policy can
    lift: a degraded/placeholder draft is never auto-sent, and the very first
    outbound of a negotiation stays human-gated while
    ``hitl_on_first_outbound`` is on.
    """
    if any(f in flags for f in _FORCE_L0_FLAGS):
        return "L0"
    if session.round_no == 0 and settings.hitl_on_first_outbound:
        return "L0"
    return _resolve_gate_level("SEND_NEGOTIATION_EMAIL")


async def _draft_safety(session: NegotiationSession, party: str, to_address: str, body: str) -> tuple[list[str], list[str]]:
    """Draft-time check: the other side's name / address / domain / price in the
    body, or no real recipient → flags that force human review (L0)."""
    from .email_safety import is_real_address, leak_findings
    flags: list[str] = []
    leaks: list[str] = []
    try:
        deal = await _load_deal_quiet(session.deal_id)
        leaks = leak_findings(body, party, session, deal)
    except Exception as exc:  # noqa: BLE001 — the send-time preflight still runs
        logger.warning("Draft safety check failed for %s: %s", session.negotiation_id, exc)
    if leaks:
        flags.append("counterparty_leak")
    if not is_real_address(to_address):
        flags.append("no_real_address")
    return flags, leaks


async def _create_and_gate_email(
    session: NegotiationSession,
    party: str,
    to_address: str,
    subject: str,
    body: str,
    degraded: bool = False,
    extra_flags: list[str] | None = None,
    kind: str = "negotiation",
) -> str:
    """Persist an email draft and create an L0 HITL approval gate.

    The email is NOT sent here.  The HITL callback (send_approved_email /
    reject_email) handles the actual dispatch once an operator decides.

    Returns the generated email_id.
    """
    now = datetime.now(timezone.utc)
    email_id = f"EMAIL-{uuid.uuid4().hex[:10].upper()}"

    record = EmailHistoryRecord(
        email_id=email_id,
        negotiation_id=session.negotiation_id,
        deal_id=session.deal_id,
        round_no=session.round_no,
        direction=EmailDirection.OUTBOUND,
        party=party,
        to_address=to_address,
        from_address=_SMTP_FROM,
        subject=subject,
        body=body,
        status=EmailStatus.DRAFT,
        kind=kind,
        created_at=now,
        updated_at=now,
    )
    await get_email_repository().save(record)
    safety_flags, leaks = await _draft_safety(session, party, to_address, body)
    if str(getattr(session, "logistics_incoterm", "") or "").upper() == "DDP" and "ddp_requested" not in safety_flags:
        safety_flags = [*safety_flags, "ddp_requested"]

    try:
        from services.hitl_approval.service import create_approval  # type: ignore[import]
        from services.hitl_approval.schemas import CreateApprovalRequest  # type: ignore[import]

        preview = body[:150] + ("..." if len(body) > 150 else "")
        flags = draft_risk_flags(body, degraded)
        flags += [f for f in (extra_flags or []) + safety_flags if f not in flags]
        quality_note = ""
        if "counterparty_leak" in flags:
            quality_note = f"⛔ Mentions the other side ({'; '.join(leaks)}) — edit before sending. "
        elif "no_real_address" in flags:
            quality_note = f"⛔ No real address for the {party} ({to_address}) — set the contact first. "
        elif "premature_funds_claim" in flags:
            quality_note = "⚠ Says escrow money is already there; nothing is funded yet — edit before sending. "
        elif "ddp_requested" in flags:
            quality_note = ("⚠ DDP asked for or mentioned — PortLess does not sell DDP (importer of record abroad); "
                            "offer DAP or CIF instead. ")
        elif "stage_order_wrong" in flags:
            quality_note = ("⚠ Puts the order steps in the wrong order (" + "; ".join(stage_order_errors(body))
                            + ") — edit before sending. ")
        elif "degraded_llm_fallback" in flags:
            quality_note = "⚠ DEGRADED TEMPLATE (LLM unavailable) — edit before sending. "
        elif "unresolved_placeholders" in flags:
            quality_note = "⚠ Contains unresolved [placeholders] — edit before sending. "
        elif "price_out_of_band" in flags:
            quality_note = "⚠ Draft quoted a price outside the allowed range — check the figure in the text. "
        elif "false_target_claim" in flags:
            quality_note = ("⚠ The draft said our price meets the buyer's target; it does not, so that sentence "
                            "was removed — read it before sending. ")
        elif "market_check_avoid" in flags:
            quality_note = ("⛔ The pre-trade market check says AVOID this trade now (see GET /deals/{id}/market-check) "
                            "— decide before this first e-mail goes out. ")
        elif "internal_terms" in flags:
            quality_note = ("⚠ The draft used internal pricing words ('allowed range', 'floor', 'margin'); "
                            "that sentence was removed — read it before sending. ")
        elif "unverified_market_claim" in flags:
            quality_note = ("⚠ The draft compared our price to 'the market' / 'the benchmark' with no verified "
                            "figure; that sentence was removed — read it before sending. ")
        approval_req = CreateApprovalRequest(
            deal_id=session.deal_id,
            action="SEND_NEGOTIATION_EMAIL",
            summary=(
                f"{quality_note}Round {session.round_no} draft email to {party} — {preview}"
            ),
            risk_flags=flags,
            autonomy_level=_email_gate_level(session, flags),
            callback_payload={
                "email_id": email_id,
                "negotiation_id": session.negotiation_id,
                "party": party,
            },
            idempotency_key=email_id,
        )
        approval = await create_approval(approval_req)

        updated = record.model_copy(update={
            "approval_id": approval.approval_id,
            "status": EmailStatus.PENDING_APPROVAL,
            "updated_at": datetime.now(timezone.utc),
        })
        await get_email_repository().save(updated)

        logger.info(
            "Email draft %s gated via HITL approval %s (party=%s round=%d)",
            email_id, approval.approval_id, party, session.round_no,
        )
    except Exception as exc:
        logger.error("Failed to create HITL approval for email %s: %s", email_id, exc)

    return email_id


async def _create_agreement_gate(
    session: NegotiationSession,
    final_state: NegotiationGraphState,
) -> None:
    """Create the L0 HITL approval that gates a detected agreement.

    The graph's NEGOTIATION_AGREED verdict (convergence or detected acceptance)
    is NOT final — the session sits at HITL_PENDING until an operator resolves
    this approval. APPROVE → finalize_agreement(); REJECT → reject_agreement()
    (soft reject: the negotiation reopens, no deal exception).

    Idempotent per round via the idempotency key, so a re-run of the same
    round never creates a duplicate gate. Best-effort like the email gate —
    a failure here leaves the session at HITL_PENDING for manual follow-up.
    """
    try:
        from services.hitl_approval.service import create_approval  # type: ignore[import]
        from services.hitl_approval.schemas import CreateApprovalRequest  # type: ignore[import]

        margin = session.margin_at_current
        margin_txt = f"{margin:.2f}%" if margin is not None else "n/a"
        approval_req = CreateApprovalRequest(
            deal_id=session.deal_id,
            action="CONFIRM_NEGOTIATION_AGREEMENT",
            summary=(
                f"Negotiation {session.negotiation_id} reads as agreed at "
                f"USD {session.agreed_price:.2f} (margin {margin_txt}). "
                f"{final_state.get('reasoning', '')[:200]}"
            ),
            risk_flags=["deal_closing_confirmation"],
            autonomy_level=_resolve_gate_level("CONFIRM_NEGOTIATION_AGREEMENT"),
            callback_payload={
                "negotiation_id": session.negotiation_id,
                "agreed_price": session.agreed_price,
            },
            idempotency_key=f"{session.negotiation_id}:agreement:{session.round_no}",
        )
        approval = await create_approval(approval_req)
        logger.info(
            "Agreement for negotiation %s gated via HITL approval %s (price=%s)",
            session.negotiation_id, approval.approval_id, session.agreed_price,
        )
    except Exception as exc:
        logger.error(
            "Failed to create agreement-confirmation approval for negotiation %s: %s",
            session.negotiation_id, exc,
        )


def negotiation_subject(session: NegotiationSession, party: str, stage: str | None) -> str:
    """Subject line that tells the reader in one glance what this e-mail is for.

    Names the product (catalogue / display name, never a bare "HS 1520" when a
    name is known), never says "Round N" (reads like a missed thread), and only
    uses "Re:" when a real thread with this party already exists. Reply mapping
    relies on headers + the ``[NEG:…]`` token the gateway appends, not this text.
    """
    from shared.product_label import product_title

    from .briefing import AFTER_INTRO, CONTINUING

    title = product_title(session.product_code)
    qty = f"{session.quantity_mt:g} MT" if session.quantity_mt else ""
    if stage is None:  # legacy callers: infer from the round
        stage = "cold_introduction" if session.round_no <= 1 else CONTINUING
    if party == "buyer":
        if stage == CONTINUING:
            return f"Re: {title}{' — ' + qty if qty else ''} offer"
        if stage == AFTER_INTRO:
            return f"{title} — our offer{' for ' + qty if qty else ''}, CIF your port"
        return f"{title} from India — CIF offer with independent inspection and escrow"
    if stage == CONTINUING:
        return f"Re: {title}{' — ' + qty if qty else ''} order"
    if stage == AFTER_INTRO:
        return f"{title} — your quotation and our order offer{' for ' + qty if qty else ''}"
    return f"{title} export order{' — ' + qty if qty else ''}: payment secured in escrow"


async def _with_products(session: NegotiationSession, party: str, message: str, price: float | None) -> str:
    """An order of several products is negotiated on its average price; the e-mail says what that means
    for each product. A list that cannot be read stops nothing: the e-mail still waits for its approval."""
    if not message or not price:
        return message
    from shared import company_profile
    from shared.orchestration import order_lines
    try:
        from services.deals.service import get_deal  # type: ignore[import]
        lines = order_lines.lines_of(await get_deal(session.deal_id))
    except Exception as exc:  # noqa: BLE001
        logger.warning("Negotiation %s: list of products not read: %s", session.negotiation_id, exc)
        return message
    if not lines:
        return message
    rows = order_lines.priced(lines, party, price)
    block = order_lines.mail_block(rows, title=f"Price per product (average USD {price:,.2f}/MT)")
    sign = company_profile.signature()
    body = message[: -len(sign)] if message.endswith(sign) else message
    return f"{body.rstrip()}\n\n{block}{sign}"


async def _post_graph_notify(
    session: NegotiationSession,
    final_state: NegotiationGraphState,
    repo: NegotiationRepository,
) -> None:
    """Create HITL-gated email drafts and emit domain events after graph completes.

    Emails are NOT dispatched directly — each draft is stored and routed
    through a SEND_NEGOTIATION_EMAIL HITL approval.  The operator can then
    approve (send as-is), modify+approve, or reject each draft.
    """
    buyer_msg = final_state.get("buyer_outbound_message", "")
    supplier_msg = final_state.get("supplier_outbound_message", "")
    buyer_msg = await _with_products(session, "buyer", buyer_msg, session.last_offer_to_buyer)
    supplier_msg = await _with_products(session, "supplier", supplier_msg, session.last_offer_to_supplier)

    # First outbound is an introduction, not a negotiation update — "Round 1"
    # in a cold email reads as if the recipient missed prior messages. Reply
    # threading is unaffected: inbound mapping uses headers + the [NEG:{uuid}]
    # token the Email Gateway appends, never the human-readable subject.
    buyer_subject = negotiation_subject(session, "buyer", final_state.get("buyer_stage"))
    supplier_subject = negotiation_subject(session, "supplier", final_state.get("supplier_stage"))

    tasks = []
    if buyer_msg:
        tasks.append(_create_and_gate_email(
            session,
            "buyer",
            session.buyer_email or f"{session.buyer_id}@portless.placeholder",
            buyer_subject,
            buyer_msg,
            degraded=bool(final_state.get("buyer_draft_degraded")),
            extra_flags=final_state.get("buyer_draft_flags") or [],
        ))
    if supplier_msg:
        tasks.append(_create_and_gate_email(
            session,
            "supplier",
            session.seller_email or f"{session.seller_id}@portless.placeholder",
            supplier_subject,
            supplier_msg,
            degraded=bool(final_state.get("supplier_draft_degraded")),
            extra_flags=final_state.get("supplier_draft_flags") or [],
        ))

    if tasks:
        results = await asyncio.gather(*tasks, return_exceptions=True)
        for r in results:
            if isinstance(r, Exception):
                logger.warning("Email gating error: %s", r)

    # A detected agreement is gated behind operator confirmation — the CMS
    # computation and deal hand-off happen in finalize_agreement() (the
    # CONFIRM_NEGOTIATION_AGREEMENT approve callback), never here.
    if final_state.get("routing") == "NEGOTIATION_AGREED" and session.agreed_price:
        await _create_agreement_gate(session, final_state)

    # Hand off to the deal pipeline on a terminal failure.
    if session.status == "FAILED":
        await _sync_deal_status(session)

    await get_publisher().publish(DomainEvent(
        topic=EventTopic.NEGOTIATION_ROUND,
        deal_id=session.deal_id,
        payload={
            "negotiation_id": session.negotiation_id,
            "round_no": session.round_no,
            "status": session.status,
            "current_bid": session.current_bid,
            "current_ask": session.current_ask,
            "margin_at_current": session.margin_at_current,
            "routing": final_state.get("routing"),
            "hitl_required": session.hitl_required,
        },
    ))


async def _compute_realized_cms(session: NegotiationSession, repo: NegotiationRepository) -> None:
    """Call Match Engine post-agreement to compute Realized CMS.

    Scores the agreed price (as buyer target) against the supplier's final ask with
    pass-through verification — the supplier was already verified during Sourcing
    before the deal reached negotiation. Best-effort: a failure never blocks the
    agreement.
    """
    try:
        from services.match_engine.service import score_match  # type: ignore[import]
        from services.match_engine.schemas import (  # type: ignore[import]
            ScoreRequest,
            SupplierVerification,
        )

        req = ScoreRequest(
            deal_id=session.deal_id,
            supplier_id=session.seller_id,
            buyer_target_price=session.agreed_price or session.buyer_target_price,
            supplier_quote_price=session.current_ask or session.supplier_quote_price,
            currency="USD",
            verification=SupplierVerification(
                gst_verified=True, iec_active=True, dgft_denied=False
            ),
            supplier_to_port_km=300.0,
            business_age_years=0.0,
            udyam_registered=False,
            annual_shipment_count=0,
        )
        resp = await score_match(req)
        session.realized_cms = getattr(resp, "composite_score", None)
        session.updated_at = datetime.now(timezone.utc)
        await repo.save_session(session)
        logger.info(
            "Realized CMS saved for negotiation_id=%s cms=%s",
            session.negotiation_id,
            session.realized_cms,
        )
    except Exception as exc:
        logger.warning("Realized CMS computation failed (non-fatal): %s", exc)


async def _sync_deal_status(session: NegotiationSession) -> None:
    """Advance the parent deal when the negotiation reaches a terminal outcome.

    This is the hand-off to the rest of the pipeline:
      AGREED → deal ``NEGOTIATION_AGREED``  (unblocks DealMaker PI issuance)
      FAILED → deal ``NEGOTIATION_FAILED``  (routes to Exception Resolver / re-match)

    The deal-service transition emits the corresponding domain event, so this is
    the single point where the negotiation outcome propagates to other services.
    Best-effort and idempotent: if the deal is already at the target status, or the
    transition isn't currently valid, it is logged and swallowed — a failed hand-off
    never crashes the round (it surfaces as the deal simply staying in NEGOTIATING).
    """
    target = {"AGREED": "NEGOTIATION_AGREED", "FAILED": "NEGOTIATION_FAILED"}.get(session.status)
    if target is None:
        return
    try:
        from services.deals.service import get_deal, update_status  # type: ignore[import]
        from services.deals.schemas import UpdateStatusRequest  # type: ignore[import]
        from shared.domain.enums import DealStatus

        deal = await get_deal(session.deal_id)
        current = deal.status.value if hasattr(deal.status, "value") else str(deal.status)
        if current == target:
            return  # already advanced — idempotent no-op

        reason = (
            f"Negotiation {session.negotiation_id} agreed at {session.agreed_price}"
            if session.status == "AGREED"
            else f"Negotiation {session.negotiation_id} failed after {session.round_no} round(s)"
        )
        await update_status(
            session.deal_id,
            UpdateStatusRequest(target_status=DealStatus(target), reason=reason),
        )
        logger.info(
            "Deal %s → %s (from negotiation %s)",
            session.deal_id, target, session.negotiation_id,
        )
    except Exception as exc:
        logger.warning(
            "Could not sync deal %s to %s from negotiation %s: %s",
            session.deal_id, target, session.negotiation_id, exc,
        )


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------

def _record_offers(session: NegotiationSession, final_state: NegotiationGraphState) -> None:
    """Remember the price each drafted e-mail commits to — the price strategy
    only ever moves our offers toward the counterpart (pricing.py)."""
    if final_state.get("buyer_outbound_message") and final_state.get("current_bid") is not None:
        session.last_offer_to_buyer = final_state["current_bid"]
    if final_state.get("supplier_outbound_message") and final_state.get("current_ask") is not None:
        session.last_offer_to_supplier = final_state["current_ask"]


async def start_negotiation(payload: StartNegotiationRequest) -> NegotiationResponse:
    repo = get_repository()

    existing = await repo.get_session_by_deal(payload.deal_id)
    if existing and existing.status not in ("FAILED", "ESCALATED"):
        logger.info("Reusing existing negotiation session_id=%s for deal_id=%s",
                    existing.negotiation_id, payload.deal_id)
        return _session_to_response(existing)

    negotiation_id = str(uuid.uuid4())

    # Race guard: two callers can both pass the get_session_by_deal check above
    # before either persists (e.g. the dev auto-flow and the NEGOTIATION_STARTED
    # continuation firing on the same transition ~1s apart). Atomically claim the
    # deal; if we lose the claim, the winner already created the session — reuse
    # it instead of creating a duplicate with a different buyer email + a second
    # round-1 HITL approval.
    won = await repo.claim_deal(payload.deal_id, negotiation_id)
    if not won:
        winner = await repo.get_session_by_deal(payload.deal_id)
        if winner is not None:
            logger.info(
                "Negotiation start for deal_id=%s lost the claim race — reusing "
                "session_id=%s", payload.deal_id, winner.negotiation_id,
            )
            return _session_to_response(winner)
        # Claimed by someone who hasn't persisted the session yet — extremely
        # narrow window; fall through and let this call proceed (save_session is
        # keyed on negotiation_id, and the claim is advisory, not a hard lock).
    market_context, usd_inr_rate, (qc_provider, cost_envelope), logistics_cost = (
        await asyncio.gather(
            fetch_both(payload.product_code, payload.buyer_country_code),
            get_usd_inr_rate(),
            _seed_qc_costing(payload),
            _seed_logistics_cost(payload),
        )
    )
    trade_context = trade_context_for_product(payload.product_code)

    now = datetime.now(timezone.utc)
    session = NegotiationSession(
        negotiation_id=negotiation_id,
        deal_id=payload.deal_id,
        trade_match_id=payload.trade_match_id,
        buyer_id=payload.buyer_id,
        seller_id=payload.seller_id,
        product_code=payload.product_code,
        buyer_country_code=payload.buyer_country_code,
        buyer_target_price=payload.buyer_target_price,
        supplier_quote_price=payload.supplier_quote_price,
        composite_match_score=payload.composite_match_score,
        policy=payload.policy,
        cost_envelope=cost_envelope,
        qc_provider=qc_provider,
        quantity_mt=payload.quantity_mt,
        logistics_cost_usd=logistics_cost,
        batna=payload.batna,
        buyer_email=payload.buyer_email,
        seller_email=payload.seller_email,
        trade_context=trade_context,
        status="STARTED",
        round_no=0,
        current_bid=payload.buyer_target_price,
        current_ask=payload.supplier_quote_price,
        created_at=now,
        updated_at=now,
    )
    # Before a single price goes out: every cost between supplier and buyer.
    session = await refresh_cost_sheet(session)
    await repo.save_session(session)
    market_check = await _market_check_for(session)

    initial_state: NegotiationGraphState = {
        "session": session,
        "market_check": market_check,
        "logistics_cost": session.logistics_cost_usd or 0.0,
        "is_first_round": True,
        "party": "init",
        "inbound_message": None,
        "inbound_price": None,
        "operator_override_price": None,
        "buyer_history": "",
        "supplier_history": "",
        "buyer_market_context": market_context["buyer"],
        "supplier_market_context": market_context["supplier"],
        "usd_inr_rate": usd_inr_rate,
        "current_bid": session.buyer_target_price,
        "current_ask": session.supplier_quote_price,
        "current_margin": 0.0,
        "orchestrator_decision": None,
        "buyer_outbound_message": "",
        "supplier_outbound_message": "",
        "buyer_terms": {},
        "supplier_terms": {},
        "routing": "CALL_BUYER_AGENT",
        "hitl_required": False,
        "agreed_price": None,
        "mentioned_qc_providers": None,
        "pending_agreement_info": [],
        "reasoning": "",
        "error": None,
    }

    graph = build_negotiation_graph()
    try:
        final_state: NegotiationGraphState = await graph.ainvoke(initial_state)
    except Exception as exc:
        logger.error("Graph execution failed on start_negotiation: %s", exc)
        final_state = {**initial_state, "routing": "HITL_APPROVAL", "error": str(exc), "hitl_required": True}

    session.status = _graph_state_to_status(
        final_state.get("routing", "HITL_APPROVAL"),
        final_state.get("hitl_required", False),
    )
    session.round_no = session.round_no + 1
    session.current_bid = final_state.get("current_bid", session.current_bid)
    session.current_ask = final_state.get("current_ask", session.current_ask)
    _record_offers(session, final_state)
    session.agreed_price = final_state.get("agreed_price")
    session.margin_at_current = final_state.get("current_margin")
    session.hitl_required = final_state.get("hitl_required", False)
    session.updated_at = datetime.now(timezone.utc)
    await repo.save_session(session)

    round_rec = NegotiationRound(
        round_id=str(uuid.uuid4()),
        negotiation_id=negotiation_id,
        deal_id=payload.deal_id,
        round_no=session.round_no,
        party="init",
        channel="portal",
        inbound_price=None,
        inbound_message=None,
        outbound_message=final_state.get("buyer_outbound_message", ""),
        negotiated_terms=final_state.get("buyer_terms", {}),
        orchestrator_routing=final_state.get("routing"),
        orchestrator_reasoning=final_state.get("reasoning", ""),
        margin_at_round=final_state.get("current_margin"),
        hitl_required=session.hitl_required,
        escalation_flag=False,
        llm_reasoning=final_state.get("reasoning", ""),
        created_at=datetime.now(timezone.utc),
    )
    await repo.save_round(round_rec)

    await _post_graph_notify(session, final_state, repo)

    return NegotiationResponse(
        negotiation_id=negotiation_id,
        deal_id=session.deal_id,
        status=session.status,
        round_no=session.round_no,
        current_bid=session.current_bid,
        current_ask=session.current_ask,
        agreed_price=session.agreed_price,
        margin_at_current=session.margin_at_current,
        hitl_required=session.hitl_required,
        qc_provider=session.qc_provider,
        reasoning=final_state.get("reasoning"),
        outbound_buyer_message=final_state.get("buyer_outbound_message") or None,
        outbound_supplier_message=final_state.get("supplier_outbound_message") or None,
    )


async def run_round(negotiation_id: str, request: RoundRequest) -> NegotiationResponse:
    repo = get_repository()
    session = await repo.get_session(negotiation_id)
    if session is None:
        raise ValueError(f"Negotiation session not found: {negotiation_id}")
    if session.status in ("AGREED", "FAILED", "ESCALATED"):
        raise ValueError(f"Negotiation {negotiation_id} is terminal (status={session.status})")

    # Price plausibility guard: an extracted price wildly outside the
    # negotiation corridor is an extraction error, not a real counter — it
    # must never become the working bid/ask (a $102k/unit "agreement" against
    # a $1,255 target got through before this guard existed). An operator
    # override is an explicit human decision and bypasses the check.
    effective_price = request.operator_override_price or request.counter_price
    price_veto_note = ""
    from .guards import is_price_plausible
    if request.operator_override_price is None and not is_price_plausible(
        session, effective_price, settings.price_band_factor
    ):
        price_veto_note = (
            f"[PRICE GUARD] Inbound price {effective_price} is outside the plausible "
            f"band (~{settings.price_band_factor}× of the negotiation corridor) — "
            "treated as an extraction error; bid/ask unchanged, round flagged for review. "
        )
        logger.warning(
            "Negotiation %s: implausible inbound %s price %s vetoed (corridor bid=%s ask=%s)",
            negotiation_id, request.party, effective_price,
            session.current_bid, session.current_ask,
        )
        effective_price = (
            session.current_bid if request.party == "buyer" else session.current_ask
        ) or request.counter_price
    elif request.party == "buyer":
        session.current_bid = effective_price
        session.buyer_last_offer = effective_price
    else:
        session.current_ask = effective_price
        session.supplier_last_quote = effective_price

    # Capture a buyer QC-provider opt-in BEFORE the graph pass so this round's
    # floor/acceptance math already prices the chosen inspector. Deterministic
    # single-name scan here; the LLM classifier refines it post-graph.
    if request.party == "buyer" and request.inbound_message:
        from shared.connectors.qc_providers import detect_qc_provider_mention
        mention = detect_qc_provider_mention(request.inbound_message)
        if mention and mention != session.qc_provider:
            await _apply_buyer_qc_choice(session, mention)
        # The buyer's escrow provider (Tazapay / Escrow.com), if this reply names one.
        from shared.connectors.escrow import detect_escrow_provider_mention
        from shared.orchestration import inspection_plan
        phases = inspection_plan.detect_types(request.inbound_message)
        if phases:
            try:
                await inspection_plan.set_plan(session.deal_id, phases, "buyer")
            except Exception as exc:  # noqa: BLE001
                logger.warning("Negotiation %s: inspection plan not recorded: %s", negotiation_id, exc)
        escrow_choice = detect_escrow_provider_mention(request.inbound_message)
        if escrow_choice and escrow_choice != session.escrow_provider:
            session.escrow_provider = escrow_choice
            try:
                from shared.orchestration import escrow_status
                await escrow_status.set_choice(session.deal_id, escrow_choice, "buyer")
            except Exception as exc:  # noqa: BLE001
                logger.warning("Negotiation %s: escrow choice not recorded on the deal: %s", negotiation_id, exc)
        # The buyer's packing requirements, read from the NEW part of its reply
        # (a quoted copy of our own question must not count as its answer).
        session = _capture_buyer_packing(session, request.inbound_message)
    if session.packing is None:
        session = await _seed_packing_from_outreach(session)

    if request.party == "supplier":
        session.supplier_price_basis = supplier_basis_from(request.inbound_message, session.supplier_price_basis)
    session = await refresh_cost_sheet(session)
    history, market_context, usd_inr_rate, buyer_awaiting, market_check = await asyncio.gather(
        _build_conversation_history(negotiation_id),
        fetch_both(session.product_code, session.buyer_country_code),
        get_usd_inr_rate(),
        _awaiting_reply_from(negotiation_id, "buyer") if request.party == "supplier" else asyncio.sleep(0, False),
        _market_check_for(session),
    )

    state: NegotiationGraphState = {
        "session": session,
        "market_check": market_check,
        "logistics_cost": session.logistics_cost_usd or 0.0,
        "is_first_round": False,
        "party": request.party,
        "buyer_awaiting_reply": bool(buyer_awaiting),
        "inbound_message": request.inbound_message,
        "inbound_price": effective_price,
        "operator_override_price": request.operator_override_price,
        "buyer_history": history["buyer"],
        "supplier_history": history["supplier"],
        "buyer_market_context": market_context["buyer"],
        "supplier_market_context": market_context["supplier"],
        "usd_inr_rate": usd_inr_rate,
        "current_bid": session.current_bid,
        "current_ask": session.current_ask,
        "current_margin": session.margin_at_current or 0.0,
        "orchestrator_decision": None,
        "buyer_outbound_message": "",
        "supplier_outbound_message": "",
        "buyer_terms": {},
        "supplier_terms": {},
        "routing": "CALL_BUYER_AGENT",
        "hitl_required": False,
        "agreed_price": None,
        "mentioned_qc_providers": None,
        "pending_agreement_info": [],
        "reasoning": "",
        "error": None,
    }

    graph = build_negotiation_graph()
    try:
        final_state: NegotiationGraphState = await graph.ainvoke(state)
    except Exception as exc:
        logger.error("Graph execution failed on run_round: %s", exc)
        final_state = {**state, "routing": "HITL_APPROVAL", "error": str(exc), "hitl_required": True}

    # Post-graph: the intent classifier may have caught a QC-provider choice
    # the deterministic scan missed (e.g. indirect phrasing). Several named
    # acceptable agencies = the buyer left the pick to PortLess → cheapest.
    classifier_mentions = final_state.get("mentioned_qc_providers")
    if request.party == "buyer" and classifier_mentions:
        if len(classifier_mentions) == 1:
            from shared.connectors.qc_providers import bookable_qc_provider
            chosen = bookable_qc_provider(classifier_mentions[0])
        else:
            from shared.connectors.qc_providers import cheapest_qc_provider
            chosen = cheapest_qc_provider(classifier_mentions)
            logger.info(
                "Negotiation %s: buyer accepts any of %s — choosing cheapest: %s",
                negotiation_id, classifier_mentions, chosen,
            )
        if chosen != session.qc_provider:
            await _apply_buyer_qc_choice(session, chosen)

    if price_veto_note:
        # A vetoed price forces operator review of this round's draft and the
        # note is prepended to every reasoning surface the operator sees.
        final_state["hitl_required"] = True
        final_state["reasoning"] = price_veto_note + (final_state.get("reasoning") or "")

    session.status = _graph_state_to_status(
        final_state.get("routing", "HITL_APPROVAL"),
        final_state.get("hitl_required", False),
    )
    session.round_no += 1
    session.current_bid = final_state.get("current_bid", session.current_bid)
    session.current_ask = final_state.get("current_ask", session.current_ask)
    _record_offers(session, final_state)
    session.agreed_price = final_state.get("agreed_price")
    session.margin_at_current = final_state.get("current_margin")
    session.hitl_required = final_state.get("hitl_required", False)
    session.updated_at = datetime.now(timezone.utc)
    await repo.save_session(session)

    round_rec = NegotiationRound(
        round_id=str(uuid.uuid4()),
        negotiation_id=negotiation_id,
        deal_id=session.deal_id,
        round_no=session.round_no,
        party=request.party,
        channel=request.channel,
        inbound_price=effective_price,
        inbound_message=request.inbound_message,
        outbound_message="\n\n".join(
            f"[to {side}] {msg}" if final_state.get("routing") == "CALL_BOTH_AGENTS" else msg
            for side, msg in (
                ("supplier", final_state.get("supplier_outbound_message", "")),
                ("buyer", final_state.get("buyer_outbound_message", "")),
            )
            if msg
        ),
        negotiated_terms=final_state.get("buyer_terms", {}) or final_state.get("supplier_terms", {}),
        orchestrator_routing=final_state.get("routing"),
        orchestrator_reasoning=final_state.get("reasoning", ""),
        margin_at_round=final_state.get("current_margin"),
        hitl_required=session.hitl_required,
        escalation_flag=session.status == "ESCALATED",
        llm_reasoning=final_state.get("reasoning", ""),
        created_at=datetime.now(timezone.utc),
    )
    await repo.save_round(round_rec)

    await _post_graph_notify(session, final_state, repo)

    return NegotiationResponse(
        negotiation_id=negotiation_id,
        deal_id=session.deal_id,
        status=session.status,
        round_no=session.round_no,
        current_bid=session.current_bid,
        current_ask=session.current_ask,
        agreed_price=session.agreed_price,
        margin_at_current=session.margin_at_current,
        hitl_required=session.hitl_required,
        qc_provider=session.qc_provider,
        reasoning=final_state.get("reasoning"),
        outbound_buyer_message=final_state.get("buyer_outbound_message") or None,
        outbound_supplier_message=final_state.get("supplier_outbound_message") or None,
    )


async def get_negotiation(negotiation_id: str) -> NegotiationSession:
    repo = get_repository()
    session = await repo.get_session(negotiation_id)
    if session is None:
        raise ValueError(f"Negotiation session not found: {negotiation_id}")
    return session


async def list_negotiations(deal_id: str | None = None) -> list[NegotiationSession]:
    return await get_repository().list_sessions(deal_id=deal_id)


async def list_rounds(negotiation_id: str) -> list[NegotiationRound]:
    return await get_repository().list_rounds(negotiation_id)


# ---------------------------------------------------------------------------
# Email history helpers — called by HITL callbacks and router
# ---------------------------------------------------------------------------

class EmailBlockedError(RuntimeError):
    """An approved e-mail failed the send-time safety check (email_safety.preflight).
    Raised so the HITL callback turns it into a deal exception for the operator."""


async def _load_deal_quiet(deal_id: str) -> Any | None:
    try:
        from services.deals.service import get_deal  # type: ignore[import]
        return await get_deal(deal_id)
    except Exception:  # noqa: BLE001 — no deal (tests / standalone) → session-only checks
        return None


async def _send_preflight(record: EmailHistoryRecord) -> list[str]:
    from .email_safety import preflight
    session = await get_repository().get_session(record.negotiation_id) if record.negotiation_id else None
    deal = await _load_deal_quiet(record.deal_id or (session.deal_id if session else ""))
    try:
        thread = await get_email_repository().list_by_negotiation(record.negotiation_id)
    except Exception:  # noqa: BLE001
        thread = []
    return preflight(record, session, deal, thread)


async def send_approved_email(email_id: str, modified_body: str | None = None) -> EmailStatus | None:
    """Send an operator-approved email draft.

    Called by the HITL SEND_NEGOTIATION_EMAIL callback on APPROVE.
    If *modified_body* is provided the operator has edited the draft; the
    original body is preserved in ``EmailHistoryRecord.original_body``.
    Returns the record's resulting status (SENT / MODIFIED_SENT / LOGGED_ONLY /
    FAILED), the unchanged status when it was not sent again, or None when the
    record does not exist.
    """
    repo = get_email_repository()
    record = await repo.get(email_id)
    if not record:
        logger.error("send_approved_email: email %s not found", email_id)
        return None

    # Idempotent: a callback retry / redelivered event must never send twice.
    if record.status not in (EmailStatus.DRAFT, EmailStatus.PENDING_APPROVAL):
        logger.warning("send_approved_email: email %s is already %s — not sent again",
                       email_id, record.status.value)
        return record.status

    body_to_send = modified_body or record.body

    # Last check before SMTP: right recipient for the side this was written
    # for, never the other side, nothing of the other side in the body, thread
    # not moved on since drafting. A refusal is surfaced, never silent.
    reasons = await _send_preflight(record.model_copy(update={"body": body_to_send}))
    if reasons:
        reason = "; ".join(reasons)
        await repo.save(record.model_copy(update={
            "status": EmailStatus.BLOCKED,
            "block_reason": reason,
            "updated_at": datetime.now(timezone.utc),
        }))
        logger.error("Email %s to %s (%s) BLOCKED before sending: %s",
                     email_id, record.to_address, record.party, reason)
        raise EmailBlockedError(f"E-mail {email_id} to the {record.party} was not sent: {reason}")

    try:
        # SMTP transport is a separate service (the Email Gateway; single
        # responsibility). In the monolith this is an in-process call; in
        # microservice mode swap for EmailGatewayClient().send_email(...) over HTTP.
        from services.email_gateway.sender import send_email  # type: ignore[import]
        from services.email_gateway.schemas import SendEmailRequest  # type: ignore[import]

        result = await send_email(SendEmailRequest(
            to_address=record.to_address,
            subject=record.subject,
            body=body_to_send,
            negotiation_id=record.negotiation_id,
            round_no=record.round_no,
            email_id=record.email_id,
        ))
        now = datetime.now(timezone.utc)
        outcome = str(getattr(getattr(result, "outcome", None), "value", getattr(result, "outcome", "")) or "")
        updates: dict = {"sent_at": now, "updated_at": now, "delivery_note": None}
        if outcome == "logged":
            # No mailbox: composed and logged, never delivered — say so.
            new_status = EmailStatus.LOGGED_ONLY
            updates["delivery_note"] = (getattr(result, "detail", None)
                                        or "No outbound mailbox configured — logged only, not delivered.")
        else:
            new_status = EmailStatus.MODIFIED_SENT if modified_body else EmailStatus.SENT
        updates["status"] = new_status
        if modified_body:
            updates["original_body"] = record.body
            updates["body"] = modified_body
        await repo.save(record.model_copy(update=updates))
        logger.info("Email %s dispatched (status=%s)", email_id, new_status.value)
        return new_status
    except Exception as exc:
        logger.error("Email %s send failed: %s", email_id, exc)
        await repo.save(record.model_copy(update={
            "status": EmailStatus.FAILED,
            "delivery_note": str(exc)[:500] or exc.__class__.__name__,
            "updated_at": datetime.now(timezone.utc),
        }))
        return EmailStatus.FAILED


async def reject_email(email_id: str) -> None:
    """Mark an email draft as rejected (operator declined to send it).

    Called by the HITL SEND_NEGOTIATION_EMAIL callback on REJECT.
    """
    repo = get_email_repository()
    record = await repo.get(email_id)
    if not record:
        logger.error("reject_email: email %s not found", email_id)
        return

    await repo.save(record.model_copy(update={
        "status": EmailStatus.REJECTED,
        "updated_at": datetime.now(timezone.utc),
    }))
    logger.info("Email %s rejected by operator", email_id)


async def finalize_agreement(
    negotiation_id: str, agreed_price: float | None = None
) -> None:
    """Operator confirmed a detected agreement — close the negotiation for real.

    Called by the HITL CONFIRM_NEGOTIATION_AGREEMENT callback on APPROVE. This
    is the single place a negotiation transitions to AGREED: it computes the
    realized CMS and advances the parent deal to NEGOTIATION_AGREED. Idempotent.
    """
    repo = get_repository()
    session = await repo.get_session(negotiation_id)
    if session is None:
        logger.error("finalize_agreement: negotiation %s not found", negotiation_id)
        return
    if session.status == "AGREED":
        return  # already finalized — idempotent no-op

    session.status = "AGREED"
    if agreed_price is not None:
        session.agreed_price = agreed_price
    session.hitl_required = False
    session.updated_at = datetime.now(timezone.utc)
    await repo.save_session(session)

    await _drop_open_drafts(session)
    if session.agreed_price:
        await _compute_realized_cms(session, repo)
    await _sync_deal_status(session)
    await _provision_counterparty_orgs(session)

    await get_publisher().publish(DomainEvent(
        topic=EventTopic.NEGOTIATION_AGREED,
        deal_id=session.deal_id,
        payload={
            "negotiation_id": session.negotiation_id,
            "agreed_price": session.agreed_price,
            "round_no": session.round_no,
            "realized_cms": session.realized_cms,
        },
    ))
    logger.info(
        "Negotiation %s finalized as AGREED at %s (operator-confirmed)",
        negotiation_id, session.agreed_price,
    )


async def _drop_open_drafts(session: NegotiationSession) -> None:
    """The price is agreed: a draft still waiting for approval offers another one. Close it, so
    nobody sends it by mistake and it does not wait on the daily list for ever. Never raises."""
    reason = "the price was agreed before this draft was sent"
    try:
        from services.hitl_approval.service import withdraw_pending  # type: ignore[import]
        await withdraw_pending(session.deal_id, {"SEND_NEGOTIATION_EMAIL"}, reason)
        emails = get_email_repository()
        for draft in await emails.list_by_negotiation(session.negotiation_id):
            if draft.status in (EmailStatus.DRAFT, EmailStatus.PENDING_APPROVAL) and draft.kind == "negotiation" and not draft.notice_kind:
                await emails.save(draft.model_copy(update={
                    "status": EmailStatus.REJECTED, "block_reason": reason, "updated_at": datetime.now(timezone.utc)}))
    except Exception:  # noqa: BLE001
        logger.warning("Open drafts of negotiation %s could not be closed", session.negotiation_id, exc_info=True)


async def _provision_counterparty_orgs(session: NegotiationSession) -> None:
    """Auto-provision buyer + seller organizations once the deal is agreed.

    Finds-or-creates an Organization for each side (named after the deal's
    party legal names, falling back to the session's buyer/seller ids),
    registers the negotiation contact email on it, and links both org ids
    onto the deal — from then on, users assigned to those organizations see
    this deal in their own portal (deals list/get scope matches owner org OR
    buyer org OR seller org). Best-effort: a failure here never rolls back
    the agreement."""
    try:
        from services.auth.service import find_or_create_organization_for_deal  # type: ignore[import]
        from services.deals.service import get_deal, set_counterparty_orgs  # type: ignore[import]

        buyer_name = session.buyer_id
        seller_name = session.seller_id
        try:
            deal = await get_deal(session.deal_id)
            for p in getattr(deal, "parties", None) or []:
                raw_role = getattr(p, "role", "")
                role = (raw_role.value if hasattr(raw_role, "value") else str(raw_role)).lower()
                if role == "buyer" and p.legal_name:
                    buyer_name = p.legal_name
                elif role == "supplier" and p.legal_name:
                    seller_name = p.legal_name
        except Exception:  # noqa: BLE001 — party names are a nice-to-have
            pass

        buyer_org = await find_or_create_organization_for_deal(
            buyer_name, session.buyer_email
        )
        seller_org = await find_or_create_organization_for_deal(
            seller_name, session.seller_email
        )
        await set_counterparty_orgs(
            session.deal_id,
            buyer_org_id=buyer_org.org_id,
            seller_org_id=seller_org.org_id,
        )
        logger.info(
            "Negotiation %s: counterparty orgs provisioned (buyer=%s %r, seller=%s %r)",
            session.negotiation_id, buyer_org.org_id, buyer_org.name,
            seller_org.org_id, seller_org.name,
        )
    except Exception as exc:
        logger.error(
            "Negotiation %s: counterparty org provisioning failed (deal %s): %s",
            session.negotiation_id, session.deal_id, exc,
        )


async def reject_agreement(negotiation_id: str) -> None:
    """Operator declined a detected agreement — reopen the negotiation.

    Called by the HITL CONFIRM_NEGOTIATION_AGREEMENT callback on REJECT (soft
    reject). The session returns to ROUND with the provisional agreed_price
    cleared, so the negotiation simply continues on the next inbound reply.
    """
    repo = get_repository()
    session = await repo.get_session(negotiation_id)
    if session is None:
        logger.error("reject_agreement: negotiation %s not found", negotiation_id)
        return
    if session.status == "AGREED":
        logger.warning(
            "reject_agreement: negotiation %s already finalized — ignoring", negotiation_id
        )
        return

    session.status = "ROUND"
    session.agreed_price = None
    session.hitl_required = False
    session.updated_at = datetime.now(timezone.utc)
    await repo.save_session(session)
    logger.info("Negotiation %s agreement declined by operator — reopened", negotiation_id)


async def list_email_history(negotiation_id: str) -> list[EmailHistoryRecord]:
    """The whole conversation of this negotiation's deal, oldest first: the
    introductions and RFQs that came before it, then its own e-mails."""
    session = await get_repository().get_session(negotiation_id)
    return await _merged_history(negotiation_id, session.deal_id if session else None)


async def _merged_history(negotiation_id: str, deal_id: str | None) -> list[EmailHistoryRecord]:
    repo = get_email_repository()
    records = list(await repo.list_by_negotiation(negotiation_id))
    if deal_id:
        records += [r for r in await repo.list_by_deal(deal_id) if not r.negotiation_id]
    return sorted(records, key=history_time)


async def get_email_threads(
    deal_id: str | None = None,
) -> list[object]:
    """Return all negotiation sessions with their full email threads attached.

    Used by GET /negotiation-agent/email-threads to power the Negotiation
    Inbox page in the UI.  Sessions are sorted most-recently-updated first.
    Email queries run in parallel via asyncio.gather for performance.
    """
    from .schemas import NegotiationEmailThread  # local import avoids circulars

    sessions = await get_repository().list_sessions(deal_id=deal_id)
    if not sessions:
        return []

    email_lists = await asyncio.gather(
        *[_merged_history(s.negotiation_id, s.deal_id) for s in sessions]
    )

    threads = []
    for session, emails in zip(sessions, email_lists):
        sorted_emails = emails
        pending = sum(
            1 for e in sorted_emails
            if e.status == EmailStatus.PENDING_APPROVAL
        )
        thread_data = session.model_dump()
        thread_data["emails"] = [e.model_dump() for e in sorted_emails]
        thread_data["pending_approval_count"] = pending
        threads.append(NegotiationEmailThread(**thread_data))

    threads.sort(key=lambda t: t.updated_at, reverse=True)
    return threads


async def record_inbound_email(
    negotiation_id: str,
    deal_id: str,
    round_no: int,
    party: str,
    from_address: str,
    subject: str,
    body: str,
) -> EmailHistoryRecord:
    """Persist an inbound email received from a buyer or supplier.

    Called by InboxMonitor when it parses a reply.  The record is terminal
    (status=RECEIVED) — no HITL gate is created for inbound messages.
    """
    now = datetime.now(timezone.utc)
    email_id = f"EMAIL-{uuid.uuid4().hex[:10].upper()}"
    record = EmailHistoryRecord(
        email_id=email_id,
        negotiation_id=negotiation_id,
        deal_id=deal_id,
        round_no=round_no,
        direction=EmailDirection.INBOUND,
        party=party,
        to_address=_SMTP_FROM,
        from_address=from_address,
        subject=subject,
        body=body,
        status=EmailStatus.RECEIVED,
        sent_at=now,
        created_at=now,
        updated_at=now,
    )
    await get_email_repository().save(record)
    logger.info("Inbound email %s recorded (party=%s round=%d)", email_id, party, round_no)
    return record


# ---------------------------------------------------------------------------
# Stale-negotiation watcher
# ---------------------------------------------------------------------------

# Non-terminal statuses — a session in any of these can get stuck (waiting on a
# never-actioned approval or an inbound reply that never comes). Terminal states
# (AGREED / FAILED / ESCALATED) are excluded: they've already handed off.
_NON_TERMINAL_STATUSES = ["STARTED", "ROUND", "HITL_PENDING"]


def _session_idle_seconds(session: NegotiationSession, now: datetime) -> float:
    """Seconds since the session last changed. Treats a naive updated_at as UTC
    (Mongo round-trips it as an ISO string that pydantic may parse tz-naive)."""
    updated = session.updated_at
    if updated.tzinfo is None:
        updated = updated.replace(tzinfo=timezone.utc)
    return (now - updated).total_seconds()


async def _renotify_stuck_round0(session: NegotiationSession) -> bool:
    """Re-surface the pending first-outbound approval for a round-0 session.

    The round-0 email is L0-gated (SEND_NEGOTIATION_EMAIL) and never auto-sent.
    If nobody actioned it, the deal is stuck before the first email even left.
    We re-broadcast the still-PENDING approval so it reappears in the Approvals
    Inbox — we deliberately do NOT auto-send (a human must clear the first
    outbound). Returns True if an approval was re-notified.
    """
    try:
        from services.hitl_approval.service import list_approvals  # type: ignore[import]
        from services.hitl_approval.notification import notify  # type: ignore[import]
    except Exception as exc:  # pragma: no cover - import guard
        logger.warning("StaleWatcher: HITL modules unavailable: %s", exc)
        return False

    approvals = await list_approvals(status="PENDING", deal_id=session.deal_id)
    pending_email = next(
        (a for a in approvals if getattr(a, "action", None) == "SEND_NEGOTIATION_EMAIL"),
        None,
    )
    if pending_email is None:
        # No pending first-outbound approval — nothing to re-notify. (The draft
        # may have failed to gate; that's logged at creation time, not here.)
        return False

    payload = pending_email.model_dump(mode="json") if hasattr(pending_email, "model_dump") else dict(pending_email)
    await notify("approval_renotified", payload)
    logger.info(
        "StaleWatcher: re-notified stuck round-0 approval %s for deal %s (negotiation %s)",
        pending_email.approval_id, session.deal_id, session.negotiation_id,
    )
    return True


# ---------------------------------------------------------------------------
# Gateway-failure auto-retry — sessions dead-ended by an LLM Gateway error
# ---------------------------------------------------------------------------

_RETRY_BACKOFF_SECONDS = 300.0
"""Minimum gap between retry attempts on the same session — one per 5-min
sweep tick, so a persistently-exhausted gateway is retried steadily rather
than hammered, and each attempt gets its own sweep-cycle log line."""

_MAX_GATEWAY_RETRIES = 12
"""Give up auto-retrying after this many attempts (~1 hour at the 5-min sweep
cadence) and fall through to the normal 30-day stale-fail path instead of
retrying forever — a human should look at a session that's failed this many
times in a row, it likely isn't a transient quota issue."""


async def _is_gateway_failure_deadend(session: NegotiationSession) -> bool:
    """True when *session* is HITL_PENDING with nothing a human can act on.

    A normal HITL_PENDING session always has a live SEND_NEGOTIATION_EMAIL or
    CONFIRM_NEGOTIATION_AGREEMENT approval waiting. The LLM Gateway failure
    path in start_negotiation/run_round catches the graph exception, sets
    routing=HITL_APPROVAL, but never reaches _post_graph_notify's email-gating
    step (buyer_outbound_message/supplier_outbound_message are both empty) — so
    NO approval is ever created. That combination (HITL_PENDING + zero pending
    approvals + the last round drafted nothing) is unique to this failure mode
    and is the only reliable signal to retry on.

    This includes a failed start_negotiation itself: round_no is unconditionally
    bumped 0 → 1 before save_session runs (see start_negotiation), so a graph
    exception on the very first round still lands the session at round_no=1,
    not 0 — there is no real round_no==0 case to special-case here, and
    _renotify_stuck_round0 only helps once an approval actually exists.

    A rarer, harder crash also lands here: the process dies (deploy, OOM,
    system restart) mid-way through start_negotiation itself — anywhere after
    the initial save_session(status=STARTED, round_no=0) but before
    graph.ainvoke() returns and the round record is written. Nothing ever runs
    the except block or writes a round, so the session is left at STARTED /
    round_no=0 with ZERO round records — no draft, no approval, no exception
    for continuations.py's own try/except to catch and route to the Exception
    Resolver. This is otherwise invisible to every other safety net.
    """
    try:
        from services.hitl_approval.service import list_approvals  # type: ignore[import]
        approvals = await list_approvals(status="PENDING", deal_id=session.deal_id)
        if approvals:
            return False  # a human has something real to act on — not our case
    except Exception as exc:
        logger.warning(
            "StaleWatcher: could not check approvals for %s: %s",
            session.negotiation_id, exc,
        )
        return False

    rounds = await get_repository().list_rounds(session.negotiation_id)
    if not rounds:
        # Crashed before even the first round record was written. Only a
        # freshly-STARTED, still-round-0 session can be in this shape —
        # anything further along would have at least one round row.
        return session.status == "STARTED" and session.round_no == 0
    last = max(rounds, key=lambda r: r.round_no)
    return last.round_no == session.round_no and not last.outbound_message


async def _retry_gateway_failed_round(session: NegotiationSession) -> bool:
    """Replay the last round's inputs through run_round() / start_negotiation's
    round-0 path to recover a session dead-ended by an LLM Gateway failure.

    Idempotent and safe to call repeatedly: run_round re-derives everything
    from the session + the replayed request, and a session that recovers (gets
    a real draft this time) simply won't match _is_gateway_failure_deadend on
    the next sweep, so retries stop naturally. A retry that fails again just
    re-increments round_no and leaves the same dead-end signature for the next
    sweep tick — bounded by _MAX_GATEWAY_RETRIES.
    """
    rounds = await get_repository().list_rounds(session.negotiation_id)
    last = max(rounds, key=lambda r: r.round_no) if rounds else None

    if last is None:
        # Zero round records at all — start_negotiation crashed before writing
        # even the first one (see _is_gateway_failure_deadend). Nothing to
        # count retries against, so fall back to the session's own round_no —
        # it's still 0 here (see the STARTED/round_no==0 guard above), so this
        # simply behaves like attempt 0.
        retry_count = 0
    else:
        retry_count = sum(1 for r in rounds if r.round_no >= 1 and not r.outbound_message)

    if retry_count > _MAX_GATEWAY_RETRIES:
        logger.error(
            "StaleWatcher: negotiation %s exceeded %d gateway-failure retries — "
            "giving up auto-retry, awaiting manual intervention or the 30-day stale-fail",
            session.negotiation_id, _MAX_GATEWAY_RETRIES,
        )
        return False

    logger.info(
        "StaleWatcher: retrying negotiation %s round %d after apparent LLM Gateway "
        "failure (attempt %d) — replaying party=%s",
        session.negotiation_id, session.round_no, retry_count,
        last.party if last is not None else "init",
    )
    try:
        if last is None or last.party == "init":
            # Round-0 draft never completed (or never even started). Re-run
            # the same graph pass start_negotiation would have, in place,
            # without minting a second session (get_session_by_deal's dedup
            # in start_negotiation would just hand back this same session
            # anyway — going straight to the graph avoids redundant
            # trade-context/market/QC/freight re-seeding).
            await _retry_round_zero(session)
        else:
            await run_round(
                session.negotiation_id,
                RoundRequest(
                    counter_price=last.inbound_price or session.current_bid or session.current_ask or 0.0,
                    party=last.party,  # type: ignore[arg-type]
                    channel=last.channel,
                    inbound_message=last.inbound_message,
                ),
            )
        return True
    except Exception as exc:
        logger.error(
            "StaleWatcher: retry failed for negotiation %s: %s", session.negotiation_id, exc,
        )
        return False


async def _retry_round_zero(session: NegotiationSession) -> None:
    """Re-run the round-0 graph pass for a session whose first attempt never
    produced a draft (LLM Gateway failure). Mirrors start_negotiation's own
    graph invocation but reuses the existing session/repo instead of creating
    a new one."""
    repo = get_repository()
    session = await refresh_cost_sheet(session)
    market_context, usd_inr_rate, market_check = await asyncio.gather(
        fetch_both(session.product_code, session.buyer_country_code),
        get_usd_inr_rate(),
        _market_check_for(session),
    )
    initial_state: NegotiationGraphState = {
        "session": session,
        "market_check": market_check,
        "logistics_cost": session.logistics_cost_usd or 0.0,
        "is_first_round": True,
        "party": "init",
        "inbound_message": None,
        "inbound_price": None,
        "operator_override_price": None,
        "buyer_history": "",
        "supplier_history": "",
        "buyer_market_context": market_context["buyer"],
        "supplier_market_context": market_context["supplier"],
        "usd_inr_rate": usd_inr_rate,
        "current_bid": session.buyer_target_price,
        "current_ask": session.supplier_quote_price,
        "current_margin": 0.0,
        "orchestrator_decision": None,
        "buyer_outbound_message": "",
        "supplier_outbound_message": "",
        "buyer_terms": {},
        "supplier_terms": {},
        "routing": "CALL_BUYER_AGENT",
        "hitl_required": False,
        "agreed_price": None,
        "mentioned_qc_providers": None,
        "pending_agreement_info": [],
        "reasoning": "",
        "error": None,
    }

    graph = build_negotiation_graph()
    try:
        final_state: NegotiationGraphState = await graph.ainvoke(initial_state)
    except Exception as exc:
        logger.error("StaleWatcher: round-0 retry graph execution failed again: %s", exc)
        final_state = {**initial_state, "routing": "HITL_APPROVAL", "error": str(exc), "hitl_required": True}

    session.status = _graph_state_to_status(
        final_state.get("routing", "HITL_APPROVAL"),
        final_state.get("hitl_required", False),
    )
    session.round_no = session.round_no + 1
    session.current_bid = final_state.get("current_bid", session.current_bid)
    session.current_ask = final_state.get("current_ask", session.current_ask)
    _record_offers(session, final_state)
    session.agreed_price = final_state.get("agreed_price")
    session.margin_at_current = final_state.get("current_margin")
    session.hitl_required = final_state.get("hitl_required", False)
    session.updated_at = datetime.now(timezone.utc)
    await repo.save_session(session)

    round_rec = NegotiationRound(
        round_id=str(uuid.uuid4()),
        negotiation_id=session.negotiation_id,
        deal_id=session.deal_id,
        round_no=session.round_no,
        party="init",
        channel="portal",
        inbound_price=None,
        inbound_message=None,
        outbound_message=final_state.get("buyer_outbound_message", ""),
        negotiated_terms=final_state.get("buyer_terms", {}),
        orchestrator_routing=final_state.get("routing"),
        orchestrator_reasoning=final_state.get("reasoning", ""),
        margin_at_round=final_state.get("current_margin"),
        hitl_required=session.hitl_required,
        escalation_flag=False,
        llm_reasoning=final_state.get("reasoning", ""),
        created_at=datetime.now(timezone.utc),
    )
    await repo.save_round(round_rec)
    await _post_graph_notify(session, final_state, repo)


async def _fail_stale_negotiation(session: NegotiationSession) -> None:
    """Mark a long-idle post-round-0 session FAILED and advance the deal.

    Setting status=FAILED and calling _sync_deal_status transitions the parent
    deal to NEGOTIATION_FAILED (emitting the domain event that routes it to the
    Exception Resolver / re-match), so it leaves NEGOTIATING instead of sitting
    stale forever.
    """
    repo = get_repository()
    session.status = "FAILED"
    session.updated_at = datetime.now(timezone.utc)
    await repo.save_session(session)
    logger.warning(
        "StaleWatcher: negotiation %s (deal %s) marked FAILED after cooling period "
        "(round_no=%d, idle past threshold)",
        session.negotiation_id, session.deal_id, session.round_no,
    )
    await _sync_deal_status(session)


# ---------------------------------------------------------------------------
# No-reply follow-ups — drafted (L0-gated) when a party goes quiet
# ---------------------------------------------------------------------------

_ACTUALLY_SENT = ISSUED_STATUSES
_OUTSTANDING = (EmailStatus.DRAFT, EmailStatus.PENDING_APPROVAL)


def _record_ts(record: EmailHistoryRecord) -> datetime:
    """Best timestamp for ordering a record; naive values are treated as UTC."""
    ts = record.sent_at or record.updated_at or record.created_at
    if ts.tzinfo is None:
        ts = ts.replace(tzinfo=timezone.utc)
    return ts


async def _draft_followup_body(
    session: NegotiationSession,
    party: str,
    history_text: str,
    last_subject: str,
    days_waiting: float,
) -> tuple[str, bool]:
    """LLM-draft the follow-up body; deterministic template on any failure.

    Returns (body, degraded) — degraded=True means the canned template was used
    and the HITL approval will carry the degraded_llm_fallback risk flag.
    """
    from .graph import _chat_json
    from .prompts import FOLLOWUP_AGENT_SYSTEM_PROMPT

    from shared import company_profile

    template = (
        "Dear Sir or Madam,\n\n"
        "I hope this message finds you well. I wanted to make sure our earlier note regarding the HS "
        f"{session.product_code} product reached you. The offer and terms it set out still stand, and "
        "we would be glad to continue the discussion at your convenience.\n\n"
        "Should you have any questions, I would be happy to answer them."
    )
    payload = {
        "party": party,
        "product_hs_code": session.product_code,
        "days_since_last_message": round(days_waiting, 1),
        "last_message_subject": last_subject,
        "conversation_history": history_text,
    }
    result = await _chat_json(
        FOLLOWUP_AGENT_SYSTEM_PROMPT, payload, "negotiation_agent.followup_agent",
        fallback={"outbound_message": template, "reasoning": "template fallback"},
    )
    body = str(result.get("outbound_message") or "").strip() or template
    return company_profile.with_signature(body), bool(result.get("_degraded"))


async def _maybe_followup_party(
    session: NegotiationSession,
    records: list[EmailHistoryRecord],
    party: str,
    now: datetime,
) -> bool:
    """Draft one L0-gated follow-up for *party* if their reply is overdue.

    Eligibility (all must hold):
      • our last outbound to them was actually SENT ≥ followup_after_seconds ago
      • no inbound from them since that outbound (waiting on THEM, not on us)
      • no outbound draft already outstanding for them (operator queue is clear)
      • the unanswered chain (original + follow-ups) is under the per-party cap
      • no REJECTED/FAILED outbound newer than the last sent one — an operator
        reject (or a failed send needing manual attention) suppresses re-nagging
        the same unanswered message; the chain resets when the party replies
      • the address is real, not a @portless.placeholder stand-in
    Returns True when a follow-up draft was created.
    """
    party_recs = [r for r in records if r.party == party]
    if any(
        r.direction == EmailDirection.OUTBOUND and r.status in _OUTSTANDING
        for r in party_recs
    ):
        return False

    last_in: datetime | None = max(
        (
            _record_ts(r) for r in party_recs
            if r.direction == EmailDirection.INBOUND and r.status == EmailStatus.RECEIVED
        ),
        default=None,
    )
    unanswered = sorted(
        (
            r for r in party_recs
            if r.direction == EmailDirection.OUTBOUND
            and r.status in _ACTUALLY_SENT
            and (last_in is None or _record_ts(r) > last_in)
        ),
        key=_record_ts,
    )
    if not unanswered:
        return False  # nothing sent since their last reply — ball is in OUR court
    if len(unanswered) >= 1 + settings.followup_max_per_party:
        return False  # cap reached — go quiet; the 30-day stale fail takes over

    last_out = unanswered[-1]
    if any(
        r.direction == EmailDirection.OUTBOUND
        and r.status in (EmailStatus.REJECTED, EmailStatus.FAILED)
        and _record_ts(r) > _record_ts(last_out)
        for r in party_recs
    ):
        return False
    if last_out.to_address.endswith("@portless.placeholder"):
        return False

    idle = (now - _record_ts(last_out)).total_seconds()
    if idle < settings.followup_after_seconds:
        return False

    history_text = _format_history(records, party)
    body, degraded = await _draft_followup_body(
        session, party, history_text, last_out.subject, idle / 86400.0
    )
    subject = (
        last_out.subject
        if last_out.subject.lower().startswith("re:")
        else f"Re: {last_out.subject}"
    )
    await _create_and_gate_email(
        session, party, last_out.to_address, subject, body, degraded, kind="followup",
    )
    logger.info(
        "FollowUp: drafted no-reply follow-up to %s for negotiation %s "
        "(unanswered for %.1f days, chain length %d)",
        party, session.negotiation_id, idle / 86400.0, len(unanswered),
    )
    return True


async def _sweep_followups_for_session(session: NegotiationSession, now: datetime) -> int:
    """Check both parties of one session; returns how many follow-ups drafted."""
    try:
        records = await get_email_repository().list_by_negotiation(session.negotiation_id)
    except Exception as exc:
        logger.warning(
            "FollowUp: could not load email history for %s: %s",
            session.negotiation_id, exc,
        )
        return 0
    created = 0
    for party in ("buyer", "supplier"):
        try:
            if await _maybe_followup_party(session, records, party, now):
                created += 1
        except Exception:
            logger.exception(
                "FollowUp: error checking %s for negotiation %s",
                party, session.negotiation_id,
            )
    return created


async def sweep_stale_negotiations() -> dict[str, int]:
    """One sweep: auto-retry gateway-failure dead-ends, re-notify stuck round-0
    approvals, draft no-reply follow-ups, fail long-idle later rounds.

    Returns a small counts dict ({"renotified": n, "failed": n, "followups": n,
    "retried": n, "scanned": n}) — handy for tests and for logging what a sweep
    did.
    """
    now = datetime.now(timezone.utc)
    repo = get_repository()
    sessions = await repo.list_sessions_by_status(_NON_TERMINAL_STATUSES)

    renotified = failed = followups = retried = 0
    for session in sessions:
        idle = _session_idle_seconds(session, now)
        try:
            # Case 0: parked HITL_PENDING with NOTHING for a human to act on —
            # the LLM Gateway threw during drafting (e.g. every fallback model's
            # quota exhausted) and the caught-exception path never reached the
            # email-gating step, so no approval was ever created. This is a
            # dead end a human wouldn't even find in the Approvals Inbox — waiting
            # on it is NOT "expected" the way a real pending draft or a
            # counterparty's silence is, so it's retried on every sweep tick
            # (bounded by _MAX_GATEWAY_RETRIES) rather than gated on idle time.
            if idle >= _RETRY_BACKOFF_SECONDS and await _is_gateway_failure_deadend(session):
                if await _retry_gateway_failed_round(session):
                    retried += 1
                continue

            if session.round_no == 0:
                # Case 1: first email never went out. Re-notify (never auto-send).
                if idle >= settings.stale_round0_after_seconds:
                    if await _renotify_stuck_round0(session):
                        renotified += 1
            elif idle >= settings.stale_post_round0_after_seconds:
                # Case 2: past round 0, gone quiet → fail after the cooling period.
                await _fail_stale_negotiation(session)
                failed += 1
            elif settings.followup_enabled:
                # Case 3: alive but a party's reply is overdue → draft an
                # L0-gated follow-up nudge (waiting on a reply is EXPECTED and
                # never fails the session — this only nudges the quiet party).
                followups += await _sweep_followups_for_session(session, now)
        except Exception:
            logger.exception(
                "StaleWatcher: error handling stale negotiation %s (deal %s)",
                session.negotiation_id, session.deal_id,
            )

    if renotified or failed or followups or retried:
        logger.info(
            "StaleWatcher: sweep done — scanned=%d re-notified=%d failed=%d "
            "followups=%d gateway-retried=%d",
            len(sessions), renotified, failed, followups, retried,
        )
    return {
        "scanned": len(sessions),
        "renotified": renotified,
        "failed": failed,
        "followups": followups,
        "retried": retried,
    }


async def run_stale_watcher() -> None:
    """Background loop that periodically sweeps stale negotiations.

    Started from the app lifespan (mirrors hitl_approval.run_timeout_watcher).
    No-op loop exit when the watcher is disabled. Never lets a single failing
    sweep kill the loop.
    """
    if not settings.stale_watcher_enabled:
        logger.info("StaleWatcher: disabled (NEGOTIATION_STALE_WATCHER_ENABLED=false)")
        return
    interval = settings.stale_watcher_interval_seconds
    logger.info("StaleWatcher: started (interval=%.0fs)", interval)
    while True:
        try:
            await asyncio.sleep(interval)
            from shared import leader_lock
            if not await leader_lock.acquire("negotiation_stale_watcher", ttl_seconds=interval * 3):
                continue
            await sweep_stale_negotiations()
            from shared import heartbeat
            await heartbeat.beat("negotiation_stale_watcher", interval)
        except asyncio.CancelledError:
            logger.info("StaleWatcher: stopped")
            return
        except Exception as exc:
            logger.error("StaleWatcher: sweep error: %s", exc)
