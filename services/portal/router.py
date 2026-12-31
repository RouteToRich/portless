"""Private pages for buyers, suppliers, customs agents and forwarders (``/p/…``, no sign-in: the signed
link is the key), the page where a company asks for an offer (``/request``), what staff see and do
(``/portal/…``) and the WhatsApp webhook."""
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
from pydantic import BaseModel, Field

from shared.auth.dependencies import AuthUser, require_portless

from . import actions, buyer_requests, facts, files, i18n, links, reader, whatsapp
from .links import Page

logger = logging.getLogger(__name__)
router = APIRouter(tags=["private pages"])
_templates = Environment(loader=FileSystemLoader(Path(__file__).parent / "templates"), autoescape=True)
_templates.globals.update({"_": i18n.t, "_b": i18n.bold, "lang_now": i18n.current, "languages_all": i18n.LANGUAGES})
_MAX_FORM = 20_000

_PRIVATE = {"Cache-Control": "no-store", "Referrer-Policy": "no-referrer", "X-Robots-Tag": "noindex, nofollow",
            "X-Content-Type-Options": "nosniff", "X-Frame-Options": "DENY"}


def _policy(nonce: str) -> str:
    return (f"default-src 'none'; style-src 'nonce-{nonce}'; script-src 'nonce-{nonce}'; img-src blob:; "
            "connect-src 'self'; form-action 'self'; base-uri 'none'; frame-ancestors 'none'")


def _html(name: str, status: int = 200, **values: Any) -> HTMLResponse:
    nonce = secrets.token_urlsafe(16)
    text = _templates.get_template(name).render(nonce=nonce, lang=i18n.current(), dir=i18n.direction(), **values)
    return HTMLResponse(text, status_code=status, headers={**_PRIVATE, "Content-Security-Policy": _policy(nonce)})


def _plain(title: str, text: str, status: int) -> HTMLResponse:
    from shared import company_profile
    return _html("plain.html.j2", status, title=i18n.t(title), text=i18n.t(text), brand=company_profile.brand())


def _not_valid() -> HTMLResponse:
    return _plain("This link is not valid", "It may have been replaced by a newer one. Please use the link in our latest "
                  "e-mail, or answer that e-mail and we will help you.", 404)


def _unavailable() -> HTMLResponse:
    return _plain("Please try again in a moment", "We could not open your page just now. If you just pressed a button, "
                  "check here first whether it was recorded.", 503)


def _browser(request: Request) -> None:
    i18n.use(i18n.from_browser(request.headers.get("accept-language")))


async def _open(deal_id: str, role: str, sig: str, request: Request, chosen: str = "") -> tuple[Page | None, dict[str, Any]]:
    """The page behind the link and what we keep about it, with the reader's language set: chosen on the
    page (and remembered), else the browser's. Agents and forwarders read English."""
    _browser(request)
    page = await links.open_page(deal_id, role, sig)
    if page is None:
        return None, {}
    state = await links.state(deal_id, role)
    if page.side not in (links.BUYER, links.SUPPLIER):
        i18n.use("en")
    elif chosen in i18n.LANGUAGES:
        if state.get("lang") != chosen:
            await links.change(deal_id, role, set_={"lang": chosen})
            state["lang"] = chosen
        i18n.use(chosen)
    elif state.get("lang"):
        i18n.use(state["lang"])
    return page, state


async def _show(page: Page, *, message: str | None = None, problem: str | None = None, status: int = 200) -> HTMLResponse:
    v = await facts.view(page, await links.state(page.deal_id, page.role))
    return _html(f"{page.side}.html.j2", status, v=v, message=i18n.t(message) if message else None, problem=problem)


@router.get("/p/{deal_id}/{role}/{sig}", response_class=HTMLResponse, include_in_schema=False)
async def open_page(deal_id: str, role: str, sig: str, request: Request, done: str = "", lang: str = "") -> HTMLResponse:
    """Shows, never changes anything on the deal: mail scanners open every link."""
    try:
        page, _ = await _open(deal_id, role, sig, request, lang)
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
        page, _ = await _open(deal_id, role, sig, request)
        if page is None:
            return JSONResponse({"detail": i18n.t("This link is not valid")}, status_code=404)
        data = await _body(request, files.MAX_BYTES)
        if data is None:
            return JSONResponse({"detail": i18n.t("This file is larger than 4 MB. Please send a smaller one.")}, status_code=413)
        saved = await files.save(page, name, data)
        return JSONResponse({"saved": saved["saved"], "differs": saved.get("status") == "differs"})
    except actions.Refused as exc:
        return JSONResponse({"detail": i18n.t(exc.text, **exc.values)}, status_code=422)
    except Exception:  # noqa: BLE001
        logger.exception("File for %s (%s) not kept", deal_id, role)
        return JSONResponse({"detail": i18n.t("it did not arrive, please try again")}, status_code=503)


@router.post("/p/{deal_id}/{role}/{sig}/{action}", response_class=HTMLResponse, include_in_schema=False)
async def act(deal_id: str, role: str, sig: str, action: str, request: Request) -> Response:
    try:
        page, _ = await _open(deal_id, role, sig, request)
        if page is None:
            return _not_valid()
        raw = await _body(request, _MAX_FORM)
        if raw is None:
            return await _show(page, problem=i18n.t("Your text is too long."), status=413)
        form = dict(parse_qsl(raw.decode("utf-8", "replace")))
        try:
            done = await actions.run(page, action, form)
        except LookupError:
            return _not_valid()
        except actions.Refused as exc:
            return await _show(page, problem=i18n.t(exc.text, **exc.values), status=409)
        if await links.open_page(deal_id, role, sig) is None:  # e.g. the order went to another supplier
            return _plain("Thank you", actions.DONE[done], 200)
        return RedirectResponse(f"{page.path}?done={done}", status_code=303, headers=_PRIVATE)
    except Exception:  # noqa: BLE001
        logger.exception("Private page of %s (%s): %s failed", deal_id, role, action)
        return _unavailable()


@router.get("/p/{deal_id}/{role}/{sig}/doc/{doc}", include_in_schema=False)
async def open_document(deal_id: str, role: str, sig: str, doc: str, request: Request) -> Response:
    """Only a document the page itself lists."""
    try:
        page, _ = await _open(deal_id, role, sig, request)
        if page is None:
            return _not_valid()
        v = await facts.view(page, {})
        if doc == "invoice" and v.get("invoice"):
            from services.dealmaker.service import get_pi_file  # type: ignore[import]
            data, mime, _ = await get_pi_file(v["invoice"]["id"])
        elif doc == "order" and v.get("po"):
            from services.dealmaker.service import get_po_file  # type: ignore[import]
            data, mime, _ = await get_po_file(v["po"]["id"])
        elif doc == "contract" and v.get("contract"):
            from shared.orchestration import contracts
            data, mime = (await contracts.document(v["contract"]["id"])).encode(), "text/html; charset=utf-8"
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


# -- a company asks for an offer ----------------------------------------------

async def _form(request: Request) -> dict[str, str]:
    raw = await _body(request, _MAX_FORM)
    return dict(parse_qsl((raw or b"").decode("utf-8", "replace")))


async def _request_form(form: dict[str, str], problem: str | None = None, status: int = 200) -> HTMLResponse:
    from shared import company_profile
    return _html("request.html.j2", status, brand=company_profile.brand(), products=buyer_requests.products(),
                 countries=buyer_requests.countries(), started=await buyer_requests.stamp(), form=form, problem=problem)


@router.get(buyer_requests.PATH, response_class=HTMLResponse, include_in_schema=False)
async def request_page(request: Request, lang: str = "") -> HTMLResponse:
    try:
        _browser(request)
        if lang:
            i18n.use(lang)
        if not buyer_requests.enabled():
            return _plain("This page is closed", "Please write to us by e-mail instead.", 404)
        return await _request_form({})
    except Exception:  # noqa: BLE001
        logger.exception("Request page could not be shown")
        return _unavailable()


@router.post(buyer_requests.PATH, response_class=HTMLResponse, include_in_schema=False)
async def send_request(request: Request) -> HTMLResponse:
    try:
        form = await _form(request)
        i18n.use(form.get("lang"))
        if not buyer_requests.enabled():
            return _plain("This page is closed", "Please write to us by e-mail instead.", 404)
        try:
            await buyer_requests.submit(form)
        except actions.Refused as exc:
            return await _request_form(form, i18n.t(exc.text, **exc.values), 422)
        return _plain("Please open your mailbox", "We sent you a link. Open it and confirm your request, then we start looking for "
                      "an offer. If nothing arrives in a few minutes, please look in the spam folder.", 200)
    except Exception:  # noqa: BLE001
        logger.exception("Buyer request not kept")
        return _unavailable()


@router.get(buyer_requests.PATH + "/confirm/{request_id}/{sig}", response_class=HTMLResponse, include_in_schema=False)
async def open_request(request_id: str, sig: str) -> HTMLResponse:
    """Shows the request; only the button on it confirms, because mail scanners open every link."""
    return await _request(request_id, sig, press=False)


@router.post(buyer_requests.PATH + "/confirm/{request_id}/{sig}", response_class=HTMLResponse, include_in_schema=False)
async def confirm_request(request_id: str, sig: str) -> HTMLResponse:
    return await _request(request_id, sig, press=True)


async def _request(request_id: str, sig: str, *, press: bool) -> HTMLResponse:
    from shared import company_profile
    try:
        row = await buyer_requests.open_link(request_id, sig)
        if row is None:
            return _not_valid()
        i18n.use(row["lang"])
        if press:
            await buyer_requests.confirm(request_id)
        elif row["status"] == "new":
            return _html("confirm.html.j2", row=row, path=await buyer_requests.confirm_path(request_id), brand=company_profile.brand())
        return _plain("Thank you", "Your request is confirmed. We check it, ask our suppliers and write to you by e-mail.", 200)
    except Exception:  # noqa: BLE001
        logger.exception("Buyer request %s could not be confirmed", request_id)
        return _unavailable()


# -- staff ---------------------------------------------------------------------

def _file_for_staff(f: dict[str, Any], still_open: set[str]) -> dict[str, Any]:
    r = f.get("reading") or {}
    return {**{k: f[k] for k in ("id", "name", "mime", "size", "sha256", "by", "at")}, "via": f.get("via", "page"),
            "status": r.get("status"), "kind": reader.NAMES.get(r.get("kind", "")), "why": files.WHY.get(r.get("why", "")),
            "differences": [files.sentence(d) for d in r.get("differences") or []], "open": f["id"] in still_open,
            "settled_by": f.get("settled_by"), "asked_at": f.get("asked_at")}


async def _deal(deal_id: str) -> Any:
    from services.deals.service import DealNotFoundError, get_deal  # type: ignore[import]
    try:
        return await get_deal(deal_id)
    except DealNotFoundError as exc:
        raise HTTPException(404, detail=str(exc)) from exc


def _name_of(deal: Any, role: str) -> str | None:
    if role == links.CUSTOMS:
        return deal.cha.get("agent_firm")
    return next((r["name"] for r in deal.freight_rfq.get("requests") or [] if role == f"{links.FREIGHT}-{r['forwarder_id']}"), None)


async def _quote_of(deal: Any, role: str) -> dict[str, Any] | None:
    """A forwarder's offer, whether it can be taken now, and whether it was."""
    if links.side_of(role) != links.FREIGHT:
        return None
    fid, rfq = role[len(links.FREIGHT) + 1:], deal.freight_rfq
    q = next((x for x in rfq.get("quotes") or [] if x["forwarder_id"] == fid), None)
    chosen = (rfq.get("chosen") or {}).get("forwarder_id") == fid
    from services.shield_link import space  # type: ignore[import]
    now = facts.text_of(deal.status) == "QC_PASSED" or await space.expected(deal) is not None  # space before loading
    return {"total_usd": (q or {}).get("total_usd"), "valid_until": (q or {}).get("valid_until"), "transit_days": (q or {}).get("transit_days"),
            "free_days": (q or {}).get("free_days"), "chosen": chosen,
            "can_choose": bool(q and q.get("total_usd")) and not chosen and now}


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
            "name": _name_of(deal, role), "lang": s.get("lang"), "quote": await _quote_of(deal, role),
            "files": [_file_for_staff(f, {x["id"] for x in reader.open_points(s.get("files", []))}) for f in s.get("files", [])]})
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


@router.post("/portal/deals/{deal_id}/{role}/files/{file_id}/settle")
async def api_settle_file(deal_id: str, role: str, file_id: str, user: AuthUser = Depends(require_portless)) -> dict[str, Any]:
    """Staff looked at the file: it is fine as it is."""
    from shared.audit_log import staff_relay
    if not await files.settle(deal_id, role, file_id, user.email or user.user_id):
        raise HTTPException(404, detail="no such file")
    await staff_relay(user, "private_page.file_settled", deal_id, role=role, file=file_id)
    return {"settled": True}


@router.post("/portal/deals/{deal_id}/{role}/files/{file_id}/ask-correction")
async def api_ask_correction(deal_id: str, role: str, file_id: str, user: AuthUser = Depends(require_portless)) -> dict[str, Any]:
    """Write to the sender what does not match the order."""
    from shared.audit_log import staff_relay
    await _deal(deal_id)
    try:
        done = await files.ask_correction(deal_id, role, file_id, user.email or user.user_id)
    except LookupError as exc:
        raise HTTPException(404, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(409, detail=str(exc)) from exc
    await staff_relay(user, "private_page.correction_asked", deal_id, role=role, file=file_id)
    return done


@router.post("/portal/deals/{deal_id}/forwarders/{forwarder_id}/choose")
async def api_choose_forwarder(deal_id: str, forwarder_id: str, user: AuthUser = Depends(require_portless)) -> dict[str, Any]:
    """Take this forwarder's quote; it is asked to book and enters the booking on its page."""
    from shared.audit_log import staff_relay
    from shared.orchestration import freight_procurement
    try:
        chosen = await freight_procurement.choose(deal_id, forwarder_id, by=user.email or user.user_id)
    except LookupError as exc:
        raise HTTPException(404, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(409, detail=str(exc)) from exc
    await staff_relay(user, "freight.forwarder_chosen", deal_id, forwarder=forwarder_id, total_usd=chosen["total_usd"])
    return chosen


class StartRequest(BaseModel):
    hs_code: str | None = Field(default=None, max_length=12)


class RefuseRequest(BaseModel):
    reason: str = Field(min_length=3, max_length=300)


@router.get("/portal/requests")
async def api_requests(_user: AuthUser = Depends(require_portless)) -> dict[str, Any]:
    """Requests from the public page, open ones first, and the address of that page."""
    return {"page": buyer_requests.address(), "requests": await buyer_requests.list_all()}


@router.post("/portal/requests/{request_id}/start")
async def api_start_request(request_id: str, body: StartRequest, user: AuthUser = Depends(require_portless)) -> dict[str, Any]:
    """Staff looked at it: open the prospect with this buyer as interested."""
    try:
        deal_id = await buyer_requests.start(request_id, by=user.email or user.user_id, hs_code=body.hs_code, org_id=user.org_id)
    except LookupError as exc:
        raise HTTPException(404, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(409, detail=str(exc)) from exc
    return {"deal_id": deal_id}


@router.post("/portal/requests/{request_id}/refuse")
async def api_refuse_request(request_id: str, body: RefuseRequest, user: AuthUser = Depends(require_portless)) -> dict[str, Any]:
    from shared.audit_log import staff_relay
    try:
        await buyer_requests.refuse(request_id, body.reason, by=user.email or user.user_id)
    except ValueError as exc:
        raise HTTPException(409, detail=str(exc)) from exc
    await staff_relay(user, "buyer_request.refused", request_id, reason=body.reason)
    return {"refused": True}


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
