"""Deal SLA watcher — keeps a deal from silently dying while it waits on the
counterparty.

The event-driven continuations move a deal forward the moment something
happens. This sweep handles the opposite case — *nothing* happens:

  PI_SENT         the buyer never accepted the Proforma Invoice
                  → reminder emails (templated, policy-gated) every
                    ``DEAL_PI_REMINDER_AFTER_HOURS``, at most ``DEAL_REMINDER_MAX``
                  → once the PI's own ``expires_at`` passes: ``deal.exception``
                    (stage ``PI_SENT:expired``) so the Exception Resolver /
                    operator decides (re-issue, re-negotiate, cancel)
  ESCROW_PENDING  the buyer never funded the escrow
                  → same reminder cadence (``DEAL_ESCROW_REMINDER_AFTER_HOURS``)
                  → after the last reminder window: ``deal.exception``
                    (stage ``ESCROW_PENDING:unfunded``)
  PO_ISSUED       the supplier never acknowledged the Purchase Order / QC was
                  never booked → supplier reminder every
                  ``DEAL_PO_ACK_REMINDER_AFTER_HOURS`` (max ``DEAL_REMINDER_MAX``);
                  while the inspection waits for the supplier's facility address:
                  address reminder every ``DEAL_FACILITY_ADDRESS_REMINDER_AFTER_HOURS``
                  from the request, then ``PO_ISSUED:facility_address_missing``
  SUPPLIER_DISPATCH_READY  API inspection provider (QIMA) polled every
                  ``QC_POLL_MINUTES`` — a report found moves the deal; once the
                  inspection date + ``QC_REPORT_GRACE_HOURS`` passes without one →
                  supplier readiness reminder every ``DEAL_QC_READINESS_REMINDER_AFTER_HOURS``
                  (max ``DEAL_REMINDER_MAX``), then ``deal.exception``
  IN_TRANSIT      carrier-tracking poll every ``TRACKING_POLL_HOURS`` (the
                  ``apify_carrier_tracking`` actor; no-op while it is a stub)
  CLEARED         no delivery confirmation ``INSPECTION_WINDOW_FALLBACK_DAYS``
                  after clearance → the buyer's acceptance window is opened
                  anyway (the money chain must not wait forever)
  MATCHING /      buyer outreach follow-ups (``shared/orchestration/outreach``):
  NEGOTIATING     one follow-up after ``OUTREACH_FOLLOWUP_DAYS``, next candidate
                  after ``OUTREACH_NO_REPLY_DAYS`` more
  any other       no status change for ``DEAL_STALL_SLA_HOURS`` (default 7 days)
  non-terminal    → ``deal.exception`` (stage ``<STATUS>:stalled``), once per
                    (deal, status)

Reminders are idempotent through the notification email id (kind + deal +
reminder number); exceptions are de-duplicated in-process per (deal, kind) —
after a restart a still-stuck deal may be reported once more, which is the
safe direction. Negotiation-stage stalls are NOT handled here: the
negotiation agent's own stale watcher owns NEGOTIATING (follow-ups, 30-day
fail). Enabled by default; ``DEAL_WATCHER_ENABLED=false`` turns it off.
"""
from __future__ import annotations

import asyncio
import logging
import os
from datetime import datetime, timedelta, timezone
from typing import Any

from shared.domain.events import DomainEvent, EventTopic

logger = logging.getLogger(__name__)

_TERMINAL = {"PAID", "CANCELLED", "REFUNDED", "NEGOTIATION_FAILED"}
_NEGOTIATION_OWNED = {"NEGOTIATING"}  # negotiation agent's stale watcher owns these
_SKIP = _TERMINAL | _NEGOTIATION_OWNED | {"DRAFT"}

_raised: set[tuple[str, str]] = set()
"""(deal_id, kind) exceptions already emitted by this process."""

_last_tracking_poll: dict[str, datetime] = {}
"""deal_id → last carrier-tracking poll (in-process)."""


def _flag(name: str, default: str) -> str:
    return os.getenv(name, default).strip()


def enabled() -> bool:
    return _flag("DEAL_WATCHER_ENABLED", "true").lower() not in ("0", "false", "no", "off")


def _hours(name: str, default: float) -> float:
    try:
        return float(_flag(name, str(default)))
    except ValueError:
        return default


def interval_seconds() -> float:
    return _hours("DEAL_WATCHER_INTERVAL_SECONDS", 600.0)


def _reminder_max() -> int:
    try:
        return int(_flag("DEAL_REMINDER_MAX", "2"))
    except ValueError:
        return 2


def _aware(dt: datetime | None) -> datetime | None:
    if dt is None:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


async def _emit_exception(deal_id: str, kind: str, detail: str, extra: dict[str, Any]) -> bool:
    key = (deal_id, kind)
    if key in _raised:
        return False
    from shared import leader_lock
    if not await leader_lock.once(f"raised:{deal_id}:{kind}", 7 * 86400.0):
        return False  # raised by another instance; a deal still stuck is reported again after a week
    try:
        from shared.bus import get_publisher
        await get_publisher().publish(DomainEvent(
            topic=EventTopic.DEAL_EXCEPTION,
            deal_id=deal_id,
            payload={
                "source": "deal_watcher",
                "stage": kind,
                "error": detail,
                "action_required": "counterparty_silent_or_deal_stalled",
                **extra,
            },
        ))
        _raised.add(key)
        logger.warning("DealWatcher: %s for deal %s — %s", kind, deal_id, detail)
        return True
    except Exception as exc:  # noqa: BLE001
        logger.error("DealWatcher: could not emit %s for deal %s: %s", kind, deal_id, exc)
        await leader_lock.again_in(f"raised:{deal_id}:{kind}")
        return False


async def _sweep_pi_sent(deal: Any, now: datetime, counts: dict[str, int]) -> None:
    from services.dealmaker.repository import get_repository as _dm_repo  # type: ignore[import]
    from shared.orchestration import notifications

    pi = await _dm_repo().get_pi_by_deal(deal.deal_id)
    if pi is None:
        await _emit_exception(
            deal.deal_id, "PI_SENT:missing_pi",
            "deal is PI_SENT but no Proforma Invoice record exists", {},
        )
        counts["exceptions"] += 1
        return
    expires_at = _aware(getattr(pi, "expires_at", None))
    if expires_at is not None and expires_at <= now:
        if await _emit_exception(
            deal.deal_id, "PI_SENT:expired",
            f"PI {pi.pi_id} expired on {expires_at.date()} without buyer acceptance",
            {"pi_id": pi.pi_id, "expires_at": expires_at.isoformat()},
        ):
            counts["exceptions"] += 1
        return
    issued_at = _aware(getattr(pi, "issued_at", None)) or _aware(deal.updated_at) or now
    every = _hours("DEAL_PI_REMINDER_AFTER_HOURS", 48.0)
    due = int((now - issued_at).total_seconds() // (every * 3600)) if every > 0 else 0
    if 1 <= due <= _reminder_max():
        if await notifications.notify_pi_reminder(deal, pi, due):
            counts["reminders"] += 1


async def _sweep_escrow_pending(deal: Any, now: datetime, counts: dict[str, int]) -> None:
    from services.escrow_guard.repository import get_repository as _eg_repo  # type: ignore[import]
    from shared.orchestration import notifications

    hold = await _eg_repo().get_hold_by_deal(deal.deal_id)
    if hold is None:
        await _emit_exception(
            deal.deal_id, "ESCROW_PENDING:missing_escrow",
            "deal is ESCROW_PENDING but no escrow record exists", {},
        )
        counts["exceptions"] += 1
        return
    opened_at = _aware(getattr(hold, "created_at", None)) or _aware(deal.updated_at) or now
    every = _hours("DEAL_ESCROW_REMINDER_AFTER_HOURS", 48.0)
    due = int((now - opened_at).total_seconds() // (every * 3600)) if every > 0 else 0
    if 1 <= due <= _reminder_max():
        if await notifications.notify_escrow_reminder(deal, hold, due):
            counts["reminders"] += 1
    elif due > _reminder_max():
        if await _emit_exception(
            deal.deal_id, "ESCROW_PENDING:unfunded",
            f"escrow {hold.escrow_id} ({hold.amount} {hold.currency}) unfunded after "
            f"{_reminder_max()} reminder(s)",
            {"escrow_id": hold.escrow_id, "amount": hold.amount, "since": opened_at.isoformat(), "category": "PAYMENT_FAILED"},
        ):
            counts["exceptions"] += 1


async def _sweep_supplier_wait(
    deal: Any, status: str, now: datetime, counts: dict[str, int],
    *, every_var: str, every_default: float, kind: str, notify,
) -> None:
    """Supplier-side waits: remind the supplier on a cadence, then raise."""
    since = _aware(deal.updated_at) or now
    every = _hours(every_var, every_default)
    due = int((now - since).total_seconds() // (every * 3600)) if every > 0 else 0
    if 1 <= due <= _reminder_max():
        if await notify(deal, due):
            counts["reminders"] += 1
    elif due > _reminder_max():
        if await _emit_exception(
            deal.deal_id, f"{status}:{kind}",
            f"supplier silent in {status} for {(now - since).days} day(s) after {_reminder_max()} reminder(s)",
            {"status": status, "since": since.isoformat()},
        ):
            counts["exceptions"] += 1


async def _sweep_po_issued(deal: Any, now: datetime, counts: dict[str, int]) -> None:
    """PO issued: while the inspection waits for the supplier's facility address,
    remind the supplier about the address (not about the PO it already
    acknowledged), then raise; otherwise the PO-acknowledgement reminders."""
    from shared.orchestration import notifications, rework
    if await rework.sweep(deal, now, counts) or await _sweep_facility_address(deal, now, counts):
        return
    await _sweep_supplier_wait(
        deal, "PO_ISSUED", now, counts, every_var="DEAL_PO_ACK_REMINDER_AFTER_HOURS",
        every_default=48.0, kind="po_unacknowledged", notify=notifications.notify_po_reminder,
    )


async def _sweep_facility_address(deal: Any, now: datetime, counts: dict[str, int]) -> bool:
    """True when the deal waits for the facility address (this sweep owns it).
    Reminder every ``DEAL_FACILITY_ADDRESS_REMINDER_AFTER_HOURS`` counted from the
    request (max ``DEAL_REMINDER_MAX``), then ``PO_ISSUED:facility_address_missing``.
    An address that arrived without booking the inspection books it now."""
    from shared.orchestration import notifications, supplier_address, supplier_commitment
    try:
        rec = await supplier_commitment.get(deal.deal_id)
    except Exception as exc:  # noqa: BLE001
        logger.warning("DealWatcher: commitment read for %s failed: %s", deal.deal_id, exc)
        return False
    if rec is None or rec.facility_address_status != "awaiting" or not supplier_address.required():
        return False
    known, complete = await supplier_address.current(deal.deal_id)
    if complete:
        try:
            if await supplier_commitment.address_known(deal.deal_id) is not None:
                counts["qc_booked"] = counts.get("qc_booked", 0) + 1
        except Exception as exc:  # noqa: BLE001
            logger.error("DealWatcher: booking after the facility address failed for %s: %s", deal.deal_id, exc)
        return True
    since = _aware(rec.facility_address_asked_at) or _aware(deal.updated_at) or now
    every = _hours("DEAL_FACILITY_ADDRESS_REMINDER_AFTER_HOURS", 48.0)
    due = int((now - since).total_seconds() // (every * 3600)) if every > 0 else 0
    if 1 <= due <= _reminder_max():
        if await notifications.notify_facility_address_reminder(deal, due, known):
            counts["reminders"] += 1
    elif due > _reminder_max():
        if await _emit_exception(
            deal.deal_id, "PO_ISSUED:facility_address_missing",
            f"supplier has not sent its facility address {(now - since).days} day(s) after the request and "
            f"{_reminder_max()} reminder(s); the inspection cannot be booked",
            {"status": "PO_ISSUED", "since": since.isoformat(), "known_address": known, "category": "QC_FAILED",
             "action": "get the address by phone and set it with PATCH /deals/{id}/parties/supplier"},
        ):
            counts["exceptions"] += 1
    return True


async def _sweep_dispatch_ready(deal: Any, now: datetime, counts: dict[str, int]) -> None:
    """Inspection booked: poll an API provider (QIMA) for the order status and
    report (every ``QC_POLL_MINUTES``); remind the supplier only once the
    inspection date plus ``QC_REPORT_GRACE_HOURS`` has passed without a result."""
    from shared.orchestration import notifications, qc_schedule, qc_status, rework
    order = None
    await qc_status.sync(deal.deal_id)  # time-based: OVERDUE once the report is late
    if await rework.sweep(deal, now, counts):
        return
    await _sweep_ship_space(deal, now, counts)
    try:
        from services.shield_link import qc as shield_qc  # type: ignore[import]
        from services.shield_link.repository import get_repository as sl_repo  # type: ignore[import]
        polled = await shield_qc.poll_qc(deal.deal_id)
        if any(o.get("result") in ("PASS", "FAIL") for o in polled.get("orders") or []):
            counts["qc_results"] = counts.get("qc_results", 0) + 1
            return
        orders = [o for o in await sl_repo().list_by_deal(deal.deal_id)
                  if o.order_type == "QC" and o.status not in ("CANCELLED", "FAILED") and o.qc_result not in ("PASS", "FAIL")]
        order = max(orders, key=lambda o: o.created_at) if orders else None
    except Exception as exc:  # noqa: BLE001
        logger.warning("DealWatcher: QC poll for %s failed: %s", deal.deal_id, exc)
    inspection = qc_schedule.to_date(order.inspection_date) if order is not None else None
    if inspection is not None:
        due = datetime(inspection.year, inspection.month, inspection.day, tzinfo=timezone.utc) + timedelta(
            hours=24 + qc_schedule.report_grace_hours())
        if now < due:
            return
        if await _emit_exception(
            deal.deal_id, f"SUPPLIER_DISPATCH_READY:report_overdue:{order.tpo_id}",
            f"{str(order.provider).upper()} inspection of {inspection.isoformat()}: no report {(now.date() - inspection).days} days later",
            {"status": "SUPPLIER_DISPATCH_READY", "category": "QC_FAILED", "tpo_id": order.tpo_id,
             "action_required": "ask_the_inspector_for_the_report_or_move_the_inspection"},
        ):
            counts["exceptions"] += 1
    await _sweep_supplier_wait(
        deal, "SUPPLIER_DISPATCH_READY", now, counts, every_var="DEAL_QC_READINESS_REMINDER_AFTER_HOURS",
        every_default=72.0, kind="inspection_overdue", notify=notifications.notify_qc_readiness_reminder,
    )


async def _sweep_ship_space(deal: Any, now: datetime, counts: dict[str, int]) -> None:
    try:
        from services.shield_link import space  # type: ignore[import]
        if done := await space.check(deal, now):
            counts[f"ship_space_{done}"] = counts.get(f"ship_space_{done}", 0) + 1
    except Exception as exc:  # noqa: BLE001
        logger.warning("DealWatcher: ship space of %s not checked: %s", deal.deal_id, exc)


async def _sweep_in_transit(deal: Any, now: datetime, counts: dict[str, int]) -> None:
    """Poll the carrier for the container; the generic stall SLA still applies.
    A carrier booking (Maersk) is read through its own API every
    ``FREIGHT_POLL_MINUTES``; a forwarder booking uses the tracking actor."""
    if await _carrier_sync(deal, counts):
        await _sweep_transit_silence(deal, now, counts)
        return
    every = _hours("TRACKING_POLL_HOURS", 12.0)
    last = _last_tracking_poll.get(deal.deal_id)
    if last is None or now - last >= timedelta(hours=every):
        _last_tracking_poll[deal.deal_id] = now
        from shared import leader_lock
        if not await leader_lock.once(f"tracking:{deal.deal_id}", every * 3600.0 * 0.95):
            await _sweep_transit_silence(deal, now, counts)
            return
        try:
            from services.shield_link.service import poll_tracking  # type: ignore[import]
            result = await poll_tracking(deal.deal_id)
            if result.get("status") == "ok":
                counts["tracking_updates"] = counts.get("tracking_updates", 0) + 1
                logger.info("DealWatcher: tracking → %s for deal %s", result.get("milestone"), deal.deal_id)
        except Exception as exc:  # noqa: BLE001
            logger.warning("DealWatcher: tracking poll failed for %s: %s", deal.deal_id, exc)
    await _sweep_transit_silence(deal, now, counts)


async def _sweep_transit_silence(deal: Any, now: datetime, counts: dict[str, int]) -> None:
    """A ship at sea sends nothing for weeks, and that is fine until its arrival date. Silence before
    the departure, or after the arrival date, for longer than the stall SLA is a freight delay."""
    from shared.orchestration import qc_schedule
    order = None
    try:
        from services.shield_link.repository import get_repository as sl_repo  # type: ignore[import]
        orders = [o for o in await sl_repo().list_by_deal(deal.deal_id)
                  if o.order_type == "FREIGHT" and o.status not in ("CANCELLED", "FAILED")]
        order = max(orders, key=lambda o: o.created_at) if orders else None
    except Exception as exc:  # noqa: BLE001
        logger.warning("DealWatcher: freight orders of %s not read: %s", deal.deal_id, exc)
    since = _aware(deal.updated_at)
    if since is None:
        return
    if order is not None:
        eta = qc_schedule.to_date(order.eta)
        if order.last_milestone == "DEPARTED" and eta is not None and now.date() <= eta + timedelta(days=2):
            return  # at sea, not late
        heard = [_aware(order.last_milestone_at)]
        for event in order.tracking_events or []:
            try:
                heard.append(_aware(datetime.fromisoformat(str(event.get("at") or "").replace("Z", "+00:00"))))
            except ValueError:
                continue
        since = max([since, *(h for h in heard if h is not None)])
    sla = _hours("DEAL_STALL_SLA_HOURS", 168.0)
    if now - since >= timedelta(hours=sla) and await _emit_exception(
        deal.deal_id, "IN_TRANSIT:stalled",
        f"no news from the carrier for {(now - since).days} day(s)" + (f" (booking {order.ext_ref})" if order is not None else ""),
        {"status": "IN_TRANSIT", "since": since.isoformat(), "category": "FREIGHT_DELAY"},
    ):
        counts["exceptions"] += 1


async def _carrier_sync(deal: Any, counts: dict[str, int]) -> bool:
    """True when the deal has a carrier booking (read here when due)."""
    try:
        from services.shield_link import freight  # type: ignore[import]
        result = await freight.sync_deal(deal.deal_id, force=False)
    except Exception as exc:  # noqa: BLE001
        logger.warning("DealWatcher: carrier read failed for %s: %s", deal.deal_id, exc)
        return False
    if result.get("status") == "no_booking":
        return False
    if result.get("milestone"):
        counts["tracking_updates"] = counts.get("tracking_updates", 0) + 1
    return True


async def _sweep_cleared(deal: Any, now: datetime, counts: dict[str, int]) -> None:
    """Delivery never confirmed: open the acceptance window after the fallback
    period so the final tranche and the supplier's balance are not stuck.
    A carrier booking keeps being read until the container is delivered."""
    await _carrier_sync(deal, counts)
    try:
        from services.escrow_guard.repository import get_repository as _eg_repo  # type: ignore[import]
        hold = await _eg_repo().get_hold_by_deal(deal.deal_id)
    except Exception as exc:  # noqa: BLE001
        logger.warning("DealWatcher: escrow lookup failed for %s: %s", deal.deal_id, exc)
        hold = None
    if hold is None or hold.status not in ("FUNDED", "RELEASED"):
        await _sweep_generic(deal, "CLEARED", now, counts)
        return
    pending_final = [t for t in (hold.tranches or []) if t.trigger == "ACCEPTED" and t.status == "PENDING"]
    if hold.inspection_deadline is None and pending_final:
        since = _aware(deal.updated_at)
        days = _hours("INSPECTION_WINDOW_FALLBACK_DAYS", 21.0)
        if since is not None and now - since >= timedelta(days=days):
            try:
                from services.escrow_guard.service import open_inspection_window  # type: ignore[import]
                await open_inspection_window(
                    hold.escrow_id, trigger="fallback",
                    reason=f"no delivery confirmation {int(days)} days after customs clearance", now=now,
                )
                counts["window_fallbacks"] = counts.get("window_fallbacks", 0) + 1
                logger.warning("DealWatcher: inspection window opened by fallback for deal %s", deal.deal_id)
            except Exception as exc:  # noqa: BLE001
                logger.error("DealWatcher: window fallback failed for %s: %s", deal.deal_id, exc)
        return  # the escrow timeline owns this deal until the window closes
    if hold.inspection_deadline is not None and pending_final:
        return  # window running — the escrow watcher auto-releases on lapse
    await _sweep_generic(deal, "CLEARED", now, counts)


async def _sweep_generic(deal: Any, status: str, now: datetime, counts: dict[str, int]) -> None:
    since = _aware(deal.updated_at)
    if since is None:
        return
    sla = _hours("DEAL_STALL_SLA_HOURS", 168.0)
    if now - since >= timedelta(hours=sla):
        if await _emit_exception(
            deal.deal_id, f"{status}:stalled",
            f"deal unchanged in {status} for {(now - since).days} day(s) (SLA {sla:.0f}h)",
            {"status": status, "since": since.isoformat()},
        ):
            counts["exceptions"] += 1


def _composition_keeps_open(deal: Any) -> bool:
    try:
        from shared.orchestration import composition
        return composition.keeps_open(deal)
    except Exception:  # noqa: BLE001
        return False


_DAY, _WEEK, _MONTH = 20.0, 6.5 * 24, 29.0 * 24


async def _once(label: str, hours: float, job: Any) -> Any:
    """Run a daily / weekly / monthly job once for all instances. The jobs also keep the date in
    memory, but a serverless instance starts with that empty and would run (and pay for) them again.
    Not due or switched off (None) keeps the turn; a failed job, or one without its source yet, is
    tried again a day later."""
    from shared import leader_lock
    if not await leader_lock.once(f"job:{label}", hours * 3600.0):
        return None
    try:
        res = await job()
    except BaseException:  # also cut off by the caller's time limit
        await leader_lock.again_in(f"job:{label}", min(hours, _DAY) * 3600.0)
        raise
    if res is None:
        await leader_lock.again_in(f"job:{label}")
    elif isinstance(res, dict) and res.get("stub"):
        await leader_lock.again_in(f"job:{label}", min(hours, _DAY) * 3600.0)
    return res


async def _open_deals() -> list[Any] | None:
    try:
        from services.deals.repository import get_repository  # type: ignore[import]
        return await get_repository().list_active(limit=1000)
    except Exception as exc:  # noqa: BLE001
        logger.error("DealWatcher: could not list deals: %s", exc)
        return None


async def sweep_data_jobs(now: datetime | None = None, *, deals: list[Any] | None = None,
                          counts: dict[str, int] | None = None) -> dict[str, int]:
    """The daily / weekly / monthly readers of outside sources. Slow by nature: on a serverless host
    they have a turn of their own (watch_tick.py), so a slow website never delays a deal."""
    counts = {} if counts is None else counts
    if not enabled():
        return counts
    from shared.orchestration import kill_switch
    if await kill_switch.is_paused():
        return counts
    now = now or datetime.now(timezone.utc)
    if deals is None:
        deals = await _open_deals() or []
    # DGFT / CBIC notices read once a day and matched to the catalogue (regulatory_watch.py),
    # and the country-risk feed applied (country_profiles.py).
    try:
        from shared.orchestration import regulatory_watch
        res = await _once("regulatory_watch", _DAY, lambda: regulatory_watch.daily(now))
        if res and res.get("hits"):
            counts["regulatory_hits"] = len(res["hits"])
    except Exception as exc:  # noqa: BLE001
        logger.error("DealWatcher: regulatory watch failed: %s", exc)
    try:
        from shared import country_profiles
        if os.getenv("COUNTRY_RISK_FEED_URL", "").strip() and now.hour >= 2:
            res = await _once("country_risk_feed", _DAY, country_profiles.refresh_from_feed)
            if res and res.get("changed"):
                counts["country_risk_changed"] = len(res["changed"])
    except Exception as exc:  # noqa: BLE001
        logger.error("DealWatcher: country risk feed failed: %s", exc)

    # Reference exchange rates: refreshed from the published feed once a day (fx_rates.py).
    try:
        from shared import fx_rates
        res = await _once("fx_rates", _DAY, lambda: fx_rates.daily_refresh(now))
        if res and res.get("recorded"):
            counts["fx_rates_refreshed"] = len(res["recorded"])
    except Exception as exc:  # noqa: BLE001
        logger.error("DealWatcher: FX reference refresh failed: %s", exc)

    # Data jobs (each off by its own switch, and an actor slot only once that actor is built):
    # Gulf peg check (monthly), destination requirements (monthly ITP / weekly ePing), import refusals,
    # PortLess registrations at their source, buy requests, customs agents' licences, courier AWBs, mission reminders.
    data_jobs = (
        ("fx_peg_check", "shared.fx_rates", "monthly_peg_check", _MONTH),
        ("destination_itp", "shared.orchestration.destination_rules", "monthly", _MONTH),
        ("destination_eping", "shared.orchestration.destination_rules", "weekly", _WEEK),
        ("refusals", "shared.orchestration.refusals", "daily", _DAY),
        ("registration_checks", "shared.orchestration.registration_checks", "monthly", _MONTH),
        ("demand_leads", "shared.orchestration.demand_leads", "daily", _DAY),
        ("india_exports", "services.trade_min.india_exports", "monthly", _MONTH),
        ("directory_sources", "services.trade_min.directory_sources", "weekly", _WEEK),
        ("profit_inputs", "services.trade_min.profit_inputs", "weekly", _DAY),
        ("freight_procurement", "shared.orchestration.freight_procurement", "sweep", 0.0),
        ("shared_booking", "shared.orchestration.shared_booking", "sweep", 0.0),
        ("country_feeds", "shared.country_feeds", "daily", _DAY),
        ("india_lists", "shared.orchestration.india_lists", "daily", _DAY),
        ("customs_agents", "shared.orchestration.cha", "check_notices", _DAY),
    )
    import importlib
    from shared.hosting import serverless
    for label, module, fn, hours in data_jobs:
        if label == "profit_inputs" and serverless():
            continue  # starts a task of its own; there the scheduled scans refresh the prices
        try:
            job = getattr(importlib.import_module(module), fn)
            res = await (_once(label, hours, lambda job=job: job(now)) if hours else job(now))
            if res and not res.get("stub"):
                counts[label] = 1
        except Exception as exc:  # noqa: BLE001
            logger.error("DealWatcher: %s failed: %s", label, exc)
    if os.getenv("DATA_JOBS_ENABLED", "true").strip().lower() not in ("0", "false", "no", "off"):
        try:
            from shared.orchestration import gov_leads, samples
            res = await samples.poll_couriers(deals)
            if res.get("delivered"):
                counts["samples_delivered"] = len(res["delivered"])
            reminded = await gov_leads.reminders(now)
            if reminded:
                counts["mission_reminders"] = len(reminded)
        except Exception as exc:  # noqa: BLE001
            logger.error("DealWatcher: courier / mission jobs failed: %s", exc)
    return counts


async def sweep_stalled_deals(now: datetime | None = None, *, data_jobs: bool = True) -> dict[str, int]:
    """One pass over every non-terminal deal. Returns counters for logging/tests."""
    counts = {"scanned": 0, "reminders": 0, "exceptions": 0}
    if not enabled():
        return counts
    from shared.orchestration import kill_switch
    if await kill_switch.is_paused():
        return counts
    now = now or datetime.now(timezone.utc)
    deals = await _open_deals()
    if deals is None:
        return counts

    for deal in deals:
        status = deal.status.value if hasattr(deal.status, "value") else str(deal.status)
        if status in _SKIP:
            continue
        counts["scanned"] += 1
        try:
            if status == "QC_PASSED":  # the goods wait for their ship
                await _sweep_ship_space(deal, now, counts)
            if status == "PI_SENT":
                await _sweep_pi_sent(deal, now, counts)
            elif status == "ESCROW_PENDING":
                await _sweep_escrow_pending(deal, now, counts)
            elif status == "PO_ISSUED":
                await _sweep_po_issued(deal, now, counts)
            elif status == "SUPPLIER_DISPATCH_READY":
                await _sweep_dispatch_ready(deal, now, counts)
            elif status == "IN_TRANSIT":
                await _sweep_in_transit(deal, now, counts)
            elif status == "CLEARED":
                await _sweep_cleared(deal, now, counts)
            elif status in ("DRAFT", "MATCHING") and _parked(deal, now):
                continue  # parked from the desk: no reminders, no stall exception
            elif status == "MATCHING" and _outreach_owns(deal):
                continue  # the buyer funnel's own follow-up cadence applies
            elif status in ("DRAFT", "MATCHING") and _composition_keeps_open(deal):
                continue  # live offers on both sides: the composition agent decides, not the stall clock
            else:
                await _sweep_generic(deal, status, now, counts)
        except Exception as exc:  # noqa: BLE001 — one bad deal must not stop the sweep
            logger.error("DealWatcher: sweep failed for deal %s (%s): %s", deal.deal_id, status, exc)

    # Firm order requests nobody answered in time → the next-ranked supplier.
    try:
        from shared.orchestration import supplier_commitment
        moved = await supplier_commitment.sweep(now)
        if moved:
            counts["supplier_standby"] = moved
    except Exception as exc:  # noqa: BLE001
        logger.error("DealWatcher: supplier confirmation sweep failed: %s", exc)

    # Deal composition (todo 13.1-13.4): firm-offer validity, silent supplier legs, near-expiry
    # re-runs, and per-leg reminders after the PO.
    try:
        from shared.orchestration import composition, firm_offers, supplier_legs
        for name, res in (("firm_offers", await firm_offers.sweep(now)), ("composition", await composition.sweep(now)),
                          ("legs", await supplier_legs.sweep(now))):
            for key, value in res.items():
                if value:
                    counts[f"{name}_{key}"] = value
    except Exception as exc:  # noqa: BLE001
        logger.error("DealWatcher: composition sweeps failed: %s", exc)

    # Outreach / RFQ e-mails that failed in transport: retried on the back-off schedule.
    try:
        from shared.orchestration import send_retry
        for key, value in (await send_retry.sweep(now)).items():
            counts[f"send_retry_{key}"] = value
    except Exception as exc:  # noqa: BLE001
        logger.error("DealWatcher: send retries failed: %s", exc)

    # Prospects untouched for PROSPECT_RETENTION_DAYS (once a day, when enabled).
    try:
        from shared.orchestration import prospect_cleanup
        res = await _once("prospect_cleanup", _DAY, lambda: prospect_cleanup.daily(now))
        if res and res.get("closed"):
            counts["prospects_closed"] = len(res["closed"])
    except Exception as exc:  # noqa: BLE001
        logger.error("DealWatcher: prospect clean-up failed: %s", exc)

    # Buyers near their usual next order: a priced repeat offer behind its gate (reorder_agent.py).
    try:
        from shared.orchestration import reorder_agent
        res = await reorder_agent.sweep(now)
        if res.get("offered"):
            counts["reorders_offered"] = res["offered"]
    except Exception as exc:  # noqa: BLE001
        logger.error("DealWatcher: reorder agent failed: %s", exc)

    # Standing orders due today (standing_orders.py).
    try:
        from shared.orchestration import standing_orders
        for key, value in (await standing_orders.sweep(now)).items():
            if value:
                counts[f"standing_orders_{key}"] = value
    except Exception as exc:  # noqa: BLE001
        logger.error("DealWatcher: standing orders failed: %s", exc)

    # Export proceeds past RBI's time limit (realisation.py).
    try:
        from shared.orchestration import realisation
        overdue = await _once("realisation_overdue", _DAY, realisation.raise_overdue)
        if overdue:
            counts["realisation_overdue"] = overdue
    except Exception as exc:  # noqa: BLE001
        logger.error("DealWatcher: export proceeds not checked: %s", exc)

    # Requests from the public page nobody confirmed, or refused, are deleted (buyer_requests.py).
    try:
        from services.portal import buyer_requests  # type: ignore[import]
        gone = await _once("buyer_requests_clean_up", _DAY, lambda: buyer_requests.clean_up(now))
        if gone:
            counts["buyer_requests_deleted"] = gone
    except Exception as exc:  # noqa: BLE001
        logger.error("DealWatcher: clean-up of buyer requests failed: %s", exc)

    # Interested buyer, no supplier quote after the stall period: widen the RFQ (sourcing_agent.py).
    try:
        from shared.orchestration import sourcing_agent
        res = await sourcing_agent.sweep(now)
        if res.get("asked"):
            counts["sourcing_widened"] = res["asked"]
    except Exception as exc:  # noqa: BLE001
        logger.error("DealWatcher: sourcing agent failed: %s", exc)

    # Supplier quotes about to expire: ask for a reconfirmation; unanswered ones expire.
    try:
        from shared.orchestration import quote_reconfirm
        for key, value in (await quote_reconfirm.sweep(now)).items():
            if value:
                counts[f"quote_reconfirm_{key}"] = value
    except Exception as exc:  # noqa: BLE001
        logger.error("DealWatcher: quote reconfirmation failed: %s", exc)

    # Containers at the port of discharge near the end of their free days (demurrage.py).
    try:
        from shared.orchestration import demurrage
        warned = await demurrage.sweep(deals, now)
        if warned:
            counts["demurrage_warnings"] = warned
    except Exception as exc:  # noqa: BLE001
        logger.error("DealWatcher: demurrage check failed: %s", exc)

    # Shipments the insurer was not told about yet (cargo_cover.py).
    try:
        from shared.orchestration import cargo_cover
        insured = await cargo_cover.sweep(deals)
        if insured:
            counts["shipments_insured"] = insured
    except Exception as exc:  # noqa: BLE001
        logger.error("DealWatcher: insurance check failed: %s", exc)

    # Buyer outreach follow-ups (MATCHING / NEGOTIATING deals waiting for a buyer).
    try:
        from shared.orchestration import outreach
        oc = await outreach.sweep_followups(now)
        for key in ("followups", "no_reply", "advanced"):
            if oc.get(key):
                counts[f"outreach_{key}"] = oc[key]
    except Exception as exc:  # noqa: BLE001
        logger.error("DealWatcher: outreach follow-ups failed: %s", exc)

    if data_jobs:
        await sweep_data_jobs(now, deals=deals, counts=counts)

    if any(v for k, v in counts.items() if k != "scanned"):
        logger.info("DealWatcher: %s", counts)
    return counts


def _parked(deal: Any, now: datetime) -> bool:
    from shared.orchestration.prospect_actions import is_parked
    return is_parked(deal, now)


def _outreach_owns(deal: Any) -> bool:
    try:
        from shared.orchestration import outreach
        return outreach.waiting_for_buyer(deal)
    except Exception:  # noqa: BLE001
        return False


async def run_deal_watcher() -> None:
    """Background loop started from the app lifespan; cancelled on shutdown."""
    if not enabled():
        logger.info("DealWatcher: disabled (DEAL_WATCHER_ENABLED=false)")
        return
    logger.info("DealWatcher: started (every %.0fs)", interval_seconds())
    while True:
        try:
            await asyncio.sleep(interval_seconds())
            from shared import leader_lock
            if not await leader_lock.acquire("deal_watcher", ttl_seconds=interval_seconds() * 3):
                continue  # another instance runs the sweep
            await sweep_stalled_deals()
            from shared import heartbeat
            await heartbeat.beat("deal_watcher", interval_seconds())
        except asyncio.CancelledError:
            logger.info("DealWatcher: stopped")
            return
        except Exception as exc:  # noqa: BLE001 — never let the watcher die
            logger.warning("DealWatcher: tick failed: %s", exc)


def reset_for_tests() -> None:
    _raised.clear()
    _last_tracking_poll.clear()
