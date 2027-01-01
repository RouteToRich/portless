"""Redkik API simulator: the published request and answer shapes the connector uses.

It checks what the description marks as required and prices the cover at ``rate_pct`` of the insured
value with a smallest premium, plus a technology fee. ``POST /redkik/_sandbox/play`` plays the insurer:
``rate_pct``, ``amendments`` (the policy wants changes), ``purchase_status`` (e.g. AWAITING_APPROVAL),
``clause``, ``currency``, ``down`` (answers 503).
"""
from __future__ import annotations

from datetime import UTC, datetime
from typing import Any
from uuid import uuid4

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import Response

router = APIRouter(prefix="/redkik")
API = "/api/v2"
COMMODITIES = ("Rice", "Wheat flour", "Spices", "Tea", "Coffee", "Sugar", "Vegetable oils", "Cotton textiles")
PDF = b"%PDF-1.4\n% PortLess simulator: not a real certificate\n%%EOF\n"


class _State:
    def __init__(self) -> None:
        self.reset()

    def reset(self) -> None:
        self.tokens: set[str] = set()
        self.offers: dict[str, dict[str, Any]] = {}
        self.bookings: dict[str, dict[str, Any]] = {}
        self.requests: list[dict[str, Any]] = []
        self.play: dict[str, Any] = {"rate_pct": 0.3, "amendments": [], "purchase_status": "ACTIVE",
                                     "clause": "Institute Cargo Clauses (A)", "currency": "USD", "down": False}


STATE = _State()


def _err(status: int, message: str) -> HTTPException:
    return HTTPException(status, detail={"name": "Error", "message": message, "status": status})


async def _signed_in(request: Request) -> dict[str, Any]:
    if STATE.play["down"]:
        raise _err(503, "the service is not available")
    if request.headers.get("authorization", "").removeprefix("Bearer ") not in STATE.tokens:
        raise _err(401, "invalid token")
    body = await request.json() if await request.body() else {}
    STATE.requests.append({"method": request.method, "path": request.url.path, "body": body})
    return body


@router.post(f"{API}/user/oauth/token")
async def token(request: Request) -> dict[str, Any]:
    if STATE.play["down"]:
        raise _err(503, "the service is not available")
    body = await request.json()
    if body.get("grant_type") != "client_credentials" or not body.get("client_id") or not body.get("client_secret"):
        raise _err(401, "client_credentials with client_id and client_secret required")
    value = uuid4().hex
    STATE.tokens.add(value)
    return {"access_token": value, "token_type": "Bearer", "expires_in": 3600}


@router.get(f"{API}/quote/quotes/setup")
async def setup(request: Request) -> dict[str, Any]:
    await _signed_in(request)
    return {"commodities": [{"id": f"c-{n.split()[0].lower()}", "name": n, "updatedAt": "2027-01-01T00:00:00Z"} for n in COMMODITIES],
            "currencies": [{"id": "USD", "symbol": "$", "decimalPlaces": 2, "divisionModifier": 100}],
            "policies": [{"id": "pol-1", "name": "Simulated open cover", "alias": "sim"}], "coverTypes": ["ALL_RISKS"], "currencyId": "USD"}


@router.post(f"{API}/quote/quotes/quote")
async def quote(request: Request) -> list[dict[str, Any]]:
    body = await _signed_in(request)
    for name in ("commodities", "startDate", "endDate"):
        if not body.get(name):
            raise _err(400, f"{name} is required")
    for c in body["commodities"]:
        if not str(c.get("commodityId", "")).startswith("c-") or float(c.get("insuredValue") or 0) <= 0:
            raise _err(400, "commodities[] needs a known commodityId and an insuredValue")
    if body["startDate"] >= body["endDate"]:
        raise _err(400, "the cover ends before it starts")
    for name in ("customer", "consignee"):
        if not (body.get(name) or {}).get("type") or not ((body[name].get("address") or {}).get("formatted")):
            raise _err(400, f"{name} needs a type and an address")
    play, value = STATE.play, sum(float(c["insuredValue"]) for c in body["commodities"])
    premium, fee = max(2500, round(value * play["rate_pct"])), 500  # whole cents: value × pct / 100 × 100
    offer = {"id": f"offer-{uuid4().hex[:12]}", "insurerPremium": premium, "technologyFee": fee, "bookingFee": 0,
             "insurerPremiumTax": 0, "technologyFeeTax": 0, "bookingFeeTax": 0, "totalCost": premium + fee,
             "accepted": not play["amendments"], "amendments": play["amendments"], "currencySymbol": "$",
             "currencyDecimalPlaces": 2, "currencyDivisionModifier": 100, "clauses": [{"id": "cl-1", "name": play["clause"]}]}
    STATE.offers[offer["id"]] = {**offer, "currency": {"id": play["currency"], "symbol": "$"}, "risk": body}
    return [offer]


def _offer(offer_id: str) -> dict[str, Any]:
    if offer_id not in STATE.offers:
        raise _err(404, "offer not found")
    return STATE.offers[offer_id]


@router.get(f"{API}/quote/offers/{{offer_id}}")
async def offer(offer_id: str, request: Request) -> dict[str, Any]:
    await _signed_in(request)
    return _offer(offer_id)


@router.get(f"{API}/quote/offers/{{offer_id}}/booking")
async def offer_booking(offer_id: str, request: Request) -> dict[str, Any]:
    await _signed_in(request)
    found = next((b for b in STATE.bookings.values() if b["offer"]["id"] == offer_id), None)
    if found is None:
        raise _err(404, "nothing bought on this offer")
    return found


@router.post(f"{API}/quote/bookings/purchase")
async def purchase(request: Request) -> dict[str, Any]:
    body = await _signed_in(request)
    chosen = _offer(str(body.get("offerId")))
    if not chosen["accepted"] or any(b["offer"]["id"] == chosen["id"] for b in STATE.bookings.values()):
        raise _err(400, "this offer cannot be bought")
    now = datetime.now(UTC).isoformat()
    booking = {"id": f"book-{uuid4().hex[:12]}", "reference": f"RK-{len(STATE.bookings) + 1:06d}", "riskId": "risk-1",
               "status": STATE.play["purchase_status"], "organizationId": "org-1", "statusAt": now, "createdAt": now,
               "risk": chosen["risk"], "offer": chosen, "events": []}
    STATE.bookings[booking["id"]] = booking
    return booking


def _booking(booking_id: str) -> dict[str, Any]:
    if booking_id not in STATE.bookings:
        raise _err(404, "booking not found")
    return STATE.bookings[booking_id]


@router.get(f"{API}/quote/bookings/{{booking_id}}")
async def booking(booking_id: str, request: Request) -> dict[str, Any]:
    await _signed_in(request)
    return _booking(booking_id)


@router.get(f"{API}/quote/bookings/{{booking_id}}/certificate")
async def certificate(booking_id: str, request: Request) -> Response:
    await _signed_in(request)
    _booking(booking_id)
    return Response(PDF, media_type="application/pdf")


@router.patch(f"{API}/quote/bookings/{{booking_id}}/cancel")
async def cancel(booking_id: str, request: Request) -> bool:
    await _signed_in(request)
    if _booking(booking_id)["status"] == "CANCELLED":
        raise _err(400, "already cancelled")
    STATE.bookings[booking_id]["status"] = "CANCELLED"
    return True


@router.post("/_sandbox/play")
async def play(request: Request) -> dict[str, Any]:
    body = await request.json()
    unknown = set(body) - set(STATE.play) - {"booking_status"}
    if unknown:
        raise _err(400, f"unknown: {sorted(unknown)}")
    for b in STATE.bookings.values():
        b["status"] = body.get("booking_status", b["status"])
    STATE.play.update({k: v for k, v in body.items() if k != "booking_status"})
    return STATE.play
