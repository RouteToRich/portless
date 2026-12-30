"""Standalone FastAPI app for the Email Gateway service.

Transport only: runs the inbound IMAP pollers (forwarding each fetched email to
the Email Processor) and serves the outbound send API. Runs on port 8012 in
microservice mode (see Makefile).
"""
from __future__ import annotations

import logging
from contextlib import asynccontextmanager

from fastapi import FastAPI

from .config import settings
from .imap_poller import ImapPoller, create_buyer_poller, create_supplier_poller
from .router import router

logger = logging.getLogger(__name__)

_buyer_poller: ImapPoller | None = None
_supplier_poller: ImapPoller | None = None


def _forward_callback():
    """Return the callback the IMAP pollers forward each fetched email to.

    Default (in-process): call the Email Processor's process_inbound directly —
    efficient in the combined monolith. When FORWARD_VIA_HTTP=true, POST each
    email to the Processor's receiving API so the two services can run apart.
    """
    if settings.forward_via_http:
        from shared.config import settings as shared_settings
        from services.email_processor.client import EmailProcessorClient

        logger.info("EmailGateway: pollers forward via HTTP to %s", shared_settings.email_processor_url)
        return EmailProcessorClient().submit_inbound

    from services.email_processor import service as processor
    return processor.process_inbound


async def _already_stored(message_id: str) -> bool:
    from services.email_processor.repository import get_repository
    try:
        return await get_repository().find_by_message_id(message_id) is not None
    except Exception:  # noqa: BLE001 - the processor drops a duplicate itself
        return False


def _pollers(callback) -> list[ImapPoller]:
    """The mailbox readers: one for a shared folder, else one per party."""
    if settings.imap_buyer_folder == settings.imap_supplier_folder:
        # One folder for both parties (the common single-account setup): run a
        # single poller with NO party hint — the Processor's mapper resolves the
        # party from the sender address via the negotiation's own outbound
        # records. Two pollers on one folder would fetch everything twice and
        # attach conflicting buyer/supplier hints to the same message.
        return [ImapPoller(on_email_received=callback, folder=settings.imap_buyer_folder, party_hint=None,
                           label="shared")]
    return [create_buyer_poller(callback), create_supplier_poller(callback)]


async def poll_once() -> int | str:
    """Read the mailbox once (shared/orchestration/watch_tick.py)."""
    if not (settings.imap_user and settings.imap_password):
        return "no mailbox (IMAP_USER / IMAP_PASSWORD)"
    n = 0
    for poller in _pollers(_forward_callback()):
        poller._stored = None if settings.forward_via_http else _already_stored
        n += await poller.poll_once()
    return n


async def on_startup() -> None:
    global _buyer_poller, _supplier_poller
    from shared.hosting import serverless
    if serverless():
        logger.info("EmailGateway: no mailbox loop on this host - the watchers workflow reads the mailbox")
        return
    callback = _forward_callback()
    pollers = _pollers(callback)
    _buyer_poller = pollers[0]
    _supplier_poller = pollers[1] if len(pollers) > 1 else None
    for poller in pollers:
        await poller.start()
    logger.info("EmailGateway startup complete (IMAP pollers active + SMTP send ready)")


async def on_shutdown() -> None:
    global _buyer_poller, _supplier_poller
    if _buyer_poller:
        await _buyer_poller.stop()
    if _supplier_poller:
        await _supplier_poller.stop()
    logger.info("EmailGateway shutdown complete")


@asynccontextmanager
async def lifespan(app: FastAPI):
    await on_startup()
    yield
    await on_shutdown()


def create_app() -> FastAPI:
    app = FastAPI(
        title="PortLess · Email Gateway Service",
        version="1.0.0",
        description=(
            "Email transport (single IMAP + SMTP config). Monitors and fetches "
            "inbound mail over IMAP (automatic) and forwards it to the Email "
            "Processor; sends outbound mail over SMTP via POST /email-gateway/send."
        ),
        lifespan=lifespan,
    )
    app.include_router(router)
    return app


app = create_app()
