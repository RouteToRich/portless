"""Take a deal's next step again (``POST /deals/{id}/resume``, "Continue" in the console).

Every step is started once, by the event that opened it. When that step was held back (a compliance
hold, an exposure limit, no supplier left), failed at a provider, or its gate was rejected, nothing
starts it again once the cause is gone. This runs the step of the deal's current status again. The
steps are idempotent: what already exists is found, not made twice. A gate that was rejected or timed
out is asked again; an approved one whose action failed has its own retry.
"""
from __future__ import annotations

import logging
from typing import Any

logger = logging.getLogger(__name__)

_WAITS = {
    "PI_SENT": "waits for the buyer to accept the proforma invoice",
    "ESCROW_PENDING": "waits for the buyer's payment into the escrow",
    "PO_ISSUED": "waits for the supplier: purchase order confirmed, goods-ready date and facility address",
    "SUPPLIER_DISPATCH_READY": "waits for the inspection result",
    "QC_PASSED": "waits for the container, seal and survey record of the supervised loading",
    "IN_TRANSIT": "waits for the shipment to arrive",
    "CLEARED": "waits for the delivery, the buyer's acceptance and the payments",
}


async def _reopen_gates(deal_id: str) -> int:
    """A rejected or timed-out gate holds its key, so its step could never ask again. Free the key."""
    from services.hitl_approval.repository import get_repository
    repo = get_repository()
    n = 0
    for rec in await repo.list_by_deal(deal_id):
        key = rec.idempotency_key or ""
        if rec.status in ("REJECTED", "TIMED_OUT") and key.startswith("auto-") and "#closed-" not in key:
            await repo.save(rec.model_copy(update={"idempotency_key": f"{key}#closed-{rec.approval_id}"}))
            n += 1
    return n


async def _step(deal: Any, status: str) -> None:
    from shared.domain.events import DomainEvent, EventTopic
    from shared.orchestration import continuations as c

    async def run(handler: Any, topic: EventTopic, **payload: Any) -> None:
        await handler(DomainEvent(topic=topic, deal_id=deal.deal_id, payload={"resumed": True, **payload}))

    if status == "NEGOTIATING":
        await run(c.on_negotiation_started, EventTopic.NEGOTIATION_STARTED)
    elif status == "NEGOTIATION_AGREED":
        from agents.negotiation_agent.repository import get_repository
        from shared.orchestration import supplier_commitment
        session = await get_repository().get_session_by_deal(deal.deal_id)
        if session is None or not session.agreed_price:
            raise ValueError("no agreed price is on record for this deal")
        await supplier_commitment.reopen(deal.deal_id)
        await run(c.on_negotiation_agreed, EventTopic.NEGOTIATION_AGREED, agreed_price=session.agreed_price,
                  negotiation_id=session.negotiation_id)
    elif status == "PI_SENT":
        await run(c.on_pi_sent, EventTopic.PI_SENT)
    elif status == "PI_ACCEPTED":
        await run(c.on_pi_accepted, EventTopic.PI_ACCEPTED)
    elif status == "ESCROW_PENDING":
        from services.escrow_guard.repository import get_repository as escrows
        from services.escrow_guard.service import NEUTRAL_PROVIDERS, poll_provider
        hold = await escrows().get_hold_by_deal(deal.deal_id)
        if hold is not None and hold.ext_ref and hold.provider in NEUTRAL_PROVIDERS:
            await poll_provider(hold.escrow_id)
    elif status == "ESCROW_FUNDED":
        await run(c.on_escrow_funded, EventTopic.ESCROW_FUNDED)
    elif status == "PO_ISSUED":
        from shared.orchestration import supplier_commitment, supplier_legs
        await run(c.on_po_issued, EventTopic.PO_ISSUED)
        rec = await supplier_commitment.get(deal.deal_id)
        if not supplier_legs.is_multi(deal) and rec is not None and rec.po_ack == "acknowledged":
            await supplier_commitment.book_qc_when_ready(deal.deal_id)
    elif status == "QC_PASSED":
        await run(c.on_qc_passed, EventTopic.QC_PASSED)
    elif status == "IN_TRANSIT":
        from services.shield_link.service import list_deal_orders
        orders = [o for o in (await list_deal_orders(deal.deal_id)).orders
                  if o.order_type == "FREIGHT" and o.status not in ("FAILED", "CANCELLED")]
        o = orders[-1] if orders else None
        await run(c.on_freight_booked, EventTopic.FREIGHT_BOOKED,
                  **({"tpo_id": o.tpo_id, "provider": o.provider, "ext_ref": o.ext_ref, "vessel": o.vessel,
                      "voyage": o.voyage, "etd": o.etd, "eta": o.eta} if o else {}))
    elif status == "CLEARED":
        await run(c.on_customs_cleared, EventTopic.CUSTOMS_CLEARED)
    else:
        raise ValueError(f"a deal in {status} has no step to take again")


async def resume(deal_id: str) -> dict[str, Any]:
    from services.deals.service import get_deal
    from services.hitl_approval.service import list_approvals
    from shared.background import drain
    from shared.orchestration import kill_switch
    await kill_switch.assert_running(f"Continuing deal {deal_id}")
    deal = await get_deal(deal_id)
    before = deal.status.value
    reopened = await _reopen_gates(deal_id)
    await _step(deal, before)
    await drain(20.0)  # the events this step started: the answer shows where the deal ended up
    after = (await get_deal(deal_id)).status.value
    approvals = await list_approvals(deal_id=deal_id)
    waiting = [a.action for a in approvals if a.status == "PENDING"]
    failed = [{"approval_id": a.approval_id, "action": a.action, "error": a.callback_error} for a in approvals
              if a.callback_state in ("FAILED", "LOST")]
    if after != before:
        detail = f"moved from {before} to {after}"
    elif waiting:
        detail = "waits for a decision in Approvals: " + ", ".join(sorted(set(waiting)))
    elif failed:
        detail = "an approved action failed and can be run again: " + ", ".join(f["action"] for f in failed)
    else:
        detail = _WAITS.get(after, "did not move; the Exceptions page shows why")
    logger.info("Resume: deal %s %s (%d gate(s) asked again)", deal_id, detail, reopened)
    return {"deal_id": deal_id, "status_before": before, "status": after, "waiting_for": waiting,
            "failed_actions": failed, "gates_asked_again": reopened, "detail": detail}
