"""Several products in one order (shared/orchestration/order_lines.py): two rice grades on one invoice.

The order of these tests: 60 MT basmati sold at 1,200 and bought at 950, 40 MT broken rice sold at 600 and
bought at 450. Together 100 MT, 96,000 in and 75,000 out: an average of 960 and 750 per MT."""
from __future__ import annotations

import json
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

import agents.negotiation_agent.repository as neg_repo
from agents.negotiation_agent import service as talks
from agents.negotiation_agent.schemas import NegotiationSession
from services.dealmaker import service as dealmaker
from services.dealmaker.schemas import PoRecord
from services.deals.router import router as deal_routes
from services.email_processor import service as inbox
from services.escrow_guard import money_back as mb
from services.portal import facts as portal_facts, reader
from services.shield_link import service as shield
from services.shield_link.schemas import LoadedProduct, LoadingRecordRequest
from shared.auth.dependencies import AuthUser, get_current_user, require_portless
from shared.domain.enums import DocumentType
from shared.orchestration import (
    compliance, contracts, notifications, order_lines as ol, prearranged, reorders, standing_orders, trade_brief, trade_costs,
)
from tests.factories import make, run
from tests.test_money_back import _loaded, _open_gate, w  # noqa: F401
from tests.test_private_pages import _gates, _set, world  # noqa: F401
from tests.test_trade_documents import _full_trade, _gen, _html, deal as paper_deal  # noqa: F401

BASMATI = {"product": "1121 basmati rice", "hs_code": "1006.30.20", "quantity_mt": 60, "buyer_price": 1200, "supplier_price": 950,
           "packing": "5 kg bags"}
BROKEN = {"product": "Broken rice", "hs_code": "10064000", "quantity_mt": 40, "buyer_price": 600, "supplier_price": 450}
TWO = ol.prepare([ol.OrderLine(**BASMATI), ol.OrderLine(**BROKEN)])
SOLD, BOUGHT = ol.priced(TWO, "buyer"), ol.priced(TWO, "supplier")


def _line(**kw):
    return ol.OrderLine(**{**BASMATI, **kw})


def _order(w, **kw):
    """The stored deal with the two products on it."""
    d = run(w.deals.get("D-1")).model_copy(update={"order_lines": TWO, "hs_code": "10063020", "quantity_mt": 100.0, **kw})
    run(w.deals.save(d))
    return d


def _papers(w):
    """Invoice and purchase order of the list."""
    run(w.docs.save_pi(w.pi.model_copy(update={"agreed_price": 960.0, "total_value": 96000.0, "order_lines": SOLD})))
    run(w.docs.save_po(make(PoRecord, po_id="PO-1", deal_id="D-1", total_value=75000.0, agreed_price=750.0, currency="USD",
                            quantity_mt=100.0, order_lines=BOUGHT, port_of_loading="Mundra")))


# -- the arithmetic ------------------------------------------------------------

def test_the_average_stands_for_the_list_and_goes_back_to_a_price_per_product():
    assert (ol.total_mt(TWO), ol.average(TWO, "buyer"), ol.average(TWO, "supplier")) == (100.0, 960.0, 750.0)
    assert [r["unit_price"] for r in SOLD] == [1200.0, 600.0] and ol.amount(SOLD) == 96000.0
    lower = ol.priced(TWO, "buyer", 912.0)  # 5 % off the average is 5 % off every product
    assert [r["unit_price"] for r in lower] == [1140.0, 570.0] and ol.amount(lower) == 91200.0
    assert ol.main_code(TWO) == "10063020" and ol.codes(NS(order_lines=TWO)) == ["10063020", "10064000"]


def test_the_total_is_the_sum_of_the_lines_to_the_cent():
    rows = ol.priced(TWO, "buyer", 957.77)
    assert ol.amount(rows) == round(sum(r["amount"] for r in rows), 2)
    assert all(r["amount"] == round(r["unit_price"] * r["quantity_mt"], 2) for r in rows)
    assert abs(ol.amount(rows) / 100 - 957.77) < 0.01


def test_one_product_is_a_normal_order():
    for lines in ([], TWO[:1], None):
        assert ol.lines_of(NS(order_lines=lines)) == []
    one = NS(order_lines=[], hs_code="10063020")
    assert ol.codes(one) == ["10063020"] and ol.views(one) == [one] and ol.names(one) is None and ol.goods(one) is None


@pytest.mark.parametrize("lines, says", [
    ([], "at least one"),
    ([_line(product=f"Rice {i}") for i in range(13)], "at most 12"),
    ([_line(), _line(product="1121 BASMATI rice")], "same product"),
    ([_line(buyer_price=900)], "no margin"),
])
def test_a_list_that_cannot_work_is_refused_with_the_reason(lines, says):
    with pytest.raises(ol.OrderLinesError, match=says):
        ol.prepare(lines)


def test_chilled_and_dry_goods_are_two_orders(monkeypatch):
    monkeypatch.setattr("shared.catalogue.container_for", lambda hs: (None, "reefer" if hs == "10064000" else "dry"))
    with pytest.raises(ol.OrderLinesError, match="chilled and dry"):
        ol.prepare([_line(), ol.OrderLine(**BROKEN)])


@pytest.mark.parametrize("bad", ["abc", "12", "12345678901"])
def test_an_hs_code_is_digits(bad):
    with pytest.raises(ValueError):
        _line(hs_code=bad)


# -- a pasted list and a reply ---------------------------------------------------

def test_a_pasted_list_is_read_line_by_line_and_nothing_is_guessed():
    got = ol.read_list("Dear team, our needs:\n1) 1121 basmati rice (HS 1006.30.20) - 60 MT at USD 1,200/MT\n"
                       "- Broken rice, 40 tons @ $600 per MT\nParboiled rice 5% 25 MT\nTotal 125 MT\nRegards")
    assert [(r["product"], r["quantity_mt"], r["price"]) for r in got] == [
        ("1121 basmati rice", 60.0, 1200.0), ("Broken rice", 40.0, 600.0), ("Parboiled rice 5%", 25.0, None)]
    assert got[0]["hs_code"] == "10063020" and got[2]["hs_code"] == ""


def test_a_price_in_another_currency_is_left_empty():
    assert ol.read_list("Broken rice 40 MT at AED 2200/MT")[0]["price"] is None


def test_a_line_without_a_product_name_is_left_out():
    assert ol.read_list("40 MT at USD 600/MT") == []


@pytest.mark.parametrize("text, prices", [
    ("1121 basmati: USD 1,150/MT\nBroken rice: USD 580/MT", {1: 1150.0, 2: 580.0}),
    ("Broken: $580\nBasmati: $1150", {1: 1150.0, 2: 580.0}),
    ("1121 basmati: USD 1,150/MT", None),                        # one product is missing
    ("Basmati USD 1150\nBasmati USD 1100\nBroken USD 580", None),   # the same one twice
    ("Basmati and broken rice: USD 900/MT", None),               # which one?
    ("Basmati USD 1150 or USD 1100\nBroken USD 580", None),
    ("Basmati AED 4000\nBroken AED 2000", None),
])
def test_a_reply_counts_only_when_every_product_has_one_clear_price(text, prices):
    assert ol.match_reply(TWO, text) == prices


def test_new_prices_in_a_reply_move_the_average(world):  # noqa: F811
    _order(world)
    assert run(ol.take_reply("D-1", "buyer", "Basmati: USD 1,100\nBroken: USD 550")) == 880.0
    assert [x.buyer_price for x in run(world.deals.get("D-1")).order_lines] == [1100.0, 550.0]
    assert run(ol.take_reply("D-1", "buyer", "Basmati: USD 110\nBroken: USD 550")) is None  # ten times off: a misreading
    assert run(ol.take_reply("D-1", "buyer", "Please send samples")) is None


def test_the_mailbox_never_takes_one_products_price_for_the_order(world):  # noqa: F811
    _order(world)
    nid = run(neg_repo._repo.get_session_by_deal("D-1")).negotiation_id
    mail = NS(negotiation_id=nid, party="buyer")

    def read(text, price, ours=960.0):
        return run(inbox._price_of_list(mail, text, price, ours))
    assert read("We can pay USD 1,150 for the basmati", 1150.0) is None                # a person reads it
    assert read("USD 960 per MT is fine", 960.0) == 960.0                              # our own average
    assert read("Basmati: USD 1,100\nBroken: USD 550\n> Basmati USD 1200", None) == 880.0  # not the quoted mail
    _order(world, order_lines=[])
    assert read("USD 940", 940.0) == 940.0 and read("hello", None) is None
    assert run(inbox._price_of_list(NS(negotiation_id="gone", party="buyer"), "USD 940", 940.0, None)) == 940.0


# -- entering the list ------------------------------------------------------------

def test_the_list_sets_quantity_code_and_average_of_the_order(world):  # noqa: F811
    _set(world, "NEGOTIATING")
    saved = run(ol.set_lines("D-1", [ol.OrderLine(**BROKEN), ol.OrderLine(**BASMATI)]))
    assert (saved.hs_code, saved.quantity_mt, saved.buyer_target_price_usd) == ("10063020", 100.0, 960.0)
    talk = run(neg_repo._repo.get_session_by_deal("D-1"))
    assert (talk.product_code, talk.quantity_mt, talk.buyer_target_price, talk.supplier_quote_price) == ("10063020", 100.0, 960.0, 750.0)
    one = run(ol.set_lines("D-1", [ol.OrderLine(**BASMATI)]))
    assert one.order_lines == [] and one.quantity_mt == 60.0


def test_a_new_product_needs_its_own_checks_again(world):  # noqa: F811
    compliance.reset_for_tests()
    _set(world, "NEGOTIATING")
    rec = run(compliance.get_record("D-1"))
    rec.cleared_holds = ["hs_unverified", "related_parties"]
    run(compliance.save_record(rec))
    run(ol.set_lines("D-1", TWO))
    assert run(compliance.get_record("D-1")).cleared_holds == ["related_parties"]
    compliance.reset_for_tests()


def test_when_the_list_is_fixed(world):  # noqa: F811
    with pytest.raises(ol.OrderLinesError, match="fixed once the price is agreed"):
        run(ol.set_lines("D-1", TWO))
    _set(world, "NEGOTIATING")
    d = run(world.deals.get("D-1"))
    assert "several suppliers" in run(ol._in_the_way(d.model_copy(update={"supplier_legs": [NS()]})))
    assert "known buyer" in run(ol._in_the_way(d.model_copy(update={"parties": d.parties[:1]})))
    from services.hitl_approval import service as hitl
    from services.hitl_approval.schemas import CreateApprovalRequest
    run(hitl.create_approval(CreateApprovalRequest(deal_id="D-1", action="SEND_NEGOTIATION_EMAIL", summary="x", requested_by="t",
                                                   autonomy_level="L0", callback_payload={})))
    with pytest.raises(ol.OrderLinesError, match="waits for approval"):
        run(ol.set_lines("D-1", TWO))


@pytest.fixture
def api(world):  # noqa: F811
    app = FastAPI()
    app.include_router(deal_routes)
    staff = AuthUser(user_id="u1", email="ops@portless.test", org_id="portless", is_portless=True)
    app.dependency_overrides[require_portless] = app.dependency_overrides[get_current_user] = lambda: staff
    return TestClient(app)


def test_the_order_page_reads_and_saves_the_list(api, world):  # noqa: F811
    _set(world, "NEGOTIATING")
    empty = api.get("/deals/D-1/lines").json()
    assert empty["lines"] == [] and empty["can_edit"]
    found = api.post("/deals/order-lines/read", json={"text": "Broken rice 40 MT at $600"}).json()["lines"]
    assert found[0]["product"] == "Broken rice"
    out = api.put("/deals/D-1/lines", json={"lines": [BASMATI, {**BROKEN, "supplier_price": 640}]})
    assert out.status_code == 200, out.text
    body = out.json()
    assert body["total_sell"] == 96000.0 and [r["loses_money"] for r in body["lines"]] == [False, True]
    assert "deal.order_lines_set" in world.audit
    _set(world, "PI_SENT")
    refused = api.put("/deals/D-1/lines", json={"lines": [BASMATI, BROKEN]})
    assert refused.status_code == 409 and "fixed" in refused.json()["detail"]
    assert api.put("/deals/D-1/lines", json={"lines": []}).status_code == 422
    assert api.get("/deals/D-1/lines").json()["why_not"]


def test_the_page_shows_agreed_prices_and_loaded_tonnes(world):  # noqa: F811
    compliance.reset_for_tests()
    d = _order(world)
    _papers(world)
    run(compliance.record_loading("D-1", compliance.LoadingRecord(
        container_numbers=["MSCU1234565"], seal_numbers=["S1"], loaded_quantity_mt=99.0, source="operator",
        lines=[{"line_no": 1, "loaded_mt": 59.0}, {"line_no": 2, "loaded_mt": 40.0}])))
    view = run(ol.view(d))
    assert view["invoiced"] and [r["loaded_mt"] for r in view["lines"]] == [59.0, 40.0]
    assert (view["average_sell"], view["average_buy"]) == (960.0, 750.0)
    compliance.reset_for_tests()


# -- a trade started with the list, and ordered again ------------------------------

BUY = {"legal_name": "Gulf Foods LLC", "email": "buy@gulf.test"}
SELL = {"legal_name": "Mill One Pvt Ltd", "email": "sales@mill.test"}


def test_a_known_trade_starts_with_the_list(world, monkeypatch):  # noqa: F811
    monkeypatch.setenv("EVENT_CONTINUATION_ENABLED", "false")
    d = run(prearranged.start(by="ops", org_id="portless", market="AE", buyer=BUY, supplier=SELL, lines=TWO))
    assert (d.hs_code, d.quantity_mt, d.buyer_target_price_usd, len(d.order_lines)) == ("10063020", 100.0, 960.0, 2)
    assert d.match_results[0].fob_price_usd == 750.0
    with pytest.raises(ValueError, match="or a list of products"):
        run(prearranged.start(by="ops", org_id="portless", market="AE", buyer=BUY, supplier=SELL, hs_code="10063020"))


def test_a_list_is_ordered_again_at_its_last_prices(world, monkeypatch):  # noqa: F811
    monkeypatch.setenv("EVENT_CONTINUATION_ENABLED", "false")
    _order(world, status="PAID")
    run(world.docs.save_pi(world.pi.model_copy(update={"order_lines": ol.priced(TWO, "buyer", 912.0)})))
    new = run(reorders.reorder("D-1", by="ops", quantity_mt=50.0))
    assert [(x.quantity_mt, x.buyer_price, x.supplier_price) for x in new.order_lines] == [(30.0, 1140.0, 950.0), (20.0, 570.0, 450.0)]
    assert new.reorder_of == "D-1" and new.quantity_mt == 50.0


def test_repeating_by_itself_is_for_one_product(world):  # noqa: F811
    _order(world, status="PAID")
    from shared.orchestration import reorder_agent
    with pytest.raises(standing_orders.StandingOrderError, match="several products"):
        run(standing_orders.create("D-1", standing_orders.StandingOrderIn(quantity_mt=100, next_date="2030-01-10"), by="ops"))
    with pytest.raises(contracts.ContractError, match="one product"):
        run(contracts.create("D-1", contracts.ContractIn(quantity_mt=100, start="2030-01-10", end="2030-12-10", base_price_usd=900), by="ops"))
    assert "Reorder" in run(reorder_agent.offer_repeat("D-1"))["reason"]


# -- costs and e-mails ---------------------------------------------------------------

def test_light_goods_in_the_list_cost_more_freight(monkeypatch):
    monkeypatch.setattr("shared.catalogue.container_for", lambda hs: (10.0 if hs == "10064000" else 20.0, None))
    assert ol.mt_per_20(TWO) == round(100 / (60 / 20 + 40 / 10), 3)
    monkeypatch.setattr("shared.orchestration.landed_cost.freight_per_mt", lambda m, hs: 100.0 if hs == "10064000" else 50.0)
    assert ol.freight_per_mt("AE", TWO) == 70.0
    sheet = trade_costs.build(hs_code="10063020", market="AE", quantity_mt=100.0, supplier_address=None, order_lines=TWO,
                                  freight_usd_per_mt=None, freight_is_quote=False, qc_usd_per_mt=None, qc_is_quote=False)
    assert next(x for x in sheet.lines if x.key == "ocean_freight").usd_per_mt == 70.0


def test_an_incentive_counts_for_the_product_that_has_it():
    async def pct(hs):
        return 4.0 if hs == "10064000" else 0.0
    assert run(ol.weighted_pct(TWO, pct)) == 1.0  # 4 % on 24,000 of 96,000
    assert run(ol.weighted_pct([], pct)) == 0.0


def test_volume_only_when_every_product_is_measured(monkeypatch):
    sizes = {"10063020": 1.5, "10064000": 2.0}
    monkeypatch.setattr("shared.catalogue.line_for", lambda hs: NS(m3_per_mt=sizes.get(hs)))
    assert ol.volume(TWO) == 170.0
    sizes.pop("10064000")
    assert ol.volume(TWO) is None


def test_every_negotiation_mail_says_what_the_average_means(world):  # noqa: F811
    from shared import company_profile
    _order(world)
    talk = make(NegotiationSession, deal_id="D-1")
    text = run(talks._with_products(talk, "buyer", "We can do USD 912." + company_profile.signature(), 912.0))
    assert "1121 basmati rice (5 kg bags) - 60 MT at USD 1,140.00/MT" in text and text.endswith(company_profile.signature())
    assert "950" not in text and "450" not in text
    assert run(talks._with_products(talk, "buyer", "Hello", None)) == "Hello"
    _order(world, order_lines=[])
    assert run(talks._with_products(talk, "buyer", "Hello", 912.0)) == "Hello"
    assert run(talks._with_products(make(NegotiationSession, deal_id="gone"), "buyer", "Hello", 912.0)) == "Hello"


def test_order_mails_list_each_side_its_own_prices(world):  # noqa: F811
    _papers(world)
    ctx = {"deal_id": "D-1", "hs_code": "10063020", "product": "Rice"}
    pi, po = run(world.docs.get_pi_by_deal("D-1")), run(world.docs.get_po_by_deal("D-1"))
    _s, invoice = notifications._TEMPLATES["pi_issued"]({**ctx, "pi": pi})
    assert "Broken rice - 40 MT at" in invoice and "on average" in invoice and "450" not in invoice
    _s, order = notifications._TEMPLATES["po_issued"]({**ctx, "po": po})
    assert "Broken rice - 40 MT at" in order and "on average" in order and "600" not in order


# -- papers ---------------------------------------------------------------------------

def test_invoice_and_purchase_order_add_up(world):  # noqa: F811
    d = _order(world)
    rows, total, unit = dealmaker._price_list(d, "buyer", 957.77, 100.0)
    assert total == ol.amount(rows) and unit == total / 100 and len(rows) == 2
    with pytest.raises(dealmaker.OrderListMismatch, match="correct the list"):
        dealmaker._price_list(d, "buyer", 957.77, 90.0)
    assert dealmaker._price_list(NS(order_lines=[]), "buyer", 10.0, 5.0) == ([], 50.0, 10.0)


PAPERS = [DocumentType.COMMERCIAL_INVOICE, DocumentType.PACKING_LIST, DocumentType.CERTIFICATE_OF_ORIGIN, DocumentType.SDF,
          DocumentType.SHIPPING_BILL, DocumentType.SALES_CONTRACT, DocumentType.INSPECTION_ORDER, DocumentType.SHIPPING_INSTRUCTIONS]


@pytest.mark.parametrize("kind", PAPERS)
async def test_every_paper_names_every_product(paper_deal, tmp_path, kind):  # noqa: F811
    await _full_trade(paper_deal)
    from services.dealmaker import repository as dm
    small = [x.model_copy(update={"quantity_mt": x.quantity_mt / 5}) for x in TWO]  # 20 MT as in that trade
    paper_deal.order_lines = small
    for kind_, side in (("pi", "buyer"), ("po", "supplier")):
        rec = await getattr(dm._repository, f"get_{kind_}_by_deal")("D-DOC")
        rows = ol.priced(small, side)
        await getattr(dm._repository, f"save_{kind_}")(rec.model_copy(update={
            "order_lines": rows, "total_value": ol.amount(rows), "agreed_price": ol.amount(rows) / 20}))
    await compliance.record_loading("D-DOC", compliance.LoadingRecord(
        container_numbers=["MSCU1234565"], seal_numbers=["S"], loaded_quantity_mt=19.0, source="operator",
        lines=[{"line_no": 1, "loaded_mt": 11.0}, {"line_no": 2, "loaded_mt": 8.0}]))
    page = _html(tmp_path, await _gen(kind))
    assert "1121 basmati rice" in page and "Broken rice" in page and "10064000" in page
    if kind is DocumentType.COMMERCIAL_INVOICE:
        assert "13,200.00" in page and "4,800.00" in page and "18,000.00" in page  # 11 × 1,200 + 8 × 600


# -- checks, inspection and loading ------------------------------------------------------

def test_each_product_is_checked_on_its_own(world, monkeypatch):  # noqa: F811
    compliance.reset_for_tests()
    d = _order(world)
    asked = []

    async def check(hs):
        asked.append(hs)
        return compliance.Finding(code="hs_unverified", severity="review", message=hs, data={"hs_code": hs})
    monkeypatch.setattr(compliance, "check_hs", check)
    prices = []

    async def market(view, *, buyer_price, supplier_price):
        prices.append((view.hs_code, buyer_price, supplier_price))
        return [compliance.Finding(code="buyer_price_low", severity="review", message="low")]
    monkeypatch.setattr(compliance, "check_prices", market)
    found = run(compliance._prices_of(d, 912.0, 750.0))
    assert prices == [("10063020", 1140.0, 950.0), ("10064000", 570.0, 450.0)]
    assert [f.message for f in found] == ["1121 basmati rice: low", "Broken rice: low"]
    run(compliance.check_trade(d, stage="deal_created", persist=False))
    assert asked == ["10063020", "10064000"]
    compliance.reset_for_tests()


def test_the_inspector_gets_one_entry_per_product_without_prices(world, monkeypatch):  # noqa: F811
    _order(world)
    brief = run(trade_brief.brief("D-1"))
    assert brief["goods"] == "60 MT 1121 basmati rice (HS 10063020); 40 MT Broken rice (HS 10064000)"
    from shared.connectors.maersk import MaerskConnector
    from shared.connectors.qc_providers import QimaConnector, SgsConnector
    monkeypatch.setenv("QIMA_PRODUCT_CATEGORY_ID", "c")
    monkeypatch.setenv("QIMA_PRODUCT_FAMILY_ID", "f")
    monkeypatch.setenv("QIMA_PRODUCT_TYPE_ID", "t")
    request = {"deal_id": "D-1", "po_number": "PO-1", "quantity_mt": 100.0, "inspection_date": "2027-02-01", "hs_code": "10063020",
               "supplier": {"name": "Mill"}, "products": [x.model_dump(exclude={"buyer_price", "supplier_price"}) for x in TWO]}
    order = QimaConnector().build_inspection_order(request, "u1")
    goods = next(v for v in order.values() if isinstance(v, list) and v and isinstance(v[0], dict) and "prodReference" in v[0])
    assert [(g["name"], g["prodReference"], g["prodQuantity"]) for g in goods] == [
        ("1121 basmati rice", "10063020", 60), ("Broken rice", "10064000", 40)]
    assert goods[0]["unitPacking"] == "5 kg bags"
    portal = SgsConnector().booking_request(request, "R-1")
    assert len(portal["product"]["items"]) == 2 and "1200" not in str(portal) and "950" not in str(portal)
    assert '"HSCodes": ["10063020", "10064000"]' in json.dumps(MaerskConnector().build_booking({
        "deal_id": "D-1", "quantity_mt": 100.0, "hs_codes": ["10063020", "10064000"], "origin_port": "Chennai, IN",
        "destination_port": "Jebel Ali, AE", "ready_date": "2027-02-01"}))


def test_loaded_tonnes_are_given_for_every_product(world):  # noqa: F811
    d = _order(world)
    both = [{"line_no": 1, "loaded_mt": 59}, {"line_no": 2, "loaded_mt": 40}]
    assert ol.loaded_lines(d, both)[0] == {"line_no": 1, "loaded_mt": 59.0}
    for given, says in ((both[:1], "every product"), ([{"line_no": 1, "loaded_mt": 0}, {"line_no": 2, "loaded_mt": 0}], "nothing was loaded")):
        with pytest.raises(ol.OrderLinesError, match=says):
            ol.loaded_lines(d, given)
    with pytest.raises(ol.OrderLinesError, match="one product"):
        ol.loaded_lines(NS(order_lines=[]), both)
    assert [r["quantity_mt"] for r in ol.at_loading(SOLD, NS(lines=[], loaded_quantity_mt=99.0))] == [59.4, 39.6]
    assert len(ol.at_loading(SOLD, NS(lines=[{"line_no": 1, "loaded_mt": 60}, {"line_no": 2, "loaded_mt": 0}]))) == 1


def test_the_shipment_is_compared_product_by_product(world):  # noqa: F811
    d = _order(world)

    def check(lines):
        return [f.code for f in compliance._products_loaded(d, compliance.LoadingRecord(lines=lines, source="operator"), 0.05)]
    assert check([]) == ["shipment_products_unknown"]
    assert check([{"line_no": 1, "loaded_mt": 50}, {"line_no": 2, "loaded_mt": 50}]) == ["shipment_product_mismatch"]  # total is right
    assert check([{"line_no": 1, "loaded_mt": 60}, {"line_no": 2, "loaded_mt": 39}]) == []
    assert compliance._products_loaded(NS(order_lines=[]), compliance.LoadingRecord(source="operator"), 0.05) == []


def test_staff_record_the_loading_per_product(world, monkeypatch):  # noqa: F811
    compliance.reset_for_tests()
    _order(world, status="QC_PASSED")
    monkeypatch.setattr("services.shield_link.service._emit", AsyncMock(), raising=False)
    run(shield.record_loading("D-1", LoadingRecordRequest(
        container_numbers=["MSCU1234565"], seal_numbers=["S1"], lines=[LoadedProduct(line_no=1, loaded_mt=59), LoadedProduct(line_no=2, loaded_mt=40)])))
    seen = run(compliance.get_record("D-1")).loading
    assert seen.loaded_quantity_mt == 99.0 and ol.loaded_by_line(seen) == {1: 59.0, 2: 40.0}
    compliance.reset_for_tests()


# -- money back, pages and files ----------------------------------------------------------

def _weighed(one, two):
    run(compliance.record_loading("D-1", compliance.LoadingRecord(
        container_numbers=["MSCU1234565"], seal_numbers=["S1"], loaded_quantity_mt=one + two, source="operator",
        lines=[{"line_no": 1, "loaded_mt": one}, {"line_no": 2, "loaded_mt": two}])))


def test_money_back_is_the_price_of_the_product_that_is_short(w):  # noqa: F811
    _order(w)
    _papers(w)
    _weighed(60.0, 38.0)
    assert _loaded(w, 98.0)
    gate = _open_gate(w)
    assert gate.financial_impact_usd == 1200.0 and "2 MT Broken rice" in gate.summary and "900.00 less" in gate.summary


def test_without_tonnes_per_product_a_person_is_asked(w, monkeypatch):  # noqa: F811
    _order(w)
    _papers(w)
    told = AsyncMock()
    monkeypatch.setattr(mb, "_tell_person", told)
    assert _loaded(w, 98.0) is None and _gates(w, "REFUND_ESCROW") == []
    assert told.await_args.args[1] == "MONEY_BACK:which_product_is_short"
    told.reset_mock()
    assert _loaded(w, 100.0) is None and told.await_count == 0  # the whole order is in the box: nothing to ask


def test_no_standby_supplier_for_a_list(world, monkeypatch):  # noqa: F811
    """A price for one product says nothing about the whole list: only the chosen supplier stays."""
    from shared.orchestration import supplier_commitment as sc
    monkeypatch.setattr(sc, "_manual_standbys", AsyncMock(return_value=[]))
    offers = [NS(supplier_id=i, company_name=i, fob_price_usd_per_mt=p, email=f"{i}@x.invalid") for i, p in (("S-1", 750), ("S-2", 700))]
    deal = NS(match_results=[], supplier_offers=offers, winning_supplier_id="S-1", order_lines=[])
    assert {r["supplier_id"] for r in run(sc.standby_suppliers(deal))} == {"S-1", "S-2"}
    deal.order_lines = TWO
    assert [r["supplier_id"] for r in run(sc.standby_suppliers(deal))] == ["S-1"]


def test_a_claim_says_that_the_offer_is_an_average(w):  # noqa: F811
    assert run(mb._several_products("D-1")) == ""
    _papers(w)
    assert "Broken rice 600.00/MT" in run(mb._several_products("D-1"))


def test_each_page_lists_the_products_at_its_own_price(world):  # noqa: F811
    rows = portal_facts._lines(SOLD)
    assert rows[1] == {"product": "Broken rice", "quantity": "40 MT", "price": portal_facts.money(600.0, "USD")}
    assert portal_facts._lines(None) == []


def test_a_file_may_name_any_code_of_the_order():
    order = {"hs_code": "10063020", "hs_codes": ["10063020", "10064000"], "quantity_mt": 100.0}
    assert reader.compare("coo", "HS code 10064000, 100 MT", order)[0] == []
    wrong = reader.compare("coo", "HS code 08039010, 100 MT", order)[0]
    assert wrong[0]["field"] == "hs_code" and wrong[0]["expected"] == "100630, 100640"
