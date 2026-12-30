"""Private pages for buyers and suppliers (``/p/…``, no sign-in: the signed link is the key), what
staff see of them (``/portal/…``) and the WhatsApp webhook."""
from __future__ import annotations

import json
import logging
import secrets
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, PlainTextResponse, RedirectResponse, Response
from jinja2 import Environment, FileSystemLoader

from shared.auth.dependencies import AuthUser, require_portless

from . import actions, facts, files, links, whatsapp
from .links import Page

logger = logging.getLogger(__name__)
router = APIRouter(tags=["private pages"])
_templates = Environment(loader=FileSystemLoader(Path(__file__).parent / "templates"), autoescape=True)
_MAX_FORM = 20_000

_PRIVATE = {"Cache-Control": "no-store", "Referrer-Policy": "no-referrer", "X-Robots-Tag": "noindex, nofollow",
            "X-Content-Type-Options": "nosniff", "X-Frame-Options": "DENY"}


def _policy(nonce: str) -> str:
    return (f"default-src 'none'; style-src 'nonce-{nonce}'; script-src 'nonce-{nonce}'; img-src blob:; "
            "connect-src 'self'; form-action 'self'; base-uri 'none'; frame-ancestors 'none'")


def _html(name: str, status: int = 200, **values: Any) -> HTMLResponse:
    nonce = secrets.token_urlsafe(16)
    text = _templates.get_template(name).render(nonce=nonce, **values)
    return HTMLResponse(text, status_code=status, headers={**_PRIVATE, "Content-Security-Policy": _policy(nonce)})


def _plain(title: str, text: str, status: int) -> HTMLResponse:
    from shared import company_profile
    return _html("plain.html.j2", status, title=title, text=text, brand=company_profile.brand())


def _not_valid() -> HTMLResponse:
    return _plain("This link is not valid", "It may have been replaced by a newer one. Please use the link in our latest "
                  "e-mail, or answer that e-mail and we will help you.", 404)


def _unavailable() -> HTMLResponse:
    return _plain("Please try again in a moment", "We could not open your page just now. If you just pressed a button, "
                  "check here first whether it was recorded.", 503)


async def _show(page: Page, *, message: str | None = None, problem: str | None = None, status: int = 200) -> HTMLResponse:
    v = await facts.view(page, await links.state(page.deal_id, page.role))
    return _html(f"{page.side}.html.j2", status, v=v, message=message, problem=problem)


@router.get("/p/{deal_id}/{role}/{sig}", response_class=HTMLResponse, include_in_schema=False)
async def open_page(deal_id: str, role: str, sig: str, done: str = "") -> HTMLResponse:
    """Shows, never changes anything on the deal: mail scanners open every link."""
    try:
        page = await links.open_page(deal_id, role, sig)
        if page is None:
            return _not_valid()
        await links.change(deal_id, role, set_={"opened_at": links.now().isoformat(), "opened_by": page.email},
                           inc={"opens": 1})
        return await _show(page, message=actions.DONE.get(done))
    except Exception:  # noqa: BLE001 - never a stack trace to an outsider
        logger.exception("Private page of %s (%s) could not be shown", deal_id, role)
        return _unavailable()


async def _body(request: Request, limit: int) -> bytes | None:
    """The body, or None as soon as it is longer than ``limit``."""
    data = bytearray()
    async for chunk in request.stream():
        data += chunk
        if len(data) > limit:
            return None
    return bytes(data)


@router.post("/p/{deal_id}/{role}/{sig}/files", include_in_schema=False)
async def send_file(deal_id: str, role: str, sig: str, request: Request, name: str = "file") -> JSONResponse:
    try:
        page = await links.open_page(deal_id, role, sig)
        if page is None:
            return JSONResponse({"detail": "this link is no longer valid"}, status_code=404)
        data = await _body(request, files.MAX_BYTES)
        if data is None:
            return JSONResponse({"detail": "it is larger than 4 MB"}, status_code=413)
        return JSONResponse(await files.save(page, name, data))
    except actions.Refused as exc:
        return JSONResponse({"detail": str(exc)}, status_code=422)
    except Exception:  # noqa: BLE001
        logger.exception("File for %s (%s) not kept", deal_id, role)
        return JSONResponse({"detail": "it did not arrive, please try again"}, status_code=503)


@router.post("/p/{deal_id}/{role}/{sig}/{action}", response_class=HTMLResponse, include_in_schema=False)
async def act(deal_id: str, role: str, sig: str, action: str, request: Request) -> Response:
    try:
        page = await links.open_page(deal_id, role, sig)
        if page is None:
            return _not_valid()
        raw = await _body(request, _MAX_FORM)
        if raw is None:
            return await _show(page, problem="Your text is too long.", status=413)
        form = dict(parse_qsl(raw.decode("utf-8", "replace")))
        try:
            done = await actions.run(page, action, form)
        except LookupError:
            return _not_valid()
        except actions.Refused as exc:
            return await _show(page, problem=str(exc), status=409)
        if await links.open_page(deal_id, role, sig) is None:  # e.g. the order went to another supplier
            return _plain("Thank you", actions.DONE[done], 200)
        return RedirectResponse(f"{page.path}?done={done}", status_code=303, headers=_PRIVATE)
    except Exception:  # noqa: BLE001
        logger.exception("Private page of %s (%s): %s failed", deal_id, role, action)
        return _unavailable()


@router.get("/p/{deal_id}/{role}/{sig}/doc/{doc}", include_in_schema=False)
async def open_document(deal_id: str, role: str, sig: str, doc: str) -> Response:
    """Only a document the page itself lists."""
    try:
        page = await links.open_page(deal_id, role, sig)
        if page is None:
            return _not_valid()
        v = await facts.view(page, {})
        if doc == "invoice" and v.get("invoice"):
            from services.dealmaker.service import get_pi_file  # type: ignore[import]
            data, mime, _ = await get_pi_file(v["invoice"]["id"])
        elif doc == "order" and v.get("po"):
            from services.dealmaker.service import get_po_file  # type: ignore[import]
            data, mime, _ = await get_po_file(v["po"]["id"])
        elif any(d["id"] == doc for d in v["documents"]):
            from services.docugen.service import get_document, load_stored_document  # type: ignore[import]
            data, mime = await load_stored_document((await get_document(doc)).storage_uri)
        else:
            return _not_valid()
        return Response(data, media_type=mime, headers={
            **_PRIVATE, "Content-Security-Policy": "sandbox; default-src 'none'; style-src 'unsafe-inline'; img-src data:"})
    except Exception:  # noqa: BLE001
        logger.exception("Private page of %s (%s): document %s not shown", deal_id, role, doc)
        return _unavailable()


# -- staff ---------------------------------------------------------------------

async def _deal(deal_id: str) -> Any:
    from services.deals.service import DealNotFoundError, get_deal  # type: ignore[import]
    try:
        return await get_deal(deal_id)
    except DealNotFoundError as exc:
        raise HTTPException(404, detail=str(exc)) from exc


@router.get("/portal/deals/{deal_id}")
async def api_pages(deal_id: str, _user: AuthUser = Depends(require_portless)) -> dict[str, Any]:
    """The deal's private pages: link, who it is for, when it was opened, files sent, WhatsApp."""
    from shared import public_url
    deal = await _deal(deal_id)
    known = {s["role"]: s for s in await links.states(deal_id)}
    current = links.roles(deal)
    pages = []
    for role in [*current, *[r for r in known if r not in current]]:
        s, email = known.get(role, {}), await links.recipient(deal, role)
        opened = s.get("opened_by") == email
        pages.append({
            "role": role, "email": email, "current": role in current, "link": await links.link(deal, role),
            "opened_at": s.get("opened_at") if opened else None,
            "whatsapp": bool(s.get("whatsapp")) and s["whatsapp"]["email"] == email, "whatsapp_error": s.get("whatsapp_error"),
            "files": [{k: f[k] for k in ("id", "name", "mime", "size", "sha256", "by", "at")} for f in s.get("files", [])]})
    return {"public_address_ok": public_url.is_public_https(public_url.base()), "whatsapp_on": whatsapp.enabled(), "pages": pages}


@router.post("/portal/deals/{deal_id}/{role}/new-link")
async def api_new_link(deal_id: str, role: str, user: AuthUser = Depends(require_portless)) -> dict[str, Any]:
    """The link sent so far stops working; returns the new one to send."""
    deal = await _deal(deal_id)
    if role not in links.roles(deal):
        raise HTTPException(404, detail="this deal has no such page")
    await links.revoke(deal_id, role)
    from shared.audit_log import staff_relay
    await staff_relay(user, "private_page.link_replaced", deal_id, role=role)
    return {"role": role, "link": await links.link(deal, role)}


@router.get("/portal/deals/{deal_id}/{role}/files/{file_id}")
async def api_file(deal_id: str, role: str, file_id: str, _user: AuthUser = Depends(require_portless)) -> Response:
    """A file a party sent, always as a download: it comes from outside."""
    found = await files.load(deal_id, role, file_id)
    if found is None:
        raise HTTPException(404, detail="no such file")
    data, mime, name = found
    return Response(data, media_type=mime, headers={**_PRIVATE, "Content-Disposition": f'attachment; filename="{name}"',
                                                    "Content-Security-Policy": "sandbox"})


# -- WhatsApp ------------------------------------------------------------------

@router.get("/whatsapp/webhook", include_in_schema=False)
async def whatsapp_verify(request: Request) -> Response:
    """Meta proves the address once: the challenge is repeated only for our own verify token."""
    from shared.connectors import whatsapp as wa
    q = request.query_params
    if q.get("hub.mode") != "subscribe" or not wa.verify_token_valid(q.get("hub.verify_token")):
        raise HTTPException(403, detail="verify token does not match")
    return PlainTextResponse(q.get("hub.challenge", "")[:200])


@router.post("/whatsapp/webhook")
async def whatsapp_webhook(request: Request) -> dict[str, Any]:
    from shared import failure_monitor, provider_connections
    from shared.connectors import whatsapp as wa
    raw = await _body(request, 3_000_000)
    ok = raw is not None and wa.signature_valid(request.headers.get("x-hub-signature-256"), raw)
    failure_monitor.record("webhook", "WhatsApp", ok)
    await provider_connections.note_call("whatsapp", ok)
    if raw is None or not ok:
        raise HTTPException(401, detail="signature does not match")
    try:
        payload = json.loads(raw)
    except ValueError as exc:
        raise HTTPException(400, detail="Webhook body is not valid JSON") from exc
    return {"done": await whatsapp.handle(payload if isinstance(payload, dict) else {})}
