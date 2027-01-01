"""The five worked trades of docs/operations/EXAMPLE_TRADES.md: the page fits the code, and each trade's money
goes through the real escrow to PAID with the profit the page promises. Plus the fault found while writing them:
freight of light goods was estimated as if every box were full by weight."""
from __future__ import annotations

from datetime import datetime, timezone
from unittest.mock import AsyncMock, patch

import pytest

from scripts import example_trades as ex
from services.dealmaker.schemas import PoRecord
from services.escrow_guard.repository import get_repository
from services.escrow_guard.schemas import AcceptEscrowRequest, PayoutRequest, PayoutWebhookPayload, ReleaseTrancheRequest
from services.escrow_guard.service import (
    accept_escrow, get_deal_ledger, handle_payout_webhook, release_tranche, request_payout,
)
from services.trade_min import freight_lanes
from shared import catalogue
from shared.orchestration import chargebacks, composition, landed_cost, trade_costs
from tests.factories import make, run
from tests.test_escrow_money_chain import _deal, _fund, _open, _repo, emitted  # noqa: F401
from tests.test_money_back import _h, _loaded, w, world  # noqa: F401

RESULTS = {t.key: ex.work_out(t) for t in ex.TRADES}
ALL = pytest.mark.parametrize("key", list(RESULTS))


def test_the_page_fits_the_code():
    assert ex.main(["--check"]) == 0


@ALL
def test_the_numbers_add_up_and_the_agreed_price_keeps_the_lowest_margin(key):
    r = RESULTS[key]
    assert r.purchase + sum(r.costs.values()) + r.profit == pytest.approx(r.sale, abs=0.05)
    assert r.trade.buyer_final >= r.lowest and r.margin_pct >= ex.FLOOR_PCT
    assert trade_costs.net_margin_pct(r.sheet, r.lowest, r.supplier_price) == pytest.approx(ex.FLOOR_PCT, abs=0.01)
    assert sum(pct for _n, pct in ex.STAGES) == pytest.approx(1.0)


def test_what_each_example_teaches():
    assert RESULTS["shrimp"].first_margin < ex.FLOOR_PCT <= RESULTS["turmeric"].first_margin
    assert {"inland_transport", "origin_handling", "insurance_inland"} <= set(RESULTS["turmeric"].costs)
    assert not {"inland_transport", "origin_handling"} & set(RESULTS["rice"].costs)
    assert RESULTS["shrimp"].boxes[0][1] == {"40RH": 1} and RESULTS["psyllium"].boxes[0][1] == {"40HC": 1}
    assert RESULTS["groundnut"].costs["inspection"] == 2 * RESULTS["rice"].costs["inspection"]


def test_every_supplier_of_the_two_supplier_trade_keeps_the_margin_alone():
    t = RESULTS["groundnut"].trade
    for s in t.suppliers:
        _cost, _usd, pct = composition.leg_economics(s.price, s.quantity_mt, t.buyer_final, "CIF", t.market)
        assert pct >= ex.FLOOR_PCT


@ALL
@pytest.mark.asyncio
async def test_the_money_reaches_paid_with_the_promised_result(key, emitted):  # noqa: F811
    """Sale − escrow fee − purchase is what the page calls left for PortLess plus the costs paid outside the escrow."""
    r, deal_id = RESULTS[key], f"DEAL-EX-{key}"
    esc = await _open(deal_id, amount=r.sale)
    await _fund(esc)
    for n, stage in enumerate(("T1", "T2", "T3")):
        await release_tranche(esc.escrow_id, ReleaseTrancheRequest(tranche_id=stage))
        hold = await get_repository().get_hold(esc.escrow_id)
        assert hold.tranches[n].amount == pytest.approx(r.sale * ex.STAGES[n][1], abs=0.01)
    patched = (
        patch("services.escrow_guard.service._fetch_deal", new=AsyncMock(return_value=_deal(deal_id, "CLEARED"))),
        patch("services.escrow_guard.service._transition_deal", new=AsyncMock()),
        patch("shared.connectors.payments.PayoneerConnector.webhook_verify", new=AsyncMock(return_value=True)),
        patch("services.escrow_guard.service._patch_deal_realized_margin", new=AsyncMock()),
    )
    with patched[0], patched[1] as moved, patched[2], patched[3]:
        first = round(min((await _free(deal_id)), r.purchase * 0.9), 2)
        await _pay(deal_id, first, r.purchase, "a")
        moved.assert_not_awaited()
        await accept_escrow(esc.escrow_id, AcceptEscrowRequest())
        await _pay(deal_id, round(r.purchase - first, 2), r.purchase, "b")
        assert moved.await_args.args[1] == "PAID"
    ledger = await get_deal_ledger(deal_id)
    assert ledger.reconciled and ledger.supplier_balance_due == pytest.approx(0.0, abs=0.01)
    outside = sum(v for k, v in r.costs.items() if k != "escrow_fee")
    assert ledger.realized_margin == pytest.approx(r.profit + outside, abs=0.05)


async def _free(deal_id: str) -> float:
    return (await get_deal_ledger(deal_id)).available_for_payout


async def _pay(deal_id: str, amount: float, owed: float, key: str) -> None:
    p = await request_payout(PayoutRequest(deal_id=deal_id, payee_id="SUP", amount=amount, idempotency_key=key, total_owed=owed))
    await handle_payout_webhook(PayoutWebhookPayload(ext_ref=p.ext_ref, status="COMPLETED", event_id=f"{deal_id}-{key}"), {}, b"{}")


def test_less_loaded_gives_back_what_the_page_says(w):  # noqa: F811
    r = RESULTS["psyllium"]
    t = r.trade
    run(w.docs.save_po(make(PoRecord, po_id="PO-1", deal_id="D-1", total_value=r.purchase, agreed_price=r.supplier_price,
                            currency="USD", quantity_mt=t.quantity_mt, port_of_loading="Mundra")))
    pi = run(w.docs.get_pi_by_deal("D-1"))
    run(w.docs.save_pi(pi.model_copy(update={"total_value": r.sale, "agreed_price": t.buyer_final, "quantity_mt": t.quantity_mt})))
    assert _loaded(w, t.loaded_mt)
    item = _h(w).money_back[0]
    assert item.amount == pytest.approx(r.money_back) and item.supplier_amount == pytest.approx(r.supplier_less)
    assert run(chargebacks.total("D-1")) == pytest.approx(r.supplier_less)


# -- freight of light and refrigerated goods ----------------------------------------------------------------

@pytest.fixture
def goods(monkeypatch):
    freight_lanes.reset_for_tests()
    monkeypatch.setattr(catalogue, "_state", catalogue.Catalogue(products=[
        catalogue.ProductLine(product_id="h", hs_code="100630", name="Rice"),
        catalogue.ProductLine(product_id="l", hs_code="121190", name="Psyllium husk", container_mt=12),
        catalogue.ProductLine(product_id="v", hs_code="530500", name="Coir fibre", m3_per_mt=5.0),
        catalogue.ProductLine(product_id="c", hs_code="030617", name="Shrimp", container_type="reefer")]))
    yield
    freight_lanes.reset_for_tests()


def test_light_goods_carry_more_freight_per_tonne(goods):
    lane = landed_cost.freight_per_mt("US")
    assert landed_cost.freight_per_mt("US", "100630") == lane
    assert landed_cost.freight_per_mt("US", "121190") == pytest.approx(lane * 20 / 12, abs=0.01)
    assert landed_cost.freight_per_mt("US", "530500") == pytest.approx(lane * 20 / 6.6, abs=0.01)
    assert landed_cost.freight_per_mt("US", "030617") == pytest.approx(lane * 1.6)
    plain, light = (landed_cost.landed(7600, "US", 22, hs_code=hs).min_offer_usd_per_mt for hs in ("100630", "121190"))
    assert light - plain > 80  # the lowest price was this much too low


def test_the_price_of_a_box_is_shared_by_what_fits_in_it(goods):
    now = datetime.now(timezone.utc)
    run(freight_lanes.save(freight_lanes.LaneRate(market="US", usd_per_container=3000, container_mt=25, quoted_at=now)))
    assert run(freight_lanes.freight_per_mt("US"))[0] == 120
    assert run(freight_lanes.freight_per_mt("US", "dry", 12))[0] == 250
