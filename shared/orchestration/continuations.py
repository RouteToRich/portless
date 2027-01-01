"""Event-driven pipeline continuations.

Subscribes handlers to the event bus so a deal state change itself triggers
the next pipeline step — instead of depending on a long-lived poller task
(the dev auto-flow) that can die and leave the deal parked.

  OPPORTUNITY_DETECTED → create the deal (opt-in: AUTO_DEAL_FROM_OPPORTUNITY_ENABLED)
  DEAL_CREATED (MATCHING) → identify + screen the counterparties on the PortLess
                        Apify actors (contact finder, e-mail check, sanctions)
                        → buyer outreach funnel (SEND_BUYER_OUTREACH introductions
                          to the identified buyers; shared/orchestration/outreach.py)
                        → DISPATCH_RFQ gate → RFQs to the shortlisted suppliers
  QUOTE_RECEIVED      → if the Match Engine did not auto-SOURCE the quote:
                        CONFIRM_SUPPLIER_SELECTION gate (operator → NEGOTIATING)
  NEGOTIATION_STARTED → start the negotiation session (round 0 draft, policy-gated);
                        waits while the buyer funnel is still open (no counter-price
                        to a buyer who has not said they are interested)
  NEGOTIATION_FAILED  → deal.exception + propose the next-best supplier
                        (CONFIRM_SUPPLIER_SELECTION → re-match)
  NEGOTIATION_AGREED  → sanctions screening of the buyer (fresh ≤ 30 days):
                        clear → issue PI → deal PI_SENT · review →
                        CONFIRM_COUNTERPARTY_RISK gate · block → deal.exception
  PI_SENT             → email the PI to the buyer   (SEND_DEAL_NOTIFICATION)
  PI_ACCEPTED         → open neutral escrow          → deal ESCROW_PENDING
                        + email funding instructions to the buyer
  ESCROW_FUNDED       → create ISSUE_PO HITL gate    (operator approves → PO)
  PO_ISSUED           → (PO acknowledged + supplier's goods-ready date) → book QC
                        (buyer-opted agency) for that date → SUPPLIER_DISPATCH_READY
                        + email the PO to the supplier
                        + RELEASE_ESCROW_TRANCHE gate (T1, PO_ISSUED trigger)
  QC_BOOKED           → email the inspection booking to the supplier
  QC_PASSED           → generate CI / PL / CoO / SDF / Shipping Bill (DocuGen)
                        + RELEASE_ESCROW_TRANCHE gate (T2, QC_PASSED trigger)
                        + create BOOK_FREIGHT HITL gate
  QC_FAILED           → deal → DISPUTE + deal.exception (Exception Resolver)
  FREIGHT_BOOKED      → FILE_CUSTOMS gate (CHA / ICEGATE) + email shipment to buyer
  FREIGHT_MILESTONE   → DELIVERED (carrier webhook / tracking actor / operator):
                        open the buyer's acceptance window on the escrow
  ESCROW_INSPECTION_OPENED → tell the buyer the acceptance window is open (T4)
  CUSTOMS_CLEARED     → RELEASE_ESCROW_TRANCHE gate (T3, CLEARED trigger)
                        + email arrival to buyer
                        + RELEASE_SUPPLIER_PAYOUT gate — amount capped at the
                          funds already released from escrow (never pay out
                          money PortLess has not received)
  ESCROW_TRANCHE_RELEASED → re-gate the next due tranche, top up the supplier
                        payout (and, in legacy "proof" window mode, tell the
                        buyer the acceptance window is open)
  ESCROW_SETTLED      → final supplier balance payout gate + settlement notices
  PAYOUT_COMPLETED    → partial: supplier balance gate · fully paid (PAID):
                        completion emails to both parties
  DEAL_EXCEPTION      → route to the Exception Resolver agent (loop-safe:
                        resolver lifecycle echoes carry an exception_id and
                        are skipped)

Every HITL gate is created from ``resolve_gate`` of the per-action autonomy
policy (``shared/orchestration/autonomy_policy.py``): level, L1 timeout +
on-timeout default, and a value threshold that only applies when this
module's preconditions for the leg hold (``conditions_ok``). L0/L1 wait for an
operator, L2/L3 auto-approve and run the callback — that policy, not this
module, decides how autonomous the pipeline is. Money-moving gates (tranche
release, supplier payout) are additionally capped by ``AUTONOMY_MONEY_CEILING``
and by the four-eyes threshold in the HITL service.
Buyer actions (accepting the PI, funding the escrow) remain buyer actions —
no handler fakes them; the counterparty notifications exist so the buyer
actually knows what to do next.

Design rules every handler must follow:

  • Idempotent — safe to fire twice (idempotency key + deal-state validation
    inside the target service make the second call a no-op / clean rejection;
    the same topic can legitimately arrive from both the origin service and
    the Deals status-transition emitter).
  • Never raise for business no-ops (deal already advanced, feature disabled).
  • On genuine failure: log loudly and emit ``deal.exception`` so the failure
    is visible in the UI instead of only in a console.
  • Secondary effects (notifications, document generation, tranche gates) are
    best-effort and never block the primary step of the leg.

Enabled by default; set ``EVENT_CONTINUATION_ENABLED=false`` to fall back to
purely manual/auto-flow-driven progression.
"""
from __future__ import annotations

import asyncio
import logging
import os
from typing import Any, Awaitable

from shared.domain.events import DomainEvent, EventTopic

logger = logging.getLogger(__name__)

_DEFAULT_QUANTITY_MT = 25.0
_DEFAULT_PAYMENT_TERMS = "30% advance + 70% on BL"
_RFQ_MAX_SUPPLIERS = int(os.getenv("RFQ_MAX_SUPPLIERS", "5") or 5)
"""Suppliers asked for a quote per prospect — more quotes give the match board
real prices to pair (and feed the price book)."""


def _enabled() -> bool:
    return os.getenv("EVENT_CONTINUATION_ENABLED", "true").strip().lower() not in (
        "0", "false", "no", "off",
    )


def _enrichment_enabled() -> bool:
    """Counterparty identification + screening on the PortLess Apify actors."""
    return os.getenv("ENRICHMENT_ON_DEAL_CREATED", "true").strip().lower() not in (
        "0", "false", "no", "off",
    )


# Pipeline order used to decide whether a tranche trigger has already been reached.
_STATUS_ORDER = (
    "DRAFT", "MATCHING", "NEGOTIATING", "NEGOTIATION_AGREED", "PI_SENT", "PI_ACCEPTED",
    "ESCROW_PENDING", "ESCROW_FUNDED", "PO_ISSUED", "SUPPLIER_DISPATCH_READY", "QC_PASSED",
    "IN_TRANSIT", "CLEARED", "PAID",
)


def _status_reached(status: str, trigger: str) -> bool:
    try:
        return _STATUS_ORDER.index(status) >= _STATUS_ORDER.index(trigger)
    except ValueError:
        return False


def _status_of(deal) -> str:
    return deal.status.value if hasattr(deal.status, "value") else str(deal.status)


_MOVES_TO = {"NEGOTIATION_AGREED": "PI_SENT", "PI_ACCEPTED": "ESCROW_PENDING", "PO_ISSUED": "SUPPLIER_DISPATCH_READY",
             "QC_FAILED": "DISPUTE"}
"""Steps that move the deal themselves. Cut off after the move, the rest of such a step (the order
confirmation, the payment instructions) still has to happen when the event is delivered again."""


def _repeated() -> bool:
    from shared.bus.durable import replaying
    return replaying.get()


async def _get_deal_in_status(deal_id: str | None, required: str, stage: str):
    """Fetch the deal and return it only when it sits in *required* status.

    Returns None (logged, no error) otherwise — either the event is a
    duplicate and someone already advanced the deal, or it predates a manual
    intervention; both are idempotent no-ops.
    """
    if not deal_id:
        logger.error("Continuation[%s]: event without deal_id — skipped", stage)
        return None
    from services.deals.service import get_deal  # type: ignore[import]
    deal = await get_deal(deal_id)
    status = _status_of(deal)
    if status != required and not (_repeated() and status == _MOVES_TO.get(required)):
        logger.info(
            "Continuation[%s]: deal %s is %s, not %s — skipped (idempotent)",
            stage, deal_id, status, required,
        )
        return None
    return deal


async def _negotiation_numbers(deal_id: str, deal=None) -> tuple[float | None, float]:
    """(supplier's price, quantity_mt) from the deal's negotiation session,
    falling back to the deal's own quantity (RFQ lead) and then the default.

    The price is the last one the supplier itself stated, else its quote.
    ``current_ask`` can be PortLess's own counter-offer, which the supplier may
    never have accepted, so a PO must not be written at it."""
    fallback_qty = _deal_quantity(deal) if deal is not None else _DEFAULT_QUANTITY_MT
    try:
        from agents.negotiation_agent.repository import get_repository as _neg_repo  # type: ignore[import]
        session = await _neg_repo().get_session_by_deal(deal_id)
        if session is not None:
            supplier_price = (
                getattr(session, "supplier_last_quote", None)
                or getattr(session, "supplier_quote_price", None)
                or session.current_ask
            )
            return (
                supplier_price,
                float(session.quantity_mt) if session.quantity_mt else fallback_qty,
            )
    except Exception as exc:
        logger.warning("Continuation: could not read negotiation session for %s: %s", deal_id, exc)
    return None, fallback_qty


def _gate_level(action: str, deal=None) -> str:
    """Autonomy level for a gate from the per-action policy (L0 if unavailable)."""
    try:
        from shared.orchestration.autonomy_policy import resolve_level
        return resolve_level(action, deal)
    except Exception as exc:  # noqa: BLE001
        logger.warning("Continuation: autonomy policy unavailable for %s (%s) — L0", action, exc)
        return "L0"


async def _create_gate(
    deal_id: str, action: str, summary: str,
    financial_impact_usd: float | None,
    callback_payload: dict, idempotency_key: str,
    autonomy_level: str | None = None,
    risk_flags: list[str] | None = None,
    deal=None,
    conditions_ok: bool = True,
) -> Any:
    """Create a HITL approval gate (idempotent on *idempotency_key*); returns the approval.

    The level, the L1 timeout and the timeout default come from the autonomy
    policy (``resolve_gate``); money-moving gates below the value
    threshold with ``conditions_ok`` are created at L2. ``autonomy_level``
    forces the level (the callers use it for hard L0 cases such as a
    sanctions hit) — the timeout settings still come from the policy.
    """
    from services.hitl_approval.schemas import CreateApprovalRequest  # type: ignore[import]
    from services.hitl_approval.service import create_approval  # type: ignore[import]

    spec = None
    try:
        from shared.orchestration.autonomy_policy import resolve_gate
        spec = resolve_gate(action, deal, amount=financial_impact_usd, conditions_ok=conditions_ok)
    except Exception as exc:  # noqa: BLE001
        logger.warning("Continuation: autonomy policy unavailable for %s (%s) — L0", action, exc)
    level = autonomy_level or (spec.level if spec else "L0")
    flags = list(risk_flags or [])
    person = ("this step always needs a person" if autonomy_level == "L0"
              else None if conditions_ok else "the proof or the money ledger is not complete")
    if spec and spec.threshold_applied and not autonomy_level:
        flags.append("auto_approved_below_value_threshold")
    if action in _COMPLIANCE_HELD_ACTIONS:
        # An open trade-compliance finding (product / destination / payer /
        # loading / seal) puts a human on every money or commitment step.
        from shared.orchestration import compliance
        held = await compliance.hold_flags(deal_id)
        if held:
            level = "L0"
            flags += [f for f in held if f not in flags]
            callback_payload = {**callback_payload,
                                "compliance_accept": [f.split(":", 1)[1] for f in held]}
    return await create_approval(CreateApprovalRequest(
        deal_id=deal_id, action=action, summary=summary,
        financial_impact_usd=financial_impact_usd,
        risk_flags=flags,
        autonomy_level=level,
        expires_at=(spec.expires_at_iso() if (spec and level == "L1") else None),
        default_on_timeout=(spec.default_on_timeout if spec else "REJECT"),
        callback_payload=callback_payload,
        idempotency_key=idempotency_key,
        person_required=person,
    ))


_COMPLIANCE_HELD_ACTIONS = frozenset({
    "ISSUE_PO", "RESERVE_SHIP_SPACE", "BOOK_FREIGHT", "FILE_CUSTOMS", "RELEASE_ESCROW_TRANCHE",
    "RELEASE_SUPPLIER_PAYOUT", "CONFIRM_BUYER_ACCEPTANCE",
})


def _deal_quantity(deal) -> float:
    """Shipment quantity for the deal: the buyer's stated quantity (RFQ lead /
    negotiation) when known, else the configured default."""
    qty = getattr(deal, "quantity_mt", None) if deal is not None else None
    try:
        return float(qty) if qty and float(qty) > 0 else _DEFAULT_QUANTITY_MT
    except (TypeError, ValueError):
        return _DEFAULT_QUANTITY_MT


def payment_terms_for(provider: str | None = None) -> str:
    """Payment terms the PI / PO state — derived from the staged escrow schedule,
    so the document never contradicts how the money actually moves."""
    try:
        from services.escrow_guard.service import DEFAULT_TRANCHES  # type: ignore[import]
        from services.escrow_guard.config import settings as _eg  # type: ignore[import]
        labels = {
            "PO_ISSUED": "on Purchase Order", "QC_PASSED": "on inspection pass",
            "CLEARED": "on arrival at the destination port", "ACCEPTED": "on delivery acceptance",
        }
        parts = [f"{int(round(pct * 100))}% {labels.get(trg, trg)}" for _, trg, pct in DEFAULT_TRANCHES]
        name = (provider or _eg.escrow_default_provider or "escrow").replace("_", ".").title()
        return f"100% into neutral escrow ({name}) before production; released {', '.join(parts)}"
    except Exception:  # noqa: BLE001
        return _DEFAULT_PAYMENT_TERMS


async def _emit_exception(deal_id: str | None, stage: str, exc: Exception) -> None:
    logger.exception("Continuation[%s]: FAILED for deal %s", stage, deal_id)
    await _publish_exception(deal_id, stage, str(exc), {"category": "CALLBACK_FAILED"})


async def _publish_exception(
    deal_id: str | None, stage: str, error: str, extra: dict[str, Any] | None = None,
) -> None:
    try:
        from shared.bus import get_publisher
        await get_publisher().publish(DomainEvent(
            topic=EventTopic.DEAL_EXCEPTION,
            deal_id=deal_id,
            payload={
                "stage": stage,
                "error": error,
                "action_required": "manual_retry_or_intervention",
                **(extra or {}),
            },
        ))
    except Exception:
        logger.exception("Continuation[%s]: could not emit deal.exception for %s", stage, deal_id)


async def _best_effort(stage: str, deal_id: str | None, coro: Awaitable[Any]) -> Any:
    """Run a secondary effect; log (never raise) on failure."""
    try:
        return await coro
    except Exception as exc:  # noqa: BLE001
        logger.error("Continuation[%s]: secondary step failed for deal %s: %s", stage, deal_id, exc)
        return None


async def _issue_document(deal_id: str, doc_type: str, suffix: str = "", **fields: Any) -> Any:
    """Render one trade document for the deal (idempotent per deal x type x suffix).
    A document missing a required fact is still rendered, marked DRAFT."""
    from services.docugen.schemas import GenerateDocumentRequest  # type: ignore[import]
    from services.docugen.service import generate_document  # type: ignore[import]
    from shared.domain.enums import DocumentType
    key = f"auto-doc-{deal_id}-{doc_type}" + (f"-{suffix}" if suffix else "")
    doc = await generate_document(GenerateDocumentRequest(
        deal_id=deal_id, doc_type=DocumentType(doc_type), idempotency_key=key, **fields))
    logger.info("Continuation[DOCS]: %s %s for deal %s%s", doc_type, doc.doc_id, deal_id,
                f" (DRAFT: {'; '.join(doc.draft_reasons)})" if doc.draft else "")
    return doc


async def _issue_freight_documents(deal_id: str) -> None:
    """Freight booked: shipping instructions for the B/L, and the insurance
    declaration when PortLess insures the cargo. The insurer is told first, so that
    the declaration can print the certificate (cargo_cover.py)."""
    from shared.orchestration import cargo_cover, cargo_insurance, landed_cost
    await _issue_document(deal_id, "SHIPPING_INSTRUCTIONS")
    from services.dealmaker.repository import get_repository as _dm_repo  # type: ignore[import]
    pi = await _dm_repo().get_pi_by_deal(deal_id)
    if pi is not None and landed_cost.term(pi.incoterm) in cargo_insurance.INSURED_BY_SELLER:
        await _best_effort("FREIGHT_BOOKED→INSURANCE", deal_id, cargo_cover.arrange(deal_id))
        await _issue_document(deal_id, "INSURANCE_DECLARATION")


async def _supplier_port(deal_id: str) -> str:
    """The export port nearest the supplier (cost sheet route), else Chennai."""
    try:
        from agents.negotiation_agent.repository import get_repository as _neg_repo  # type: ignore[import]
        session = await _neg_repo().get_session_by_deal(deal_id)
        port = getattr(getattr(getattr(session, "cost_sheet", None), "supplier_route", None), "port", None)
        if port:
            return f"{port}, IN"
    except Exception as exc:  # noqa: BLE001
        logger.debug("Continuation: supplier port for %s unavailable: %s", deal_id, exc)
    return "Chennai, IN"


# Buyer CIF prices typically sit ~25% above the supplier's FOB ask; when the
# deal carries a supplier ask but no buyer target (thin/mocked seeds never
# populate buyer_target_price_usd), derive one so the negotiation has a corridor
# to work in. Mirrors auto_flow._ensure_match_results' 1.25× heuristic.
_BUYER_MARKUP_OVER_FOB = 1.25


def _winning_match(deal):
    """The deal's winning MatchResult (by winning_supplier_id, else best score)."""
    results = getattr(deal, "match_results", None) or []
    if not results:
        return None
    win_id = getattr(deal, "winning_supplier_id", None)
    if win_id:
        for mr in results:
            if getattr(mr, "supplier_id", None) == win_id:
                return mr
    sourced = [m for m in results if getattr(m, "decision", None) == "SOURCE"]
    pool = sourced or results
    return max(pool, key=lambda m: getattr(m, "composite_score", 0) or 0)


def _party_email(deal, role: str) -> str | None:
    """Best-effort contact email for a deal party (buyer/supplier).

    Party carries no dedicated email field in the shared model; some deployments
    stuff a contact address into an ``email``/``contact_email`` attribute. Returns
    None when absent — the negotiation then falls back to a placeholder address and
    the L0-gated first draft simply waits for an operator to set the recipient.
    """
    for p in getattr(deal, "parties", None) or []:
        raw_role = getattr(p, "role", "")
        p_role = (raw_role.value if hasattr(raw_role, "value") else str(raw_role)).lower()
        if p_role == role:
            return getattr(p, "email", None) or getattr(p, "contact_email", None)
    return None


def _negotiation_seed(deal) -> tuple[float, float, str, str] | None:
    """Derive (buyer_target, supplier_ask, buyer_country, supplier_id) for a deal.

    Returns None when there isn't enough to open a negotiation corridor (no
    supplier price anywhere) — the caller logs and leaves the deal in NEGOTIATING
    for an operator to complete sourcing.
    """
    win = _winning_match(deal)
    supplier_ask = getattr(win, "fob_price_usd", None) if win is not None else None
    buyer_target = getattr(deal, "buyer_target_price_usd", None)

    if supplier_ask is None and buyer_target is None:
        return None
    if supplier_ask is None:
        # Only a buyer target — assume the supplier opens at parity; the agent
        # negotiates the real ask in from the supplier's first reply.
        supplier_ask = buyer_target
    if buyer_target is None:
        buyer_target = round(float(supplier_ask) * _BUYER_MARKUP_OVER_FOB, 2)

    supplier_id = (
        getattr(deal, "winning_supplier_id", None)
        or (getattr(win, "supplier_id", None) if win is not None else None)
        or "UNKNOWN"
    )
    return float(buyer_target), float(supplier_ask), getattr(deal, "market", "") or "", supplier_id


def _auto_flow_owns(deal) -> bool:
    """True when the dev auto-flow drives this (opportunity-seeded) deal itself."""
    if not getattr(deal, "opportunity_id", None):
        return False
    try:
        from shared.orchestration import auto_flow  # type: ignore[import]
        return bool(auto_flow.enabled())
    except Exception as exc:  # noqa: BLE001
        logger.warning("Continuation: could not check auto-flow ownership: %s", exc)
        return False


# ---------------------------------------------------------------------------
# OPPORTUNITY_DETECTED → deal (opt-in)
# ---------------------------------------------------------------------------

async def on_opportunity_detected(event: DomainEvent) -> None:
    """OPPORTUNITY_DETECTED → create the deal automatically (opt-in).

    Guards (all from ``shared.config.settings``):
      • ``auto_deal_from_opportunity_enabled`` must be true (default false);
      • ``arbitrage_rank`` ≥ ``auto_deal_min_arbitrage_rank`` and
        ``confidence_score`` ≥ ``auto_deal_min_confidence``;
      • the opportunity is ACTIVE (opportunities are only built on live data);
      • no deal exists for this opportunity, and no non-terminal deal exists
        for the same HS code × market (duplicate-demand guard).
    """
    if not _enabled():
        return
    from shared.config import settings
    if not settings.auto_deal_from_opportunity_enabled:
        return
    payload = event.payload or {}
    opportunity_id = payload.get("opportunity_id")
    if not opportunity_id:
        return
    rank = float(payload.get("arbitrage_rank") or 0.0)
    confidence = float(payload.get("confidence_score") or 0.0)
    if rank < settings.auto_deal_min_arbitrage_rank or confidence < settings.auto_deal_min_confidence:
        logger.info(
            "Continuation[OPPORTUNITY]: %s below thresholds (rank %.1f/%.1f, confidence %.1f/%.1f) — skipped",
            opportunity_id, rank, settings.auto_deal_min_arbitrage_rank,
            confidence, settings.auto_deal_min_confidence,
        )
        return
    try:
        from services.trade_min.service import get_opportunity  # type: ignore[import]
        opp = await get_opportunity(opportunity_id)
        if opp is None:
            logger.warning("Continuation[OPPORTUNITY]: %s not found — skipped", opportunity_id)
            return
        if getattr(opp, "status", "ACTIVE") != "ACTIVE":
            logger.info("Continuation[OPPORTUNITY]: %s is %s — skipped", opportunity_id, opp.status)
            return

        from services.deals.service import create_deal, list_deals  # type: ignore[import]
        from services.deals.schemas import CreateDealRequest  # type: ignore[import]
        from shared.domain.enums import AutonomyLevel

        terminal = {"PAID", "CANCELLED", "REFUNDED", "NEGOTIATION_FAILED"}
        for existing in await list_deals(limit=500):
            if existing.opportunity_id == opportunity_id:
                logger.info("Continuation[OPPORTUNITY]: %s already has deal %s — skipped",
                            opportunity_id, existing.deal_id)
                return
            if (
                existing.hs_code == opp.hs_code and existing.market == opp.market
                and _status_of(existing) not in terminal
            ):
                logger.info(
                    "Continuation[OPPORTUNITY]: live deal %s already covers %s×%s — skipped",
                    existing.deal_id, opp.hs_code, opp.market,
                )
                return

        deal = await create_deal(
            CreateDealRequest(
                operator_id=settings.auto_deal_operator_id,
                hs_code=opp.hs_code,
                market=opp.market,
                autonomy_profile=AutonomyLevel(settings.auto_deal_autonomy_profile),
                opportunity_id=opportunity_id,
            ),
            org_id=settings.auto_deal_org_id,
        )
        logger.info(
            "Continuation: deal %s auto-created from opportunity %s (rank %.1f, confidence %.1f, status %s)",
            deal.deal_id, opportunity_id, rank, confidence, _status_of(deal),
        )
    except Exception as exc:
        logger.exception("Continuation[OPPORTUNITY]: auto-create failed for %s", opportunity_id)
        await _publish_exception(None, "OPPORTUNITY_DETECTED→DEAL", str(exc),
                                 {"opportunity_id": opportunity_id})


# ---------------------------------------------------------------------------
# DEAL_CREATED (MATCHING) → RFQ dispatch
# ---------------------------------------------------------------------------

def _rfq_source(value: Any) -> str:
    v = str(value or "").lower()
    return v if v in ("indiamart", "tradeindia") else "other"


async def _rfq_candidates(deal) -> list[dict[str, Any]]:
    """Shortlist for the RFQ: SOURCE matches first, then the rest by score; when
    the Match Engine never ran (no buyer price at creation), fall back to the
    opportunity's seller candidates."""
    results = list(getattr(deal, "match_results", None) or [])
    results.sort(key=lambda m: ((m.decision != "SOURCE"), -(m.composite_score or 0)))
    out = [
        {"supplier_id": m.supplier_id, "company_name": m.company_name,
         "source": "other", "contact_id": None, "fob_price_usd": m.fob_price_usd,
         "verification": getattr(m, "verification", None)}
        for m in results
    ]
    if getattr(deal, "opportunity_id", None):
        # The opportunity's seller rows carry the addresses the scan found; a
        # Match Engine result names the supplier but not how to reach it.
        try:
            from services.trade_min.service import get_match_seed  # type: ignore[import]
            seed = await get_match_seed(deal.opportunity_id)
            sellers = [{
                "supplier_id": s.get("supplier_id"),
                "company_name": s.get("company_name", ""),
                "source": _rfq_source(s.get("source")),
                "contact_id": s.get("contact_id"),
                "fob_price_usd": s.get("fob_price_usd"),
                "email": s.get("email"),
                "verification": (s.get("validation") or {}).get("status"),
                "capacity_mt": s.get("annual_capacity_mt"),
            } for s in (seed.top_sellers if seed else [])]
            if out:
                by_id = {s["supplier_id"]: s for s in sellers if s["supplier_id"]}
                for c in out:
                    s = by_id.get(c["supplier_id"])
                    if s:
                        c.update(email=s["email"], contact_id=s["contact_id"], source=s["source"],
                                 capacity_mt=s.get("capacity_mt"))
            else:
                out = sellers
        except Exception as exc:  # noqa: BLE001
            logger.warning("Continuation[RFQ]: match seed lookup failed for %s: %s", deal.deal_id, exc)
    out = [c for c in out if c.get("supplier_id")] + _hand_added_suppliers(deal, out)
    out = await _traded_suppliers_first(deal, out)
    if rfq_verified_only():
        skipped = [c["supplier_id"] for c in out if c.get("verification") != "verified"]
        if skipped:
            logger.info("Continuation[RFQ]: deal %s — %d unverified supplier(s) left out (RFQ_VERIFIED_ONLY)",
                        deal.deal_id, len(skipped))
        out = [c for c in out if c.get("verification") == "verified"]
    return _cap_rfq(deal, await _rank_for_rfq(deal, out))


def rfq_traded_max() -> int:
    """RFQ_TRADED_MAX (default 2): how many already-traded suppliers an RFQ may take before
    the deal's own suppliers (Match Engine, opportunity, hand-added) get theirs."""
    try:
        return max(0, int(os.getenv("RFQ_TRADED_MAX", "2")))
    except ValueError:
        return 2


def rfq_base_suppliers() -> int:
    """RFQ_BASE_SUPPLIERS (default 3): suppliers asked when their stated capacity covers what
    the buyers want; the list widens up to RFQ_MAX_SUPPLIERS when it does not."""
    try:
        return max(1, int(os.getenv("RFQ_BASE_SUPPLIERS", "3")))
    except ValueError:
        return 3


def _buyers_quantity_mt(deal) -> float:
    """What the buyers want in total: interested / pending candidates' stated quantities,
    else the deal's own quantity."""
    total = 0.0
    for c in getattr(deal, "buyer_candidates", None) or []:
        if str(getattr(c, "status", "") or "") in ("declined", "no_reply", "skipped"):
            continue
        req = getattr(c, "requirement", None)
        q = getattr(req, "quantity_mt", None) if req is not None else None
        if q:
            total += float(q)
    return total or float(getattr(deal, "quantity_mt", None) or 0.0)


def _capacity_mt(c: dict[str, Any], deal) -> float:
    """A supplier's stated capacity, as MT it could ship for this order (0 = not stated)."""
    cap = c.get("capacity_mt")
    if cap:
        return float(cap)
    for o in getattr(deal, "supplier_offers", None) or []:
        if getattr(o, "supplier_id", None) == c.get("supplier_id") and getattr(o, "capacity_mt_per_month", None):
            return float(o.capacity_mt_per_month)
    return 0.0


def rfq_cap(deal, ranked: list[dict[str, Any]]) -> int:
    """How many suppliers the RFQ asks (todo 13.1): RFQ_BASE_SUPPLIERS, widened one by one up
    to RFQ_MAX_SUPPLIERS while the stated capacity of those asked is below the buyers' total
    quantity. A supplier that states no capacity covers nothing, so with no capacities known
    the RFQ goes to RFQ_MAX_SUPPLIERS."""
    hard = _RFQ_MAX_SUPPLIERS
    need = _buyers_quantity_mt(deal)
    if not need:  # nothing to cover against: ask as many as allowed
        return hard
    cap = min(rfq_base_suppliers(), hard)
    while cap < hard and cap < len(ranked):
        if sum(_capacity_mt(c, deal) for c in ranked[:cap]) >= need:
            break
        cap += 1
    return cap


def _cap_rfq(deal, ranked: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The RFQ list within RFQ_MAX_SUPPLIERS (review board B-15). Traded suppliers are asked
    first but take at most RFQ_TRADED_MAX slots, so a new — maybe cheaper — supplier is never
    crowded out by old ones; slots nobody else wants go back to traded suppliers. Ranking
    order is kept. The suppliers the cap leaves out are logged. How many are asked comes
    from ``rfq_cap`` (capacity against the buyers' quantity)."""
    cap = rfq_cap(deal, ranked)
    traded = [c for c in ranked if c.get("traded")]
    own = [c for c in ranked if not c.get("traded")]
    keep_traded = traded[: rfq_traded_max()]
    keep_own = own[: max(0, cap - len(keep_traded))]
    spare = cap - len(keep_traded) - len(keep_own)
    if spare > 0:
        keep_traded += traded[len(keep_traded): len(keep_traded) + spare]
    chosen = {id(c) for c in keep_traded + keep_own}
    out = [c for c in ranked if id(c) in chosen]
    dropped = [c.get("company_name") or c.get("supplier_id") for c in ranked if id(c) not in chosen]
    if dropped:
        logger.info("Continuation[RFQ]: deal %s — RFQ capped at %d (traded %d of max %d); not asked: %s",
                    getattr(deal, "deal_id", "?"), cap, len(keep_traded), rfq_traded_max(), ", ".join(map(str, dropped)))
    return out


async def _traded_suppliers_first(deal, cands: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Suppliers PortLess already completed a deal with for this product always get the RFQ
    (added when missing) and go first — a known supplier closes faster and safer."""
    try:
        from shared.orchestration.outreach import _directory_view
        from services.trade_min import directory  # type: ignore[import]
        view = await _directory_view("supplier")
        store = await directory.get_directory()
        rows = {r.id: r for r in await store.list("supplier", limit=100_000)}
    except Exception as exc:  # noqa: BLE001
        logger.debug("Continuation[RFQ]: traded suppliers unavailable: %s", exc)
        return cands
    from services.trade_min.relationships import keys_for, record_keys  # type: ignore[import]
    hs6 = str(getattr(deal, "hs_code", "") or "")[:6]
    traded: list[dict[str, Any]] = []
    for rec in rows.values():
        r = next((x for k, x in view if k == record_keys(rec)), {})
        if (r.get("deals_won") or 0) <= 0 or not rec.email or rec.do_not_contact:
            continue
        if rec.validation is not None and rec.validation.status == "failed":
            continue
        if not any(c[:6] == hs6 for c in rec.hs_codes):
            continue
        traded.append({"supplier_id": rec.id, "company_name": rec.name, "source": "other", "contact_id": None,
                       "fob_price_usd": rec.estimated_fob_price_usd, "email": rec.email,
                       "verification": rec.validation.status if rec.validation else None, "traded": True})
    if not traded:
        return cands
    traded_keys = [keys_for(t["email"], t["supplier_id"], name=t["company_name"]) for t in traded]
    rest = []
    for c in cands:
        ck = keys_for(c.get("email"), c.get("supplier_id"), name=c.get("company_name"))
        same = next((t for t, k in zip(traded, traded_keys) if ck & k), None)
        if same is None:
            rest.append(c)
            continue
        # The same company is already on the deal (match result / opportunity / hand-added):
        # keep the deal's own id and contact — the quote maps to its match result and the
        # freshest address is the deal's — and mark it traded.
        same.update({k: c[k] for k in ("supplier_id", "email", "contact_id", "source") if c.get(k)})
        if c.get("fob_price_usd") is not None:
            same["fob_price_usd"] = c["fob_price_usd"]
    return traded + rest


def _hand_added_suppliers(deal, already: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Suppliers a person put on the deal — its supplier party and offers still waiting for a
    price (added from the directory or by staff) — so a hand-made deal never parks without an
    RFQ. Not those already on the shortlist; never one that already quoted."""
    seen_ids = {c.get("supplier_id") for c in already}
    seen_mail = {(c.get("email") or "").lower() for c in already if c.get("email")}
    out: list[dict[str, Any]] = []

    def add(supplier_id: str | None, name: str | None, email: str | None, verification: str | None) -> None:
        if not supplier_id or not email or supplier_id in seen_ids or email.lower() in seen_mail:
            return
        seen_ids.add(supplier_id)
        seen_mail.add(email.lower())
        out.append({"supplier_id": supplier_id, "company_name": name or supplier_id, "source": "other",
                    "contact_id": None, "fob_price_usd": None, "email": email, "verification": verification})

    for p in getattr(deal, "parties", None) or []:
        if str(getattr(getattr(p, "role", ""), "value", getattr(p, "role", ""))).lower() == "supplier":
            add(getattr(p, "party_id", None) or getattr(p, "legal_name", None), p.legal_name, getattr(p, "email", None),
                "verified" if getattr(p, "verification_status", None) == "scan_verified" else None)
    for o in getattr(deal, "supplier_offers", None) or []:
        if getattr(o, "fob_price_usd_per_mt", None) is None:
            add(o.supplier_id, o.company_name, o.email, "failed" if o.verification_failed else None)
    return out


def rfq_verified_only() -> bool:
    """RFQ_VERIFIED_ONLY (default off): quote requests go only to suppliers whose scan-time
    check is ``verified`` (match result ``verification`` or the seed's ``validation``)."""
    return os.getenv("RFQ_VERIFIED_ONLY", "false").strip().lower() in ("1", "true", "yes", "on")


async def _rank_for_rfq(deal, cands: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Who gets the RFQ: reachable suppliers first (an RFQ needs an address or a
    marketplace contact), then a known price inside the price book's supplier
    band, then any price, then the rest in their original order."""
    band: tuple[float, float] | None = None
    try:
        from shared import pricebook
        est = await pricebook.estimate(deal.hs_code, "supplier", market=getattr(deal, "market", None))
        if est.p25 and est.p75:
            band = (est.p25 * 0.9, est.p75 * 1.1)
    except Exception as exc:  # noqa: BLE001
        logger.debug("Continuation[RFQ]: no price-book band for %s: %s", deal.deal_id, exc)

    def key(item: tuple[int, dict[str, Any]]) -> tuple:
        i, c = item
        reachable = bool(c.get("email") or c.get("contact_id"))
        fob = c.get("fob_price_usd")
        in_band = bool(fob and band and band[0] <= float(fob) <= band[1])
        return (not c.get("traded"), not reachable, not in_band, not fob, i)

    return [c for _, c in sorted(enumerate(cands), key=key)]


async def _ensure_buyer_target(deal, candidates: list[dict[str, Any]]) -> float | None:
    """Return the buyer target price, deriving + persisting the 1.25× heuristic
    when the opportunity carried none (loudly — this is a data gap, see P1-D1)."""
    target = getattr(deal, "buyer_target_price_usd", None)
    if target:
        return float(target)
    fobs = [float(c["fob_price_usd"]) for c in candidates if c.get("fob_price_usd")]
    if not fobs:
        return None
    target = round(min(fobs) * _BUYER_MARKUP_OVER_FOB, 2)
    logger.warning(
        "Continuation[RFQ]: deal %s has no buyer target price — HEURISTIC %.2f "
        "(1.25× cheapest FOB %.2f) persisted so sourcing can re-score; replace with "
        "real buyer pricing before relying on the margin guard",
        deal.deal_id, target, min(fobs),
    )
    try:
        from services.deals.schemas import UpdateFinancialsRequest  # type: ignore[import]
        from services.deals.service import update_financials  # type: ignore[import]
        await update_financials(deal.deal_id, UpdateFinancialsRequest(buyer_target_price_usd=target))
    except Exception as exc:  # noqa: BLE001
        logger.warning("Continuation[RFQ]: could not persist buyer target for %s: %s", deal.deal_id, exc)
    return target


async def rfq_for_supplier(deal: Any, supplier_id: str, company_name: str, email: str | None) -> str | None:
    """One supplier added to a prospect by hand (directory "Add to prospect") gets the quote
    request too: a DISPATCH_RFQ gate for that supplier alone (policy level as usual).
    Returns the approval id, None when it cannot be asked (no address)."""
    if not email:
        return None
    target = getattr(deal, "buyer_target_price_usd", None)
    approval = await _create_gate(
        deal.deal_id, "DISPATCH_RFQ",
        summary=f"Deal {deal.deal_id} ({deal.hs_code} → {deal.market}): send RFQ to {company_name or supplier_id} "
                f"(added from the directory)",
        financial_impact_usd=None,
        callback_payload={
            "deal_id": deal.deal_id, "hs_code": deal.hs_code,
            "suppliers": [{"supplier_id": supplier_id, "company_name": company_name, "source": "other",
                           "contact_id": None, "email": email}],
            "quantity_mt": _deal_quantity(deal), "target_price_usd": float(target) if target else None,
            "validity_days": 7,
        },
        idempotency_key=f"auto-rfq-{deal.deal_id}-{supplier_id}",
        risk_flags=["supplier_added_by_hand"],
        deal=deal,
    )
    return getattr(approval, "approval_id", None) if approval is not None else None


async def on_deal_created(event: DomainEvent) -> None:
    """DEAL_CREATED at MATCHING → DISPATCH_RFQ gate (policy default L2 → sent).

    Fills the first structural gap of an unattended run: a deal reached
    MATCHING and nothing ever asked a supplier for a quote. Defers to the dev
    auto-flow for the deals it owns (it submits its own quote).
    """
    if not _enabled():
        return
    if (event.payload or {}).get("status") != "MATCHING":
        return
    deal_id = event.deal_id
    deal = await _get_deal_in_status(deal_id, "MATCHING", "DEAL_CREATED→RFQ")
    if deal is None:
        return
    if _auto_flow_owns(deal):
        logger.info("Continuation[RFQ]: deal %s is auto-flow's — deferring RFQ dispatch", deal_id)
        return

    # Identify + screen the counterparties on PortLess's own Apify actors
    # (contact finder → e-mail check → sanctions / LEI / VIES) before anybody
    # is written to. Best-effort: a missing APIFY_TOKEN just leaves the
    # parties "unchecked" / "unverified" for the UI to show.
    risk_flags: list[str] = []
    if _enrichment_enabled():
        from shared.orchestration import enrichment
        result = await _best_effort("DEAL_CREATED→ENRICH", deal_id,
                                    enrichment.enrich_deal_parties(deal_id))
        if result:
            deal = result.get("deal") or deal
            for role in ("buyer", "supplier"):
                verdict = enrichment.screening_verdict(deal, role)
                if verdict in ("review", "block"):
                    risk_flags.append(f"{role}_sanctions_{verdict}")
    # Trade compliance: a prohibited / SCOMET product or an embargoed
    # destination stops the prospect before a single e-mail goes out.
    from shared.orchestration import compliance
    if compliance.enabled():
        check = await _best_effort("DEAL_CREATED→COMPLIANCE", deal_id,
                                   compliance.check_trade(deal, stage="deal_created"))
        if check is not None and check.status == "block":
            await _publish_exception(
                deal_id, "DEAL_CREATED→COMPLIANCE_BLOCK",
                f"trade compliance BLOCK — {check.summary()}",
                {"category": "APPROVAL_REJECTED", "compliance": "block",
                 "findings": [f.model_dump() for f in check.blocks],
                 "action_required": "compliance_block_review"},
            )
            logger.error("Continuation: deal %s STOPPED at creation — %s", deal_id, check.summary())
            return
        if check is not None:
            risk_flags += [f"compliance:{f.code}" for f in check.reviews]
    if getattr(deal, "prearranged_by", None):
        # Buyer and supplier are agreed: the checks above still count, but nobody is introduced or asked for a quote.
        logger.info("Continuation: deal %s is pre-arranged, no outreach and no RFQ", deal_id)
        return
    # Buyer outreach funnel: introduce PortLess to the identified buyers now,
    # in parallel with the supplier RFQ — the negotiation waits for a "yes".
    from shared.orchestration import outreach
    await _best_effort("DEAL_CREATED→OUTREACH", deal_id, outreach.start_outreach(deal))

    try:
        candidates = await _rfq_candidates(deal)
        if not candidates:
            logger.warning(
                "Continuation[RFQ]: deal %s has no supplier candidates — leaving in MATCHING "
                "for an operator to add suppliers", deal_id,
            )
            return
        target = await _ensure_buyer_target(deal, candidates)
        names = ", ".join(c["company_name"] or c["supplier_id"] for c in candidates)
        supplier_email = _party_email(deal, "supplier")
        # A sanctions hit anywhere on the deal forces a human onto the first
        # outbound step, whatever the autonomy policy says.
        level = "L0" if any(f.endswith("_block") for f in risk_flags) else None
        await _create_gate(
            deal_id, "DISPATCH_RFQ",
            summary=f"Deal {deal_id} ({deal.hs_code} → {deal.market}): send RFQ to {names}"
                    + (f" [{', '.join(risk_flags)}]" if risk_flags else ""),
            financial_impact_usd=None,
            callback_payload={
                "deal_id": deal_id,
                "hs_code": deal.hs_code,
                "suppliers": [
                    {"supplier_id": c["supplier_id"], "company_name": c["company_name"],
                     "source": c["source"], "contact_id": c["contact_id"],
                     "email": c.get("email") or (
                         supplier_email if c["supplier_id"] == getattr(deal, "winning_supplier_id", None) else None
                     )}
                    for c in candidates
                ],
                "quantity_mt": _deal_quantity(deal),
                "target_price_usd": target,
                "validity_days": 7,
            },
            idempotency_key=f"auto-rfq-{deal_id}",
            autonomy_level=level,
            risk_flags=risk_flags,
            deal=deal,
        )
        logger.info("Continuation: DISPATCH_RFQ gate created for deal %s (%d supplier(s), event %s)",
                    deal_id, len(candidates), event.event_id)
    except Exception as exc:
        await _emit_exception(deal_id, "DEAL_CREATED→DISPATCH_RFQ", exc)


# ---------------------------------------------------------------------------
# QUOTE_RECEIVED → supplier selection when the Match Engine did not SOURCE
# ---------------------------------------------------------------------------

async def on_quote_received(event: DomainEvent) -> None:
    """QUOTE_RECEIVED while still MATCHING → CONFIRM_SUPPLIER_SELECTION gate.

    ``receive_quote`` already moves the deal to NEGOTIATING when the re-scored
    decision is SOURCE. When it is DISCARD (the reliability leg defaults to 0
    for any supplier without MCA/Udyam history, which alone caps the CMS below
    the SOURCE threshold) or unscored (no buyer price), the deal used to park
    in MATCHING forever. This proposes the quoting supplier to the operator
    instead; APPROVE records the match and moves the deal to NEGOTIATING.
    Verification hard-fails (GST inactive, IEC inactive) force L0 with a risk flag.
    """
    if not _enabled():
        return
    deal_id = event.deal_id
    payload = event.payload or {}
    from shared.orchestration import matchmaking
    if matchmaking.enabled():
        # Prospect matching: the quote is now an offer on the match board — score
        # every buyer × supplier pair and open the next gate (confirm match /
        # indicative offer) instead of picking this supplier on its own.
        if await _get_deal_in_status(deal_id, "MATCHING", "QUOTE_RECEIVED→MATCH") is not None:
            await _best_effort("QUOTE_RECEIVED→MATCH", deal_id, matchmaking.evaluate(deal_id))
        return
    if (payload.get("re_scored_decision") == "SOURCE"
            and payload.get("gst_checked") is True and payload.get("iec_checked") is True):
        return  # receive_quote transitioned the deal itself (registries answered)
    deal = await _get_deal_in_status(deal_id, "MATCHING", "QUOTE_RECEIVED→SELECT")
    if deal is None:
        return
    supplier_id = payload.get("supplier_id")
    if not supplier_id:
        return
    try:
        flags: list[str] = []
        if payload.get("gst_verified") is False:
            flags.append("gst_not_verified")
        if payload.get("iec_active") is False:
            flags.append("iec_inactive")
        unchecked = not (payload.get("gst_checked") is True and payload.get("iec_checked") is True)
        if unchecked:
            flags.append("registry_unchecked")
        if payload.get("re_scored_decision") is None:
            flags.append("unscored_quote")
        elif payload.get("re_scored_decision") == "SOURCE":
            flags.append("source_pending_registry_check")
        else:
            flags.append("match_engine_discard")
        price = payload.get("unit_price_usd")
        company = payload.get("company_name") or ""
        try:
            from services.sourcing.service import get_quote  # type: ignore[import]
            if payload.get("quote_id"):
                q = await get_quote(payload["quote_id"])
                company = company or q.company_name
        except Exception:  # noqa: BLE001
            pass
        from shared.orchestration import refusals as _refusals
        await _refusals.fresh()
        if _refusals.supplier_refusals(company):
            flags.append("supplier_import_refusal")
        hard = "gst_not_verified" in flags or "iec_inactive" in flags or "supplier_import_refusal" in flags
        # Auto-source rule: a supplier whose GSTIN and IEC were actually checked
        # and passed, quoting inside the margin corridor, needs no human to
        # start negotiating — the Match Engine's DISCARD came from the empty
        # reliability leg, not from a real risk signal.
        verified = (
            payload.get("gst_checked") is True and payload.get("gst_verified") is True
            and payload.get("iec_checked") is True and payload.get("iec_active") is True
        )
        in_corridor = _price_in_corridor(price, deal)
        auto_source = verified and in_corridor and not hard and _auto_source_enabled()
        if auto_source:
            flags.append("auto_sourced_verified_in_corridor")
        # An unanswered GSTN / DGFT registry is not a pass: a person confirms the supplier.
        level = "L0" if (hard or unchecked) else ("L2" if auto_source else None)
        await _create_gate(
            deal_id, "CONFIRM_SUPPLIER_SELECTION",
            summary=(
                f"Quote {price} USD/MT from {company or supplier_id} "
                + ("verified (GST + IEC) and inside the margin corridor — auto-sourced"
                   if auto_source else
                   f"was not auto-sourced ({', '.join(flags)}) — confirm supplier to start negotiating")
            ),
            financial_impact_usd=(round(float(price) * _deal_quantity(deal), 2) if price else None),
            callback_payload={
                "deal_id": deal_id,
                "supplier_id": supplier_id,
                "company_name": company,
                "fob_price_usd": price,
                "composite_score": payload.get("re_scored_cms"),
                "match_id": payload.get("re_scored_match_id"),
                "buyer_target_price_usd": getattr(deal, "buyer_target_price_usd", None),
                "reason": f"Quote {payload.get('quote_id')} confirmed by operator",
            },
            idempotency_key=f"auto-select-{deal_id}-{supplier_id}",
            autonomy_level=level,
            risk_flags=flags,
            deal=deal,
        )
        logger.info("Continuation: CONFIRM_SUPPLIER_SELECTION gate for deal %s / %s (%s)",
                    deal_id, supplier_id, ", ".join(flags))
    except Exception as exc:
        await _emit_exception(deal_id, "QUOTE_RECEIVED→CONFIRM_SUPPLIER_SELECTION", exc)


def _auto_source_enabled() -> bool:
    return os.getenv("SOURCING_AUTO_SOURCE_VERIFIED", "true").strip().lower() not in (
        "0", "false", "no", "off",
    )


def _price_in_corridor(price: Any, deal) -> bool:
    """Supplier ask leaves at least the deal's margin floor under the buyer target."""
    try:
        target = float(getattr(deal, "buyer_target_price_usd", None) or 0)
        floor = float(getattr(deal, "margin_floor_pct", None) or 8.0)
        return bool(price) and target > 0 and float(price) <= target * (1.0 - floor / 100.0)
    except (TypeError, ValueError):
        return False


# ---------------------------------------------------------------------------
# NEGOTIATION_STARTED → open the session
# ---------------------------------------------------------------------------

async def on_negotiation_started(event: DomainEvent) -> None:
    """NEGOTIATION_STARTED → open the negotiation session (round-0 draft).

    Fills the structural gap where a deal reaches NEGOTIATING (via a Sourcing
    SOURCE decision, a manual/UI status change, or a restart that lost the dev
    auto-flow task) but nothing ever calls ``start_negotiation`` — leaving the
    deal parked with no session behind it.

    Ownership boundary: the dev auto-flow (``AUTO_FLOW_ENABLED``) already starts
    the negotiation for OPPORTUNITY-SEEDED deals, and it does so with the real
    buyer/seller contact addresses. This handler therefore DEFERS to auto-flow
    for those deals and only drives deals auto-flow doesn't own (no
    opportunity_id, or auto-flow disabled). Without this deferral both paths race
    on the same NEGOTIATING transition and create two sessions ~1s apart — each
    drafting its own round-1 email to a different buyer address (real vs. the
    placeholder), producing two pending approvals for one deal.

    Idempotent: ``start_negotiation`` itself claims the deal atomically and
    reuses an existing non-terminal session, so a duplicate NEGOTIATION_STARTED
    (the topic can arrive from the status-transition emitter more than once) is a
    no-op. The round-0 email is gated per the autonomy policy (first outbound
    stays L0 while ``hitl_on_first_outbound`` is on) — this creates the draft +
    approval, it never sends anything itself.
    """
    if not _enabled():
        logger.info(
            "Continuation disabled — skipping negotiation start for deal %s", event.deal_id
        )
        return
    deal_id = event.deal_id
    deal = await _get_deal_in_status(deal_id, "NEGOTIATING", "NEGOTIATING→NEGOTIATE")
    if deal is None:
        return

    if _auto_flow_owns(deal):
        logger.info(
            "Continuation[NEGOTIATING]: deal %s is opportunity-seeded and auto-flow "
            "is enabled — deferring negotiation start to auto-flow", deal_id,
        )
        return

    # Skip if a negotiation session already exists in a non-terminal state
    # (the dev auto-flow, or a prior firing of this handler, already opened one).
    try:
        from agents.negotiation_agent.repository import get_repository as _neg_repo  # type: ignore[import]
        existing = await _neg_repo().get_session_by_deal(deal_id)
        if existing is not None and existing.status not in ("FAILED", "ESCALATED"):
            logger.info(
                "Continuation[NEGOTIATING]: deal %s already has session %s (%s) — skipped",
                deal_id, existing.negotiation_id, existing.status,
            )
            return
    except Exception as exc:
        logger.warning(
            "Continuation[NEGOTIATING]: could not check existing session for %s: %s",
            deal_id, exc,
        )

    # Never pitch a counter-price to a buyer who has not said they are
    # interested: while the outreach funnel is open the session waits; the
    # funnel re-fires this leg once a buyer replies with interest.
    from shared.orchestration import outreach
    if outreach.waiting_for_buyer(deal):
        logger.info(
            "Continuation[NEGOTIATING]: deal %s is waiting for an interested buyer "
            "(outreach funnel open) — negotiation not started yet", deal_id,
        )
        return

    seed = _negotiation_seed(deal)
    if seed is None:
        logger.warning(
            "Continuation[NEGOTIATING]: deal %s has no supplier/buyer price yet — "
            "leaving in NEGOTIATING for an operator to complete sourcing", deal_id,
        )
        return
    buyer_target, supplier_ask, market, supplier_id = seed

    try:
        from agents.negotiation_agent.schemas import (  # type: ignore[import]
            NegotiationPolicy,
            StartNegotiationRequest,
        )
        from agents.negotiation_agent.service import start_negotiation  # type: ignore[import]

        gap = abs(buyer_target - supplier_ask)
        policy = NegotiationPolicy(concession_step=max(round(gap * 0.08, 2), 1.0))
        session = await start_negotiation(StartNegotiationRequest(
            deal_id=deal_id,
            trade_match_id=(getattr(_winning_match(deal), "match_id", None) or f"MATCH-{deal_id}"),
            buyer_id=f"BUYER-{market or 'NA'}",
            seller_id=supplier_id,
            product_code=getattr(deal, "hs_code", "") or "",
            buyer_country_code=market,
            buyer_target_price=buyer_target,
            supplier_quote_price=supplier_ask,
            buyer_email=_party_email(deal, "buyer"),
            seller_email=_party_email(deal, "supplier"),
            quantity_mt=_deal_quantity(deal),
            policy=policy,
        ))
        logger.info(
            "Continuation: negotiation %s opened for deal %s (status=%s, buyer=%s ask=%s, event %s)",
            session.negotiation_id, deal_id, session.status,
            buyer_target, supplier_ask, event.event_id,
        )
    except Exception as exc:
        await _emit_exception(deal_id, "NEGOTIATING→NEGOTIATION_STARTED", exc)


# ---------------------------------------------------------------------------
# NEGOTIATION_FAILED → triage + re-match
# ---------------------------------------------------------------------------

async def on_negotiation_failed(event: DomainEvent) -> None:
    """NEGOTIATION_FAILED → deal.exception (resolver triage) + next-best supplier.

    Before this leg a failed negotiation parked the deal in NEGOTIATION_FAILED
    with nobody told. Now the Exception Resolver gets the failure, and when the
    Match Engine scored another SOURCE candidate, the operator is offered it
    through CONFIRM_SUPPLIER_SELECTION (APPROVE → MATCHING → NEGOTIATING with
    the new supplier; the old session is FAILED so a fresh one opens).
    """
    if not _enabled():
        return
    deal_id = event.deal_id
    deal = await _get_deal_in_status(deal_id, "NEGOTIATION_FAILED", "NEGOTIATION_FAILED→TRIAGE")
    if deal is None:
        return
    payload = event.payload or {}
    await _publish_exception(
        deal_id, "NEGOTIATION_FAILED",
        payload.get("reason") or "negotiation failed",
        {"category": "NEGOTIATION_FAILED", "winning_supplier_id": deal.winning_supplier_id},
    )
    try:
        failed_id = getattr(deal, "winning_supplier_id", None)
        alternates = [
            m for m in (getattr(deal, "match_results", None) or [])
            if m.supplier_id != failed_id and m.decision == "SOURCE"
        ]
        if not alternates:
            logger.info("Continuation[NEGOTIATION_FAILED]: deal %s has no alternate SOURCE "
                        "candidate — resolver/operator decides", deal_id)
            return
        nxt = max(alternates, key=lambda m: m.composite_score or 0)
        await _create_gate(
            deal_id, "CONFIRM_SUPPLIER_SELECTION",
            summary=(
                f"Negotiation with {failed_id} failed — re-match with next-best supplier "
                f"{nxt.company_name or nxt.supplier_id} (CMS {nxt.composite_score:.1f}, "
                f"FOB {nxt.fob_price_usd})?"
            ),
            financial_impact_usd=(
                round(float(nxt.fob_price_usd) * _deal_quantity(deal), 2) if nxt.fob_price_usd else None
            ),
            callback_payload={
                "deal_id": deal_id,
                "supplier_id": nxt.supplier_id,
                "company_name": nxt.company_name,
                "fob_price_usd": nxt.fob_price_usd,
                "composite_score": nxt.composite_score,
                "match_id": nxt.match_id,
                "reason": f"Re-match after failed negotiation with {failed_id}",
            },
            idempotency_key=f"auto-rematch-{deal_id}-{nxt.supplier_id}",
            deal=deal,
            risk_flags=["re_match_after_failed_negotiation"],
        )
        logger.info("Continuation: re-match gate for deal %s → %s", deal_id, nxt.supplier_id)
    except Exception as exc:
        await _emit_exception(deal_id, "NEGOTIATION_FAILED→REMATCH", exc)


# ---------------------------------------------------------------------------
# NEGOTIATION_AGREED → PI
# ---------------------------------------------------------------------------

async def on_negotiation_agreed(event: DomainEvent) -> None:
    """NEGOTIATION_AGREED → issue the Proforma Invoice automatically.

    The PI is the next commercial artifact after agreement; issuing it flips
    the deal to PI_SENT. Buyer acceptance of the PI remains a buyer action —
    this handler never auto-accepts.
    """
    if not _enabled():
        logger.info("Continuation disabled — skipping PI issuance for deal %s", event.deal_id)
        return
    deal_id = event.deal_id
    agreed_price = event.payload.get("agreed_price")
    if deal_id and not agreed_price and "negotiation_id" not in event.payload:
        # The Deals status emitter's echo of the same transition carries no
        # price; the Negotiation Agent's own event right behind it does.
        logger.debug("Continuation: status echo of NEGOTIATION_AGREED for %s — skipped", deal_id)
        return
    if not deal_id or not agreed_price or float(agreed_price) <= 0:
        logger.error(
            "Continuation: cannot issue PI for deal %s — missing/invalid agreed_price %r",
            deal_id, agreed_price,
        )
        return

    deal = await _get_deal_in_status(deal_id, "NEGOTIATION_AGREED", "AGREED→PI")
    if deal is None:
        return
    _, quantity_mt = await _negotiation_numbers(deal_id, deal)
    try:  # an agreed price is the strongest buyer-side evidence the price book gets
        from shared import pricebook
        from shared.orchestration import order_lines
        products = order_lines.lines_of(deal)
        for p in (order_lines.priced(products, "buyer", float(agreed_price)) if products else
                  [{"hs_code": deal.hs_code, "unit_price": float(agreed_price), "quantity_mt": quantity_mt}]):
            await pricebook.record(pricebook.PriceObservation(
                hs_code=p["hs_code"], side="buyer", kind="buyer_agreed", market=deal.market,
                price_usd_per_mt=p["unit_price"], quantity_mt=p["quantity_mt"], deal_id=deal_id,
                note="negotiation agreed price",
            ))
    except Exception as exc:  # noqa: BLE001
        logger.debug("Price book: agreed price not recorded for %s: %s", deal_id, exc)

    # Know who you are invoicing: a Proforma Invoice never goes to a buyer the
    # sanctions / registry screening has not cleared. Re-screen when the last
    # check is older than 30 days or never ran (best-effort — without an
    # APIFY_TOKEN the verdict stays "unchecked" and the PI proceeds, loudly).
    from shared.orchestration import enrichment
    verdict = enrichment.screening_verdict(deal, "buyer")
    if verdict == "unchecked" or not enrichment.screening_is_fresh(deal, "buyer"):
        result = await _best_effort(
            "AGREED→SCREEN_BUYER", deal_id,
            enrichment.enrich_deal_parties(deal_id, roles=("buyer",), contacts=False, screen=True),
        )
        if result:
            deal = result.get("deal") or deal
            verdict = enrichment.screening_verdict(deal, "buyer")
    if verdict == "block":
        await _publish_exception(
            deal_id, "NEGOTIATION_AGREED→PI_BLOCKED",
            "buyer failed sanctions / registry screening — Proforma Invoice withheld",
            {"category": "APPROVAL_REJECTED", "screening": "block",
             "action_required": "sanctions_block_review"},
        )
        logger.error("Continuation: PI for deal %s WITHHELD — buyer screening verdict is BLOCK", deal_id)
        return
    if verdict == "review":
        try:
            buyer = next((p for p in (getattr(deal, "parties", None) or [])
                          if (getattr(getattr(p, "role", ""), "value", getattr(p, "role", "")) or "").lower() == "buyer"), None)
            await _create_gate(
                deal_id, "CONFIRM_COUNTERPARTY_RISK",
                summary=(
                    f"Buyer {getattr(buyer, 'legal_name', '?')} screening = REVIEW "
                    f"({(getattr(buyer, 'sanctions_reason', None) or 'possible list / registry hit')[:160]}) "
                    f"— confirm before issuing PI at {agreed_price} × {quantity_mt} MT"
                ),
                financial_impact_usd=round(float(agreed_price) * quantity_mt, 2),
                callback_payload={
                    "deal_id": deal_id, "agreed_price": float(agreed_price),
                    "quantity_mt": quantity_mt, "market": getattr(deal, "market", None),
                    "buyer": getattr(buyer, "legal_name", None),
                    "screening_reason": getattr(buyer, "sanctions_reason", None),
                },
                idempotency_key=f"auto-risk-{deal_id}",
                deal=deal,
                risk_flags=["buyer_sanctions_review"],
            )
            logger.info("Continuation: CONFIRM_COUNTERPARTY_RISK gate for deal %s (review)", deal_id)
        except Exception as exc:
            await _emit_exception(deal_id, "NEGOTIATION_AGREED→RISK_GATE", exc)
        return
    if verdict == "unchecked":
        logger.warning(
            "Continuation: buyer of deal %s is UNSCREENED (no APIFY_TOKEN / actor unavailable) — "
            "the trade-compliance check decides (COMPLIANCE_UNCHECKED_SCREENING)", deal_id,
        )

    try:
        pi = await pi_after_compliance(
            deal_id, agreed_price=float(agreed_price), quantity_mt=quantity_mt,
            market=getattr(deal, "market", None), deal=deal,
        )
        if pi is not None:
            logger.info(
                "Continuation: PI %s issued for deal %s at %s × %s MT (event %s)",
                pi.pi_id, deal_id, agreed_price, quantity_mt, event.event_id,
            )
    except Exception as exc:
        await _emit_exception(deal_id, "NEGOTIATION_AGREED→PI_SENT", exc)


async def pi_after_compliance(
    deal_id: str, *, agreed_price: float, quantity_mt: float | None, market: str | None, deal=None,
):
    """Run the trade-compliance check, then issue the PI — or stop (block →
    deal.exception) or ask (review → CONFIRM_TRADE_COMPLIANCE, L0). Returns the
    PI, or None when it was withheld. Shared by the AGREED leg and the
    counterparty-risk / compliance approve callbacks."""
    from shared.orchestration import compliance
    if compliance.enabled():
        if deal is None:
            from services.deals.service import get_deal  # type: ignore[import]
            deal = await get_deal(deal_id)
        supplier_ask, qty = await _negotiation_numbers(deal_id, deal)
        quantity_mt = quantity_mt or qty
        check = await compliance.check_trade(
            deal, stage="pre_pi", buyer_price=float(agreed_price), supplier_price=supplier_ask,
        )
        if check.status == "block":
            await _publish_exception(
                deal_id, "NEGOTIATION_AGREED→COMPLIANCE_BLOCK",
                f"trade compliance BLOCK — Proforma Invoice withheld: {check.summary()}",
                {"category": "APPROVAL_REJECTED", "compliance": "block",
                 "findings": [f.model_dump() for f in check.blocks],
                 "action_required": "compliance_block_review"},
            )
            logger.error("Continuation: PI for deal %s WITHHELD — %s", deal_id, check.summary())
            return None
        if check.status == "review":
            codes = sorted(f.code for f in check.reviews)
            await _create_gate(
                deal_id, "CONFIRM_TRADE_COMPLIANCE",
                summary=(f"Trade compliance REVIEW before the PI ({agreed_price} × {quantity_mt} MT): "
                         f"{check.summary()}")[:900],
                financial_impact_usd=round(float(agreed_price) * float(quantity_mt or 0), 2),
                callback_payload={
                    "deal_id": deal_id, "agreed_price": float(agreed_price),
                    "quantity_mt": quantity_mt, "market": market,
                    "hs_code": getattr(deal, "hs_code", None),
                    "codes": codes,
                    "findings": [f.model_dump() for f in check.reviews],
                },
                idempotency_key=f"auto-compliance-{deal_id}-{'-'.join(codes)}"[:200],
                autonomy_level="L0",
                risk_flags=[f"compliance:{c}" for c in codes]
                + (["money_approver_required"] if any((f.data or {}).get("money_approver_required")
                                                      for f in check.reviews) else []),
                deal=deal,
            )
            logger.info("Continuation: CONFIRM_TRADE_COMPLIANCE gate for deal %s (%s)", deal_id, codes)
            return None
    return await issue_pi_for_deal(deal_id, agreed_price=agreed_price, quantity_mt=quantity_mt, market=market)


PORT_TO_BE_CONFIRMED = "Port to be confirmed by buyer"


async def _buyer_destination_port(deal_id: str) -> str | None:
    """The port the buyer itself named: its latest e-mail that says so, else
    the requirement read from its outreach reply. None when it never said."""
    from agents.negotiation_agent.email_history import EmailDirection, get_email_repository
    from agents.negotiation_agent.guards import _new_reply_text
    from shared.orchestration.extraction import parse_destination_port

    try:
        emails = await get_email_repository().list_by_deal(deal_id)
        for mail in sorted(emails, key=lambda m: m.created_at, reverse=True):
            if mail.direction == EmailDirection.INBOUND and mail.party == "buyer":
                port = parse_destination_port(_new_reply_text(mail.body))
                if port:
                    return port
        from services.deals.service import get_deal  # type: ignore[import]
        deal = await get_deal(deal_id)
        for cand in getattr(deal, "buyer_candidates", None) or []:
            port = getattr(getattr(cand, "requirement", None), "destination_port", None)
            if port and str(getattr(cand, "status", "")) == "selected":
                return port
    except Exception as exc:  # noqa: BLE001 — the PI still goes out, saying the port is open
        logger.warning("Continuation: could not read the buyer's port for deal %s: %s", deal_id, exc)
    return None


async def _pi_destination_port(deal_id: str) -> str | None:
    """The destination printed on the deal's PI, when the buyer has named one."""
    try:
        from services.dealmaker.repository import get_repository as _dm_repo  # type: ignore[import]
        pi = await _dm_repo().get_pi_by_deal(deal_id)
    except Exception as exc:  # noqa: BLE001
        logger.warning("Continuation: could not read the PI of deal %s: %s", deal_id, exc)
        return None
    if pi is None or pi.port_of_destination.startswith(PORT_TO_BE_CONFIRMED):
        return None
    return pi.port_of_destination


async def issue_pi_for_deal(
    deal_id: str, *, agreed_price: float, quantity_mt: float | None, market: str | None,
):
    """Issue the Proforma Invoice (idempotent per deal). Shared by the AGREED leg
    and the CONFIRM_COUNTERPARTY_RISK approve callback."""
    from services.dealmaker.schemas import IssuePiRequest  # type: ignore[import]
    from services.dealmaker.service import issue_pi  # type: ignore[import]

    if not quantity_mt:
        _, quantity_mt = await _negotiation_numbers(deal_id)
    # The supplier commits before PortLess commits to the buyer: the PI waits
    # for the supplier's confirmation of a firm order request (or a standby
    # supplier's) — shared/orchestration/supplier_commitment.py.
    from shared.orchestration import supplier_commitment
    if not await supplier_commitment.ready_for_pi(
        deal_id, agreed_price=float(agreed_price), quantity_mt=quantity_mt, market=market,
    ):
        logger.info("Continuation: PI for deal %s waits for the supplier's order confirmation", deal_id)
        return None
    # Exposure limits (DEF-14): a PI above a limit waits for a person to accept the risk.
    from shared.orchestration import exposure
    try:
        from services.deals.service import get_deal  # type: ignore[import]
        _deal = await get_deal(deal_id)
        over = await exposure.check(_deal, float(agreed_price) * float(quantity_mt or 0))
    except Exception as exc:  # noqa: BLE001
        logger.warning("Continuation: exposure check for %s failed: %s", deal_id, exc)
        over = []
    if over:
        await _publish_exception(
            deal_id, f"EXPOSURE:{over[0]['limit']}",
            "Proforma Invoice withheld — exposure limit: " + "; ".join(
                f"{b['limit']} would be {b['would_be_usd']:,.0f} USD (limit {b['cap_usd']:,.0f})" for b in over),
            {"category": "MARGIN_BREACH", "breaches": over, "action_required": "accept_the_exposure_or_reduce_the_lot"},
        )
        logger.warning("Continuation: PI for deal %s withheld by exposure limits %s", deal_id, [b["limit"] for b in over])
        return None
    port = await _buyer_destination_port(deal_id)
    place = port or PORT_TO_BE_CONFIRMED
    # The escrow the buyer chose (their e-mail / an operator), else the default —
    # printed on the PI, and the provider the escrow opens with on acceptance.
    escrow_provider = None
    try:
        from services.escrow_guard.service import resolve_provider  # type: ignore[import]
        escrow_provider, _ = await resolve_provider(deal_id)
    except Exception as exc:  # noqa: BLE001
        logger.warning("Continuation: escrow provider for the PI of %s not resolved: %s", deal_id, exc)
    return await issue_pi(IssuePiRequest(
        deal_id=deal_id,
        agreed_price=float(agreed_price),
        quantity_mt=float(quantity_mt),
        port_of_destination=f"{place}, {market}" if market else place,
        payment_terms=payment_terms_for(),
        escrow_provider=escrow_provider,
        idempotency_key=f"auto-pi-{deal_id}",
    ))


# ---------------------------------------------------------------------------
# PI_SENT → email the PI to the buyer
# ---------------------------------------------------------------------------

async def on_pi_sent(event: DomainEvent) -> None:
    """PI_SENT → send the Proforma Invoice to the buyer (SEND_DEAL_NOTIFICATION).

    The buyer cannot accept a PI nobody sent them. Fires from both the
    DealMaker emit (carries pi_id) and the Deals status emitter; the
    notification is keyed per deal so the second firing is a no-op.
    """
    if not _enabled():
        return
    deal_id = event.deal_id
    deal = await _get_deal_in_status(deal_id, "PI_SENT", "PI_SENT→NOTIFY_BUYER")
    if deal is None:
        return
    try:
        from services.dealmaker.repository import get_repository as _dm_repo  # type: ignore[import]
        pi = None
        if (event.payload or {}).get("pi_id"):
            pi = await _dm_repo().get_pi(event.payload["pi_id"])
        if pi is None:
            pi = await _dm_repo().get_pi_by_deal(deal_id)
        if pi is None:
            raise RuntimeError(f"no PI found for deal {deal_id}")
        from shared.orchestration import notifications
        email_id = await notifications.notify_pi_issued(deal, pi)
        logger.info("Continuation: PI %s notification for deal %s → %s", pi.pi_id, deal_id, email_id)
    except Exception as exc:
        await _emit_exception(deal_id, "PI_SENT→NOTIFY_BUYER", exc)


# ---------------------------------------------------------------------------
# PI_ACCEPTED → escrow (+ funding instructions)
# ---------------------------------------------------------------------------

async def on_pi_accepted(event: DomainEvent) -> None:
    """PI_ACCEPTED → open the neutral escrow (deal → ESCROW_PENDING).

    Funding the escrow remains the buyer's action; this only opens it so the
    buyer has something to pay into — and then emails them the funding
    instructions (amount, provider, checkout link, tranche schedule).
    Amount comes from the accepted PI itself.
    """
    if not _enabled():
        return
    deal_id = event.deal_id
    deal = await _get_deal_in_status(deal_id, "PI_ACCEPTED", "PI_ACCEPTED→ESCROW")
    if deal is None:
        return
    await _best_effort("PI_ACCEPTED→SALES_CONTRACT", deal_id, _issue_document(deal_id, "SALES_CONTRACT"))

    try:
        from services.dealmaker.repository import get_repository as _dm_repo  # type: ignore[import]
        pi = None
        pi_id = event.payload.get("pi_id")
        if pi_id:
            pi = await _dm_repo().get_pi(pi_id)
        if pi is None:
            pi = await _dm_repo().get_pi_by_deal(deal_id)
        if pi is None:
            raise RuntimeError(f"no PI found for deal {deal_id} — cannot size the escrow")

        # Buyer-opted QC provider drives the escrow's QC-proof tranche context.
        qc_provider = None
        try:
            from agents.negotiation_agent.repository import get_repository as _neg_repo  # type: ignore[import]
            session = await _neg_repo().get_session_by_deal(deal_id)
            qc_provider = getattr(session, "qc_provider", None) if session else None
        except Exception:
            pass

        from services.escrow_guard.schemas import CreateEscrowRequest  # type: ignore[import]
        from services.escrow_guard.service import create_escrow  # type: ignore[import]
        escrow = await create_escrow(CreateEscrowRequest(
            deal_id=deal_id,
            amount=round(float(pi.total_value), 2),
            qc_provider=qc_provider,
            idempotency_key=f"auto-escrow-{deal_id}",
        ))
        logger.info(
            "Continuation: escrow %s opened for deal %s (amount=%s, event %s)",
            escrow.escrow_id, deal_id, pi.total_value, event.event_id,
        )
    except Exception as exc:
        await _emit_exception(deal_id, "PI_ACCEPTED→ESCROW_PENDING", exc)
        return

    from shared.orchestration import notifications
    await _best_effort(
        "PI_ACCEPTED→ORDER_CONFIRMED", deal_id,
        notifications.notify_order_confirmed(deal, pi, escrow),
    )
    await _best_effort(
        "ESCROW_PENDING→NOTIFY_BUYER", deal_id,
        notifications.notify_escrow_opened(deal, escrow, getattr(pi, "pi_id", None)),
    )


# ---------------------------------------------------------------------------
# Escrow tranche release gates (money-moving; policy + ceiling)
# ---------------------------------------------------------------------------

async def _tranche_gate(
    deal, trigger: str, proof_refs: list[str], stage: str, key_suffix: str = "",
) -> None:
    """Create a RELEASE_ESCROW_TRANCHE gate for the PENDING tranche with *trigger*.

    No-op (logged) when the deal has no funded escrow or no such pending
    tranche — the legacy Stripe-hold path has no tranches at all. ``key_suffix``
    lets the tranche-released leg re-gate a tranche whose earlier gate ran
    before its predecessor was released (sequential release rule).
    """
    deal_id = deal.deal_id
    try:
        from services.escrow_guard.repository import get_repository as _eg_repo  # type: ignore[import]
        hold = await _eg_repo().get_hold_by_deal(deal_id)
    except Exception as exc:  # noqa: BLE001
        logger.warning("Continuation[%s]: escrow lookup failed for %s: %s", stage, deal_id, exc)
        return
    if hold is None or hold.status not in ("FUNDED", "RELEASED"):
        logger.info("Continuation[%s]: deal %s has no funded escrow — tranche %s not gated",
                    stage, deal_id, trigger)
        return
    tranche = next(
        (t for t in (hold.tranches or []) if t.trigger == trigger and t.status == "PENDING"), None,
    )
    if tranche is None:
        logger.info("Continuation[%s]: no pending %s tranche on escrow %s — skipped",
                    stage, trigger, hold.escrow_id)
        return
    amount = tranche.amount if tranche.amount is not None else round(hold.amount * tranche.pct, 2)
    # Preconditions for an unattended release below the value threshold: the
    # proof refs are there and the escrow ledger reconciles.
    conditions_ok = bool([p for p in proof_refs if p])
    if conditions_ok:
        try:
            from services.escrow_guard.service import _ledger_issues  # type: ignore[import]
            conditions_ok = not _ledger_issues(hold)[1]
        except Exception:  # noqa: BLE001
            conditions_ok = False
    await _create_gate(
        deal_id, "RELEASE_ESCROW_TRANCHE",
        summary=(
            f"{trigger} reached — release tranche {tranche.tranche_id} "
            f"({int(round(tranche.pct * 100))}% = {amount:.2f} {hold.currency}) from escrow {hold.escrow_id}"
        ),
        financial_impact_usd=float(amount),
        callback_payload={
            "deal_id": deal_id,
            "escrow_id": hold.escrow_id,
            "tranche_id": tranche.tranche_id,
            "trigger": trigger,
            "proof_refs": [p for p in proof_refs if p],
            "idempotency_key": f"auto-tranche-{deal_id}-{tranche.tranche_id}",
        },
        idempotency_key=f"auto-tranche-gate-{deal_id}-{tranche.tranche_id}{key_suffix}",
        deal=deal,
        conditions_ok=conditions_ok,
        risk_flags=["money_movement"],
    )
    logger.info("Continuation[%s]: RELEASE_ESCROW_TRANCHE gate for %s/%s (%.2f)",
                stage, deal_id, tranche.tranche_id, amount)


# ---------------------------------------------------------------------------
# ESCROW_FUNDED → PO gate
# ---------------------------------------------------------------------------

async def _payer_facts(deal_id: str, payload: dict[str, Any]) -> dict[str, Any]:
    """Who paid, whichever ESCROW_FUNDED copy arrives first: the Deals status
    emitter's echo carries no payer, so fall back to the provider's webhook
    stored on the hold before the deal moved."""
    if payload.get("payer_name"):
        return payload
    try:
        from services.escrow_guard.repository import get_repository as _eg_repo  # type: ignore[import]
        hold = await _eg_repo().get_hold_by_deal(deal_id)
        funded = (hold.provider_payload or {}).get("funded_event") or {} if hold else {}
    except Exception as exc:  # noqa: BLE001
        logger.warning("Continuation: funded webhook lookup failed for %s: %s", deal_id, exc)
        return payload
    return {**payload, "payer_name": funded.get("payer_name"), "payer_country": funded.get("payer_country")}


async def _overpaid(deal_id: str, payload: dict) -> float:
    """What the buyer paid above the invoice. The status event of the deal carries no amounts and often
    arrives before the escrow's own, so the escrow record is asked too."""
    if payload.get("funded_amount") is not None and payload.get("amount") is not None:
        return float(payload["funded_amount"]) - float(payload["amount"])
    try:
        from services.escrow_guard.repository import get_repository as _eg_repo  # type: ignore[import]
        hold = await _eg_repo().get_hold_by_deal(deal_id)
        return float(getattr(hold, "overpaid", None) or 0.0)
    except Exception as exc:  # noqa: BLE001
        logger.debug("Continuation: escrow of %s not read for an overpayment: %s", deal_id, exc)
        return 0.0


async def on_escrow_funded(event: DomainEvent) -> None:
    """ESCROW_FUNDED → create the ISSUE_PO HITL gate (operator approves → PO)."""
    if not _enabled():
        return
    deal_id = event.deal_id
    deal = await _get_deal_in_status(deal_id, "ESCROW_FUNDED", "ESCROW_FUNDED→PO_GATE")
    if deal is None:
        return
    from shared.orchestration import notifications
    await _best_effort("ESCROW_FUNDED→NOTIFY_BUYER", deal_id,
                       notifications.notify_escrow_funded(deal, event.payload or {}))
    from shared.orchestration import compliance
    if compliance.enabled():
        # Third-party payments are the classic laundering route: the money
        # must come from the buyer (a finding holds the PO gate at L0).
        await _best_effort("ESCROW_FUNDED→PAYER", deal_id,
                           compliance.check_payer(deal, await _payer_facts(deal_id, event.payload or {})))
        # A ban can land between the PI and the shipment: the trade check runs again before the
        # PO; its holds put the PO gate at L0 (HS policy re-confirmation, registrations, tier).
        await _best_effort("ESCROW_FUNDED→TRADE_RECHECK", deal_id, compliance.check_trade(deal, stage="before_po"))
    try:
        supplier_ask, quantity_mt = await _negotiation_numbers(deal_id, deal)
        if not supplier_ask:
            raise RuntimeError(
                f"no supplier price available for deal {deal_id} — PO gate needs one"
            )
        from shared.orchestration import supplier_commitment, supplier_legs
        legs_note = ""
        if supplier_legs.is_multi(deal):
            legs = supplier_legs.active_legs(deal)
            legs_note = " — one PO per supplier leg: " + "; ".join(
                f"{x.company_name or x.supplier_id} {x.quantity_mt:g} MT at {x.price_usd_per_mt:,.2f}" for x in legs)
        from datetime import date, timedelta
        overpaid = await _overpaid(deal_id, event.payload or {})
        await _create_gate(
            deal_id, "ISSUE_PO",
            summary=f"Escrow funded — issue PO for deal {deal_id} at ${supplier_ask}/unit" + legs_note
                    + (f" (buyer overpaid {overpaid:,.2f} — return the excess)" if overpaid > 0.01 else ""),
            risk_flags=["escrow_overpaid"] if overpaid > 0.01 else None,
            financial_impact_usd=round(supplier_ask * quantity_mt, 2),
            callback_payload={
                "deal_id": deal_id, "agreed_price": supplier_ask,
                "quantity_mt": quantity_mt, "incoterm": "FOB",
                "port_of_loading": await _supplier_port(deal_id),
                "delivery_deadline": (date.today() + timedelta(days=21)).isoformat(),
                "payment_terms": payment_terms_for(),
            },
            idempotency_key=f"auto-po-gate-{deal_id}{await supplier_commitment.round_key(deal_id)}",
            deal=deal,
        )
        logger.info("Continuation: ISSUE_PO gate created for deal %s (event %s)",
                    deal_id, event.event_id)
    except Exception as exc:
        await _emit_exception(deal_id, "ESCROW_FUNDED→ISSUE_PO_GATE", exc)


# ---------------------------------------------------------------------------
# PO_ISSUED → QC booking (+ PO to supplier, tranche T1)
# ---------------------------------------------------------------------------

async def book_qc_for_deal(deal_id: str, deal=None):
    """Book the QC inspection with the buyer-opted provider (idempotent per deal)."""
    if deal is None:
        deal = await _get_deal_in_status(deal_id, "PO_ISSUED", "PO_ACK→QC")
        if deal is None:
            return None
    _, quantity_mt = await _negotiation_numbers(deal_id, deal)
    from services.shield_link.schemas import QcBookingRequest  # type: ignore[import]
    from services.shield_link.service import book_qc  # type: ignore[import]
    from shared.orchestration import inspection_plan, supplier_commitment
    commitment = await supplier_commitment.get(deal_id)
    ready = commitment.qc_ready_date if commitment else None
    again = await supplier_commitment.round_key(deal_id)
    plan = await inspection_plan.plan_for(deal_id)
    if "DUPRO" in plan:
        if inspection_plan.dupro_date(ready) is not None:
            await _best_effort("PO_ACK→DUPRO", deal_id, book_qc(QcBookingRequest(
                deal_id=deal_id, quantity_mt=quantity_mt, hs_code=getattr(deal, "hs_code", None),
                goods_ready_date=ready, inspection_type="DUPRO", idempotency_key=f"auto-qc-dupro-{deal_id}{again}",
            )))
        else:
            logger.info("Continuation: deal %s — production ends too soon for a DUPRO (ready %s); PSI only",
                        deal_id, ready)
    tpo = await book_qc(QcBookingRequest(
        deal_id=deal_id,
        quantity_mt=quantity_mt,
        hs_code=getattr(deal, "hs_code", None),
        goods_ready_date=commitment.qc_ready_date if commitment else None,
        idempotency_key=f"auto-qc-{deal_id}{again}",
    ))
    logger.info("Continuation: QC booked %s (provider=%s) for deal %s", tpo.tpo_id, tpo.provider, deal_id)
    return tpo


async def on_po_issued(event: DomainEvent) -> None:
    """PO_ISSUED → email the PO to the supplier, gate the PO_ISSUED escrow
    tranche, and book the QC inspection — at once, or (``PO_ACK_REQUIRED``)
    when the supplier acknowledges the PO, so an inspector is never sent to a
    factory that has not accepted the order."""
    if not _enabled():
        return
    deal_id = event.deal_id
    deal = await _get_deal_in_status(deal_id, "PO_ISSUED", "PO_ISSUED→QC")
    if deal is None:
        return
    from shared.orchestration import qc_schedule, supplier_commitment, supplier_legs
    if supplier_legs.is_multi(deal):
        # todo 13.4: one PO per leg — each supplier hears about its own PO only; each leg's
        # inspection is booked once that leg acknowledged (or at once without PO_ACK_REQUIRED).
        await _best_effort("PO_ISSUED→NOTIFY_LEGS", deal_id, supplier_legs.notify_pos(deal_id))
        await _best_effort("PO_ISSUED→QC_LEGS", deal_id, supplier_legs.book_qc_when_ready(deal_id))
        await _best_effort("PO_ISSUED→TRANCHE_T1", deal_id,
                           _tranche_gate(deal, "PO_ISSUED", [(event.payload or {}).get("po_id") or ""], "PO_ISSUED→TRANCHE_T1"))
        return
    if supplier_commitment.po_ack_required():
        _, quantity_mt = await _negotiation_numbers(deal_id, deal)
        await _best_effort("PO_ISSUED→AWAIT_ACK", deal_id, supplier_commitment.await_po_ack(deal_id, quantity_mt))
        logger.info("Continuation: deal %s — inspection is booked once the supplier acknowledges the PO", deal_id)
    elif qc_schedule.readiness_required():
        _, quantity_mt = await _negotiation_numbers(deal_id, deal)
        await _best_effort("PO_ISSUED→AWAIT_READY_DATE", deal_id,
                           supplier_commitment.request_qc_readiness(deal_id, quantity_mt))
        logger.info("Continuation: deal %s — inspection is booked for the supplier's goods-ready date", deal_id)
    else:
        try:
            await book_qc_for_deal(deal_id, deal)
        except Exception as exc:
            await _emit_exception(deal_id, "PO_ISSUED→QC_BOOKED", exc)

    po_id = (event.payload or {}).get("po_id")

    async def _notify_po() -> None:
        from services.dealmaker.repository import get_repository as _dm_repo  # type: ignore[import]
        po = (await _dm_repo().get_po(po_id)) if po_id else None
        if po is None:
            po = await _dm_repo().get_po_by_deal(deal_id)
        if po is None:
            logger.info("Continuation[PO_ISSUED]: no PO record for %s — supplier not notified", deal_id)
            return
        from shared.orchestration import notifications
        await notifications.notify_po_issued(deal, po)

    await _best_effort("PO_ISSUED→NOTIFY_SUPPLIER", deal_id, _notify_po())
    await _best_effort(
        "PO_ISSUED→TRANCHE_T1", deal_id,
        _tranche_gate(deal, "PO_ISSUED", [po_id or ""], "PO_ISSUED→TRANCHE_T1"),
    )


# ---------------------------------------------------------------------------
# QC_BOOKED → tell the supplier
# ---------------------------------------------------------------------------

async def on_qc_booked(event: DomainEvent) -> None:
    """QC_BOOKED → the inspection order for the agency, and the booking e-mailed to the supplier."""
    if not _enabled():
        return
    deal_id = event.deal_id
    if not deal_id:
        return
    from shared.orchestration import supplier_commitment
    await _best_effort("QC_BOOKED→INSPECTION_ORDER", deal_id, _issue_document(
        deal_id, "INSPECTION_ORDER", suffix=(await supplier_commitment.round_key(deal_id)).lstrip("-")))
    from services.shield_link import space  # type: ignore[import]
    await _best_effort("QC_BOOKED→SHIP_SPACE", deal_id, space.ask(deal_id))
    try:
        from services.deals.service import get_deal  # type: ignore[import]
        deal = await get_deal(deal_id)
        po_id = None
        try:
            from services.dealmaker.repository import get_repository as _dm_repo  # type: ignore[import]
            po = await _dm_repo().get_po_by_deal(deal_id)
            po_id = po.po_id if po else None
        except Exception:  # noqa: BLE001
            pass
        from shared.orchestration import notifications
        await notifications.notify_qc_booked(deal, event.payload or {}, po_id)
    except Exception as exc:  # noqa: BLE001 — a missed notice must not raise an exception
        logger.error("Continuation[QC_BOOKED→NOTIFY_SUPPLIER]: failed for %s: %s", deal_id, exc)


# ---------------------------------------------------------------------------
# QC_PASSED → documents + tranche T2 + freight gate
# ---------------------------------------------------------------------------

_SHIPPING_DOCS = ("CI", "PL", "CoO", "SDF", "SHIPPING_BILL")
_document_pack_locks: dict[str, asyncio.Lock] = {}


async def _generate_documents(deal_id: str) -> list[str]:
    """Render the export document pack (idempotent per deal × type)."""
    from services.docugen.schemas import GenerateDocumentRequest  # type: ignore[import]
    from services.docugen.service import generate_document  # type: ignore[import]
    from shared.domain.enums import DocumentType

    doc_ids: list[str] = []
    # The status echo and the provider's event both arrive here: one at a time,
    # or both miss the idempotency check and render the pack twice.
    async with _document_pack_locks.setdefault(deal_id, asyncio.Lock()):
        for dt in (
            DocumentType.COMMERCIAL_INVOICE, DocumentType.PACKING_LIST,
            DocumentType.CERTIFICATE_OF_ORIGIN, DocumentType.SDF, DocumentType.SHIPPING_BILL,
        ):
            try:
                doc = await generate_document(GenerateDocumentRequest(
                    deal_id=deal_id, doc_type=dt,
                    idempotency_key=f"auto-doc-{deal_id}-{dt.value}",
                ))
                doc_ids.append(doc.doc_id)
            except Exception as exc:  # noqa: BLE001
                logger.warning("Continuation[DOCS]: %s for deal %s failed: %s", dt.value, deal_id, exc)
    if doc_ids:
        logger.info("Continuation[DOCS]: %d document(s) ready for deal %s", len(doc_ids), deal_id)
    return doc_ids


async def _cha_pack(deal_id: str) -> None:
    """The customs broker's pack (cha.py) once a CHA is on the list for the port; else nothing."""
    if os.getenv("CHA_HANDOFF_ENABLED", "true").strip().lower() in ("0", "false", "no", "off"):
        return
    from shared.orchestration import cha
    try:
        await cha.send_pack(deal_id, by="system:qc_passed")
    except LookupError as exc:
        logger.info("Continuation: no CHA pack for %s (%s)", deal_id, exc)


async def _qc_facts(deal_id: str, payload: dict[str, Any], result: str) -> dict[str, Any]:
    """The inspection behind the event. The deal's new status is announced first and names no report:
    acted on as it is, the buyer got two e-mails, the first without report and seals."""
    if payload.get("ext_ref"):
        return payload
    try:
        from services.shield_link.repository import get_repository as _sl_repo  # type: ignore[import]
        orders = [o for o in await _sl_repo().list_by_deal(deal_id)
                  if o.order_type == "QC" and o.qc_result == result and (o.inspection_type or "PSI") == "PSI" and not o.leg_id]
    except Exception as exc:  # noqa: BLE001
        logger.warning("Continuation: QC order lookup failed for %s: %s", deal_id, exc)
        return payload
    if not orders:
        return payload
    o = max(orders, key=lambda x: x.updated_at)
    kept = o.provider_payload or {}
    loading = dict(kept.get("result_loading") or {})
    return {**payload, "tpo_id": o.tpo_id, "ext_ref": o.ext_ref or o.tpo_id, "provider": o.provider, "crf_hash": o.crf_hash,
            "report_url": o.qc_report_url, "provider_order_number": o.provider_order_number, "defects": o.qc_defects,
            "notes": kept.get("result_notes"), **loading}


async def on_qc_passed(event: DomainEvent) -> None:
    """QC_PASSED → generate the document pack, gate tranche T2, create the
    BOOK_FREIGHT HITL gate."""
    if not _enabled():
        return
    deal_id = event.deal_id
    deal = await _get_deal_in_status(deal_id, "QC_PASSED", "QC_PASSED→FREIGHT_GATE")
    if deal is None:
        return
    payload = await _qc_facts(deal_id, event.payload or {}, "PASS")
    from shared.orchestration import notifications
    taken = await _taken_as_inspected(deal_id)
    if taken:
        payload = {**payload, "ext_ref": taken}
    else:
        await _best_effort("QC_PASSED→NOTIFY_BUYER", deal_id, notifications.notify_qc_result(deal, payload, passed=True))
    await _best_effort("QC_PASSED→DOCS", deal_id, _generate_documents(deal_id))
    await _best_effort("QC_PASSED→CHA_PACK", deal_id, _cha_pack(deal_id))
    from shared.orchestration import compliance
    if compliance.loading_check_required():
        if payload.get("seal_numbers"):
            # The inspector supervised the stuffing as part of the QC visit.
            await _best_effort("QC_PASSED→LOADING", deal_id, compliance.record_loading(
                deal_id, compliance.LoadingRecord(
                    container_numbers=payload.get("container_numbers") or [],
                    seal_numbers=payload.get("seal_numbers") or [],
                    loaded_quantity_mt=payload.get("loaded_quantity_mt"),
                    hs_code=payload.get("loaded_hs_code"),
                    goods_description=payload.get("goods_description"),
                    inspector_ref=payload.get("ext_ref"),
                    photos=payload.get("photos") or [],
                    container_surveys=payload.get("container_surveys") or [],
                    source="qc_webhook",
                )))
        elif taken and (await compliance.get_record(deal_id)).loading is None:
            await _publish_exception(
                deal_id, "FAILED_GOODS:loading", "The buyer takes the goods as inspected, but nobody is booked to watch them being "
                "loaded. Ask the inspector to supervise the loading, then enter container and seal on the deal page",
                {"category": "CONNECTOR_ERROR", "action_required": "book_the_loading_supervision_and_record_container_and_seal"})
        await _after_loading_check(deal, stage="QC_PASSED")
        return
    await _qc_tranche_and_freight(deal, payload)


async def _taken_as_inspected(deal_id: str) -> str | None:
    from services.escrow_guard import failed_goods  # type: ignore[import]
    try:
        return await failed_goods.taken_as_inspected(deal_id)
    except Exception as exc:  # noqa: BLE001
        logger.warning("Continuation: the buyer's choice of %s not read: %s", deal_id, exc)
        return None


async def _qc_proof(deal_id: str) -> dict[str, Any]:
    """The completed QC order's proof (report hash / url / ref) for the T2 tranche."""
    try:
        from services.shield_link.repository import get_repository as _sl_repo  # type: ignore[import]
        orders = [o for o in await _sl_repo().list_by_deal(deal_id)
                  if o.order_type == "QC" and o.qc_result == "PASS" and not o.superseded]
        if orders:
            o = max(orders, key=lambda x: x.updated_at)
            return {"crf_hash": o.crf_hash, "report_url": o.qc_report_url, "ext_ref": o.ext_ref}
    except Exception as exc:  # noqa: BLE001
        logger.warning("Continuation: QC proof lookup failed for %s: %s", deal_id, exc)
    taken = await _taken_as_inspected(deal_id)
    return {"ext_ref": taken} if taken else {}


async def _after_loading_check(deal, *, stage: str) -> None:
    """Shipment compliance: container + seal on record and consistent with the
    paperwork → QC tranche + freight gates (review findings hold them at L0);
    nothing on record yet → wait; mismatch → deal.exception."""
    from shared.orchestration import compliance
    deal_id = deal.deal_id
    check = await compliance.check_shipment(deal)
    if check.status == "block":
        if [f for f in check.blocks if f.code != "loading_not_verified"]:
            await _publish_exception(
                deal_id, f"{stage}→SHIPMENT_COMPLIANCE",
                f"container does not match the deal — {check.summary()}",
                {"category": "QC_FAILED", "compliance": "block",
                 "findings": [f.model_dump() for f in check.blocks],
                 "action_required": "stop_shipment_and_reinspect"},
            )
        else:
            logger.info(
                "Continuation[%s]: deal %s waits for the supervised loading (container + seal) "
                "— POST /shield-link/deals/%s/loading or the inspector's webhook", stage, deal_id, deal_id,
            )
        return
    rec = await compliance.get_record(deal_id)
    from services.escrow_guard import money_back  # type: ignore[import]
    await _best_effort(f"{stage}→LESS_LOADED", deal_id,
                       money_back.check_loading(deal, getattr(rec.loading, "loaded_quantity_mt", None)))
    await _qc_tranche_and_freight(deal, await _qc_proof(deal_id), loading=rec.loading)


async def freight_offer(deal) -> dict[str, Any]:
    """The route and the cheapest freight quote that meets the date, as a freight approval carries them."""
    deal_id = deal.deal_id
    destination_port = await _pi_destination_port(deal_id)
    origin_port = await _supplier_port(deal_id)
    quotes: dict[str, Any] = {}
    try:  # several freight sources quoted; the cheapest that meets the date is proposed
        from services.shield_link import freight_compare  # type: ignore[import]
        quotes = await freight_compare.compare(origin=origin_port, destination=destination_port,
                                               market=getattr(deal, "market", None),
                                               hs_code=getattr(deal, "hs_code", None),
                                               quantity_mt=getattr(deal, "quantity_mt", None))
    except Exception as exc:  # noqa: BLE001
        logger.debug("Continuation: freight quotes unavailable for %s: %s", deal_id, exc)
    chosen = quotes.get("chosen")
    from shared.orchestration import freight_procurement
    emailed = await freight_procurement.for_gate(deal_id, quotes.get("chosen_rate_usd"))
    return {"origin_port": origin_port,
            **({"provider": chosen, "freight_quotes": quotes.get("quotes"),
                "freight_cost_usd": quotes.get("chosen_rate_usd")} if chosen else {}),
            **({"destination_port": destination_port} if destination_port else {}),
            **emailed}


async def _qc_tranche_and_freight(deal, payload: dict[str, Any], loading=None) -> None:
    deal_id = deal.deal_id
    await _best_effort(
        "QC_PASSED→TRANCHE_T2", deal_id,
        _tranche_gate(
            deal, "QC_PASSED",
            [payload.get("crf_hash") or "", payload.get("report_url") or "", payload.get("ext_ref") or ""]
            + (list(loading.seal_numbers) if loading else []),
            "QC_PASSED→TRANCHE_T2",
        ),
    )
    try:
        seal_text = (f" — container {', '.join(loading.container_numbers)} sealed "
                     f"{', '.join(loading.seal_numbers)}") if loading else ""
        boxes = {"container_numbers": loading.container_numbers, "seal_numbers": loading.seal_numbers} if loading else {}
        from services.shield_link import space  # type: ignore[import]
        held = await space.for_loaded_goods(deal)
        if held is not None:
            # A person approved this ship when the space was reserved; only the goods were missing.
            from shared.orchestration.autonomy_policy import level_for_exact_answer
            await _create_gate(
                deal_id, "BOOK_FREIGHT",
                summary=(f"QC passed{seal_text} — ship in the reserved space: {held.carrier or held.provider}, booking {held.ext_ref}"
                         + (f", leaves {held.etd}" if held.etd else "")),
                financial_impact_usd=None,
                callback_payload={"deal_id": deal_id, "incoterm": held.incoterm or "FOB", "space_tpo_id": held.tpo_id,
                                  "idempotency_key": f"auto-freight-{deal_id}", **boxes,
                                  **({"freight_cost_usd": held.provider_payload.get("total_usd")}
                                     if held.provider_payload.get("total_usd") else {})},
                idempotency_key=f"auto-freight-gate-{deal_id}-{held.tpo_id}",
                autonomy_level=level_for_exact_answer("BOOK_FREIGHT", deal), deal=deal,
            )
            return
        from services.shield_link.repository import get_repository as _sl_repo  # type: ignore[import]
        done = await _sl_repo().get_by_idempotency_key(f"auto-freight-{deal_id}")
        if done is not None and done.order_type == "FREIGHT" and done.status in ("BOOKED", "IN_PROGRESS", "COMPLETED"):
            return  # the other announcement of the same pass has shipped them
        offer = await freight_offer(deal)
        chosen = offer.get("provider")
        await _create_gate(
            deal_id, "BOOK_FREIGHT",
            summary=f"QC passed — book freight for deal {deal_id}{seal_text}"
                    + (f" — cheapest quote {chosen} USD {offer.get('freight_cost_usd'):,.0f} for the lot" if chosen else ""),
            financial_impact_usd=None,
            callback_payload={"deal_id": deal_id, "incoterm": "FOB", "idempotency_key": f"auto-freight-{deal_id}", **boxes, **offer},
            idempotency_key=f"auto-freight-gate-{deal_id}",
            risk_flags=["email_quote_cheaper"] if offer.get("email_quote_cheaper") else None,
            deal=deal,
        )
        logger.info("Continuation: BOOK_FREIGHT gate created for deal %s", deal_id)
    except Exception as exc:
        await _emit_exception(deal_id, "QC_PASSED→BOOK_FREIGHT_GATE", exc)


async def on_loading_recorded(event: DomainEvent) -> None:
    """The inspector's stuffing / seal record arrived after QC passed → run the
    shipment check and, when it holds, gate the QC tranche and freight."""
    if not _enabled():
        return
    deal = await _get_deal_in_status(event.deal_id, "QC_PASSED", "LOADING_RECORDED")
    if deal is None:
        return
    try:
        await _after_loading_check(deal, stage="LOADING_RECORDED")
    except Exception as exc:
        await _emit_exception(event.deal_id, "LOADING_RECORDED→FREIGHT_GATE", exc)


# ---------------------------------------------------------------------------
# QC_FAILED → DISPUTE + resolver
# ---------------------------------------------------------------------------

async def on_qc_failed(event: DomainEvent) -> None:
    """QC_FAILED → deal → DISPUTE, deal.exception for the Exception Resolver.

    DISPUTE is the only forward transition the state machine allows from
    QC_FAILED; from there the resolver / operator chooses re-inspection via a
    new deal, supplier replacement, or ``refund`` (→ REFUNDED).
    """
    if not _enabled():
        return
    deal_id = event.deal_id
    deal = await _get_deal_in_status(deal_id, "QC_FAILED", "QC_FAILED→DISPUTE")
    if deal is None:
        return
    payload = await _qc_facts(deal_id, event.payload or {}, "FAIL")
    try:
        from services.deals.schemas import UpdateStatusRequest  # type: ignore[import]
        from services.deals.service import update_status  # type: ignore[import]
        from shared.domain.enums import DealStatus
        await update_status(deal_id, UpdateStatusRequest(
            target_status=DealStatus.DISPUTE,
            reason=f"QC failed (ref {payload.get('ext_ref')}): {payload.get('notes') or 'see report'}",
        ))
    except Exception as exc:
        await _emit_exception(deal_id, "QC_FAILED→DISPUTE", exc)
        return
    from services.escrow_guard import failed_goods  # type: ignore[import]
    from shared.orchestration import notifications
    try:  # the re-inspections are used up: the buyer chooses
        chooses = await failed_goods.start(deal, payload.get("tpo_id") or "", notifications.for_buyer(deal, payload.get("notes")))
    except Exception as exc:  # noqa: BLE001 - then a person decides, as before
        logger.error("Continuation: the buyer's choice for %s could not be prepared: %s", deal_id, exc)
        chooses = False
    await _best_effort("QC_FAILED→NOTIFY_BUYER", deal_id,
                       notifications.notify_qc_result(deal, {**payload, "final": chooses}, passed=False))
    if chooses:
        return
    await _publish_exception(
        deal_id, "QC_FAILED",
        f"QC inspection failed: {payload.get('notes') or 'no notes'}",
        {"category": "QC_FAILED", "tpo_id": payload.get("tpo_id"), "ext_ref": payload.get("ext_ref")},
    )
    logger.info("Continuation: deal %s → DISPUTE after QC failure (event %s)", deal_id, event.event_id)


# ---------------------------------------------------------------------------
# FREIGHT_BOOKED → customs filing + buyer notice
# ---------------------------------------------------------------------------

async def on_freight_booked(event: DomainEvent) -> None:
    """FREIGHT_BOOKED → FILE_CUSTOMS gate (CHA/ICEGATE) + shipment email to buyer.

    The document pack rendered at QC_PASSED is attached by id; if it is missing
    (QC_PASSED leg failed) it is rendered here first.
    """
    if not _enabled():
        return
    deal_id = event.deal_id
    deal = await _get_deal_in_status(deal_id, "IN_TRANSIT", "FREIGHT_BOOKED→CUSTOMS")
    if deal is None:
        return
    from shared.orchestration import cost_overrun
    await _best_effort("FREIGHT_BOOKED→COST_CHECK", deal_id, cost_overrun.check(deal_id, "ocean_freight"))
    payload = event.payload or {}
    await _best_effort("FREIGHT_BOOKED→SHIPPING_DOCS", deal_id, _issue_freight_documents(deal_id))
    try:
        doc_ids: list[str] = []
        try:
            from services.docugen.service import list_deal_documents  # type: ignore[import]
            docs = await list_deal_documents(deal_id)
            doc_ids = [d.doc_id for d in docs.documents if d.status == "RENDERED" and not d.replaced_by]
        except Exception as exc:  # noqa: BLE001
            logger.warning("Continuation[CUSTOMS]: document listing failed for %s: %s", deal_id, exc)
        if not doc_ids:
            doc_ids = await _generate_documents(deal_id)
        if not await _peo_cleared(deal_id, deal):
            logger.info("Continuation: deal %s — customs filing waits for the pre-customs inspection (PEO)", deal_id)
            from shared.orchestration import notifications
            await _best_effort("FREIGHT_BOOKED→NOTIFY_BUYER", deal_id,
                               notifications.notify_freight_booked(deal, payload))
            return
        await _create_gate(
            deal_id, "FILE_CUSTOMS",
            summary=(
                f"Freight booked ({payload.get('provider')} ref {payload.get('ext_ref')}) — "
                f"file Shipping Bill with CHA for deal {deal_id} ({len(doc_ids)} document(s))"
            ),
            financial_impact_usd=None,
            callback_payload={
                "deal_id": deal_id,
                "provider": "icegate",
                "documents": doc_ids,
                "rodtep_declaration": True,
                "idempotency_key": f"auto-cha-{deal_id}",
            },
            idempotency_key=f"auto-customs-gate-{deal_id}",
            deal=deal,
        )
        logger.info("Continuation: FILE_CUSTOMS gate created for deal %s (event %s)",
                    deal_id, event.event_id)
    except Exception as exc:
        await _emit_exception(deal_id, "FREIGHT_BOOKED→FILE_CUSTOMS_GATE", exc)

    from shared.orchestration import notifications
    await _best_effort("FREIGHT_BOOKED→NOTIFY_BUYER", deal_id,
                       notifications.notify_freight_booked(deal, payload))


async def _peo_cleared(deal_id: str, deal) -> bool:
    """True when no PEO is planned or it passed; books the PEO when it is planned and missing."""
    from shared.orchestration import inspection_plan
    if "PEO" not in await inspection_plan.plan_for(deal_id):
        return True
    from services.shield_link.repository import get_repository as _sl_repo  # type: ignore[import]
    peo = [o for o in await _sl_repo().list_by_deal(deal_id)
           if o.order_type == "QC" and getattr(o, "inspection_type", "PSI") == "PEO" and o.status != "CANCELLED"]
    if any(o.qc_result == "PASS" for o in peo):
        return True
    if not [o for o in peo if o.status != "FAILED"]:
        from services.shield_link.schemas import QcBookingRequest  # type: ignore[import]
        from services.shield_link.service import book_qc  # type: ignore[import]
        _, quantity_mt = await _negotiation_numbers(deal_id, deal)
        await _best_effort("FREIGHT_BOOKED→PEO", deal_id, book_qc(QcBookingRequest(
            deal_id=deal_id, quantity_mt=quantity_mt, hs_code=getattr(deal, "hs_code", None),
            inspection_type="PEO", idempotency_key=f"auto-qc-peo-{deal_id}",
        )))
    return False


async def _customs_gate(deal, *, reason: str) -> None:
    """The FILE_CUSTOMS gate with the rendered document pack (idempotent per deal)."""
    deal_id = deal.deal_id
    doc_ids: list[str] = []
    try:
        from services.docugen.service import list_deal_documents  # type: ignore[import]
        docs = await list_deal_documents(deal_id)
        doc_ids = [d.doc_id for d in docs.documents if d.status == "RENDERED" and not d.replaced_by]
    except Exception as exc:  # noqa: BLE001
        logger.warning("Continuation[CUSTOMS]: document listing failed for %s: %s", deal_id, exc)
    await _create_gate(
        deal_id, "FILE_CUSTOMS",
        summary=f"{reason} — file Shipping Bill with CHA for deal {deal_id} ({len(doc_ids)} document(s))",
        financial_impact_usd=None,
        callback_payload={"deal_id": deal_id, "provider": "icegate", "documents": doc_ids,
                          "rodtep_declaration": True, "idempotency_key": f"auto-cha-{deal_id}"},
        idempotency_key=f"auto-customs-gate-{deal_id}",
        deal=deal,
    )


async def on_qc_phase_result(event: DomainEvent) -> None:
    """A DUPRO / PEO result. DUPRO PASS → progress notice to the buyer; DUPRO FAIL →
    rework notice to the supplier + exception (the PSI is still to come); PEO PASS →
    the customs filing gate; PEO FAIL → customs held + exception."""
    if not _enabled():
        return
    deal_id = event.deal_id
    payload = event.payload or {}
    phase, result = payload.get("inspection_type"), payload.get("result")
    try:
        from services.deals.service import get_deal  # type: ignore[import]
        deal = await get_deal(deal_id)
    except Exception as exc:  # noqa: BLE001
        logger.warning("Continuation[QC_PHASE]: deal %s unavailable: %s", deal_id, exc)
        return
    from shared.orchestration import notifications, qc_status, rework
    await _best_effort("QC_PHASE→STATUS", deal_id, qc_status.sync(deal_id))
    await _best_effort("QC_PHASE→NOTIFY", deal_id, notifications.notify_inspection_phase(deal, payload))
    if phase == "DUPRO":  # the supplier corrects and is inspected again; the final one waits
        try:
            if await (rework.failed(deal, payload) if result == "FAIL" else rework.passed(deal_id)) or result == "PASS":
                return
        except Exception as exc:  # noqa: BLE001
            await _emit_exception(deal_id, f"DUPRO_{result}→REWORK", exc)
            return
    if result == "PASS" and phase == "PEO":
        status = deal.status.value if hasattr(deal.status, "value") else str(deal.status)
        if status == "IN_TRANSIT":
            try:
                await _customs_gate(deal, reason=f"Pre-customs inspection passed ({payload.get('provider')} "
                                                 f"{payload.get('provider_order_number') or payload.get('ext_ref')})")
            except Exception as exc:
                await _emit_exception(deal_id, "PEO_PASSED→FILE_CUSTOMS_GATE", exc)
        return
    if result == "FAIL":
        await _publish_exception(
            deal_id, f"{phase}_FAILED",
            (f"{phase} inspection failed: {payload.get('notes') or 'see the report'} — "
             + ("the supplier must rework before the pre-shipment inspection" if phase == "DUPRO"
                else "customs filing is held until the goods pass a re-inspection")),
            {"category": "UNKNOWN", "inspection_type": phase, "tpo_id": payload.get("tpo_id"),
             "ext_ref": payload.get("ext_ref"),
             "action_required": "supplier_rework_before_psi" if phase == "DUPRO" else "reinspect_before_customs"},
        )


async def on_transport_document_issued(event: DomainEvent) -> None:
    """B/L issued by the carrier → the buyer is told (number, vessel, containers)."""
    if not _enabled():
        return
    try:
        from services.deals.service import get_deal  # type: ignore[import]
        deal = await get_deal(event.deal_id)
    except Exception:  # noqa: BLE001
        return
    from shared.orchestration import notifications
    await _best_effort("BL_ISSUED→NOTIFY_BUYER", event.deal_id,
                       notifications.notify_bill_of_lading(deal, event.payload or {}))


async def on_freight_booking_updated(event: DomainEvent) -> None:
    """The carrier moved the goods to another ship or another arrival date → the buyer hears it from us."""
    if not _enabled() or not (event.payload or {}).get("moved"):
        return
    try:
        from services.deals.service import get_deal  # type: ignore[import]
        deal = await get_deal(event.deal_id)
    except Exception:  # noqa: BLE001
        return
    from shared.orchestration import notifications
    await _best_effort("FREIGHT_MOVED→NOTIFY_BUYER", event.deal_id, notifications.notify_shipment_moved(deal, event.payload or {}))


# ---------------------------------------------------------------------------
# CUSTOMS_CLEARED → tranche T3 + buyer notice + payout gate
# ---------------------------------------------------------------------------

async def on_customs_cleared(event: DomainEvent) -> None:
    """Deal CLEARED → tranche T3 gate, arrival email, RELEASE_SUPPLIER_PAYOUT gate."""
    if not _enabled():
        return
    deal_id = event.deal_id
    deal = await _get_deal_in_status(deal_id, "CLEARED", "CLEARED→PAYOUT_GATE")
    if deal is None:
        return
    payload = event.payload or {}

    async def _cha_proofs() -> list[str]:
        try:
            from services.shield_link.service import list_deal_orders  # type: ignore[import]
            orders = await list_deal_orders(deal_id)
            return ([o.ext_ref for o in orders.orders if o.order_type.upper() == "CHA" and o.ext_ref]
                    + [f"B/L {o.transport_document_reference}" for o in orders.orders
                       if o.order_type.upper() == "FREIGHT" and o.ebl_status == "ISSUED" and o.transport_document_reference])
        except Exception:  # noqa: BLE001
            return []

    proofs = [payload.get("ext_ref") or ""] + (await _best_effort("CLEARED→PROOFS", deal_id, _cha_proofs()) or [])
    await _best_effort("CLEARED→TRANCHE_T3", deal_id,
                       _tranche_gate(deal, "CLEARED", proofs, "CLEARED→TRANCHE_T3"))
    from shared.orchestration import notifications
    await _best_effort("CLEARED→NOTIFY_BUYER", deal_id,
                       notifications.notify_cargo_cleared(deal, payload))

    try:
        await _supplier_payout_gate(deal, stage="CLEARED→PAYOUT_GATE", first=True)
        logger.info("Continuation: RELEASE_SUPPLIER_PAYOUT gate created for deal %s (event %s)",
                    deal_id, event.event_id)
    except Exception as exc:
        await _emit_exception(deal_id, "CLEARED→PAYOUT_GATE", exc)


async def _supplier_owed_and_paid(
    deal, ask: float | None, qty: float,
) -> tuple[float | None, float, float, float, float, bool, float]:
    """→ (owed, paid, pending, available_for_payout, released_total, ledger_reconciled,
    retained_until_acceptance).

    ``owed`` is the Purchase Order value, else supplier ask × quantity.
    ``available`` is what the escrow ledger says PortLess can pay out now;
    when the ledger is unreachable it falls back to ``owed`` (uncapped) so a
    broken ledger lookup never silently under-pays a supplier — Escrow-Guard
    enforces the real cap again at request time.
    """
    owed: float | None = None
    try:
        from services.dealmaker.repository import get_repository as _dm_repo  # type: ignore[import]
        po = await _dm_repo().get_po_by_deal(deal.deal_id)
        if po is not None and po.total_value:
            owed = round(float(po.total_value), 2)
    except Exception:  # noqa: BLE001
        pass
    if owed is None and ask:
        owed = round(float(ask) * qty, 2)
    if owed is not None:
        from shared.orchestration import chargebacks
        owed = await chargebacks.net_owed(deal.deal_id, owed)
    paid = pending = released = retained = 0.0
    available: float | None = None
    reconciled = False
    try:
        from services.escrow_guard.service import get_deal_ledger  # type: ignore[import]
        ledger = await get_deal_ledger(deal.deal_id)
        paid, pending = float(ledger.payouts_total), float(ledger.payouts_pending)
        available = float(ledger.available_for_payout)
        released = float(ledger.released_total)
        reconciled = bool(getattr(ledger, "reconciled", False))
        retained = float(getattr(ledger, "retained_until_acceptance", 0.0))
        if ledger.supplier_owed:
            owed = float(ledger.supplier_owed)
    except Exception as exc:  # noqa: BLE001
        logger.warning("Continuation: escrow ledger unavailable for %s (%s) — payout not capped",
                       deal.deal_id, exc)
    if available is None:
        available = owed or 0.0
    return owed, paid, pending, available, released, reconciled, retained


async def _pending_payout_gate_exists(deal_id: str) -> bool:
    try:
        from services.hitl_approval.service import list_approvals  # type: ignore[import]
        pending = await list_approvals(status="PENDING", deal_id=deal_id)
        return any(a.action == "RELEASE_SUPPLIER_PAYOUT" for a in pending)
    except Exception:  # noqa: BLE001
        return False


async def _supplier_payout_gate(deal, stage: str, first: bool = False) -> bool:
    """RELEASE_SUPPLIER_PAYOUT gate for whatever the supplier is still owed,
    capped at the funds released from escrow. Returns True when a gate was
    created. Used at CLEARED (``first``) and again after every later tranche
    release / settlement until the supplier is paid in full."""
    deal_id = deal.deal_id
    from shared.orchestration import supplier_legs
    if supplier_legs.is_multi(deal):
        return await _leg_payout_gates(deal, stage, first=first)
    supplier_ask, quantity_mt = await _negotiation_numbers(deal_id, deal)
    if first and not supplier_ask:
        raise RuntimeError(f"no supplier price available for deal {deal_id} — payout gate needs one")
    owed, paid, pending, available, released, reconciled, retained = await _supplier_owed_and_paid(
        deal, supplier_ask, quantity_mt,
    )
    if not owed:
        logger.info("Continuation[%s]: supplier entitlement unknown for %s — no payout gate", stage, deal_id)
        return False
    due = round(owed - paid - pending, 2)
    if due <= 0.01:
        logger.info("Continuation[%s]: supplier of deal %s already paid in full (%.2f)", stage, deal_id, owed)
        return False
    if not first and await _pending_payout_gate_exists(deal_id):
        logger.info("Continuation[%s]: a RELEASE_SUPPLIER_PAYOUT gate is already pending for %s", stage, deal_id)
        return False
    amount = round(min(due, available), 2)
    if amount <= 0.01:
        logger.info(
            "Continuation[%s]: deal %s — supplier owed %.2f, nothing payable yet (%.2f held back until "
            "the buyer accepts); payout waits for the next tranche", stage, deal_id, due, retained,
        )
        return False
    supplier_id = getattr(deal, "winning_supplier_id", None) or "UNKNOWN"
    kind = "supplier_payout" if (paid == 0 and pending == 0) else "supplier_balance"
    key = f"auto-payout-gate-{deal_id}" if first else f"auto-payout-balance-{deal_id}-{int(round(released))}-{int(round(paid + pending))}"
    partial = amount < due - 0.01
    # The holdback, not the escrow's released funds, is what limits this payout.
    held_back = partial and retained > 0 and available >= owed - retained - paid - pending - 0.01
    reason = f"${retained:,.2f} held back until the buyer accepts the goods" if held_back else "capped at funds released from escrow"
    bank_flags = await _bank_flags(deal) if kind == "supplier_payout" else []
    await _create_gate(
        deal_id, "RELEASE_SUPPLIER_PAYOUT",
        summary=(
            f"{'Cargo cleared' if first else 'Escrow released funds'} — pay supplier ${amount:,.2f}"
            + (f" (of ${due:,.2f} still owed; {reason})" if partial else "")
            + f" for deal {deal_id}"
        ),
        financial_impact_usd=amount,
        callback_payload={
            "deal_id": deal_id,
            "payee_id": f"SUPPLIER-{supplier_id}",
            "amount": amount,
            "total_owed": owed,
            "kind": kind,
            "limited_by": ("holdback" if held_back else "escrow") if partial else None,
            "retained_until_acceptance": retained,
            "idempotency_key": f"auto-payout-{deal_id}" if first else f"auto-payout-{deal_id}-{int(round(paid + pending))}-{int(round(released))}",
        },
        idempotency_key=key,
        deal=deal,
        conditions_ok=reconciled and not bank_flags,
        risk_flags=["money_movement"] + bank_flags + (
            ["supplier_retention_held"] if held_back else ["partial_payout_capped_by_escrow"] if partial else []
        ),
        **({"autonomy_level": "L0"} if bank_flags else {}),
    )
    return True


async def _bank_flags(deal, leg=None) -> list[str]:
    """First payout: was the supplier's bank account checked against a cheque / bank letter? A check that
    cannot be read counts as not made: a person looks before the money goes to an account nobody checked."""
    from services.trade_min import supplier_onboarding  # type: ignore[import]
    if not supplier_onboarding.verification_required():
        return []
    try:
        verified = await (supplier_onboarding.bank_verified_for_deal(deal) if leg is None else supplier_onboarding.bank_verified_for(leg))
    except Exception as exc:  # noqa: BLE001
        logger.warning("Continuation: bank check unavailable for %s: %s", deal.deal_id, exc)
        verified = None
    return [] if verified is True else ["bank_not_verified"]


async def _leg_payout_gates(deal, stage: str, first: bool = False) -> bool:
    """Multi-supplier deal (todo 13.4): one RELEASE_SUPPLIER_PAYOUT gate per leg, the released
    funds split pro rata by leg value, never above a leg's own due (four-eyes and the compliance
    money block apply to each gate as to any payout)."""
    from services.escrow_guard.repository import get_repository as _eg_repo  # type: ignore[import]
    from shared.orchestration import supplier_legs
    deal_id = deal.deal_id
    owed = await supplier_legs.owed_by_leg(deal_id, deal)
    _o, _paid, _pend, available, released, reconciled, retained = await _supplier_owed_and_paid(deal, None, 0.0)
    payouts = await _eg_repo().list_payouts_by_deal(deal_id)
    paid = supplier_legs.paid_by_leg(deal, payouts)
    plan = supplier_legs.payout_plan(owed, paid, available)
    try:
        from services.hitl_approval.service import list_approvals  # type: ignore[import]
        pending = {(a.callback_payload or {}).get("leg_id") for a in await list_approvals(status="PENDING", deal_id=deal_id)
                   if a.action == "RELEASE_SUPPLIER_PAYOUT"}
    except Exception:  # noqa: BLE001
        pending = set()
    created = False
    for leg in supplier_legs.active_legs(deal):
        amount = plan.get(leg.leg_id, 0.0)
        if amount <= 0.01 or leg.leg_id in pending:
            continue
        done, pend = paid.get(leg.leg_id, (0.0, 0.0))
        due = round(owed[leg.leg_id] - done - pend, 2)
        kind = "supplier_payout" if (done == 0 and pend == 0) else "supplier_balance"
        bank_flags = await _bank_flags(deal, leg) if kind == "supplier_payout" else []
        await _create_gate(
            deal_id, "RELEASE_SUPPLIER_PAYOUT",
            summary=(f"{'Cargo cleared' if first else 'Escrow released funds'} — pay leg {leg.leg_id} "
                     f"({leg.company_name or leg.supplier_id}) ${amount:,.2f}"
                     + (f" of ${due:,.2f} still owed (its share of the released funds)" if amount < due - 0.01 else "")
                     + f" for deal {deal_id}"),
            financial_impact_usd=amount,
            callback_payload={
                "deal_id": deal_id, "payee_id": f"SUPPLIER-{leg.supplier_id}", "amount": amount,
                "total_owed": round(sum(owed.values()), 2), "kind": kind, "leg_id": leg.leg_id,
                "retained_until_acceptance": retained,
                "idempotency_key": f"auto-payout-{deal_id}-{leg.leg_id}-{int(round(done + pend))}-{int(round(released))}",
            },
            idempotency_key=f"auto-payout-gate-{deal_id}-{leg.leg_id}-{int(round(released))}-{int(round(done + pend))}",
            deal=deal, conditions_ok=reconciled and not bank_flags,
            risk_flags=["money_movement", "supplier_leg"] + bank_flags + (["partial_payout_capped_by_escrow"] if amount < due - 0.01 else []),
            **({"autonomy_level": "L0"} if bank_flags else {}),
        )
        created = True
    return created


# ---------------------------------------------------------------------------
# PAYOUT_COMPLETED → close-out
# ---------------------------------------------------------------------------

async def on_payout_completed(event: DomainEvent) -> None:
    """PAYOUT_COMPLETED → partial payout: gate the supplier balance; fully paid
    (deal PAID): completion emails to both parties."""
    if not _enabled():
        return
    deal_id = event.deal_id
    payload = event.payload or {}
    if deal_id and payload.get("amount"):
        async def _notify_payout() -> None:
            from services.deals.service import get_deal  # type: ignore[import]
            from shared.orchestration import notifications
            await notifications.notify_payout_sent(await get_deal(deal_id), payload)
        await _best_effort("PAYOUT_COMPLETED→NOTIFY_SUPPLIER", deal_id, _notify_payout())
        if payload.get("payout_id"):
            await _best_effort("PAYOUT_COMPLETED→REMITTANCE_ADVICE", deal_id, _issue_document(
                deal_id, "REMITTANCE_ADVICE", suffix=payload["payout_id"], payout_id=payload["payout_id"]))
    if payload.get("fully_paid") is False and deal_id:
        try:
            from services.deals.service import get_deal  # type: ignore[import]
            deal = await get_deal(deal_id)
            await _best_effort("PAYOUT_PARTIAL→BALANCE_GATE", deal_id,
                               _supplier_payout_gate(deal, stage="PAYOUT_PARTIAL→BALANCE_GATE"))
        except Exception as exc:  # noqa: BLE001
            logger.error("Continuation[PAYOUT_PARTIAL]: balance gate failed for %s: %s", deal_id, exc)
        return
    deal = await _get_deal_in_status(deal_id, "PAID", "PAYOUT_COMPLETED→CLOSE")
    if deal is None:
        return
    from shared.orchestration import notifications
    sent = await _best_effort("PAID→NOTIFY_PARTIES", deal_id, notifications.notify_deal_completed(deal))
    logger.info("Continuation: deal %s closed out (PAID) — %d completion notice(s) (event %s)",
                deal_id, len(sent or []), event.event_id)


# ---------------------------------------------------------------------------
# ESCROW_TRANCHE_RELEASED → buyer notice (T4 window), next tranche, payout top-up
# ---------------------------------------------------------------------------

async def on_escrow_tranche_released(event: DomainEvent) -> None:
    """A tranche left the escrow: tell the buyer when the acceptance window opens,
    re-gate the next tranche whose trigger is already reached (sequential
    release), and top up the supplier payout with the newly available funds."""
    if not _enabled():
        return
    deal_id = event.deal_id
    payload = event.payload or {}
    if not deal_id:
        return
    try:
        from services.deals.service import get_deal  # type: ignore[import]
        deal = await get_deal(deal_id)
    except Exception as exc:  # noqa: BLE001
        logger.error("Continuation[TRANCHE_RELEASED]: deal %s lookup failed: %s", deal_id, exc)
        return
    status = _status_of(deal)
    if payload.get("trigger") == "ACCEPTED":
        basis = "window_lapsed" if "lapsed" in str(payload.get("event") or "") else "buyer_accepted"
        await _best_effort("TRANCHE_ACCEPTED→ACCEPTANCE_CERTIFICATE", deal_id,
                           _issue_document(deal_id, "ACCEPTANCE_CERTIFICATE", acceptance_basis=basis))

    if payload.get("amount"):
        async def _notify_release() -> None:
            from services.escrow_guard.repository import get_repository as _eg_repo  # type: ignore[import]
            from shared.orchestration import notifications
            hold = await _eg_repo().get_hold_by_deal(deal_id)
            await notifications.notify_tranche_released(deal, payload, getattr(hold, "amount", None))
        await _best_effort("TRANCHE_RELEASED→NOTIFY_BUYER", deal_id, _notify_release())

    if payload.get("inspection_window_opened"):
        async def _notify_window() -> None:
            from services.escrow_guard.repository import get_repository as _eg_repo  # type: ignore[import]
            from shared.orchestration import notifications
            hold = await _eg_repo().get_hold_by_deal(deal_id)
            if hold is None:
                return
            final = [t for t in (hold.tranches or []) if t.trigger == "ACCEPTED" and t.status == "PENDING"]
            final_amount = round(sum((t.amount or 0.0) for t in final), 2) if final else None
            await notifications.notify_inspection_window_open(
                deal, hold, final_amount, payload.get("inspection_deadline"),
            )
        await _best_effort("TRANCHE_RELEASED→NOTIFY_WINDOW", deal_id, _notify_window())

    nxt_trigger = payload.get("next_pending_trigger")
    nxt_id = payload.get("next_pending_tranche")
    if nxt_trigger and nxt_trigger != "ACCEPTED" and _status_reached(status, nxt_trigger):
        await _best_effort(
            "TRANCHE_RELEASED→NEXT_GATE", deal_id,
            _tranche_gate(deal, nxt_trigger, [], "TRANCHE_RELEASED→NEXT_GATE",
                          key_suffix=f"-after-{payload.get('tranche_id')}"),
        )
        logger.info("Continuation: re-gated tranche %s (%s) for deal %s after %s",
                    nxt_id, nxt_trigger, deal_id, payload.get("tranche_id"))

    if status in ("CLEARED", "PAID"):
        await _best_effort("TRANCHE_RELEASED→PAYOUT_TOPUP", deal_id,
                           _supplier_payout_gate(deal, stage="TRANCHE_RELEASED→PAYOUT_TOPUP"))


# ---------------------------------------------------------------------------
# FREIGHT_MILESTONE (DELIVERED / ARRIVED) → inspection window
# ---------------------------------------------------------------------------

def _inspection_window_milestones() -> set[str]:
    raw = os.getenv("INSPECTION_WINDOW_MILESTONES", "DELIVERED")
    return {m.strip().upper() for m in raw.split(",") if m.strip()}


async def on_freight_milestone(event: DomainEvent) -> None:
    """A carrier milestone arrived (webhook or the tracking actor): once the
    goods are delivered the buyer's acceptance window for the final tranche
    opens — not when the proof tranches released weeks earlier at sea."""
    if not _enabled():
        return
    deal_id = event.deal_id
    payload = event.payload or {}
    milestone = str(payload.get("milestone") or "").upper()
    if deal_id and payload.get("seal_numbers"):
        from shared.orchestration import compliance
        finding = await _best_effort("FREIGHT_MILESTONE→SEAL", deal_id,
                                     compliance.check_seal(deal_id, payload.get("seal_numbers") or []))
        if finding is not None:
            await _publish_exception(
                deal_id, "FREIGHT_MILESTONE→SEAL_MISMATCH", finding.message,
                {"category": "CUSTOMS_REJECTED", "compliance": "block",
                 "findings": [finding.model_dump()],
                 "action_required": "inspect_container_before_release"},
            )
    if deal_id and milestone == "DELIVERED":
        async def _notify_delivered() -> None:
            from services.deals.service import get_deal  # type: ignore[import]
            from shared.orchestration import notifications
            await notifications.notify_goods_delivered(await get_deal(deal_id), payload)
        await _best_effort("FREIGHT_DELIVERED→NOTIFY_SUPPLIER", deal_id, _notify_delivered())
    if not deal_id or milestone not in _inspection_window_milestones():
        return
    try:
        from services.escrow_guard.repository import get_repository as _eg_repo  # type: ignore[import]
        from services.escrow_guard.service import open_inspection_window  # type: ignore[import]
        hold = await _eg_repo().get_hold_by_deal(deal_id)
        if hold is None:
            return
        await open_inspection_window(hold.escrow_id, reason=f"carrier milestone {milestone}")
    except Exception as exc:  # noqa: BLE001
        logger.error("Continuation[FREIGHT_MILESTONE]: window open failed for %s: %s", deal_id, exc)


async def on_escrow_inspection_opened(event: DomainEvent) -> None:
    """Tell the buyer the acceptance window is open (final tranche + deadline)."""
    if not _enabled():
        return
    deal_id = event.deal_id
    payload = event.payload or {}
    if not deal_id:
        return
    try:
        from services.deals.service import get_deal  # type: ignore[import]
        from services.escrow_guard.repository import get_repository as _eg_repo  # type: ignore[import]
        from shared.orchestration import notifications
        deal = await get_deal(deal_id)
        hold = await _eg_repo().get_hold_by_deal(deal_id)
        if hold is None:
            return
        await notifications.notify_inspection_window_open(
            deal, hold, payload.get("final_amount"), payload.get("deadline"),
        )
    except Exception as exc:  # noqa: BLE001
        logger.error("Continuation[INSPECTION_OPENED]: notice failed for %s: %s", deal_id, exc)


# ---------------------------------------------------------------------------
# ESCROW_SETTLED → supplier balance + settlement notices
# ---------------------------------------------------------------------------

async def on_escrow_settled(event: DomainEvent) -> None:
    """Every tranche released: pay the supplier whatever is still owed (the
    final 10 % that waited on buyer acceptance) and tell both parties the money
    side is closed."""
    if not _enabled():
        return
    deal_id = event.deal_id
    payload = event.payload or {}
    if not deal_id:
        return
    try:
        from services.deals.service import get_deal  # type: ignore[import]
        deal = await get_deal(deal_id)
    except Exception as exc:  # noqa: BLE001
        logger.error("Continuation[ESCROW_SETTLED]: deal %s lookup failed: %s", deal_id, exc)
        return
    created = await _best_effort("ESCROW_SETTLED→BALANCE_GATE", deal_id,
                                 _supplier_payout_gate(deal, stage="ESCROW_SETTLED→BALANCE_GATE"))
    await _best_effort("ESCROW_SETTLED→STATEMENT", deal_id, _issue_document(deal_id, "SETTLEMENT_STATEMENT"))
    from shared.orchestration import notifications
    await _best_effort(
        "ESCROW_SETTLED→NOTIFY", deal_id,
        notifications.notify_deal_settled(deal, payload.get("supplier_balance_due"),
                                          payload.get("currency") or "USD"),
    )
    logger.info("Continuation: escrow settled for deal %s (balance gate created=%s, event %s)",
                deal_id, bool(created), event.event_id)


# ---------------------------------------------------------------------------
# DEAL_EXCEPTION → resolver
# ---------------------------------------------------------------------------

async def on_deal_exception(event: DomainEvent) -> None:
    """DEAL_EXCEPTION → route to the Exception Resolver agent.

    Completes the documented flow (\"On REJECT / callback failure →
    deal.exception emitted; Exception Resolver handles next step\") — until
    this subscriber existed, those events were emitted and never consumed.

    Loop safety: ``raise_exception()`` itself emits DEAL_EXCEPTION lifecycle
    events (OPEN, then the final status) whose payload carries the
    ``exception_id`` of the record it just persisted. Those echoes are
    notifications, not new failures — skip them, or every exception would
    re-trigger the resolver forever.

    Failure safety: this handler must NEVER call ``_emit_exception`` — a
    failure while handling deal.exception must not publish more
    deal.exception events. Log and stop; the OPEN record (when reached) is
    the crash-safe audit trace.
    """
    if not _enabled():
        return
    payload = event.payload or {}
    if payload.get("exception_id"):
        return  # resolver lifecycle echo — already being handled
    if not event.deal_id:
        logger.error("Continuation[DEAL_EXCEPTION]: event without deal_id — skipped")
        return
    try:
        from services.exception_resolver.schemas import RaiseExceptionRequest  # type: ignore[import]
        from services.exception_resolver.service import raise_exception  # type: ignore[import]

        result = await raise_exception(RaiseExceptionRequest(
            deal_id=event.deal_id,
            source_event=str(payload.get("stage") or payload.get("failed_topic") or event.topic.value),
            source_service=str(payload.get("source") or payload.get("source_service") or "event_bus"),
            detail=str(payload.get("error") or payload.get("detail") or ""),
            context=payload,
            event_id=event.event_id,
        ))
        logger.info(
            "Continuation: exception %s (%s) raised for deal %s (event %s)",
            result.exception_id, result.status.value, event.deal_id, event.event_id,
        )
    except Exception:
        logger.exception(
            "Continuation[DEAL_EXCEPTION]: resolver failed for deal %s (event %s) "
            "— manual intervention required",
            event.deal_id, event.event_id,
        )


# ---------------------------------------------------------------------------
# Startup catch-up
# ---------------------------------------------------------------------------

async def resume_parked_negotiations() -> None:
    """Startup catch-up: open a session for any deal already stuck in NEGOTIATING.

    The NEGOTIATION_STARTED event that would trigger ``on_negotiation_started``
    only helps deals that transition AFTER the subscriber is live. A deal that
    was already sitting in NEGOTIATING before this handler existed (or whose
    event fired while nothing was subscribed, or during a restart) never gets a
    session. This one-shot sweep — called once from the app lifespan, mirroring
    ``auto_flow.resume_in_flight`` — replays ``on_negotiation_started`` for every
    such deal. It is fully idempotent: the handler skips any deal that already
    has a non-terminal session, so re-running never double-opens.

    Covers ALL deals, including operator-created ones with no opportunity_id
    (which auto_flow.resume_in_flight deliberately skips).
    """
    if not _enabled():
        return
    try:
        from services.deals.repository import get_repository  # type: ignore[import]
        from services.deals.schemas import DealStatus  # type: ignore[import]
        deals = await get_repository().list_active(limit=500, status=DealStatus.NEGOTIATING)
    except Exception:
        logger.exception("Continuation: resume scan for parked NEGOTIATING deals failed")
        return

    resumed = 0
    for deal in deals:
        try:
            # Reuse the handler so the existing-session guard + seed logic apply.
            await on_negotiation_started(DomainEvent(
                topic=EventTopic.NEGOTIATION_STARTED,
                deal_id=deal.deal_id,
                payload={"resumed": True},
            ))
            resumed += 1
        except Exception:
            logger.exception(
                "Continuation: could not resume parked negotiation for deal %s", deal.deal_id
            )
    if resumed:
        logger.info("Continuation: swept %d deal(s) parked in NEGOTIATING at startup", resumed)


def register_continuations(bus) -> None:
    """Subscribe every pipeline continuation on the given bus
    (InProcessEventBus or NatsJetStreamBus — same subscribe surface)."""
    bus.subscribe(EventTopic.OPPORTUNITY_DETECTED, on_opportunity_detected)
    bus.subscribe(EventTopic.DEAL_CREATED, on_deal_created)
    bus.subscribe(EventTopic.QUOTE_RECEIVED, on_quote_received)
    bus.subscribe(EventTopic.NEGOTIATION_STARTED, on_negotiation_started)
    bus.subscribe(EventTopic.NEGOTIATION_FAILED, on_negotiation_failed)
    bus.subscribe(EventTopic.NEGOTIATION_AGREED, on_negotiation_agreed)
    bus.subscribe(EventTopic.PI_SENT, on_pi_sent)
    bus.subscribe(EventTopic.PI_ACCEPTED, on_pi_accepted)
    bus.subscribe(EventTopic.ESCROW_FUNDED, on_escrow_funded)
    bus.subscribe(EventTopic.PO_ISSUED, on_po_issued)
    bus.subscribe(EventTopic.QC_BOOKED, on_qc_booked)
    bus.subscribe(EventTopic.QC_PASSED, on_qc_passed)
    bus.subscribe(EventTopic.QC_FAILED, on_qc_failed)
    bus.subscribe(EventTopic.FREIGHT_BOOKED, on_freight_booked)
    bus.subscribe(EventTopic.QC_PHASE_RESULT, on_qc_phase_result)
    bus.subscribe(EventTopic.FREIGHT_BOOKING_UPDATED, on_freight_booking_updated)
    bus.subscribe(EventTopic.TRANSPORT_DOCUMENT_ISSUED, on_transport_document_issued)
    bus.subscribe(EventTopic.CUSTOMS_CLEARED, on_customs_cleared)
    bus.subscribe(EventTopic.FREIGHT_MILESTONE, on_freight_milestone)
    bus.subscribe(EventTopic.LOADING_RECORDED, on_loading_recorded)
    bus.subscribe(EventTopic.ESCROW_INSPECTION_OPENED, on_escrow_inspection_opened)
    bus.subscribe(EventTopic.ESCROW_TRANCHE_RELEASED, on_escrow_tranche_released)
    bus.subscribe(EventTopic.ESCROW_SETTLED, on_escrow_settled)
    bus.subscribe(EventTopic.PAYOUT_COMPLETED, on_payout_completed)
    bus.subscribe(EventTopic.DEAL_EXCEPTION, on_deal_exception)
    logger.info("Pipeline continuations registered (EVENT_CONTINUATION_ENABLED=%s)", _enabled())
