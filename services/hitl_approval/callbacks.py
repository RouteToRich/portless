"""Saga-continuation callbacks for approved HITL actions.

When an operator approves a request, the HITL service calls the appropriate
downstream service to resume the deal flow.  The ``callback_payload`` stored
with the approval record is the full request body for the target service,
exactly as the caller submitted it when creating the approval.

On REJECT:
  - Hard-reject actions emit a ``deal.exception`` event so the Exception
    Resolver (or a human operator) can decide the next step.
  - Soft-reject actions (e.g. SEND_NEGOTIATION_EMAIL) call ``execute_reject_callback``
    instead, which updates the draft status without raising a deal exception.

Each approve callback is:
  async def _cb_<action>(deal_id, payload) -> dict | None
  Returns a dict summary (logged) or None if nothing to report.

Each reject callback follows the same signature.

The dispatchers ``execute_callback`` / ``execute_reject_callback`` map
ApprovalAction values to handlers.
"""
from __future__ import annotations

import logging
from typing import Any

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Approve handlers
# ---------------------------------------------------------------------------

async def _cb_book_freight(deal_id: str, payload: dict[str, Any]) -> dict | None:
    """Continue: book freight container after HITL approval."""
    from services.shield_link.service import book_freight  # type: ignore[import]
    from services.shield_link.schemas import FreightBookingRequest  # type: ignore[import]
    result = await book_freight(FreightBookingRequest(**payload))
    return {"tpo_id": result.tpo_id, "status": result.status}


async def _cb_reserve_ship_space(deal_id: str, payload: dict[str, Any]) -> dict | None:
    """Continue: hold space on a ship before the goods are loaded."""
    from services.shield_link import space  # type: ignore[import]
    result = await space.reserve(payload)
    return {"tpo_id": result.tpo_id, "status": result.status, "booking": result.ext_ref}


async def _cb_submit_vgm(deal_id: str, payload: dict[str, Any]) -> dict | None:
    """Continue: send the verified gross mass to the carrier (SOLAS declaration)."""
    from services.shield_link.freight import submit_vgm  # type: ignore[import]
    return await submit_vgm(payload["tpo_id"], payload.get("containers") or [])


async def _cb_approve_transport_document(deal_id: str, payload: dict[str, Any]) -> dict | None:
    """Continue: approve the carrier's draft bill of lading so it is issued."""
    from services.shield_link.freight import approve_transport_document  # type: ignore[import]
    return await approve_transport_document(payload["tpo_id"])


async def _cb_issue_po(deal_id: str, payload: dict[str, Any]) -> dict | None:
    """Continue: issue Purchase Order after HITL approval (one per supplier leg on a
    multi-supplier deal)."""
    from shared.orchestration import supplier_legs
    try:
        from services.deals.service import get_deal  # type: ignore[import]
        multi = supplier_legs.is_multi(await get_deal(deal_id))
    except Exception:  # noqa: BLE001 — no deal record readable: the one-supplier path decides
        multi = False
    if multi:
        return await supplier_legs.issue_pos(deal_id, payload)
    from services.dealmaker.service import issue_po  # type: ignore[import]
    from services.dealmaker.schemas import IssuePoRequest  # type: ignore[import]
    result = await issue_po(IssuePoRequest(**payload))
    return {"po_id": result.po_id, "status": result.status}


async def _cb_release_supplier_payout(deal_id: str, payload: dict[str, Any]) -> dict | None:
    """Continue: release supplier payout after HITL approval.

    The payload may carry ``kind`` (``supplier_payout`` / ``supplier_balance``)
    and ``total_owed`` (PO value) — Escrow-Guard caps the amount at the funds
    released from escrow and only marks the deal PAID once the supplier
    received everything they are owed."""
    from services.escrow_guard.service import request_payout  # type: ignore[import]
    from services.escrow_guard.schemas import PayoutRequest  # type: ignore[import]
    allowed = {"deal_id", "payee_id", "amount", "currency", "description", "idempotency_key",
               "kind", "total_owed"}
    from services.escrow_guard.service import InvalidDealState, MoneyDecisionInProgress  # type: ignore[import]
    try:
        result = await request_payout(PayoutRequest(**{k: v for k, v in payload.items() if k in allowed}))
    except MoneyDecisionInProgress:
        raise
    except InvalidDealState:
        await _ask_payout_again(deal_id)
        raise
    return {"payout_id": result.payout_id, "status": result.status, "kind": result.kind}


async def _ask_payout_again(deal_id: str) -> None:
    """The approved amount is not payable any more (another payout went first): ask for what is."""
    try:
        from services.deals.service import get_deal  # type: ignore[import]
        from shared.orchestration.continuations import _supplier_payout_gate
        deal = await get_deal(deal_id)
        if str(getattr(deal.status, "value", deal.status)) == "CLEARED":
            await _supplier_payout_gate(deal, "PAYOUT_REFUSED")
    except Exception as exc:  # noqa: BLE001 - the refusal itself is what the caller must hear
        logger.warning("HITL: new payout gate for deal %s not opened: %s", deal_id, exc)


async def _cb_file_customs(deal_id: str, payload: dict[str, Any]) -> dict | None:
    """Continue: file customs (CHA) after HITL approval."""
    from services.shield_link.service import file_cha  # type: ignore[import]
    from services.shield_link.schemas import ChaFilingRequest  # type: ignore[import]
    result = await file_cha(ChaFilingRequest(**payload))
    return {"tpo_id": result.tpo_id, "status": result.status}


async def _cb_resolve_exception(deal_id: str, payload: dict[str, Any]) -> dict | None:
    """Continue: resolve a deal exception after HITL approval.

    When the approval carries a ``playbook`` the operator approved a concrete
    remediation and it runs here; otherwise the approval is the operator's
    acknowledgement and the exception resolver's plan is theirs to execute."""
    playbook = payload.get("playbook")
    if playbook == "cancel_unfunded":
        from shared.orchestration.playbooks import cancel_unfunded_deal
        return await cancel_unfunded_deal(deal_id, reason=payload.get("reason") or "unfunded past grace period")
    if playbook == "reinspect":
        from shared.orchestration.playbooks import book_reinspection
        return await book_reinspection(deal_id, reason=payload.get("reason") or "operator approved re-inspection")
    logger.info("HITL: RESOLVE_EXCEPTION approved for deal %s — payload: %s", deal_id, payload)
    return {"action": "RESOLVE_EXCEPTION", "deal_id": deal_id}


async def _cb_send_buyer_outreach(deal_id: str, payload: dict[str, Any]) -> dict | None:
    """Send the templated buyer introduction / follow-up (buyer funnel)."""
    from shared.orchestration.outreach import send_outreach

    return await send_outreach(
        deal_id, payload["candidate_id"], payload["to_address"],
        payload.get("modified_body") and payload["subject"] or payload["subject"],
        payload.get("modified_body") or payload["body"], kind=payload.get("kind", "intro"),
    )


async def _cb_send_indicative_offer(deal_id: str, payload: dict[str, Any]) -> dict | None:
    """Send the buyer the indicative price range (match board price discovery)."""
    from shared.orchestration.matchmaking import send_indicative_offer

    if payload.get("modified_body"):
        payload = {**payload, "body": payload["modified_body"]}
    return await send_indicative_offer(deal_id, payload)


async def _cb_send_best_and_final(deal_id: str, payload: dict[str, Any]) -> dict | None:
    """Ask the other quoted suppliers to match or beat the best quote."""
    from shared.orchestration.best_and_final import send
    return await send(deal_id, payload)


async def _cb_confirm_match(deal_id: str, payload: dict[str, Any]) -> dict | None:
    """The confirmed buyer × supplier pair becomes the deal (MATCHING → NEGOTIATING)."""
    from shared.orchestration.matchmaking import confirm_match

    return await confirm_match(deal_id, payload)


async def _rcb_confirm_match(deal_id: str, payload: dict[str, Any]) -> dict | None:
    """Operator did not take the proposed pair — the prospect stays open and the
    decision feeds the outcome tracker (operator agreement)."""
    from shared.orchestration import outcomes

    await outcomes.mark_decision(deal_id, payload.get("candidate_id", ""), payload.get("offer_id", ""), "rejected")
    return {"deal_id": deal_id, "status": "declined"}


async def _cb_confirm_deal_composition(deal_id: str, payload: dict[str, Any]) -> dict | None:
    """The approved combination becomes the deal: buyer party, supplier legs, leg requests."""
    from shared.orchestration import composition

    return await composition.approve(deal_id, payload)


async def _rcb_confirm_deal_composition(deal_id: str, payload: dict[str, Any]) -> dict | None:
    """Combination not taken — the prospect stays open; this combination is not proposed again."""
    from shared.orchestration import composition

    return await composition.reject(deal_id, payload)


async def _rcb_send_buyer_outreach(deal_id: str, payload: dict[str, Any]) -> dict | None:
    """Operator declined to contact this buyer → skip to the next candidate."""
    from shared.orchestration.outreach import skip_candidate

    return await skip_candidate(deal_id, payload["candidate_id"], "operator declined outreach")


def _email_status(result: Any, default: str) -> str:
    """The e-mail record's status after a send (sent / logged_only / failed …)."""
    from enum import Enum
    if isinstance(result, Enum):
        return str(result.value)
    return result if isinstance(result, str) and result else default


async def _cb_send_negotiation_email(deal_id: str, payload: dict[str, Any]) -> dict | None:
    """Send the operator-approved negotiation email draft.

    If the operator supplied a ``modified_body`` in the resolve request it is
    forwarded here via the payload and passed to send_approved_email so the
    final email uses the operator's version instead of the LLM draft.
    """
    from agents.negotiation_agent.service import send_approved_email  # type: ignore[import]

    email_id: str = payload["email_id"]
    modified_body: str | None = payload.get("modified_body")
    result = await send_approved_email(email_id, modified_body)
    return {"email_id": email_id, "status": _email_status(result, "modified_sent" if modified_body else "sent")}


async def _cb_confirm_negotiation_agreement(deal_id: str, payload: dict[str, Any]) -> dict | None:
    """Continue: operator confirmed a detected agreement — finalize it.

    Moves the negotiation session to AGREED and advances the parent deal to
    NEGOTIATION_AGREED (unblocking PI issuance). Until this fires, a detected
    acceptance parks the session at HITL_PENDING — no deal transition happens
    on the LLM/guard verdict alone.
    """
    from agents.negotiation_agent.service import finalize_agreement  # type: ignore[import]

    negotiation_id: str = payload["negotiation_id"]
    await finalize_agreement(negotiation_id, payload.get("agreed_price"))
    return {"negotiation_id": negotiation_id, "status": "agreed"}


# ── Automation legs (see shared/orchestration/continuations.py) ──────────────

async def _cb_dispatch_rfq(deal_id: str, payload: dict[str, Any]) -> dict | None:
    """Deal reached MATCHING → dispatch the RFQ to the shortlisted suppliers."""
    from services.sourcing.schemas import RfqRequest  # type: ignore[import]
    from services.sourcing.service import dispatch_rfq  # type: ignore[import]

    result = await dispatch_rfq(RfqRequest(**payload))
    return {
        "rfq_id": result.rfq_id,
        "status": result.status,
        "dispatched_count": result.dispatched_count,
        "failed_count": result.failed_count,
    }


async def _cb_confirm_supplier_selection(deal_id: str, payload: dict[str, Any]) -> dict | None:
    """Operator confirmed the proposed supplier → record it on the deal and
    advance to NEGOTIATING (via MATCHING when re-matching after a failed
    negotiation). The NEGOTIATING transition emits NEGOTIATION_STARTED, which
    opens the negotiation session with this supplier's ask."""
    from services.deals.schemas import UpdateStatusRequest  # type: ignore[import]
    from services.deals.service import (  # type: ignore[import]
        get_deal, record_match_result, update_status,
    )
    from shared.domain.enums import DealStatus

    supplier_id: str = payload["supplier_id"]
    await record_match_result(
        deal_id,
        supplier_id=supplier_id,
        company_name=payload.get("company_name") or "",
        fob_price_usd=payload.get("fob_price_usd"),
        composite_score=payload.get("composite_score"),
        match_id=payload.get("match_id"),
        buyer_target_price_usd=payload.get("buyer_target_price_usd"),
        make_winner=True,
    )

    deal = await get_deal(deal_id)
    status = deal.status.value if hasattr(deal.status, "value") else str(deal.status)
    reason = payload.get("reason") or f"Supplier {supplier_id} confirmed by operator"
    if status == "NEGOTIATION_FAILED":
        await update_status(deal_id, UpdateStatusRequest(
            target_status=DealStatus.MATCHING, reason=f"Re-match: {reason}",
        ))
        status = "MATCHING"
    if status == "MATCHING":
        await update_status(deal_id, UpdateStatusRequest(
            target_status=DealStatus.NEGOTIATING, reason=reason,
        ))
        return {"deal_id": deal_id, "supplier_id": supplier_id, "status": "NEGOTIATING"}
    logger.info(
        "HITL: CONFIRM_SUPPLIER_SELECTION for deal %s — deal is %s, no transition applied",
        deal_id, status,
    )
    return {"deal_id": deal_id, "supplier_id": supplier_id, "status": status}


async def _cb_confirm_pi_acceptance(deal_id: str, payload: dict[str, Any]) -> dict | None:
    """Buyer's reply read as PI acceptance and the operator (or policy) confirmed it."""
    from services.dealmaker.schemas import AcceptPiRequest  # type: ignore[import]
    from services.dealmaker.service import accept_pi  # type: ignore[import]

    pi_id: str = payload["pi_id"]
    result = await accept_pi(pi_id, AcceptPiRequest(
        accepted_by=payload.get("accepted_by"),
        notes=payload.get("notes"),
        buyer_email=payload.get("buyer_email"),
    ))
    return {"pi_id": pi_id, "status": result.status}


async def _cb_confirm_supplier_order(deal_id: str, payload: dict[str, Any]) -> dict | None:
    """The supplier confirmed the firm order → committed price recorded, PI issued.
    A composed deal's leg (``leg_id``): that leg is confirmed; the PI follows the last one."""
    if payload.get("leg_id"):
        from shared.orchestration import composition
        return await composition.confirm_leg(deal_id, payload["leg_id"])
    from shared.orchestration import supplier_commitment
    pi = await supplier_commitment.record_confirmed(
        deal_id, supplier_id=payload["supplier_id"], price=float(payload["price"]),
    )
    return {"deal_id": deal_id, "supplier_id": payload["supplier_id"],
            "pi_id": getattr(pi, "pi_id", None), "status": "confirmed"}


async def _cb_approve_sb_checklist(deal_id: str, payload: dict[str, Any]) -> dict | None:
    """The CHA's Shipping Bill checklist approved → the CHA is told to file."""
    from shared.orchestration import cha
    return await cha.approve_filing(deal_id, payload)


async def _cb_release_escrow_tranche(deal_id: str, payload: dict[str, Any]) -> dict | None:
    """Release one staged escrow tranche against its proof refs."""
    from services.escrow_guard.schemas import ReleaseTrancheRequest  # type: ignore[import]
    from services.escrow_guard.service import release_tranche  # type: ignore[import]

    escrow_id: str = payload["escrow_id"]
    result = await release_tranche(escrow_id, ReleaseTrancheRequest(
        tranche_id=payload["tranche_id"],
        proof_refs=list(payload.get("proof_refs") or []),
        idempotency_key=payload.get("idempotency_key"),
    ))
    return {
        "escrow_id": escrow_id,
        "tranche_id": payload["tranche_id"],
        "released_total": result.released_total,
        "status": result.status,
    }


async def _cb_send_deal_notification(deal_id: str, payload: dict[str, Any]) -> dict | None:
    """Send a templated counterparty notification (same transport as negotiation emails)."""
    from agents.negotiation_agent.service import send_approved_email  # type: ignore[import]

    email_id: str = payload["email_id"]
    result = await send_approved_email(email_id, payload.get("modified_body"))
    from services.portal import whatsapp  # type: ignore[import]
    if whatsapp.enabled():
        from agents.negotiation_agent.email_history import get_email_repository  # type: ignore[import]
        mail = await get_email_repository().get(email_id)
        await whatsapp.tell(deal_id, str(payload.get("party")), str(payload.get("kind")), getattr(mail, "to_address", None))
    return {"email_id": email_id, "kind": payload.get("kind"), "status": _email_status(result, "sent")}


async def _cb_confirm_counterparty_risk(deal_id: str, payload: dict[str, Any]) -> dict | None:
    """Operator accepted a REVIEW screening verdict → the Proforma Invoice the
    NEGOTIATION_AGREED leg held back, after the trade-compliance check."""
    from shared.orchestration.continuations import pi_after_compliance

    pi = await pi_after_compliance(
        deal_id,
        agreed_price=float(payload["agreed_price"]),
        quantity_mt=payload.get("quantity_mt"),
        market=payload.get("market"),
    )
    if pi is None:
        return {"status": "pi_withheld_by_compliance"}
    return {"pi_id": getattr(pi, "pi_id", None), "status": "pi_issued"}


async def _cb_confirm_trade_compliance(deal_id: str, payload: dict[str, Any]) -> dict | None:
    """Operator accepted the compliance findings → record them (a never-verified
    HS code becomes confirmed Free) and issue the PI (re-checked first: a new
    finding asks again, a block still stops it)."""
    from shared.orchestration import compliance
    from shared.orchestration.continuations import pi_after_compliance

    await compliance.accept_findings(
        deal_id, list(payload.get("codes") or []),
        by=payload.get("resolved_by"), hs_code=payload.get("hs_code"),
    )
    pi = await pi_after_compliance(
        deal_id,
        agreed_price=float(payload["agreed_price"]),
        quantity_mt=payload.get("quantity_mt"),
        market=payload.get("market"),
    )
    if pi is None:
        return {"status": "pi_withheld_by_compliance"}
    return {"pi_id": getattr(pi, "pi_id", None), "status": "pi_issued"}


async def _cb_confirm_buyer_acceptance(deal_id: str, payload: dict[str, Any]) -> dict | None:
    """Buyer's post-delivery e-mail confirmed as acceptance → release the final
    ACCEPTED-trigger escrow tranche (the buyer's authority, relayed by the operator)."""
    from services.escrow_guard.schemas import AcceptEscrowRequest  # type: ignore[import]
    from services.escrow_guard.service import accept_escrow  # type: ignore[import]

    result = await accept_escrow(payload["escrow_id"], AcceptEscrowRequest(
        accepted_by=payload.get("accepted_by"),
        notes=payload.get("notes"),
    ))
    return {"escrow_id": payload["escrow_id"], "released_total": result.released_total,
            "status": result.status}


async def _cb_refund_escrow(deal_id: str, payload: dict[str, Any]) -> dict | None:
    """Operator-requested refund approved → undisbursed balance back to the buyer."""
    from services.escrow_guard.schemas import RefundRequest  # type: ignore[import]
    from services.escrow_guard.service import refund  # type: ignore[import]

    if payload.get("money_back_id"):  # one part of the money, not all that is left
        from services.escrow_guard import money_back  # type: ignore[import]
        hold = await money_back.approved(payload["escrow_id"], payload["money_back_id"], payload["amount"])
        return {"escrow_id": payload["escrow_id"], "money_back_id": payload["money_back_id"],
                "money_back": money_back.find(hold, payload["money_back_id"]).status, "refunded_total": hold.refunded_total}
    result = await refund(payload["escrow_id"], RefundRequest(
        reason=payload.get("reason") or "", excess_only=bool(payload.get("excess_only"))))
    return {"escrow_id": payload["escrow_id"], "refunded_total": result.refunded_total, "status": result.status}


async def _cb_parse_inbound_email(deal_id: str, payload: dict[str, Any]) -> dict | None:
    """Informational: the operator has read the email. Any resulting action
    (price, acceptance, reassignment) is submitted through the Email
    Processor's manual inbound endpoint, not here."""
    logger.info(
        "HITL: PARSE_INBOUND_EMAIL acknowledged for deal %s (inbound=%s)",
        deal_id, payload.get("inbound_id"),
    )
    return {"inbound_id": payload.get("inbound_id"), "status": "acknowledged"}


# ---------------------------------------------------------------------------
# Reject handlers (soft-reject actions only)
# ---------------------------------------------------------------------------

async def _rcb_send_negotiation_email(deal_id: str, payload: dict[str, Any]) -> dict | None:
    """Mark a negotiation email draft as rejected (operator declined to send)."""
    from agents.negotiation_agent.service import reject_email  # type: ignore[import]

    email_id: str = payload["email_id"]
    await reject_email(email_id)
    return {"email_id": email_id, "status": "rejected"}


async def _rcb_confirm_negotiation_agreement(deal_id: str, payload: dict[str, Any]) -> dict | None:
    """Operator declined the detected agreement — reopen the negotiation."""
    from agents.negotiation_agent.service import reject_agreement  # type: ignore[import]

    negotiation_id: str = payload["negotiation_id"]
    await reject_agreement(negotiation_id)
    return {"negotiation_id": negotiation_id, "status": "reopened"}


async def _rcb_log_only(deal_id: str, payload: dict[str, Any]) -> dict | None:
    """Soft reject for routine operator decisions (supplier proposal declined,
    RFQ not sent, PI-acceptance reading declined, inbound email dismissed):
    the deal simply stays where it is — no exception, nothing to undo."""
    logger.info("HITL: soft reject for deal %s — payload: %s", deal_id, payload)
    return {"deal_id": deal_id, "status": "declined"}


# ---------------------------------------------------------------------------
# Approve dispatcher
# ---------------------------------------------------------------------------

_CALLBACK_MAP = {
    "BOOK_FREIGHT": _cb_book_freight,
    "RESERVE_SHIP_SPACE": _cb_reserve_ship_space,
    "SUBMIT_VGM": _cb_submit_vgm,
    "APPROVE_TRANSPORT_DOCUMENT": _cb_approve_transport_document,
    "ISSUE_PO": _cb_issue_po,
    "RELEASE_SUPPLIER_PAYOUT": _cb_release_supplier_payout,
    "FILE_CUSTOMS": _cb_file_customs,
    "RESOLVE_EXCEPTION": _cb_resolve_exception,
    "SEND_NEGOTIATION_EMAIL": _cb_send_negotiation_email,
    "CONFIRM_NEGOTIATION_AGREEMENT": _cb_confirm_negotiation_agreement,
    "DISPATCH_RFQ": _cb_dispatch_rfq,
    "CONFIRM_SUPPLIER_SELECTION": _cb_confirm_supplier_selection,
    "CONFIRM_PI_ACCEPTANCE": _cb_confirm_pi_acceptance,
    "CONFIRM_SUPPLIER_ORDER": _cb_confirm_supplier_order,
    "RELEASE_ESCROW_TRANCHE": _cb_release_escrow_tranche,
    "SEND_DEAL_NOTIFICATION": _cb_send_deal_notification,
    "PARSE_INBOUND_EMAIL": _cb_parse_inbound_email,
    "CONFIRM_COUNTERPARTY_RISK": _cb_confirm_counterparty_risk,
    "CONFIRM_TRADE_COMPLIANCE": _cb_confirm_trade_compliance,
    "CONFIRM_BUYER_ACCEPTANCE": _cb_confirm_buyer_acceptance,
    "REFUND_ESCROW": _cb_refund_escrow,
    "SEND_BUYER_OUTREACH": _cb_send_buyer_outreach,
    "SEND_INDICATIVE_OFFER": _cb_send_indicative_offer,
    "SEND_BEST_AND_FINAL": _cb_send_best_and_final,
    "CONFIRM_MATCH": _cb_confirm_match,
    "CONFIRM_DEAL_COMPOSITION": _cb_confirm_deal_composition,
    "APPROVE_SB_CHECKLIST": _cb_approve_sb_checklist,
}


async def execute_callback(
    action: str,
    deal_id: str,
    callback_payload: dict[str, Any],
    approval_id: str,
) -> dict | None:
    """Run the callback inside the gate's deal, so what it spends (LLM, Apify) is booked to it."""
    from shared.deal_costs import deal_scope
    with deal_scope(deal_id):
        return await _execute_callback(action, deal_id, callback_payload, approval_id)


async def _callback_state(approval_id: str, state: str, error: str | None = None) -> None:
    """Note on the gate what became of its action. Never fails the action itself."""
    try:
        from .repository import get_repository
        await get_repository().set_callback(approval_id, state, error, None)
    except Exception as exc:  # noqa: BLE001
        logger.warning("HITL: outcome %s of approval %s not saved: %s", state, approval_id, exc)


async def _execute_callback(
    action: str,
    deal_id: str,
    callback_payload: dict[str, Any],
    approval_id: str,
) -> dict | None:
    """Execute the saga-continuation callback for an approved action.

    Errors are caught and logged rather than re-raised so that a failed
    callback does not roll back the approval record (the approval itself
    succeeded — the downstream failure should surface as a deal.exception).
    """
    handler = _CALLBACK_MAP.get(action)
    if handler is None:
        logger.warning(
            "HITL: no callback registered for action %r (approval=%s)", action, approval_id
        )
        await _callback_state(approval_id, "DONE")
        return None

    try:
        accept = callback_payload.get("compliance_accept") if isinstance(callback_payload, dict) else None
        if accept:
            # An operator approved a gate that showed open compliance flags:
            # the review findings are accepted (block-level ones never are).
            from shared.orchestration import compliance
            await compliance.accept_findings(deal_id, list(accept), by=callback_payload.get("resolved_by"))
        result = await handler(deal_id, callback_payload)
        logger.info(
            "HITL: callback %s executed for deal %s approval %s → %s",
            action, deal_id, approval_id, result,
        )
        await _callback_state(approval_id, "DONE")
        return result
    except Exception as exc:
        logger.error(
            "HITL: callback %s failed for deal %s approval %s: %s",
            action, deal_id, approval_id, exc,
        )
        await _callback_state(approval_id, "FAILED", str(exc)[:500])
        try:
            from shared.orchestration import trust
            await trust.take_back(action, "one failed when it was carried out")
        except Exception as err:  # noqa: BLE001
            logger.warning("HITL: trust in %s not taken back: %s", action, err)
        try:
            from shared.bus import get_publisher
            from shared.domain.events import DomainEvent, EventTopic
            await get_publisher().publish(DomainEvent(
                topic=EventTopic.DEAL_EXCEPTION,
                deal_id=deal_id,
                payload={
                    "source": "hitl_approval.callback",
                    "approval_id": approval_id,
                    "action": action,
                    "error": str(exc),
                    "action_required": "manual_retry_or_intervention",
                },
            ))
        except Exception:
            pass
        return None


# ---------------------------------------------------------------------------
# Reject dispatcher (soft-reject actions)
# ---------------------------------------------------------------------------

async def _rcb_refund_escrow(deal_id: str, payload: dict[str, Any]) -> dict | None:
    if not payload.get("money_back_id"):
        return await _rcb_log_only(deal_id, payload)
    from services.escrow_guard import money_back  # type: ignore[import]
    await money_back.rejected(payload["escrow_id"], payload["money_back_id"])
    return {"money_back_id": payload["money_back_id"], "refused": True}


_REJECT_CALLBACK_MAP = {
    "SEND_NEGOTIATION_EMAIL": _rcb_send_negotiation_email,
    "CONFIRM_NEGOTIATION_AGREEMENT": _rcb_confirm_negotiation_agreement,
    "SEND_DEAL_NOTIFICATION": _rcb_send_negotiation_email,  # same draft lifecycle
    "DISPATCH_RFQ": _rcb_log_only,
    "CONFIRM_SUPPLIER_SELECTION": _rcb_log_only,
    "CONFIRM_PI_ACCEPTANCE": _rcb_log_only,
    # "Not really a confirmation" — the request stays open; silence moves it on.
    "CONFIRM_SUPPLIER_ORDER": _rcb_log_only,
    "PARSE_INBOUND_EMAIL": _rcb_log_only,
    # "Not actually an acceptance" — the inspection window keeps running.
    "CONFIRM_BUYER_ACCEPTANCE": _rcb_log_only,
    # The refund is not given; the money and the deal stay where they are.
    "REFUND_ESCROW": _rcb_refund_escrow,
    # Operator does not want this buyer contacted — move to the next candidate.
    "SEND_BUYER_OUTREACH": _rcb_send_buyer_outreach,
    # Prospect stays open: no offer sent / pair not taken — the board keeps the rest.
    "SEND_INDICATIVE_OFFER": _rcb_log_only,
    "SEND_BEST_AND_FINAL": _rcb_log_only,
    "CONFIRM_MATCH": _rcb_confirm_match,
    "CONFIRM_DEAL_COMPOSITION": _rcb_confirm_deal_composition,
    # The checklist needs a fix — the CHA is asked again on its thread; nothing is filed.
    "APPROVE_SB_CHECKLIST": _rcb_log_only,
    "RESERVE_SHIP_SPACE": _rcb_log_only,  # the freight is then booked after the loading
}

SOFT_REJECT_ACTIONS: frozenset[str] = frozenset(_REJECT_CALLBACK_MAP)
"""Actions whose REJECT is a routine operator decision, not a blocked deal
(no DEAL_EXCEPTION). Money/commitment actions (PO, freight, customs, payout,
tranche release, exception resolution) and CONFIRM_COUNTERPARTY_RISK ("do not
trade with this buyer") stay hard rejects."""


async def execute_reject_callback(
    action: str,
    deal_id: str,
    callback_payload: dict[str, Any],
    approval_id: str,
) -> dict | None:
    """Execute the reject handler for a soft-reject action.

    Unlike ``execute_callback``, failures here are logged only — no
    DEAL_EXCEPTION is emitted because the rejection itself was intentional.
    """
    handler = _REJECT_CALLBACK_MAP.get(action)
    if handler is None:
        return None

    try:
        result = await handler(deal_id, callback_payload)
        logger.info(
            "HITL: reject callback %s executed for deal %s approval %s → %s",
            action, deal_id, approval_id, result,
        )
        return result
    except Exception as exc:
        logger.error(
            "HITL: reject callback %s failed for deal %s approval %s: %s",
            action, deal_id, approval_id, exc,
        )
        return None
