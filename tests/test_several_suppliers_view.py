"""Orders with several suppliers: every figure covers all of them, containers per supplier, and the
tonnes one of them has left find a second buyer (C24)."""
from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from services.deals.repository import InMemoryFallbackRepository
from services.deals.schemas import DealRecord, FirmOffer, SupplierLeg, SupplierOffer
from services.trade_min import directory as dr
from services.trade_min import relationships as rl
from services.trade_min import supply_first as sf
from services.trade_min.schemas import CounterpartyRecord
from shared.domain.models import Party
from shared.orchestration import container_choice, evidence, money_glance, reorder_agent, supplier_legs
from tests.factories import make

NOW = datetime.now(UTC)


def _leg(x, mt, price, **kw):
    return make(SupplierLeg, leg_id=f"LEG-{x}", supplier_id=f"S{x}", company_name=f"{x} Mills", email=f"desk@{x.lower()}-mills.in",
                quantity_mt=mt, price_usd_per_mt=price, **{"status": "confirmed", "incoterm": "FOB", "qc_result": None, "loaded_mt": None,
                                                         "po_id": None, "rest_deal_id": None, "qc_order_ids": [], "note": None, **kw})


def _deal(**kw):
    return make(DealRecord, **{"deal_id": "DEAL-S1", "hs_code": "100630", "market": "AE", "status": "PO_ISSUED", "org_id": "portless",
                               "quantity_mt": 100.0, "supplier_legs": [_leg("A", 60, 500, po_id="PO-A"), _leg("B", 40, 550, po_id="PO-B")],
                               "parties": [Party(role="buyer", legal_name="Gulf Foods", country="AE", email="desk@gulf.ae")],
                               "firm_offers": [], "supplier_offers": [], "match_results": [], "buyer_candidates": [], **kw})


def _orders(monkeypatch, *ids):
    pos = [SimpleNamespace(po_id=f"PO-{x}", leg_id=f"LEG-{x}", quantity_mt=mt, agreed_price=p, total_value=mt * p, status="ISSUED")
           for x, mt, p in (("A", 60, 500.0), ("B", 40, 550.0)) if x in ids]
    pi = SimpleNamespace(agreed_price=700.0, quantity_mt=100.0, total_value=70000.0)
    repo = SimpleNamespace(list_pos_by_deal=AsyncMock(return_value=pos), get_pi_by_deal=AsyncMock(return_value=pi),
                           get_po_by_deal=AsyncMock(return_value=pos[0] if pos else None))
    monkeypatch.setattr("services.dealmaker.repository.get_repository", lambda: repo)


async def test_value_and_price_cover_every_supplier(monkeypatch):
    _orders(monkeypatch, "A", "B")
    pos, value, price, complete = await supplier_legs.orders_of(_deal())
    assert (len(pos), value, price, complete) == (2, 52000.0, 520.0, True)
    row = await money_glance.row(_deal())
    assert (row["buy_usd_per_mt"], row["buy_basis"]) == (520.0, "firm")
    assert (await reorder_agent._prices(_deal()))["supplier_then"] == 520.0


async def test_a_supplier_without_its_order_counts_at_its_agreed_price(monkeypatch):
    _orders(monkeypatch, "A")
    pos, value, _price, complete = await supplier_legs.orders_of(_deal())
    assert (len(pos), value, complete) == (1, 52000.0, False)
    assert (await money_glance.row(_deal()))["buy_basis"] == "estimate"


async def test_one_supplier_is_read_as_before(monkeypatch):
    _orders(monkeypatch, "A")
    assert (await supplier_legs.orders_of(_deal(supplier_legs=[])))[1:] == (30000.0, 500.0, True)
    assert (await money_glance.row(_deal(supplier_legs=[])))["suppliers"] == []
    _orders(monkeypatch)
    assert await supplier_legs.orders_of(_deal(supplier_legs=[])) == ([], None, None, False)


async def test_profit_breakdown_subtracts_all_suppliers(monkeypatch):
    from services.deals import router
    _orders(monkeypatch, "A", "B")
    monkeypatch.setattr(router, "_org_deal", AsyncMock(return_value=_deal()))
    monkeypatch.setattr("agents.negotiation_agent.repository.get_repository",
                        lambda: SimpleNamespace(get_session_by_deal=AsyncMock(return_value=None)))
    path = next(r for r in router.router.routes if r.path.endswith("/profit") or "profit-breakdown" in r.path or r.path.endswith("/profit-breakdown"))
    out = await path.endpoint("DEAL-S1", None)
    assert (out["sale_value"], out["supplier_cost"], out["gross_spread"]) == (70000.0, 52000.0, 18000.0)
    assert out["supplier_price_per_mt"] == 520.0 and out["supplier_basis"] == "PO"


@pytest.mark.parametrize("facts,word", [
    ({"status": "requested"}, "asked to confirm"), ({"status": "requested", "request_delivered": False}, "request not sent"),
    ({"status": "no_reply"}, "no reply"), ({"status": "declined"}, "declined"), ({}, "confirmed"), ({"po_id": "P"}, "order sent"),
    ({"po_id": "P", "po_ack": "acknowledged"}, "order accepted"), ({"po_id": "P", "qc_order_ids": ["Q"]}, "inspection booked"),
    ({"qc_result": "FAIL"}, "inspection failed"), ({"qc_result": "PASS"}, "inspection passed"), ({"qc_result": "PASS", "loaded_mt": 59.5}, "59.5 MT loaded")])
def test_where_a_share_stands(facts, word):
    assert supplier_legs.state_in_words(_leg("A", 60, 500, **{"po_ack": None, "request_delivered": None, **facts})) == word


async def test_the_board_names_a_supplier_with_a_problem(monkeypatch):
    _orders(monkeypatch, "A", "B")
    deal = _deal(supplier_legs=[_leg("A", 60, 500, qc_result="FAIL"), _leg("B", 40, 550)])
    rows = (await money_glance.row(deal))["suppliers"]
    assert [(r["name"], r["problem"]) for r in rows] == [("A Mills", True), ("B Mills", False)]


async def test_evidence_lists_every_supplier_and_order():
    pack = {"deal_id": "D", "suppliers": supplier_legs.summary(_deal()), "purchase_order": {"po_id": "PO-A"},
            "purchase_orders": [{"po_id": "PO-A", "agreed_price": 500}, {"po_id": "PO-B", "agreed_price": 550}]}
    html = evidence.render_evidence_html(pack)
    assert "Suppliers of this order" in html and "B Mills" in html and "PO-B" in html
    assert "Suppliers of this order" not in evidence.render_evidence_html({"deal_id": "D", "suppliers": []})


async def test_each_supplier_fills_its_own_containers(monkeypatch):
    async def choose(market, hs, qty, **kw):
        n = -(-int(qty) // 25)
        return {"boxes": {"20DRY": n}, "usd": n * 1000.0, "usd_per_mt": n * 1000 / qty, "capacity_mt": n * 25.0, "fill_pct": 80.0}
    monkeypatch.setattr(container_choice, "choose", choose)
    out = await container_choice.for_suppliers(_deal())
    assert out["boxes"] == {"20DRY": 5} and out["usd"] == 5000.0  # 3 + 2, never the 4 of one joint 100 MT load
    assert out["fill_pct"] == 80.0 and [s["leg_id"] for s in out["suppliers"]] == ["LEG-A", "LEG-B"]


def _offer(x, mt, least=None, **kw):
    return make(FirmOffer, side="supplier", counterparty_id=f"S{x}", quantity_mt=mt, min_quantity_mt=least, valid_until=None,
                **{"status": "used", "received_at": NOW, **kw})


@pytest.mark.parametrize("offers,board,rest", [
    ([_offer("A", 100, 25)], [], 40.0), ([_offer("A", 100, 50)], [], 0.0), ([_offer("A", 60)], [], 0.0), ([], [], 0.0),
    ([_offer("A", 100, status="withdrawn")], [], 0.0), ([_offer("B", 500)], [], 0.0),
    ([], [make(SupplierOffer, supplier_id="SA", capacity_mt_per_month=90.0, moq_mt=10.0)], 30.0)])
def test_what_a_supplier_has_left(offers, board, rest):
    deal = _deal(firm_offers=offers, supplier_offers=board)
    assert supplier_legs.rest_of(deal, deal.supplier_legs[0])[0] == rest


@pytest.fixture
async def world(monkeypatch):
    dr.reset_directory()
    repo = InMemoryFallbackRepository()
    monkeypatch.setattr("services.deals.repository._repository", repo)
    monkeypatch.setattr(rl, "_deals", AsyncMock(return_value=[]))
    monkeypatch.setattr(rl, "_tracks", AsyncMock(return_value={}))
    monkeypatch.setattr("shared.orchestration.outreach.start_outreach", AsyncMock(return_value=1))
    store = await dr.get_directory()
    for name, site in (("Gulf Foods", "gulf.ae"), ("Desert Trading", "desert.ae")):
        await store.upsert(CounterpartyRecord(id=dr.record_key("buyer", name, f"https://{site}"), role="buyer", name=name, country="AE",
                                              website=f"https://{site}", email=f"desk@{site}", source="t", hs_codes=["100630"],
                                              markets=["AE"], first_seen_at=NOW, last_seen_at=NOW))
    await repo.save(_deal(firm_offers=[_offer("A", 100, 25)]))
    yield repo
    dr.reset_directory()


async def test_the_rest_gets_a_second_buyer_once(world):
    deal = await world.get("DEAL-S1")
    out = await sf.sell_rest(deal, deal.supplier_legs[0], "ae", by="ops")
    new = await world.get(out["deal_id"])
    assert out["quantity_mt"] == new.quantity_mt == 40.0
    assert [c.legal_name for c in new.buyer_candidates] == ["Desert Trading"]  # never the buyer of this order
    (offer,) = new.supplier_offers
    assert (offer.price_basis, offer.capacity_mt_per_month, offer.moq_mt) == ("usual", 40.0, 25)  # asked again before it is firm
    kept = await world.get("DEAL-S1")
    assert kept.supplier_legs[0].rest_deal_id == new.deal_id and kept.supplier_legs[0].quantity_mt == 60
    with pytest.raises(sf.CannotStart, match="already"):
        await sf.sell_rest(deal, deal.supplier_legs[0], "AE", by="ops")
    await world.set_fields(new.deal_id, {"status": "CANCELLED"})
    assert (await sf.sell_rest(deal, deal.supplier_legs[0], "AE", by="ops"))["deal_id"] != new.deal_id


@pytest.mark.parametrize("market,leg,blocked,words", [("UAE", 0, False, "2-letter"), ("AE", 1, False, "nothing left"), ("AE", 0, True, "not to be contacted")])
async def test_when_the_rest_cannot_be_sold(world, monkeypatch, market, leg, blocked, words):
    monkeypatch.setattr("shared.orchestration.contact_guard.supplier_blocked", AsyncMock(return_value=blocked))
    deal = await world.get("DEAL-S1")
    with pytest.raises(sf.CannotStart, match=words):
        await sf.sell_rest(deal, deal.supplier_legs[leg], market, by="ops")


async def test_no_other_buyer_is_said_as_such(world):
    deal = await world.get("DEAL-S1")
    deal = deal.model_copy(update={"hs_code": "090422"})
    await world.save(deal)
    with pytest.raises(sf.CannotStart, match="run a buyer search"):
        await sf.sell_rest(deal, deal.supplier_legs[0], "AE", by="ops")


async def test_the_route(world, monkeypatch):
    from fastapi import HTTPException

    from services.deals import router
    user = SimpleNamespace(email="ops@x.in", user_id="u")
    deal = await world.get("DEAL-S1")
    monkeypatch.setattr(router, "_org_deal", AsyncMock(return_value=deal))
    out = await router.leg_sell_rest("DEAL-S1", "LEG-A", router.SellRestBody(), user)
    assert out["introductions"] == 1
    with pytest.raises(HTTPException) as e:
        await router.leg_sell_rest("DEAL-S1", "LEG-A", router.SellRestBody(), user)
    assert e.value.status_code == 409
    assert len((await router.deal_containers("DEAL-S1", user))["suppliers"]) == 2
