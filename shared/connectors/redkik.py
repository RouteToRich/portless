"""Redkik: cargo cover bought per shipment (docs/integrations/CARGO_INSURANCE.md).

Contract: Redkik platform API v2, read on 2027-01-01 from its published description
(``https://sales.app.redkik.com/api/v2/apidoc/``, QuoteService and UserService):

  Auth      ``POST /user/oauth/token`` JSON ``{grant_type: client_credentials, client_id, client_secret}``
            → ``{access_token, token_type, expires_in}``
  Setup     ``GET /quote/quotes/setup`` → ``commodities[] {id, name}``, ``currencies[] {id, symbol, divisionModifier}``,
            ``policies[] {id, name}``, ``coverTypes[]``
  Quote     ``POST /quote/quotes/quote`` → a list of offers; every amount is a whole number of cents;
            ``accepted`` is false when the policy wants changes (``amendments[]``); ``clauses[]`` names the cover
  Offer     ``GET /quote/offers/{id}`` (its currency) and ``…/{id}/booking`` (what was bought on it)
  Purchase  ``POST /quote/bookings/purchase`` ``{offerId}`` → ``{id, reference, status}`` with status ACTIVE /
            PENDING / AWAITING_PAYMENT / PAYMENT_FAILED / AWAITING_APPROVAL / COMPLETE / CANCELLED
  After     ``GET /quote/bookings/{id}``, ``GET …/{id}/certificate`` (PDF), ``PATCH …/{id}/cancel``

Redkik is a platform, not an insurer: a licensed insurer stands behind each policy. Until somebody has
checked that the policy comes from an insurer India accepts and gives Clauses (A), PortLess asks for a
price and a person buys (``REDKIK_POLICY_CHECKED``, shared/orchestration/cargo_cover.py).

``INTEGRATION_MODE=sandbox`` with ``INSURANCE_SANDBOX_PROVIDERS=redkik`` sends the same requests to our
simulator ``services/insurance_sandbox``; in sandbox mode without it nothing is ever called.
"""
from __future__ import annotations

import base64
import binascii
import os
import re
import time
from typing import Any

import httpx

from shared.integration_mode import sandbox as stub_mode

from .payments import ConnectorError

_TIMEOUT = 25.0
_TOKENS: dict[str, tuple[str, float]] = {}


def _env(name: str, default: str = "") -> str:
    return (os.getenv(name, "") or "").strip() or default


def in_simulator() -> bool:
    return stub_mode() and "redkik" in {p.strip().lower() for p in _env("INSURANCE_SANDBOX_PROVIDERS").split(",")}


def commodity_for(hs_code: str, product: str, commodities: list[dict[str, Any]]) -> str | None:
    """Pure: the insurer's id for these goods. ``REDKIK_COMMODITY_IDS`` ("1006=<id>,09=<id>", longest
    code wins) first, else the one commodity whose name shares a word with the product. Never a guess."""
    hs = re.sub(r"\D", "", hs_code or "")
    pairs = [p.split("=", 1) for p in _env("REDKIK_COMMODITY_IDS").split(",") if "=" in p]
    own = sorted((k.strip(), v.strip()) for k, v in pairs if hs.startswith(k.strip()) and k.strip())
    if own:
        return max(own, key=lambda kv: len(kv[0]))[1]
    words = {w for w in re.findall(r"[a-z]{4,}", (product or "").lower())}
    hits = [c["id"] for c in commodities if words & set(re.findall(r"[a-z]{4,}", str(c.get("name", "")).lower()))]
    return hits[0] if len(hits) == 1 else None


class RedkikConnector:
    name = "redkik"
    display_name = "Redkik"

    def __init__(self) -> None:
        self._id = _env("REDKIK_CLIENT_ID") or ("sandbox-client" if in_simulator() else "")
        self._secret = _env("REDKIK_CLIENT_SECRET") or ("sandbox-secret" if in_simulator() else "")
        self._base = _env("REDKIK_BASE_URL", "https://sales.app.redkik.com/api/v2").rstrip("/")

    def _client(self) -> httpx.AsyncClient:
        if in_simulator():
            url = _env("INSURANCE_SANDBOX_URL").rstrip("/")
            if url:
                return httpx.AsyncClient(base_url=f"{url}/redkik/api/v2", timeout=_TIMEOUT)
            from services.insurance_sandbox.main import app
            return httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                     base_url="http://insurance-sandbox.local/redkik/api/v2", timeout=_TIMEOUT)
        if stub_mode():
            raise ConnectorError("Redkik: this server runs in sandbox mode and never calls a real insurer")
        return httpx.AsyncClient(base_url=self._base, timeout=_TIMEOUT)

    async def _token(self, client: httpx.AsyncClient) -> str:
        key = f"{self._id}@{client.base_url}"
        cached = _TOKENS.get(key)
        if cached and cached[1] > time.time() + 60:
            return cached[0]
        resp = await client.post("/user/oauth/token", json={
            "grant_type": "client_credentials", "client_id": self._id, "client_secret": self._secret})
        if not resp.is_success:
            raise ConnectorError(f"Redkik refused the sign-in (HTTP {resp.status_code})")
        body = resp.json()
        token = body.get("access_token")
        if not token:
            raise ConnectorError("Redkik answered the sign-in without a token")
        _TOKENS[key] = (token, time.time() + float(body.get("expires_in") or 600))
        return token

    async def _call(self, method: str, path: str, what: str, *, body: Any = None, missing_ok: bool = False) -> httpx.Response | None:
        try:
            async with self._client() as client:
                for last in (False, True):
                    resp = await client.request(method, path, json=body, headers={"Authorization": f"Bearer {await self._token(client)}"})
                    if resp.status_code != 401 or last:
                        break
                    _TOKENS.clear()
        except httpx.HTTPError as exc:
            raise ConnectorError(f"Redkik did not answer: {what} ({type(exc).__name__})") from exc
        if missing_ok and resp.status_code == 404:
            return None
        if not resp.is_success:
            raise ConnectorError(f"Redkik: {what} failed (HTTP {resp.status_code}): {resp.text[:200]}")
        return resp

    async def sign_in(self) -> None:
        _TOKENS.clear()
        async with self._client() as client:
            await self._token(client)

    async def setup(self) -> dict[str, Any]:
        return (await self._call("GET", "/quote/quotes/setup", "reading the policy")).json()

    async def quote(self, request: dict[str, Any]) -> dict[str, Any]:
        """One offer: ``offer_id``, ``cost`` and ``currency``, ``accepted``, ``amendments``, ``clauses``."""
        offers = (await self._call("POST", "/quote/quotes/quote", "the quote", body=request)).json()
        offers = offers if isinstance(offers, list) else [offers]
        if not offers or not offers[0].get("id"):
            raise ConnectorError("Redkik answered without an offer")
        best = min(offers, key=lambda o: (not o.get("accepted"), float(o.get("totalCost") or 0)))
        full = (await self._call("GET", f"/quote/offers/{best['id']}", "reading the offer")).json()
        return {"offer_id": best["id"], "cost": round(float(best["totalCost"]) / float(best.get("currencyDivisionModifier") or 100), 2),
                "currency": str((full.get("currency") or {}).get("id") or "").upper(), "accepted": bool(best.get("accepted")),
                "amendments": [str(a) for a in best.get("amendments") or []],
                "clauses": [str(c.get("name")) for c in best.get("clauses") or []]}

    async def booking_of(self, offer_id: str) -> dict[str, Any] | None:
        """What was already bought on this offer: asked before buying again after a crash."""
        resp = await self._call("GET", f"/quote/offers/{offer_id}/booking", "reading the booking", missing_ok=True)
        data = resp.json() if resp is not None and resp.content else None
        return data if data and data.get("id") else None

    async def purchase(self, offer_id: str, metadata: dict[str, Any]) -> dict[str, Any]:
        return (await self._call("POST", "/quote/bookings/purchase", "buying the cover",
                                 body={"offerId": offer_id, "metadata": metadata})).json()

    async def booking(self, booking_id: str) -> dict[str, Any]:
        return (await self._call("GET", f"/quote/bookings/{booking_id}", "reading the booking")).json()

    async def cancel(self, booking_id: str) -> None:
        await self._call("PATCH", f"/quote/bookings/{booking_id}/cancel", "cancelling the cover")

    async def certificate(self, booking_id: str) -> bytes:
        resp = await self._call("GET", f"/quote/bookings/{booking_id}/certificate", "the certificate")
        data = resp.content
        if not data.startswith(b"%PDF"):  # the description also allows a text answer: then it is the file in base64
            try:
                data = base64.b64decode(str(resp.json()).split("base64,")[-1], validate=True)
            except (ValueError, binascii.Error) as exc:
                raise ConnectorError("Redkik sent the certificate in a form we cannot read") from exc
        if not data.startswith(b"%PDF"):
            raise ConnectorError("Redkik sent something that is not a PDF")
        return data
