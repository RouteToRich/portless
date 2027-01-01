"""Deal watcher: what happens when a setting is wrong, a store or a partner fails, another copy of the
app was first, or a side job has something to report (shared/orchestration/deal_watcher.py)."""
from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from services.deals.repository import InMemoryFallbackRepository
from services.deals.schemas import DealRecord, DealStatus
from shared import leader_lock
from shared.orchestration import deal_watcher as dw

NOW = datetime(2026, 10, 19, 12, 0, tzinfo=UTC)
ORCH = "shared.orchestration."


def _deal(status: DealStatus, age_hours: float, deal_id: str = "D1") -> DealRecord:
    ts = NOW - timedelta(hours=age_hours)
    return DealRecord(deal_id=deal_id, operator_id="op", org_id="o", hs_code="1006", market="DE",
                      status=status, created_at=ts, updated_at=ts)


@pytest.fixture
def world(monkeypatch):
    dw.reset_for_tests()
    repo = InMemoryFallbackRepository()
    monkeypatch.setattr("services.deals.repository._repository", repo)
    w = SimpleNamespace(repo=repo, published=[], broken_bus=False, hold=None, pi=None, freight=[], commitment=None)

    class Bus:
        async def publish(self, event):
            if w.broken_bus:
                raise RuntimeError("bus down")
            w.published.append(event)

    monkeypatch.setattr("shared.bus.get_publisher", lambda: Bus())
    w.escrow_repo = SimpleNamespace(get_hold_by_deal=AsyncMock(side_effect=lambda _id: w.hold))
    monkeypatch.setattr("services.escrow_guard.repository.get_repository", lambda: w.escrow_repo)
    monkeypatch.setattr("services.dealmaker.repository.get_repository",
                        lambda: SimpleNamespace(get_pi_by_deal=AsyncMock(side_effect=lambda _id: w.pi)))
    monkeypatch.setattr("services.shield_link.repository.get_repository",
                        lambda: SimpleNamespace(list_by_deal=AsyncMock(side_effect=lambda _id: w.freight)))
    monkeypatch.setattr(ORCH + "rework.sweep", AsyncMock(return_value=False))
    monkeypatch.setattr(ORCH + "qc_status.sync", AsyncMock())
    monkeypatch.setattr("services.shield_link.space.check", AsyncMock(return_value=None))
    monkeypatch.setattr("services.shield_link.qc.poll_qc", AsyncMock(return_value={"orders": []}))
    monkeypatch.setattr(ORCH + "supplier_commitment.get", AsyncMock(side_effect=lambda _id: w.commitment))
    w.carrier = AsyncMock(return_value={"status": "no_booking"})
    monkeypatch.setattr("services.shield_link.freight.sync_deal", w.carrier)
    w.tracking = AsyncMock(return_value={"status": "stub"})
    monkeypatch.setattr("services.shield_link.service.poll_tracking", w.tracking)
    w.notices = {}
    for name in ("pi", "escrow", "po", "facility_address", "qc_readiness"):
        w.notices[name] = AsyncMock(return_value=f"EMAIL-{name}")
        monkeypatch.setattr(f"{ORCH}notifications.notify_{name}_reminder", w.notices[name])
    for var in ("DEAL_WATCHER_ENABLED", "DEAL_REMINDER_MAX", "DEAL_STALL_SLA_HOURS", "DEAL_PI_REMINDER_AFTER_HOURS",
                "DEAL_ESCROW_REMINDER_AFTER_HOURS", "TRACKING_POLL_HOURS", "INSPECTION_WINDOW_FALLBACK_DAYS",
                "DEAL_WATCHER_INTERVAL_SECONDS", "COUNTRY_RISK_FEED_URL"):
        monkeypatch.delenv(var, raising=False)
    yield w
    dw.reset_for_tests()


def _stages(w) -> list[str]:
    return [e.payload["stage"] for e in w.published]


def _hold(**kw):
    base = dict(escrow_id="ESC-1", amount=30000.0, currency="USD", created_at=NOW - timedelta(hours=60),
                status="FUNDED", tranches=[SimpleNamespace(trigger="ACCEPTED", status="PENDING")], inspection_deadline=None)
    base.update(kw)
    return SimpleNamespace(**base)


# ── settings, exceptions once ────────────────────────────────────────────────

async def test_a_setting_that_is_not_a_number_falls_back_to_the_default(world, monkeypatch):
    monkeypatch.setenv("DEAL_STALL_SLA_HOURS", "one week")
    monkeypatch.setenv("DEAL_REMINDER_MAX", "two")
    await world.repo.save(_deal(DealStatus.QC_PASSED, 167, "young"))
    await world.repo.save(_deal(DealStatus.QC_PASSED, 169, "old"))
    await world.repo.save(_deal(DealStatus.ESCROW_PENDING, 150, "unpaid"))
    world.hold = _hold(created_at=NOW - timedelta(hours=145))  # third window: after two reminders
    await dw.sweep_stalled_deals(NOW, data_jobs=False)
    assert {(e.deal_id, e.payload["stage"]) for e in world.published} == {
        ("old", "QC_PASSED:stalled"), ("unpaid", "ESCROW_PENDING:unfunded")}


def _awaiting():
    return SimpleNamespace(facility_address_status="awaiting", facility_address_asked_at=NOW - timedelta(days=10))


def _inspection():
    return SimpleNamespace(order_type="QC", status="CONFIRMED", qc_result=None, created_at=NOW, provider="qima",
                           inspection_date=(NOW - timedelta(days=20)).date().isoformat(), tpo_id="TPO-1")


STUCK = [
    (DealStatus.QC_PASSED, {}, ["QC_PASSED:stalled"]),
    (DealStatus.ESCROW_PENDING, {"hold": _hold(created_at=NOW - timedelta(days=10))}, ["ESCROW_PENDING:unfunded"]),
    (DealStatus.PO_ISSUED, {}, ["PO_ISSUED:po_unacknowledged"]),
    (DealStatus.PO_ISSUED, {"commitment": _awaiting()}, ["PO_ISSUED:facility_address_missing"]),
    (DealStatus.SUPPLIER_DISPATCH_READY, {"freight": [_inspection()]},
     ["SUPPLIER_DISPATCH_READY:report_overdue:TPO-1", "SUPPLIER_DISPATCH_READY:inspection_overdue"]),
]


@pytest.mark.parametrize(("status", "facts", "stages"), STUCK)
async def test_a_stuck_deal_is_raised_by_one_copy_of_the_app_only(world, monkeypatch, status, facts, stages):
    monkeypatch.setattr(ORCH + "supplier_address.required", lambda: True)
    monkeypatch.setattr(ORCH + "supplier_address.current", AsyncMock(return_value=(None, False)))
    for k, v in facts.items():
        setattr(world, k, v)
    await world.repo.save(_deal(status, 24 * 12))
    monkeypatch.setattr(leader_lock, "once", AsyncMock(return_value=False))  # another copy told someone
    assert (await dw.sweep_stalled_deals(NOW, data_jobs=False))["exceptions"] == 0 and world.published == []
    monkeypatch.setattr(leader_lock, "once", AsyncMock(return_value=True))
    assert (await dw.sweep_stalled_deals(NOW, data_jobs=False))["exceptions"] == len(stages)
    assert _stages(world) == stages


async def test_an_exception_that_could_not_be_published_is_tried_again(world, monkeypatch):
    again = AsyncMock()
    monkeypatch.setattr(leader_lock, "again_in", again)
    await world.repo.save(_deal(DealStatus.QC_PASSED, 24 * 12))
    world.broken_bus = True
    assert (await dw.sweep_stalled_deals(NOW, data_jobs=False))["exceptions"] == 0
    assert "raised:D1:QC_PASSED:stalled" in [c.args[0] for c in again.await_args_list]
    world.broken_bus = False
    assert (await dw.sweep_stalled_deals(NOW, data_jobs=False))["exceptions"] == 1


async def test_escrow_pending_without_an_escrow_record_is_an_exception(world):
    await world.repo.save(_deal(DealStatus.ESCROW_PENDING, 1))
    assert (await dw.sweep_stalled_deals(NOW, data_jobs=False))["exceptions"] == 1
    assert _stages(world) == ["ESCROW_PENDING:missing_escrow"]
    world.notices["escrow"].assert_not_awaited()


@pytest.mark.parametrize(("status", "notice"), [
    (DealStatus.PI_SENT, "pi"), (DealStatus.ESCROW_PENDING, "escrow"), (DealStatus.PO_ISSUED, "po"),
    (DealStatus.PO_ISSUED, "facility_address")])
async def test_a_reminder_that_went_out_before_is_not_counted_again(world, monkeypatch, status, notice):
    asked = NOW - timedelta(hours=60)
    world.pi = SimpleNamespace(pi_id="PI-1", issued_at=asked, expires_at=NOW + timedelta(days=3))
    world.hold = _hold(created_at=asked)
    if notice == "facility_address":
        world.commitment = SimpleNamespace(facility_address_status="awaiting", facility_address_asked_at=asked)
        monkeypatch.setattr(ORCH + "supplier_address.required", lambda: True)
        monkeypatch.setattr(ORCH + "supplier_address.current", AsyncMock(return_value=("Guntur", False)))
    world.notices[notice].return_value = None
    await world.repo.save(_deal(status, 60))
    counts = await dw.sweep_stalled_deals(NOW, data_jobs=False)
    world.notices[notice].assert_awaited_once()
    assert counts["reminders"] == 0 and counts["exceptions"] == 0
    world.notices[notice].return_value = "EMAIL-2"
    assert (await dw.sweep_stalled_deals(NOW, data_jobs=False))["reminders"] == 1


async def test_a_deal_without_a_date_is_never_called_stalled(world):
    counts = {"exceptions": 0}
    deal = SimpleNamespace(deal_id="D1", updated_at=None)
    await dw._sweep_generic(deal, "QC_PASSED", NOW, counts)
    await dw._sweep_transit_silence(deal, NOW, counts)
    assert counts == {"exceptions": 0} and world.published == []


# ── facility address ─────────────────────────────────────────────────────────

async def test_an_unreadable_commitment_falls_back_to_the_po_reminder(world, monkeypatch):
    monkeypatch.setattr(ORCH + "supplier_commitment.get", AsyncMock(side_effect=RuntimeError("store down")))
    await world.repo.save(_deal(DealStatus.PO_ISSUED, 60))
    assert (await dw.sweep_stalled_deals(NOW, data_jobs=False))["reminders"] == 1
    world.notices["po"].assert_awaited_once()
    world.notices["facility_address"].assert_not_awaited()


@pytest.mark.parametrize(("booking", "booked"), [
    (AsyncMock(return_value={"tpo": 1}), 1), (AsyncMock(return_value=None), None),
    (AsyncMock(side_effect=RuntimeError("QIMA down")), None)])
async def test_an_address_that_arrived_books_the_inspection_and_asks_nothing(world, monkeypatch, booking, booked):
    world.commitment = _awaiting()
    monkeypatch.setattr(ORCH + "supplier_address.required", lambda: True)
    monkeypatch.setattr(ORCH + "supplier_address.current", AsyncMock(return_value=("Plot 4, Guntur 522001", True)))
    monkeypatch.setattr(ORCH + "supplier_commitment.address_known", booking)
    await world.repo.save(_deal(DealStatus.PO_ISSUED, 60))
    counts = await dw.sweep_stalled_deals(NOW, data_jobs=False)
    assert booking.await_args.args == ("D1",) and counts.get("qc_booked") == booked
    assert counts["reminders"] == 0 and world.published == []


# ── at sea ───────────────────────────────────────────────────────────────────

async def test_tracking_is_read_by_one_copy_and_only_news_counts(world, monkeypatch):
    await world.repo.save(_deal(DealStatus.IN_TRANSIT, 24))
    monkeypatch.setattr(leader_lock, "once", AsyncMock(return_value=False))
    await dw.sweep_stalled_deals(NOW, data_jobs=False)
    world.tracking.assert_not_awaited()
    monkeypatch.setattr(leader_lock, "once", AsyncMock(return_value=True))
    counts = await dw.sweep_stalled_deals(NOW + timedelta(hours=13), data_jobs=False)
    world.tracking.assert_awaited_once()
    assert "tracking_updates" not in counts  # no answer from the line is no news
    world.tracking.return_value = {"status": "ok", "milestone": "DEPARTED"}
    assert (await dw.sweep_stalled_deals(NOW + timedelta(hours=26), data_jobs=False))["tracking_updates"] == 1


async def test_a_carrier_booking_is_read_from_the_carrier(world):
    await world.repo.save(_deal(DealStatus.IN_TRANSIT, 24))
    world.carrier.return_value = {"status": "ok", "milestone": "DEPARTED"}
    assert (await dw.sweep_stalled_deals(NOW, data_jobs=False))["tracking_updates"] == 1
    world.carrier.return_value = {"status": "ok"}
    assert "tracking_updates" not in await dw.sweep_stalled_deals(NOW, data_jobs=False)
    world.tracking.assert_not_awaited()


@pytest.mark.parametrize(("facts", "late"), [
    ({"last_milestone": "DEPARTED", "eta": "2026-10-25"}, False),                      # at sea until the 25th
    ({"last_milestone": "DEPARTED", "eta": "2026-10-10"}, True),                       # should have arrived
    ({"tracking_events": [{"at": "2026-10-18T08:00:00Z"}, {"at": "not a date"}]}, False),  # heard of yesterday
    ({"tracking_events": [{"at": "2026-10-01T08:00:00Z"}]}, True)])
async def test_silence_at_sea_is_late_only_after_the_arrival_date(world, facts, late):
    world.freight = [SimpleNamespace(**{"order_type": "FREIGHT", "status": "CONFIRMED", "created_at": NOW, "eta": None, "tpo_id": "TPO-F",
                                        "last_milestone": None, "last_milestone_at": None, "tracking_events": [],
                                        "provider": "maersk", "ext_ref": "B-1", **facts})]
    await world.repo.save(_deal(DealStatus.IN_TRANSIT, 24 * 20))
    assert (await dw.sweep_stalled_deals(NOW, data_jobs=False))["exceptions"] == int(late)


# ── cleared: the acceptance window ───────────────────────────────────────────

@pytest.mark.parametrize("hold", [None, _hold(status="PARTIALLY_FUNDED"), _hold(tranches=[])])
async def test_a_cleared_deal_without_a_final_stage_waits_on_the_stall_clock(world, hold):
    world.hold = hold
    await world.repo.save(_deal(DealStatus.CLEARED, 24 * 9))
    await dw.sweep_stalled_deals(NOW, data_jobs=False)
    assert _stages(world) == ["CLEARED:stalled"]


async def test_an_unreadable_escrow_of_a_cleared_deal_is_not_forgotten(world):
    world.escrow_repo.get_hold_by_deal = AsyncMock(side_effect=RuntimeError("store down"))
    await world.repo.save(_deal(DealStatus.CLEARED, 24 * 9))
    await dw.sweep_stalled_deals(NOW, data_jobs=False)
    assert _stages(world) == ["CLEARED:stalled"]


async def test_the_acceptance_window_opens_by_itself_after_21_days_and_a_failure_is_tried_again(world, monkeypatch):
    opened = AsyncMock(side_effect=RuntimeError("provider down"))
    monkeypatch.setattr("services.escrow_guard.service.open_inspection_window", opened)
    world.hold = _hold()
    await world.repo.save(_deal(DealStatus.CLEARED, 24 * 20))
    await dw.sweep_stalled_deals(NOW, data_jobs=False)
    opened.assert_not_awaited()
    later = NOW + timedelta(days=2)
    assert "window_fallbacks" not in await dw.sweep_stalled_deals(later, data_jobs=False)
    opened.side_effect = None
    assert (await dw.sweep_stalled_deals(later, data_jobs=False))["window_fallbacks"] == 1
    assert opened.await_args.args == ("ESC-1",) and opened.await_args.kwargs["trigger"] == "fallback"
    world.hold = _hold(inspection_deadline=later)  # running now: the escrow watcher owns it
    opened.reset_mock()
    assert (await dw.sweep_stalled_deals(later, data_jobs=False))["exceptions"] == 0
    opened.assert_not_awaited()
    assert world.published == []


# ── side jobs ────────────────────────────────────────────────────────────────

async def test_an_unreadable_deal_list_ends_the_sweep(world, monkeypatch):
    monkeypatch.setattr(world.repo, "list_active", AsyncMock(side_effect=RuntimeError("store down")))
    standby = AsyncMock()
    monkeypatch.setattr(ORCH + "supplier_commitment.sweep", standby)
    assert await dw.sweep_stalled_deals(NOW) == {"scanned": 0, "reminders": 0, "exceptions": 0}
    standby.assert_not_awaited()


SIDE_JOBS = [
    ("supplier_commitment.sweep", 2, {"supplier_standby": 2}),
    ("firm_offers.sweep", {"expired": 1, "reminded": 0}, {"firm_offers_expired": 1}),
    ("supplier_legs.sweep", {"replaced": 1}, {"legs_replaced": 1}),
    ("prospect_cleanup.daily", {"closed": ["A", "B"]}, {"prospects_closed": 2}),
    ("reorder_agent.sweep", {"offered": 1}, {"reorders_offered": 1}),
    ("standing_orders.sweep", {"opened": 1, "waiting": 0}, {"standing_orders_opened": 1}),
    ("realisation.raise_overdue", 3, {"realisation_overdue": 3}),
    ("sourcing_agent.sweep", {"asked": 2}, {"sourcing_widened": 2}),
    ("quote_reconfirm.sweep", {"asked": 1, "expired": 0}, {"quote_reconfirm_asked": 1}),
    ("demurrage.sweep", 1, {"demurrage_warnings": 1}),
    ("cargo_cover.sweep", 1, {"shipments_insured": 1}),
    ("outreach.sweep_followups", {"followups": 2, "no_reply": 0, "advanced": 1},
     {"outreach_followups": 2, "outreach_advanced": 1}),
]


async def test_what_the_side_jobs_did_is_in_the_result(world, monkeypatch):
    expected = {"buyer_requests_deleted": 4}
    monkeypatch.setattr("services.portal.buyer_requests.clean_up", AsyncMock(return_value=4))
    for path, result, counted in SIDE_JOBS:
        monkeypatch.setattr(ORCH + path, AsyncMock(return_value=result))
        expected |= counted
    counts = await dw.sweep_stalled_deals(NOW, data_jobs=False)
    assert {k: v for k, v in counts.items() if v} == expected  # a zero is not news


async def test_a_broken_side_job_never_stops_the_next(world, monkeypatch):
    broken = [ORCH + p for p in ("standing_orders.sweep", "realisation.raise_overdue", "cargo_cover.sweep")]
    broken.append("services.portal.buyer_requests.clean_up")
    for path in broken:
        monkeypatch.setattr(path, AsyncMock(side_effect=RuntimeError("down")))
    monkeypatch.setattr(ORCH + "outreach.sweep_followups", AsyncMock(return_value={"followups": 1}))
    assert (await dw.sweep_stalled_deals(NOW, data_jobs=False))["outreach_followups"] == 1


async def test_results_of_the_data_jobs(world, monkeypatch):
    monkeypatch.setenv("COUNTRY_RISK_FEED_URL", "https://risk.invalid/feed.csv")
    monkeypatch.setenv("DATA_JOBS_ENABLED", "true")
    monkeypatch.setattr("shared.country_profiles.refresh_from_feed", AsyncMock(return_value={"changed": ["EG", "LB"]}))
    monkeypatch.setattr("shared.fx_rates.daily_refresh", AsyncMock(return_value={"recorded": ["EUR"]}))
    monkeypatch.setattr(ORCH + "samples.poll_couriers", AsyncMock(return_value={"delivered": ["S1"]}))
    monkeypatch.setattr(ORCH + "gov_leads.reminders", AsyncMock(return_value=["Gulfood"]))
    counts = await dw.sweep_data_jobs(NOW, deals=[])
    assert (counts["country_risk_changed"], counts["fx_rates_refreshed"]) == (2, 1)
    assert (counts["samples_delivered"], counts["mission_reminders"]) == (1, 1)
    monkeypatch.setattr("shared.country_profiles.refresh_from_feed", AsyncMock(side_effect=RuntimeError("feed down")))
    monkeypatch.setattr("shared.fx_rates.daily_refresh", AsyncMock(side_effect=RuntimeError("feed down")))
    monkeypatch.setattr(ORCH + "samples.poll_couriers", AsyncMock(return_value={}))
    monkeypatch.setattr(ORCH + "gov_leads.reminders", AsyncMock(return_value=[]))
    later = await dw.sweep_data_jobs(NOW, deals=[])
    assert not {"country_risk_changed", "fx_rates_refreshed", "samples_delivered", "mission_reminders"} & set(later)
    early = AsyncMock()
    monkeypatch.setattr("shared.country_profiles.refresh_from_feed", early)
    await dw.sweep_data_jobs(NOW.replace(hour=1), deals=[])
    early.assert_not_awaited()  # the feed is read from 02:00 UTC


async def test_a_serverless_copy_leaves_the_price_refresh_to_the_scheduled_scans(world, monkeypatch):
    refresh = AsyncMock(return_value={"products": 1})
    monkeypatch.setattr("services.trade_min.profit_inputs.weekly", refresh)
    monkeypatch.setattr("shared.hosting.serverless", lambda: True)
    assert "profit_inputs" not in await dw.sweep_data_jobs(NOW, deals=[])
    refresh.assert_not_awaited()
    monkeypatch.setattr("shared.hosting.serverless", lambda: False)
    assert (await dw.sweep_data_jobs(NOW, deals=[]))["profit_inputs"] == 1


def test_a_failed_look_at_the_funnel_or_offers_leaves_the_deal_on_the_stall_clock(monkeypatch):
    def down(_deal):
        raise RuntimeError("down")
    monkeypatch.setattr(ORCH + "outreach.waiting_for_buyer", down)
    monkeypatch.setattr(ORCH + "composition.keeps_open", down)
    assert dw._outreach_owns(SimpleNamespace()) is False
    assert dw._composition_keeps_open(SimpleNamespace()) is False


# ── the loop ─────────────────────────────────────────────────────────────────

def _ticks(monkeypatch, n: int):
    """The loop's sleep returns ``n`` times at once, then the app shuts down."""
    sleep = AsyncMock(side_effect=[None] * n + [asyncio.CancelledError()])
    monkeypatch.setattr(dw, "asyncio", SimpleNamespace(sleep=sleep, CancelledError=asyncio.CancelledError))
    return sleep


async def test_the_loop_sweeps_only_as_leader_and_survives_a_failed_tick(monkeypatch):
    monkeypatch.delenv("DEAL_WATCHER_ENABLED", raising=False)
    monkeypatch.setenv("DEAL_WATCHER_INTERVAL_SECONDS", "120")
    sleep = _ticks(monkeypatch, 3)
    monkeypatch.setattr(leader_lock, "acquire", AsyncMock(side_effect=[False, True, True]))
    sweep = AsyncMock(side_effect=[RuntimeError("boom"), {}])
    monkeypatch.setattr(dw, "sweep_stalled_deals", sweep)
    beat = AsyncMock()
    monkeypatch.setattr("shared.heartbeat.beat", beat)
    await dw.run_deal_watcher()
    assert sweep.await_count == 2 and sleep.await_args_list[0].args == (120.0,)
    beat.assert_awaited_once_with("deal_watcher", 120.0)  # not for the failed tick


async def test_the_loop_does_not_start_when_switched_off(monkeypatch):
    monkeypatch.setenv("DEAL_WATCHER_ENABLED", "off")
    sleep = _ticks(monkeypatch, 0)
    await dw.run_deal_watcher()
    sleep.assert_not_awaited()
