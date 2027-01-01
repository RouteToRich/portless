"""The provider simulators refuse what the real provider refuses, and their controls change what PortLess reads next."""
from __future__ import annotations

import json

import httpx
import pytest

from services.carrier_sandbox import main as carrier_main
from services.carrier_sandbox import maersk
from services.escrow_sandbox import escrow_com, tazapay
from services.escrow_sandbox import main as escrow_main
from services.qc_sandbox import main as qc_main
from services.qc_sandbox import portal, qima

AUTH = ("key", "secret")


def _client(app, **kw) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://sandbox.invalid", **kw)


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    for var in ("TAZAPAY_WEBHOOK_SECRET", "SGS_WEBHOOK_SECRET", "BUREAU_VERITAS_WEBHOOK_SECRET", "QC_SANDBOX_URL",
                "ESCROW_SANDBOX_URL", "CARRIER_SANDBOX_URL"):
        monkeypatch.setenv(var, "")
    for module in (carrier_main, escrow_main, qc_main):
        module.reset()
    yield
    for module in (carrier_main, escrow_main, qc_main):
        module.reset()


def _why(resp: httpx.Response) -> str:
    return json.dumps(resp.json())


# ---------------------------------------------------------------------------
# Maersk
# ---------------------------------------------------------------------------

MA = "/maersk"
BOOKINGS = MA + "/dcsa/bkg/v2/bookings"
EVENTS = MA + "/track-and-trace-private/events"
DOCS = MA + "/dcsa/ebl/v3/transport-documents"
TOKEN = MA + "/customer-identity/oauth/v2/access_token"
CREDENTIALS = {"grant_type": "client_credentials", "client_id": "a", "client_secret": "b"}


def _vgm_path(tdr: str) -> str:
    return f"{MA}/export-shipments/vgm/v1/shipments/{tdr}/vgm"


def _booking(**kw) -> dict:
    return {"carrierServiceCode": "AE1", "receiptTypeAtOrigin": "CY", "deliveryTypeAtDestination": "CY",
            "cargoMovementTypeAtOrigin": "FCL", "cargoMovementTypeAtDestination": "FCL",
            "requestedEquipments": [{"ISOEquipmentCode": "22G1", "units": 2}], **kw}


@pytest.fixture
async def carrier():
    async with _client(carrier_main.app, headers={"Consumer-Key": "ck"}) as client:
        token = (await client.post(TOKEN, data=CREDENTIALS)).json()["access_token"]
        client.headers["authorization"] = f"Bearer {token}"
        yield client


async def test_maersk_signs_nobody_in_without_all_credentials():
    async with _client(carrier_main.app) as client:
        assert (await client.post(TOKEN, data={**CREDENTIALS, "client_secret": ""}, headers={"Consumer-Key": "k"})).status_code == 400
        assert (await client.post(TOKEN, data=CREDENTIALS)).status_code == 401
        assert "Consumer-Key" in _why(await client.get(BOOKINGS + "/1"))
        assert "access token" in _why(await client.get(BOOKINGS + "/1", headers={"Consumer-Key": "k", "authorization": "Bearer old"}))
    assert not maersk.STATE.tokens


@pytest.mark.parametrize("change, said", [
    ({"carrierServiceCode": None}, "carrierServiceCode is required"),
    ({"requestedEquipments": [{"units": 1}]}, "ISOEquipmentCode"),
    ({"requestedEquipments": [{"ISOEquipmentCode": "22G1", "units": 0}]}, "units >= 1"),
])
async def test_maersk_refuses_an_incomplete_booking(carrier, change, said):
    resp = await carrier.post(BOOKINGS, json=_booking(**change))
    assert resp.status_code == 400 and said in _why(resp)
    assert not maersk.STATE.bookings


async def test_a_changed_booking_keeps_its_number_and_waits_for_maersk(carrier):
    ref = (await carrier.post(BOOKINGS, json=_booking())).json()["carrierBookingReference"]
    resp = await carrier.patch(f"{BOOKINGS}/{ref}", json={"carrierBookingReference": "HACK", "bookingStatus": "CONFIRMED",
                                                          "expectedDepartureDate": "2027-05-01"})
    assert resp.json()["bookingStatus"] == "PENDING_UPDATE"
    assert (await carrier.get(f"{BOOKINGS}/{ref}")).json()["carrierBookingReference"] == ref
    again = (await carrier.post(f"{MA}/_sandbox/bookings/{ref}/confirm")).json()
    assert again["bookingStatus"] == "CONFIRMED"
    assert again["transportPlan"][0]["plannedDepartureDate"].startswith("2027-05-01")


async def test_a_booking_is_cancelled_only_before_the_ship_leaves(carrier):
    first = (await carrier.post(BOOKINGS, json=_booking())).json()["carrierBookingReference"]
    assert (await carrier.delete(f"{BOOKINGS}/{first}")).status_code == 204
    assert (await carrier.get(f"{BOOKINGS}/{first}")).json()["bookingStatus"] == "CANCELLED"
    # confirming it again does not bring it back, and it does not move
    assert (await carrier.post(f"{MA}/_sandbox/bookings/{first}/confirm")).json()["bookingStatus"] == "CANCELLED"
    assert (await carrier.post(f"{MA}/_sandbox/bookings/{first}/advance")).status_code == 409

    second = (await carrier.post(BOOKINGS, json=_booking())).json()["carrierBookingReference"]
    await carrier.post(f"{MA}/_sandbox/bookings/{second}/advance", json={"to": "DEPA"})
    resp = await carrier.delete(f"{BOOKINGS}/{second}")
    assert resp.status_code == 409 and "departed" in _why(resp)
    assert (await carrier.delete(f"{BOOKINGS}/404404")).status_code == 404


async def test_ship_news_is_found_by_booking_document_or_container(carrier):
    booking = (await carrier.post(BOOKINGS, json=_booking(shipmentLocations=[
        {"locationTypeCode": "POL", "location": {"UNLocationCode": "INNSA"}}]))).json()
    ref, boxes = booking["carrierBookingReference"], [e["equipmentReference"] for e in booking["confirmedEquipments"]]
    moved = (await carrier.post(f"{MA}/_sandbox/bookings/{ref}/advance", json={"to": "ARRI"})).json()
    assert moved["added"] == 2 + 2 + 1 + 1  # gate-in and loading per box, then the ship
    assert (await carrier.get(EVENTS)).status_code == 400
    by_document = (await carrier.get(EVENTS, params={"transportDocumentReference": ref})).json()
    assert len(by_document) == 6
    assert by_document[0]["eventLocation"]["UNLocationCode"] == "INNSA"
    assert by_document[-1]["eventLocation"]["UNLocationCode"] is None  # no port of discharge was booked
    for params in ({"equipmentReference": boxes[0]}, {"equipmentReference": boxes[0], "carrierBookingReference": ref}):
        mine = (await carrier.get(EVENTS, params=params)).json()
        assert len(mine) == 4 and boxes[1] not in {e.get("equipmentReference") for e in mine}
    assert (await carrier.get(EVENTS, params={"transportDocumentReference": "none"})).json() == []
    await carrier.post(f"{MA}/_sandbox/bookings/{ref}/advance", json={"to": "GTOT"})
    done = (await carrier.post(f"{MA}/_sandbox/bookings/{ref}/advance")).json()
    assert done["added"] == 0 and len(done["events"]) == 10  # the journey is over


async def test_the_bill_of_lading_is_issued_after_approval_and_weight_in_either_order(carrier):
    for weight_first in (True, False):
        booking = (await carrier.post(BOOKINGS, json=_booking())).json()
        tdr = booking["transportDocumentReference"]
        vgm = {"containers": [{"equipmentReference": e["equipmentReference"], "verifiedGrossMass": 21000,
                               "weighingMethod": "METHOD2", "responsibleParty": "PortLess"}
                              for e in booking["confirmedEquipments"]]}
        assert (await carrier.get(_vgm_path(tdr))).status_code == 404
        steps = [carrier.post(_vgm_path(tdr), json=vgm), carrier.patch(f"{DOCS}/{tdr}/approve")]
        for n, step in enumerate(steps if weight_first else reversed(steps)):
            assert (await step).status_code in (200, 202)
            status = (await carrier.get(f"{DOCS}/{tdr}")).json()["transportDocumentStatus"]
            assert (status == "ISSUED") is (n == 1)
        assert (await carrier.get(_vgm_path(tdr))).json()["containers"] == vgm["containers"]
        assert (await carrier.patch(f"{DOCS}/{tdr}/approve")).status_code == 409


@pytest.mark.parametrize("change, said", [
    ({"verifiedGrossMass": None}, "verifiedGrossMass is required"),
    ({"weighingMethod": "GUESS"}, "METHOD1 or METHOD2"),
    ({"equipmentReference": "XXXU0000000"}, "not on this booking"),
    ({"verifiedGrossMass": -5}, "must be positive"),
])
async def test_a_wrong_container_weight_is_refused_and_not_kept(carrier, change, said):
    booking = (await carrier.post(BOOKINGS, json=_booking())).json()
    tdr = booking["transportDocumentReference"]
    row = {"equipmentReference": booking["confirmedEquipments"][0]["equipmentReference"], "verifiedGrossMass": 21000,
           "weighingMethod": "METHOD1", "responsibleParty": "PortLess", **change}
    resp = await carrier.post(_vgm_path(tdr), json={"containers": [row]})
    assert resp.status_code == 400 and said in _why(resp)
    assert (await carrier.post(_vgm_path(tdr), json={})).status_code == 400
    assert tdr not in maersk.STATE.vgm


async def test_unknown_papers_and_the_manual_controls_of_maersk(carrier):
    assert (await carrier.get(f"{DOCS}/none")).status_code == 404
    assert (await carrier.patch(f"{DOCS}/none/approve")).status_code == 404
    assert "unknown transport document" in _why(await carrier.post(_vgm_path("none"), json={"containers": [{}]}))
    assert (await carrier.post(f"{MA}/_sandbox/transport-documents/none/issue")).status_code == 404

    assert (await carrier.post(f"{MA}/_sandbox/config")).json() == {"auto": True}
    assert (await carrier.post(f"{MA}/_sandbox/config", json={"auto": False})).json() == {"auto": False}
    ref = (await carrier.post(BOOKINGS, json=_booking())).json()["carrierBookingReference"]
    assert (await carrier.get(f"{BOOKINGS}/{ref}")).json()["bookingStatus"] == "RECEIVED"  # nobody confirmed it
    await carrier.post(f"{MA}/_sandbox/bookings/{ref}/confirm")
    issued = (await carrier.post(f"{MA}/_sandbox/transport-documents/{ref}/issue")).json()
    assert issued["transportDocumentStatus"] == "ISSUED" and issued["issueDate"]
    assert (await carrier.post(f"{MA}/_sandbox/bookings/{ref}/reject")).json()["bookingStatus"] == "REJECTED"


# ---------------------------------------------------------------------------
# Escrow.com
# ---------------------------------------------------------------------------

EC = "/escrow-com/2017-09-01/transaction"
EC_BOX = "/escrow-com/_sandbox/transaction"


def _milestone(**kw) -> dict:
    return {"type": "milestone", "title": "T", "inspection_period": 86400, "schedule": [
        {"amount": 100, "due_date": "2027-02-01", "payer_customer": "buyer@b.invalid", "beneficiary_customer": "me"}], **kw}


def _transaction(**kw) -> dict:
    return {"description": "Rice", "parties": [{"role": "buyer", "customer": "buyer@b.invalid"}, {"role": "seller", "customer": "me"}],
            "items": [_milestone(), _milestone()], **kw}


@pytest.fixture
async def escrow():
    async with _client(escrow_main.app, auth=AUTH) as client:
        yield client


_PAY = {"amount": 1, "due_date": "2027-02-01", "payer_customer": "a", "beneficiary_customer": "b"}


@pytest.mark.parametrize("change, said", [
    ({"description": ""}, "description is required"),
    ({"parties": [{"role": "seller", "customer": "me"}]}, "exactly one buyer"),
    ({"items": []}, "at least one item"),
    ({"items": [_milestone(type="general_merchandise")]}, "milestone"),
    ({"items": [_milestone(inspection_period=90000)]}, "whole days"),
    ({"items": [_milestone(schedule=[])]}, "needs a schedule"),
    ({"items": [_milestone(schedule=[{**_PAY, "due_date": None}])]}, "due_date"),
    ({"items": [_milestone(schedule=[{**_PAY, "payer_customer": None}])]}, "payer_customer"),
])
async def test_escrow_com_refuses_a_transaction_that_breaks_its_rules(escrow, change, said):
    resp = await escrow.post(EC, json=_transaction(**change))
    assert resp.status_code == 422 and said in _why(resp)
    assert not escrow_com.STATE.transactions


async def _opened(escrow) -> tuple[str, list[int]]:
    txn = (await escrow.post(EC, json=_transaction())).json()
    return f"{EC}/{txn['id']}", [i["id"] for i in txn["items"]]


async def test_a_milestone_is_delivered_once_and_only_when_paid(escrow):
    url, items = await _opened(escrow)
    ship = {"action": "ship", "shipping_information": {"tracking_id": "1"}}
    assert "not funded" in _why(await escrow.patch(f"{url}/item/{items[0]}", json=ship))
    await escrow.post(f"{EC_BOX}/{url.rsplit('/', 1)[1]}/pay")
    first = (await escrow.patch(f"{url}/item/{items[0]}", json=ship)).json()["items"][0]
    assert first["status"]["accepted"] and first["schedule"][0]["status"]["disbursed_to_beneficiary"]
    again = await escrow.patch(f"{url}/item/{items[0]}", json={"action": "ship", "shipping_information": {"tracking_id": "2"}})
    assert again.json()["items"][0]["shipping_information"] == {"tracking_id": "1"}  # the second send changes nothing
    assert (await escrow.patch(f"{url}/item/{items[1]}", json={"action": "accept"})).status_code == 403
    assert "unsupported" in _why(await escrow.patch(f"{url}/item/{items[1]}", json={"action": "fly"}))
    assert (await escrow.patch(f"{url}/item/7", json=ship)).status_code == 404


async def test_escrow_com_cancels_what_is_open_and_nothing_twice(escrow):
    url, items = await _opened(escrow)
    number = url.rsplit("/", 1)[1]
    assert (await escrow.patch(url, json={"action": "agree"})).json()["is_cancelled"] is False
    assert "unsupported" in _why(await escrow.patch(url, json={"action": "sell"}))
    await escrow.post(f"{EC_BOX}/{number}/pay")
    await escrow.patch(f"{url}/item/{items[0]}", json={"action": "ship"})
    txn = (await escrow.patch(url, json={"action": "cancel"})).json()
    assert txn["is_cancelled"] and txn["close_date"]
    assert [i["status"]["canceled"] for i in txn["items"]] == [False, True]  # a paid-out stage stays as it is
    assert "already cancelled" in _why(await escrow.patch(url, json={"action": "cancel"}))
    assert "is cancelled" in _why(await escrow.patch(f"{url}/item/{items[1]}", json={"action": "ship"}))

    whole, parts = await _opened(escrow)
    await escrow.post(f"{EC_BOX}/{whole.rsplit('/', 1)[1]}/pay")
    for item in parts:
        await escrow.patch(f"{whole}/item/{item}", json={"action": "ship"})
    assert "complete" in _why(await escrow.patch(whole, json={"action": "cancel"}))
    assert (await escrow.get(f"{EC}/1")).status_code == 404


async def test_the_buyer_accepts_or_refuses_a_milestone_by_hand(escrow):
    assert (await escrow.post("/escrow-com/_sandbox/config")).json() == {"auto_accept": True}
    assert (await escrow.post("/escrow-com/_sandbox/config", json={"auto_accept": False})).json() == {"auto_accept": False}
    url, items = await _opened(escrow)
    box = f"{EC_BOX}/{url.rsplit('/', 1)[1]}"
    await escrow.post(f"{box}/pay")
    assert "not delivered" in _why(await escrow.post(f"{box}/item/{items[0]}/accept"))
    shipped = (await escrow.patch(f"{url}/item/{items[0]}", json={"action": "ship"})).json()
    assert shipped["items"][0]["status"]["accepted"] is False
    assert (await escrow.post(f"{box}/item/{items[0]}/accept")).json()["items"][0]["status"]["accepted"] is True
    refused = (await escrow.post(f"{box}/item/{items[1]}/reject")).json()["items"][1]["status"]
    assert refused["rejected"] and refused["in_dispute"]


# ---------------------------------------------------------------------------
# Tazapay
# ---------------------------------------------------------------------------

TZ = "/tazapay/v3"
TZ_BOX = "/tazapay/_sandbox"


def _hold(**kw) -> dict:
    return {"invoice_currency": "USD", "amount": 100000, "transaction_description": "Rice",
            "customer_details": {"name": "B", "email": "b@b.invalid", "country": "DE"}, **kw}


@pytest.mark.parametrize("change, said", [
    ({"transaction_description": ""}, "transaction_description is required"),
    ({"amount": "many"}, "minor unit"),
    ({"amount": -1}, "must be positive"),
    ({"customer_details": {"name": "B", "email": "b@b.invalid"}}, "customer_details.country"),
])
async def test_tazapay_refuses_an_incomplete_escrow(escrow, change, said):
    resp = await escrow.post(f"{TZ}/escrow", json=_hold(**change))
    assert resp.status_code == 400 and said in _why(resp)
    assert not tazapay.STATE.escrows


async def test_tazapay_refuses_broken_json_and_unknown_escrows(escrow):
    assert "invalid JSON" in _why(await escrow.post(f"{TZ}/escrow", content=b"{nope"))
    assert (await escrow.get(f"{TZ}/escrow/esc_none")).status_code == 404
    assert (await escrow.post(f"{TZ_BOX}/document/doc_none/verify")).status_code == 404


async def test_an_unpaid_escrow_expires_and_a_paid_one_does_not(escrow):
    unpaid, paid = [(await escrow.post(f"{TZ}/escrow", json=_hold())).json()["data"]["id"] for _ in range(2)]
    changed = await escrow.put(f"{TZ}/escrow/{unpaid}", json={"metadata": {"deal": "D1"}, "items": [{"name": "rice"}]})
    assert changed.json()["data"]["metadata"] == {"deal": "D1"}
    kept = (await escrow.put(f"{TZ}/escrow/{unpaid}", json={})).json()["data"]
    assert kept["items"] == [{"name": "rice"}] and kept["metadata"] == {"deal": "D1"}
    assert (await escrow.post(f"{TZ}/escrow/{unpaid}/expire")).json()["data"]["status"] == "expired"
    await escrow.post(f"{TZ_BOX}/escrow/{paid}/pay")
    assert "refund it" in _why(await escrow.post(f"{TZ}/escrow/{paid}/expire"))
    assert (await escrow.get(f"{TZ}/escrow/{paid}")).json()["data"]["status"] == "active"


async def test_release_papers_need_a_paid_escrow_and_can_be_refused(escrow):
    eid = (await escrow.post(f"{TZ}/escrow", json=_hold())).json()["data"]["id"]
    paper = {"url": "https://x.invalid/p", "type": "proof", "reference": eid}
    assert "url is required" in _why(await escrow.post(f"{TZ}/document", json={**paper, "url": ""}))
    assert "once the escrow is paid" in _why(await escrow.post(f"{TZ}/document", json=paper))
    await escrow.post(f"{TZ_BOX}/escrow/{eid}/pay", json={"amount": 400})
    assert (await escrow.post(f"{TZ_BOX}/config")).json() == {"auto_verify": True}
    await escrow.post(f"{TZ_BOX}/config", json={"auto_verify": False})
    docs = [(await escrow.post(f"{TZ}/document", json=paper)).json()["data"]["id"] for _ in range(2)]
    await escrow.post(f"{TZ_BOX}/document/{docs[0]}/verify")
    await escrow.post(f"{TZ_BOX}/document/{docs[1]}/verify", json={"status": "failed"})
    seen = (await escrow.get(f"{TZ}/escrow/{eid}")).json()["data"]
    assert [d["status"] for d in seen["transaction_documents"]] == ["verified", "failed"]
    assert seen["partially_paid"] is True


async def test_a_refund_never_gives_back_more_than_was_paid(escrow):
    eid = (await escrow.post(f"{TZ}/escrow", json=_hold())).json()["data"]["id"]
    assert "payin is required" in _why(await escrow.post(f"{TZ}/refund", json={}))
    assert "nothing paid" in _why(await escrow.post(f"{TZ}/refund", json={"payin": eid}))
    await escrow.post(f"{TZ_BOX}/escrow/{eid}/pay")
    part = (await escrow.post(f"{TZ}/refund", json={"payin": eid, "amount": 30000})).json()["data"]
    assert (part["amount"], part["currency"], part["status"]) == (30000, "usd", "succeeded")
    assert (await escrow.get(f"{TZ}/escrow/{eid}")).json()["data"]["payment_status"] == "paid"
    assert "exceeds" in _why(await escrow.post(f"{TZ}/refund", json={"payin": eid, "amount": 70001}))
    await escrow.post(f"{TZ}/refund", json={"payin": eid, "amount": 70000})
    assert (await escrow.get(f"{TZ}/escrow/{eid}")).json()["data"]["payment_status"] == "refunded"
    assert len(tazapay.STATE.refunds) == 2


# ---------------------------------------------------------------------------
# QIMA
# ---------------------------------------------------------------------------

QU = f"/user/{qima.SANDBOX_USER_ID}"
QIMA_LOGIN = {"account": qima.SANDBOX_ACCOUNT, "password": qima.md5_hex(qima.SANDBOX_PASSWORD), "userType": "client"}


def _inspection(**kw) -> dict:
    return {"userId": qima.SANDBOX_USER_ID, "serviceDate": "18-DEC-2030", "serviceType": "1", "supplierName": "Mill",
            "supplierContactName": "M", "supplierCountryID": "India", "supplierAddress": "1 Road", "factoryName": "Mill",
            "referenceNumber": "PO-1",
            "products": [{"name": "Rice", "categoryId": "c", "familyId": "f", "typeId": "t", "prodQuantity": 20}], **kw}


@pytest.fixture
async def inspector():
    async with _client(qc_main.app, headers={"ai-api-access-token": qima.SANDBOX_ACCESS_TOKEN, "referer": qima.REFERER}) as client:
        token = (await client.post("/auth/v2/token", json=QIMA_LOGIN)).json()["content"]["token"]
        client.headers.update({"authorization": f"Bearer {token['token']}", "ai-user-id": token["userId"],
                               "ai-api-refresh-key": token["refreshKey"]})
        yield client


async def test_qima_sign_in_needs_the_right_user_and_kind(inspector):
    assert (await inspector.post("/auth/v2/token", json={**QIMA_LOGIN, "userType": "robot"})).status_code == 403
    assert (await inspector.post("/auth/v2/token", json={**QIMA_LOGIN, "password": "x"})).status_code == 401
    assert (await inspector.put("/auth/v2/token", headers={"ai-api-access-token": "x"})).status_code == 403
    assert (await inspector.put("/auth/v2/token", headers={"ai-api-refresh-key": "x"})).status_code == 401
    assert (await inspector.delete("/auth/v2/token", headers={"ai-api-refresh-key": "x"})).status_code == 401
    assert (await inspector.delete("/auth/v2/token")).json()["content"] is True
    assert (await inspector.get(f"{QU}/reports")).status_code == 401  # the token is gone


async def test_no_qima_page_opens_without_a_valid_session(inspector):
    stranger = {"authorization": "Bearer none"}
    for method, path in (("GET", f"{QU}/inspection-orders"), ("GET", f"{QU}/inspection-order/1"), ("DELETE", f"{QU}/inspection/1"),
                         ("GET", f"{QU}/reports"), ("GET", f"{QU}/report/1/pdf-info"), ("GET", f"{QU}/interactive-report/1"),
                         ("GET", f"{QU}/file/1"), ("POST", "/v1.0/inspection"), ("POST", "/v1.0/async-inspection"),
                         ("GET", "/booking-result/1")):
        resp = await inspector.request(method, path, headers=stranger)
        assert resp.status_code == 401, path
    assert (await inspector.get(f"{QU}/reports", headers={"ai-api-access-token": "x"})).status_code == 403
    assert (await inspector.get("/user/SOMEBODY/reports")).status_code == 401


@pytest.mark.parametrize("change, said", [
    ({"userId": "x"}, "userId must match"),
    ({"serviceDate": "2030-12-18"}, "serviceDate"),
    ({"shipDate": "soon"}, "shipDate"),
    ({"serviceType": "77"}, "not a valid inspection service type"),
    ({"supplierAddress": ""}, "supplierAddress"),
    ({"products": []}, "At least one product"),
    ({"products": [{"name": "Rice"}]}, "missing categoryId"),
])
async def test_qima_refuses_an_incomplete_inspection_now_or_later(inspector, change, said):
    direct = await inspector.post("/v1.0/inspection", json=_inspection(**change))
    assert direct.status_code == 400 and said in direct.json()["message"]
    request_id = (await inspector.post("/v1.0/async-inspection", json=_inspection(**change))).json()["content"]
    assert (await inspector.get(f"/booking-result/{request_id}")).json()["content"]["status"] == "PENDING"
    answer = (await inspector.get(f"/booking-result/{request_id}")).json()["content"]
    assert answer["status"] == "FAILED" and said in answer["comments"]
    assert not qima.STATE.orders


async def test_a_known_supplier_code_replaces_the_supplier_details(inspector):
    body = _inspection(supplierCode="S-9", supplierName=None, supplierContactName=None, supplierAddress=None)
    assert (await inspector.post("/v1.0/inspection", json=body)).status_code == 200


async def test_a_late_booking_answer_is_the_same_order_each_time(inspector):
    request_id = (await inspector.post("/v1.0/async-inspection", json=_inspection())).json()["content"]
    answers = [(await inspector.get(f"/booking-result/{request_id}")).json()["content"] for _ in range(3)]
    assert [a["status"] for a in answers] == ["PENDING", "SUCCEED", "SUCCEED"]
    assert answers[1]["orderId"] == answers[2]["orderId"] and len(qima.STATE.orders) == 1
    assert (await inspector.get("/booking-result/none")).status_code == 500


async def test_orders_are_found_by_service_status_and_word(inspector):
    order = (await inspector.post("/v1.0/inspection", json=_inspection(products=[
        {"name": "Rice", "categoryId": "c", "familyId": "f", "typeId": "t", "poNumber": "PO-1"}]))).json()
    order_id = order["content"]["orderGeneralInfo"]["orderId"]

    async def found(**params) -> int:
        return (await inspector.get(f"{QU}/inspection-orders", params=params)).json()["content"]["totalSize"]

    assert await found() == 1 and await found(keyword="po-1") == 1
    assert await found(**{"service-type": "dupro"}) == 0 and await found(status="60") == 0 and await found(keyword="wheat") == 0
    assert (await inspector.get(f"{QU}/inspection-order/none")).status_code == 500
    assert (await inspector.delete(f"{QU}/inspection/{order_id}")).status_code == 400  # a reason is needed
    assert (await inspector.delete(f"{QU}/inspection/{order_id}", params={"reason": "late"})).json()["content"] is True
    assert (await inspector.delete(f"{QU}/inspection/{order_id}", params={"reason": "late"})).status_code == 500
    shown = (await inspector.get("/_sandbox/qima/orders")).json()["content"]
    assert [(o["cancel_reason"], o["orderGeneralInfo"]["status"]) for o in shown] == [("late", "90")]


async def test_a_failed_inspection_reads_failed_in_every_report(inspector):
    order = (await inspector.post("/v1.0/inspection", json=_inspection())).json()["content"]
    order_id, product = order["orderGeneralInfo"]["orderId"], order["products"][0]["productBean"]["productId"]
    assert (await inspector.get(f"{QU}/report/{product}/pdf-info")).status_code == 500  # nothing inspected yet
    assert (await inspector.post("/_sandbox/qima/orders/none/validate")).status_code == 404
    assert (await inspector.post("/_sandbox/qima/orders/none/inspect")).status_code == 404
    moved = (await inspector.post(f"/_sandbox/qima/orders/{order_id}/validate", json={"inspection_date": "2030-12-20"})).json()
    assert moved["content"]["orderGeneralInfo"]["actualInspectionDate"] == "20-Dec-2030"
    await inspector.post(f"/_sandbox/qima/orders/{order_id}/inspect", json={"result": "FAIL"})
    path = f"{QU}/interactive-report/{product}"
    assert (await inspector.get(path, params={"orderId": "other"})).status_code == 500
    report = (await inspector.get(path, params={"orderId": order_id})).json()["content"]
    assert report["overallResult"]["overallResult"] == "Fail" and report["assessmentResults"][0]["result"] == "Fail"
    meta = (await inspector.get(f"{QU}/report/{product}/pdf-info")).json()["content"][0]
    pdf = await inspector.get(f"{QU}/file/{meta['id']}")
    assert pdf.content.startswith(b"%PDF") and len(pdf.content) == meta["fileSize"]
    assert (await inspector.get(f"{QU}/file/none")).status_code == 500
    assert (await inspector.get(f"{QU}/reports", params={"status": "40"})).json()["content"]["totalSize"] == 0


async def test_expired_sign_ins_and_a_clean_start(inspector):
    await inspector.post("/v1.0/inspection", json=_inspection())
    assert (await inspector.post("/_sandbox/qima/expire-tokens")).json()["content"] == 1
    assert (await inspector.get(f"{QU}/reports")).status_code == 401
    assert (await inspector.post("/_sandbox/qima/reset")).json()["content"] is True
    assert not qima.STATE.orders and not qima.STATE.tokens


# ---------------------------------------------------------------------------
# SGS / Bureau Veritas booking desks
# ---------------------------------------------------------------------------

async def test_a_booking_desk_refuses_what_it_does_not_know(inspector):
    for method, path in (("POST", "/_sandbox/acme/bookings"), ("GET", "/_sandbox/acme/bookings"),
                         ("POST", "/_sandbox/acme/bookings/1/confirm"), ("POST", "/_sandbox/acme/bookings/1/report"),
                         ("POST", "/_sandbox/sgs/bookings/1/confirm"), ("POST", "/_sandbox/sgs/bookings/1/report"),
                         ("GET", "/_sandbox/sgs/files/1")):
        resp = await inspector.request(method, path)
        assert resp.status_code == 404 and "not found" in resp.json()["detail"], path
    assert (await inspector.post("/_sandbox/sgs/bookings", json={"portless_ref": "R1"})).status_code == 422
    assert (await inspector.get("/_sandbox/sgs/bookings")).json() == {"bookings": {}}


async def test_the_desk_sends_its_news_to_portless(inspector, monkeypatch):
    got: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        got.append(request)
        return httpx.Response(202)

    real = httpx.AsyncClient
    monkeypatch.setattr(portal.httpx, "AsyncClient", lambda **kw: real(transport=httpx.MockTransport(handler)))
    await inspector.post("/_sandbox/bv/bookings", json={"portless_ref": "R1", "inspection_date": "2030-12-18"})
    confirmed = (await inspector.post("/_sandbox/bv/bookings/R1/confirm", json={"callback_url": "http://portless.invalid/"})).json()
    assert confirmed["webhook"]["delivered_status"] == 202
    assert str(got[0].url) == "http://portless.invalid/shield-link/qc/webhook"
    sent = json.loads(got[0].content)
    assert (sent["status"], sent["ext_ref"]) == ("CONFIRMED", "R1") and sent["provider_order_number"].startswith("BV-OSC-")
    assert "x-bv-signature" not in got[0].headers  # no secret, no signature
    report = (await inspector.post("/_sandbox/bv/bookings/R1/report", json={"result": "fail"})).json()["webhook"]
    assert "delivered_status" not in report and json.loads(report["body"])["result"] == "FAIL"
    assert (await inspector.post("/_sandbox/portal/reset")).json() == {"ok": True}
    assert not portal.STATE.bookings["bv"] and not portal.STATE.files
