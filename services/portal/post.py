"""One e-mail from staff to a party of a deal, on the thread its answer comes back on."""
from __future__ import annotations

from . import links


async def send(deal_id: str, role: str, to: str, subject: str, body: str, *, kind: str, email_id: str,
               news: str | None = None) -> bool:
    """Adds the page link, sends and records it. True when it really went out."""
    from agents.negotiation_agent.email_history import record_deal_email  # type: ignore[import]
    from services.email_gateway.schemas import SendEmailRequest  # type: ignore[import]
    from services.email_gateway.sender import send_email  # type: ignore[import]
    side = links.side_of(role)
    body = await links.add_to_body(body, deal_id, side, to, news)
    session = await links._session(deal_id) if role in (links.BUYER, links.SUPPLIER) else None
    if role.startswith(links.LEG):
        subject += f" [LEG:{deal_id}:{role[len(links.LEG):]}]"
    else:
        subject += {links.CUSTOMS: f" [CHA:{deal_id}]", links.FREIGHT: f" [FRT:{deal_id}]"}.get(side, "")
    sent = await send_email(SendEmailRequest(to_address=to, subject=subject, body=body,
                                             negotiation_id=getattr(session, "negotiation_id", None) or "", email_id=email_id))
    delivered = sent.outcome.value == "sent"
    await record_deal_email(deal_id=deal_id, direction="outbound", party=side, to_address=to, from_address="PortLess",
                            subject=subject, body=body, kind=kind, delivered=delivered)
    return delivered
