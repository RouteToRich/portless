"""Work a stopped host left half done: found and finished, or handed to a person.

- An approved gate whose action never reported back → the gate says so and can be run again by staff
  (``POST /hitl-approval/approvals/{id}/retry``). Never run again by itself: it may have moved money.
- A payout saved but never confirmed as sent, a tranche claimed but not released → a person checks the
  provider first.
- An inbound e-mail saved but not read to its end → read again.
"""
from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone
from typing import Any

logger = logging.getLogger(__name__)

AFTER = timedelta(minutes=15)
_MONTH = 30 * 86400.0


def _aware(dt: Any) -> datetime | None:
    if not isinstance(dt, datetime):
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


async def _tell(deal_id: str, key: str, stage: str, error: str, extra: dict[str, Any]) -> bool:
    from shared import leader_lock
    if not await leader_lock.once(f"raised:{key}", _MONTH):
        return False
    from shared.bus import get_publisher
    from shared.domain.events import DomainEvent, EventTopic
    await get_publisher().publish(DomainEvent(topic=EventTopic.DEAL_EXCEPTION, deal_id=deal_id, payload={
        "source": "recovery", "stage": stage, "error": error, **extra}))
    return True


async def lost_callbacks(now: datetime) -> int:
    from services.hitl_approval import service as hitl
    n = 0
    for rec in await hitl.get_repository().list_callbacks("RUNNING"):
        if now - (_aware(rec.callback_at or rec.resolved_at) or now) < AFTER:
            continue
        if not await hitl.get_repository().set_callback(rec.approval_id, "LOST", "the server stopped before the end", "RUNNING"):
            continue
        n += 1
        await _tell(rec.deal_id, f"callback:{rec.approval_id}", f"{rec.action}:callback_lost",
                    f"{rec.action} was approved but its action did not report back — check it, then run it again",
                    {"category": "CALLBACK_FAILED", "approval_id": rec.approval_id, "action": rec.action,
                     "action_required": "check_then_retry_the_approval"})
    return n


async def lost_money_steps(now: datetime) -> int:
    from services.escrow_guard.repository import get_repository
    repo = get_repository()
    n = 0
    for p in await repo.list_payouts():
        if p.status == "REQUESTED" and not p.ext_ref and now - (_aware(p.created_at) or now) >= AFTER:
            n += await _tell(p.deal_id, f"payout:{p.payout_id}", "PAYOUT:not_confirmed_as_sent",
                             f"payout {p.payout_id} ({p.amount:,.2f} {p.currency}) was started but the provider's answer was "
                             "lost — look it up at the provider before paying again",
                             {"category": "PAYMENT_FAILED", "payout_id": p.payout_id,
                              "action_required": "check_the_provider_then_record_the_payment"})
    for hold in await repo.list_holds():
        for t in hold.tranches:
            if t.status == "PENDING" and t.claim and now - (_aware(t.claim_at) or now) >= AFTER:
                n += await _tell(hold.deal_id, f"tranche:{hold.escrow_id}:{t.tranche_id}", "TRANCHE:release_cut_off",
                                 f"the release of escrow stage {t.tranche_id} was cut off — look it up at the provider",
                                 {"category": "PAYMENT_FAILED", "escrow_id": hold.escrow_id, "tranche_id": t.tranche_id,
                                  "action_required": "check_the_provider_then_release_again"})
    return n


async def unread_mail(now: datetime) -> int:
    from services.email_processor import service as processor
    from shared import leader_lock
    n = 0
    for rec in await processor.cut_off(now - AFTER):
        if await leader_lock.once(f"mail:{rec.inbound_id}", 3600.0):
            await processor.read_again(rec)
            n += 1
    return n


async def sweep(now: datetime | None = None) -> dict[str, int]:
    now = now or datetime.now(timezone.utc)
    out: dict[str, int] = {}
    for name, job in (("callbacks", lost_callbacks), ("money", lost_money_steps), ("mail", unread_mail)):
        try:
            out[name] = await job(now)
        except Exception as exc:  # noqa: BLE001 - the other checks still run
            logger.error("Recovery: %s failed: %s", name, exc)
    return out
