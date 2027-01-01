"""Buyer outreach funnel — turn the buyers a scan identified into one buyer
who actually wants to talk, before the negotiation agent ever writes to them.

Before this module a deal had exactly one buyer (the top signal) and the
negotiation agent's first e-mail to that cold importer was a price
negotiation. Now:

  deal.created ─▶ ``start_outreach``: the first ``OUTREACH_PARALLEL`` buyer
                  candidates with an address each get a templated introduction
                  (actor pitch angle + fit reason, escrow + third-party QC
                  story, a clear ask) behind a ``SEND_BUYER_OUTREACH`` gate
                  (policy default L2 → sent immediately). Subject carries
                  ``[BUY:<deal_id>:<candidate_id>]`` so the reply maps back.
  reply        ─▶ ``handle_reply``: classified interested / declined / unclear.
                  interested → that buyer becomes the deal's buyer party (real
                  address, contact_source ``outreach``), the negotiation opens
                  when the deal is NEGOTIATING; declined → the next candidate
                  is contacted; unclear → PARSE_INBOUND_EMAIL for a human.
  silence      ─▶ ``sweep_followups`` (deal watcher): one follow-up after
                  ``OUTREACH_FOLLOWUP_DAYS``, ``no_reply`` after
                  ``OUTREACH_NO_REPLY_DAYS`` more, then the next candidate.
  exhausted    ─▶ ``deal.exception`` (category NEGOTIATION_FAILED, stage
                  ``OUTREACH:exhausted``) — no buyer wanted the product.

The negotiation leg waits (``waiting_for_buyer``) while the funnel is open, so
no buyer is ever pitched a counter-price before saying they are interested.
Operator-created deals without candidates are untouched.
"""
from __future__ import annotations

import logging
import os
import re
from datetime import datetime, timedelta, timezone
from typing import Any

logger = logging.getLogger(__name__)

ACTION = "SEND_BUYER_OUTREACH"
_TOKEN_RE = re.compile(r"\[BUY:(DEAL-[A-Z0-9-]+):([^\]\s]+)\]", re.IGNORECASE)

_INTERESTED = re.compile(
    r"\b(interested|send (?:me|us) (?:a |the |your )?(?:quote|quotation|price|prices|offer|samples?|catalog(?:ue)?|spec)|"
    r"please (?:share|send|quote|provide)|what(?:'s| is) (?:your|the) (?:price|moq|lead time)|"
    r"(?:your|the) (?:best )?(?:price|rate|moq)\b|yes,? please|let'?s (?:talk|discuss|proceed)|"
    r"call me|schedule a call|happy to (?:discuss|talk|receive)|we (?:would|'d) like to|tell me more)\b",
    re.IGNORECASE,
)
_DECLINED = re.compile(
    r"\b(not interested|no,? thanks?|no thank you|unsubscribe|do not contact|don'?t contact|"
    r"remove (?:me|us)|no longer (?:buy|import|source)|we don'?t (?:buy|import|need)|"
    r"not (?:buying|looking|sourcing|relevant)|already have a supplier|stop (?:emailing|contacting))\b",
    re.IGNORECASE,
)


def enabled() -> bool:
    return os.getenv("OUTREACH_ENABLED", "true").strip().lower() not in ("0", "false", "no", "off")


def _int(name: str, default: int) -> int:
    try:
        return int(os.getenv(name, "") or default)
    except ValueError:
        return default


def parallel() -> int:
    return max(1, _int("OUTREACH_PARALLEL", 2))


def followup_days() -> int:
    return max(1, _int("OUTREACH_FOLLOWUP_DAYS", 3))


def no_reply_days() -> int:
    return max(1, _int("OUTREACH_NO_REPLY_DAYS", 7))


NOT_DELIVERED = "not delivered — no outbound mailbox configured (GMAIL_SENDER_ADDRESS); e-mail logged only"


def subject_token(deal_id: str, candidate_id: str) -> str:
    return f"[BUY:{deal_id}:{candidate_id}]"


def parse_token(subject: str) -> tuple[str, str] | None:
    m = _TOKEN_RE.search(subject or "")
    return (m.group(1).upper(), m.group(2)) if m else None


def _status(c: Any) -> str:
    return getattr(c, "status", None) or (c.get("status") if isinstance(c, dict) else "") or ""


def _candidates(deal: Any) -> list[Any]:
    return list(getattr(deal, "buyer_candidates", None) or [])


def waiting_for_buyer(deal: Any) -> bool:
    """True while the funnel is open and nobody has said yes yet — the
    negotiation must not start. False for deals without candidates or whose
    buyer party was set by an operator."""
    cands = _candidates(deal)
    if not cands or not enabled():
        return False
    if any(_status(c) in ("interested", "selected") for c in cands):
        return False
    for p in getattr(deal, "parties", None) or []:
        role = getattr(getattr(p, "role", ""), "value", getattr(p, "role", "")) or ""
        if str(role).lower() == "buyer" and getattr(p, "email", None) and getattr(p, "contact_source", None) == "operator":
            return False
    return True


def classify_reply(text: str | None) -> str:
    """``interested`` / ``declined`` / ``unclear`` from the new reply text only."""
    if not text:
        return "unclear"
    try:
        from agents.negotiation_agent.guards import _new_reply_text  # type: ignore[import]
        body = _new_reply_text(text) or text
    except Exception:  # noqa: BLE001
        body = text
    if _DECLINED.search(body):
        return "declined"
    if _INTERESTED.search(body):
        return "interested"
    return "unclear"


# ---------------------------------------------------------------------------
# Drafting
# ---------------------------------------------------------------------------

def _entity() -> str:
    try:
        from services.dealmaker.config import settings as dm  # type: ignore[import]
        return dm.portless_entity_name
    except Exception:  # noqa: BLE001
        return "PortLess"


def _product_label(deal: Any) -> str:
    """Display name for the e-mail ("crude glycerine"), else "the HS 1520 product".
    Never the Apify search keyword ("glycerol alcohol") — that reads badly in a letter."""
    from shared.product_label import product_phrase
    return product_phrase(getattr(deal, "hs_code", "") or "")


def _greeting(cand: Any) -> str:
    name = (getattr(cand, "legal_name", None) or "").strip()
    return f"Dear {name} team," if name else "Dear Sir or Madam,"


# The contact finder's ``generatedText`` is a note for the operator ("Write to info@x.com
# — the purchasing inbox of … (MX ok, listed on /contact/)"), not a sentence for the buyer.
_OPERATOR_NOTE = re.compile(
    r"^\s*(write|e-?mail|contact|reach out|send)\s+to\b|\bMX ok\b|\blisted on\b|\b(?:general|purchasing|sales) inbox\b|"
    r"@[a-z0-9.-]+\.[a-z]{2,}", re.IGNORECASE)


def usable_pitch(text: Any) -> str:
    """The actor's pitch angle when it is a sentence for the buyer, else "" (the default opener)."""
    pitch = str(text or "").strip()
    if not pitch or _OPERATOR_NOTE.search(pitch) or len(pitch) < 20:
        return ""
    return pitch


async def market_fact(deal: Any) -> str | None:
    """One data-backed line for the introduction when India sells the product into the
    buyer's market cheaper than the leading other origin (UN Comtrade unit values on
    the deal's opportunity). None when the data is missing or India is not cheaper:
    a competitor claim is only ever made from the measured numbers."""
    opp_id = getattr(deal, "opportunity_id", None)
    if not opp_id:
        return None
    try:
        from services.trade_min.repository import get_repository as trade_repo  # type: ignore[import]
        opp = await (await trade_repo()).get(opp_id)
    except Exception:  # noqa: BLE001 - the e-mail goes out without the line
        return None
    if opp is None:
        return None
    adv = getattr(opp, "india_price_advantage_pct", None)
    lead = next((c for c in (getattr(opp, "competitors", None) or []) if c.get("unit_value_usd_per_mt")), None)
    if adv is None or adv < 3.0 or not lead:
        return None
    return (f"Official UN Comtrade import data shows Indian {_product_label(deal)} reaching your market at about "
            f"{adv:.0f}% below {lead['country']}, its largest other source, so buying direct from India can "
            "lower your landed cost.")


def duty_fact(deal: Any) -> str | None:
    """The import duty the buyer saves by buying from India, when the India Trade Portal gives both rates for
    the product and the agreement is in force. None otherwise: no saving is ever promised from a guess."""
    from shared.documents.countries import country_name
    from shared.orchestration import destination_rules
    market = (getattr(deal, "market", None) or "").upper()
    pref = destination_rules.preferential(getattr(deal, "hs_code", "") or "", market)
    if not pref or not pref.get("certificate") or pref.get("mfn_pct") is None or pref["mfn_pct"] - pref["rate_pct"] < 1:
        return None
    return (f"Under the {pref['agreement']}, {_product_label(deal)} from India can enter {country_name(market)} at "
            f"{pref['rate_pct']:g}% import duty instead of {pref['mfn_pct']:g}%. We arrange the certificate of origin "
            "your customs needs for it.")


def spec_questions(hs_code: str, known: dict[str, Any] | None = None) -> list[str]:
    """The product's unanswered template attributes as short questions (todo 15.2 "ask for
    what is missing"); empty when the catalogue line has no template."""
    try:
        from shared import catalogue, product_spec
        line = catalogue.line_for(hs_code or "")
        facts = product_spec.ProductFacts(hs_code=hs_code or "", facts={
            k: product_spec.Fact(value=v) for k, v in (known or {}).items() if v not in (None, "", [])})
        return product_spec.missing_questions(line, facts)
    except Exception:  # noqa: BLE001
        return []


def _spec_questions(deal: Any, cand: Any) -> str:
    req = getattr(cand, "requirement", None)
    qs = spec_questions(getattr(deal, "hs_code", "") or "", dict(getattr(req, "spec", None) or {}) if req else None)
    if not qs:
        return ""
    return "  6. For the exact product: " + "; ".join(qs) + "\n"


def draft(deal: Any, cand: Any, *, followup: bool = False, market_line: str | None = None,
          variant: str | None = None) -> tuple[str, str]:
    """The buyer's first e-mail from PortLess — written to earn a reply.

    Structure: why we are writing to *them* (actor pitch angle, or the product
    they buy) → what removes their risk (escrow with staged release, inspection
    by the agency they pick, verified manufacturer — exactly as the escrow
    works, see agents/negotiation_agent/briefing.py) → a low-effort ask whose
    answers are precisely what a CIF offer needs → a concrete promise (firm
    offer in two working days) → an easy opt-out.
    """
    from shared import company_profile as cp
    from shared.orchestration import unsubscribe
    from shared.product_label import product_title

    product = _product_label(deal)
    title = product_title(getattr(deal, "hs_code", "") or "")
    pitch = usable_pitch(getattr(cand, "pitch_angle", None))
    qty = getattr(cand, "quantity_mt", None) or getattr(deal, "quantity_mt", None)
    token = subject_token(deal.deal_id, getattr(cand, "candidate_id"))
    if followup:
        subject = f"Re: {title} supply from India — following up {token}"
        body = (
            f"{_greeting(cand)}\n\n"
            f"I am following up on my earlier note about supplying {product} from verified Indian "
            "manufacturers. I appreciate how busy your team is, so I will keep this short.\n\n"
            "If you are sourcing now or planning your next purchase, simply send us the grade, quantity and "
            "destination port. You will receive a firm CIF offer within two working days, with your payment "
            "protected in a neutral escrow account and the goods inspected before shipment by the agency you "
            "choose.\n\n"
            "If the timing is not right, a one-line reply is enough and I will not follow up again."
            + cp.signature()
            + "\n" + unsubscribe.opt_out_line(deal.deal_id, getattr(cand, "candidate_id")) + "\n"
        )
        return subject, body
    subject = f"{title} from verified Indian manufacturers — inspected before shipment, paid via escrow {token}"
    opener = pitch or (
        f"I am reaching out because your company imports {product}, and we would like to offer you a "
        "reliable, low-risk way to buy it directly from verified manufacturers in India."
    )
    if (variant or getattr(cand, "outreach_variant", None)) == "b":
        from shared.orchestration.outreach_ab import opener_b
        opener = opener_b(product)
    if market_line:
        opener = f"{opener}\n\n{market_line}"
    body = (
        f"{_greeting(cand)}\n\n"
        f"{opener}\n\n"
        f"{cp.one_line()} Importers work with us because the usual risks of buying from a new overseas "
        "supplier are removed:\n\n"
        f"{cp.bullets(cp.buyer_reasons())}\n\n"
        "How an order works:\n"
        f"{cp.bullets(cp.buyer_steps(), numbered=True)}\n\n"
        + (f"We can supply lots of {qty:g} MT or multiples. " if qty else "We typically supply lots of 20–40 MT. ")
        + "If this is of interest, a short reply with the following is all we need to send you a firm offer "
        "within two working days:\n"
        "  1. Grade / specification and packaging\n"
        "  2. Quantity (MT) and required delivery date\n"
        "  3. Destination port\n"
        "  4. Your target price per MT, if you have one\n"
        "  5. Certificates or documents required at destination\n"
        + _spec_questions(deal, cand) + "\n"
        "I would be glad to answer any questions, and I look forward to the possibility of working with you."
        + cp.signature()
        + "\n" + unsubscribe.opt_out_line(deal.deal_id, getattr(cand, "candidate_id")) + "\n"
    )
    return subject, body


# ---------------------------------------------------------------------------
# Sending (through the SEND_BUYER_OUTREACH gate)
# ---------------------------------------------------------------------------

async def _gate(deal: Any, cand: Any, *, followup: bool) -> str | None:
    from services.hitl_approval.schemas import CreateApprovalRequest  # type: ignore[import]
    from services.hitl_approval.service import create_approval  # type: ignore[import]
    from shared.orchestration.autonomy_policy import resolve_gate

    variant = None
    if not followup:
        from services.deals.service import update_buyer_candidate  # type: ignore[import]
        from shared.orchestration import outreach_ab
        variant = await outreach_ab.variant_for(deal, cand)
        if getattr(cand, "outreach_variant", None) != variant:
            await update_buyer_candidate(deal.deal_id, cand.candidate_id, {"outreach_variant": variant})
    subject, body = draft(deal, cand, followup=followup, variant=variant,
                          market_line=None if followup else "\n\n".join(
                              x for x in (await market_fact(deal), duty_fact(deal)) if x) or None)
    spec = resolve_gate(ACTION, deal)
    kind = "followup" if followup else "intro"
    approval = await create_approval(CreateApprovalRequest(
        deal_id=deal.deal_id,
        action=ACTION,
        summary=f"{'Follow-up' if followup else 'Outreach'} → {cand.legal_name} <{cand.email}>: {subject[:120]}",
        risk_flags=["templated_outreach"] + (["followup"] if followup else []),
        autonomy_level=spec.level,
        expires_at=spec.expires_at_iso(),
        default_on_timeout=spec.default_on_timeout,
        callback_payload={
            "deal_id": deal.deal_id, "candidate_id": cand.candidate_id, "to_address": cand.email,
            "subject": subject, "body": body, "kind": kind,
        },
        # A retry after an undelivered send needs its own gate (the first one is resolved).
        idempotency_key=f"outreach-{kind}-{deal.deal_id}-{cand.candidate_id}"
                        + (f"-a{cand.send_attempts}" if getattr(cand, "send_attempts", 0) else ""),
    ))
    return approval.approval_id


async def _directory_view(role: str) -> list[tuple[set[str], dict]]:
    """(match keys, relationship + score) for every directory company of a role."""
    try:
        from services.trade_min import directory, relationships  # type: ignore[import]
        store = await directory.get_directory()
        rows = await relationships.annotate(await store.list(role, limit=100_000))
        return [(relationships.record_keys(r), {**(r.relationship or {}), "score": r.score or 0,
                                                "verified": bool(r.validation and r.validation.status == "verified")})
                for r in rows]
    except Exception as exc:  # noqa: BLE001
        logger.debug("Outreach: directory view unavailable: %s", exc)
        return []


async def rank_candidates(cands: list[Any]) -> list[Any]:
    """Who to write to first: a buyer PortLess already traded with (completed deal, none
    disputed / refunded — a dispute moves it down), then the likeliest to close: verified, its
    reply rate with PortLess, the scan's fit score and the directory score."""
    from services.trade_min.relationships import keys_for  # type: ignore[import]
    view = await _directory_view("buyer")

    def rel(c: Any) -> dict:
        keys = keys_for(getattr(c, "email", None), getattr(c, "website", None), getattr(c, "candidate_id", None),
                        name=getattr(c, "legal_name", None))
        return next((r for k, r in view if k & keys), {})

    def key(item: tuple[int, Any]) -> tuple:
        i, c = item
        r = rel(c)
        traded = (r.get("deals_won") or 0) > 0 and r.get("stage") != "declined"
        return (not traded, not (r.get("verified") or getattr(c, "validation_status", None) == "verified"),
                -(r.get("reply_rate") or 0.0), -(getattr(c, "fit_score", None) or 0), -(r.get("score") or 0), i)

    return [c for _, c in sorted(enumerate(cands), key=key)]


def verified_only() -> bool:
    """OUTREACH_VERIFIED_ONLY (default off): introductions go only to buyers whose scan-time
    check is ``verified``; the others wait as ``pending`` until checked (bulk "Check")."""
    return os.getenv("OUTREACH_VERIFIED_ONLY", "false").strip().lower() in ("1", "true", "yes", "on")


async def start_outreach(deal: Any, *, limit: int | None = None) -> int:
    """Open gates for the next pending candidates (up to the parallel slots).
    Returns the number of candidates contacted in this call."""
    if not enabled():
        return 0
    cands = _candidates(deal)
    from shared.orchestration import matchmaking
    # With the match board, an interested buyer does not close the funnel — more
    # interested buyers mean a better pair; it closes when a match is confirmed.
    keep_going = matchmaking.enabled() or composition_enabled()
    closing = ("selected",) if keep_going else ("interested", "selected")
    if not cands or any(_status(c) in closing for c in cands):
        return 0
    if keep_going and sum(1 for c in cands if _status(c) == "interested") >= composition_max_buyers():
        logger.info("Outreach: deal %s has %d interested buyers (COMPOSITION_MAX_BUYERS) — no new introductions",
                    deal.deal_id, composition_max_buyers())
        return 0
    active = [c for c in cands if _status(c) in ("contacted", "followed_up")]
    slots = max(0, (limit if limit is not None else parallel()) - len(active))
    pending = [c for c in cands if _status(c) == "pending" and getattr(c, "email", None)
               and getattr(c, "email_status", None) != "bounced"]  # a dead address is never written to again
    if verified_only():
        waiting = [c for c in pending if getattr(c, "validation_status", None) != "verified"]
        if waiting:
            logger.info("Outreach: deal %s — %d unverified buyer(s) wait for their check (OUTREACH_VERIFIED_ONLY)",
                        deal.deal_id, len(waiting))
        pending = [c for c in pending if getattr(c, "validation_status", None) == "verified"]
    # "Reply 'not interested' and we will not write again" holds across prospects:
    # a company on the do-not-contact list, or that declined in any prospect, is skipped.
    blocked, suspect = await _blocked(), await _suspect()
    if pending:
        from services.deals.service import update_buyer_candidate  # type: ignore[import]
        keep = []
        for c in pending:
            reason = ("skipped: on the do-not-contact list (declined before or set by staff)" if _is_blocked(c, blocked)
                      else "skipped: looks like an Indian exporter or a portal, not an importer (role_suspect)"
                      if _is_blocked(c, suspect) else None)
            if reason is None:
                verdict, why = country_refusal(deal, c)
                if verdict == "wait":
                    logger.info("Outreach: %s waits for deal %s — %s", c.candidate_id, deal.deal_id, why)
                    continue
                reason = why
            if reason:
                await update_buyer_candidate(deal.deal_id, c.candidate_id, {
                    "status": "declined", "replied_at": datetime.now(timezone.utc), "reply_preview": reason,
                })
                logger.info("Outreach: %s skipped for deal %s — %s", c.candidate_id, deal.deal_id, reason)
            else:
                keep.append(c)
        pending = keep
    pending = await rank_candidates(pending)
    sent = 0
    for cand in pending[:slots]:
        try:
            await _gate(deal, cand, followup=False)
            sent += 1
        except Exception as exc:  # noqa: BLE001
            logger.error("Outreach: gate for %s/%s failed: %s", deal.deal_id, cand.candidate_id, exc)
    skipped = [c for c in cands if _status(c) == "pending" and not getattr(c, "email", None)]
    if skipped and not pending:
        logger.warning("Outreach: deal %s has %d candidate(s) without an address — enrich or set one",
                       deal.deal_id, len(skipped))
    if sent:
        logger.info("Outreach: %d introduction(s) gated for deal %s", sent, deal.deal_id)
    return sent


def composition_enabled() -> bool:
    """The console switch (Prospect page), else DEAL_COMPOSITION_ENABLED (off)."""
    from shared import platform_switches
    return platform_switches.is_on(platform_switches.COMPOSITION)


def composition_max_buyers() -> int:
    """COMPOSITION_MAX_BUYERS (3): interested buyers a prospect collects before it stops introducing
    itself to new ones — more than one buyer to compose for, not an endless funnel."""
    try:
        return max(1, int(os.getenv("COMPOSITION_MAX_BUYERS", "3")))
    except ValueError:
        return 3


def profile_required() -> bool:
    """COUNTRY_PROFILE_REQUIRED (default on; pinned off in tests): no introduction to a market
    whose country profile is not filled in."""
    return os.getenv("COUNTRY_PROFILE_REQUIRED", "true").strip().lower() not in ("0", "false", "no", "off")


def country_refusal(deal: Any, cand: Any) -> tuple[str | None, str | None]:
    """Country rules before a cold introduction (todo 24): ``(None, None)`` = go; ``("wait", why)`` =
    not now (profile missing, postal address not set); ``("refuse", why)`` = never (blocked market, no
    escrow provider serves the buyer, cold e-mail needs consent there)."""
    from shared import country_profiles
    country = (getattr(cand, "country", None) or getattr(deal, "market", None) or "").upper()[:2]
    if not country:
        return None, None
    if profile_required() and not country_profiles.known(country):
        return "wait", f"no country profile for {country} yet — PUT /deals/compliance/countries/{country}"
    profile = country_profiles.get(country)
    if profile is not None and profile.tier == "blocked":
        return "refuse", f"skipped: {country} is a blocked market"
    if not country_profiles.escrow_serves(country):
        return "refuse", f"skipped: no enabled escrow provider accepts a buyer in {country} — it could not fund the escrow"
    rule = profile.email_rule if profile else "opt_out"
    if rule == "consent_required":
        return "refuse", f"skipped: a cold e-mail needs the buyer's prior consent in {country} (e.g. Canada's CASL)"
    if rule == "postal_address" and not os.getenv("PORTLESS_ADDRESS", "").strip():
        return "wait", f"{country} requires our postal address in every commercial e-mail — set PORTLESS_ADDRESS"
    return None, None


async def _blocked() -> set[str]:
    try:
        from services.trade_min.relationships import blocked_contacts  # type: ignore[import]
        return await blocked_contacts()
    except Exception as exc:  # noqa: BLE001 - never stop outreach on a lookup failure
        logger.debug("Outreach: do-not-contact list unavailable: %s", exc)
        return set()


async def _suspect() -> set[str]:
    try:
        from services.trade_min.relationships import suspect_contacts  # type: ignore[import]
        return await suspect_contacts()
    except Exception as exc:  # noqa: BLE001
        logger.debug("Outreach: suspect-buyer list unavailable: %s", exc)
        return set()


def _is_blocked(cand: Any, blocked: set[str]) -> bool:
    from services.trade_min.relationships import keys_for  # type: ignore[import]
    email = (getattr(cand, "email", None) or "").lower()
    if email and email in blocked:
        return True
    domains = {k[2:] for k in keys_for(getattr(cand, "email", None), getattr(cand, "website", None),
                                       getattr(cand, "candidate_id", None)) if k.startswith("d:")}
    return bool(domains & blocked)


async def _mark_do_not_contact(cand: Any, deal_id: str, preview: str) -> None:
    """A buyer that replied "not interested" goes on the directory's do-not-contact list."""
    try:
        from services.trade_min import directory, relationships  # type: ignore[import]
        store = await directory.get_directory()
        keys = relationships.keys_for(getattr(cand, "email", None), getattr(cand, "website", None),
                                      getattr(cand, "candidate_id", None), name=getattr(cand, "legal_name", None))
        for r in await store.list("buyer", limit=5000):
            if relationships.record_keys(r) & keys and not r.do_not_contact:
                await store.set_contact_preference(r.id, {
                    "do_not_contact": True, "dnc_at": datetime.now(timezone.utc),
                    "dnc_reason": f"replied not interested on {deal_id}: {preview[:120]}",
                })
    except Exception as exc:  # noqa: BLE001
        logger.debug("Outreach: could not record do-not-contact for %s: %s", getattr(cand, "candidate_id", "?"), exc)


async def send_outreach(deal_id: str, candidate_id: str, to_address: str, subject: str, body: str,
                        kind: str = "intro") -> dict[str, Any]:
    """Approve callback: send the e-mail through the gateway and mark the candidate."""
    from services.deals.service import get_deal, update_buyer_candidate  # type: ignore[import]
    from services.email_gateway.schemas import SendEmailRequest  # type: ignore[import]
    from services.email_gateway.sender import send_email  # type: ignore[import]

    email_id = f"OUT{kind[:1].upper()}{deal_id.replace('-', '')[-10:]}{re.sub(r'[^A-Z0-9]', '', candidate_id.upper())[:12]}"
    try:
        result = await send_email(SendEmailRequest(
            to_address=to_address, subject=subject, body=body, negotiation_id="", round_no=0, email_id=email_id,
        ))
    except Exception as exc:
        # A transport failure ("Connection lost") must show on the candidate, or the
        # funnel looks untouched instead of broken; the callback failure still raises.
        try:
            deal = await get_deal(deal_id)
            cand = next((c for c in deal.buyer_candidates if c.candidate_id == candidate_id), None)
            await update_buyer_candidate(deal_id, candidate_id, {
                "send_error": f"send failed: {exc}"[:300],
                "send_attempts": (getattr(cand, "send_attempts", 0) or 0) + 1,
                "send_failed_at": datetime.now(timezone.utc),
            })
        except Exception as inner:  # noqa: BLE001
            logger.error("Outreach: could not record the send failure for %s/%s: %s", deal_id, candidate_id, inner)
        raise
    outcome = getattr(getattr(result, "outcome", None), "value", getattr(result, "outcome", "sent"))
    now = datetime.now(timezone.utc)
    from agents.negotiation_agent.email_history import record_deal_email  # type: ignore[import]
    await record_deal_email(deal_id=deal_id, direction="outbound", party="buyer", to_address=to_address, from_address=_entity(),
                            subject=subject, body=body, kind=f"outreach_{kind}", delivered=str(outcome) != "logged")
    updates: dict[str, Any] = {"email_id": email_id}
    if str(outcome) == "logged":
        # No outbound mailbox: the e-mail was written to the log, nobody received
        # it. The candidate stays where it was (pending / contacted) with the
        # reason, so the funnel's clocks do not start and "Start outreach" can
        # send it for real once the mailbox is set up.
        deal = await get_deal(deal_id)
        cand = next((c for c in deal.buyer_candidates if c.candidate_id == candidate_id), None)
        await update_buyer_candidate(deal_id, candidate_id, {
            "send_error": NOT_DELIVERED,
            "send_attempts": (getattr(cand, "send_attempts", 0) or 0) + 1,
        })
        logger.warning("Outreach: %s to %s (%s) for deal %s NOT delivered — %s",
                       kind, to_address, candidate_id, deal_id, NOT_DELIVERED)
        return {"candidate_id": candidate_id, "outcome": "logged", "email_id": email_id, "delivered": False}
    updates.update({"send_error": None, "send_failed_at": None, "send_gave_up_at": None})
    if kind == "followup":
        updates.update({"status": "followed_up", "followed_up_at": now})
    else:
        updates.update({"status": "contacted", "contacted_at": now})
    await update_buyer_candidate(deal_id, candidate_id, updates)
    try:  # the person this prospect wrote to, on the company's record (todo 20 "people")
        from services.trade_min import product_facts  # type: ignore[import]
        deal_now = await get_deal(deal_id)
        cand_now = next((c for c in deal_now.buyer_candidates if c.candidate_id == candidate_id), None)
        await product_facts.note_person("buyer", {"email": (to_address or "").lower() or None,
                                                  "written_at": now.isoformat(), "source": "outreach"},
                                        name=getattr(cand_now, "legal_name", None),
                                        website=getattr(cand_now, "website", None), email=to_address)
    except Exception as exc:  # noqa: BLE001
        logger.debug("Outreach: person not noted: %s", exc)
    logger.info("Outreach: %s to %s (%s) for deal %s → %s", kind, to_address, candidate_id, deal_id, outcome)
    return {"candidate_id": candidate_id, "outcome": str(outcome), "email_id": email_id, "delivered": True}


async def retry_failed_sends(deal: Any, *, now: datetime | None = None, force: bool = False) -> dict[str, int]:
    """Re-open the send gate for candidates whose last e-mail failed in transport, on the
    back-off schedule (``force``: now). After the last try: ``deal.exception``
    ``OUTREACH:send_failed`` once, and the candidate waits for the operator."""
    from services.deals.service import update_buyer_candidate  # type: ignore[import]
    from shared.orchestration import send_retry
    now = now or datetime.now(timezone.utc)
    counts = {"retried": 0, "gave_up": 0}
    for c in _candidates(deal):
        if not (getattr(c, "send_error", None) or "").startswith("send failed") or not getattr(c, "email", None):
            continue
        if _status(c) not in ("pending", "contacted"):
            continue
        attempts = getattr(c, "send_attempts", 0) or 0
        if send_retry.exhausted(attempts):
            if not getattr(c, "send_gave_up_at", None):
                await update_buyer_candidate(deal.deal_id, c.candidate_id, {"send_gave_up_at": now})
                await _send_failed_exception(deal.deal_id, c, attempts)
                counts["gave_up"] += 1
            continue
        if not force and not send_retry.due(attempts, getattr(c, "send_failed_at", None), now):
            continue
        await _gate(deal, c, followup=_status(c) == "contacted")
        counts["retried"] += 1
    return counts


async def _send_failed_exception(deal_id: str, cand: Any, attempts: int) -> None:
    try:
        from shared.bus import get_publisher
        from shared.domain.events import DomainEvent, EventTopic
        await get_publisher().publish(DomainEvent(topic=EventTopic.DEAL_EXCEPTION, deal_id=deal_id, payload={
            "source": "outreach", "stage": "OUTREACH:send_failed",
            "error": f"introduction to {cand.legal_name} <{cand.email}> could not be sent after {attempts} tries: "
                     f"{cand.send_error}",
            "action_required": "check_the_mailbox_then_retry_sends", "candidate_id": cand.candidate_id,
        }))
    except Exception as exc:  # noqa: BLE001
        logger.error("Outreach: send-failed exception for %s not raised: %s", deal_id, exc)


async def skip_candidate(deal_id: str, candidate_id: str, reason: str = "declined by operator") -> dict[str, Any]:
    """Reject callback / operator skip: mark declined and move to the next buyer."""
    from services.deals.service import update_buyer_candidate  # type: ignore[import]
    await update_buyer_candidate(deal_id, candidate_id, {
        "status": "declined", "replied_at": datetime.now(timezone.utc), "reply_preview": reason[:200],
    })
    return await advance(deal_id)


# ---------------------------------------------------------------------------
# Replies
# ---------------------------------------------------------------------------

def sender_matches(cand: Any, from_address: str | None) -> bool:
    """The reply comes from the candidate we wrote to (same mailbox, or the same
    company domain — never just a shared free-mail domain). A candidate we never
    had an address for cannot be verified → False."""
    from agents.negotiation_agent.email_safety import same_owner
    known = [getattr(cand, "email", None), getattr(cand, "reply_address", None)]
    return any(same_owner(from_address, a) for a in known if a)


def _find(deal: Any, candidate_id: str | None, from_address: str | None) -> Any | None:
    from agents.negotiation_agent.email_safety import same_owner
    cands = _candidates(deal)
    if candidate_id:
        for c in cands:
            if c.candidate_id == candidate_id:
                return c
    if from_address:
        exact = [c for c in cands if (getattr(c, "email", None) or "").strip().lower() == from_address.strip().lower()]
        if len(exact) == 1:
            return exact[0]
        hits = [c for c in cands if getattr(c, "email", None) and same_owner(c.email, from_address)]
        if len(hits) == 1:  # two candidates on one domain → ambiguous → operator
            return hits[0]
    return None


async def handle_reply(deal_id: str, candidate_id: str | None, from_address: str, body: str) -> dict[str, Any]:
    """Classify a buyer's reply and move the funnel. Returns ``{"verdict", ...}``."""
    from services.deals.service import get_deal, update_buyer_candidate, update_party  # type: ignore[import]

    deal = await get_deal(deal_id)
    cand = _find(deal, candidate_id, from_address)
    verdict = classify_reply(body)
    now = datetime.now(timezone.utc)
    if cand is None:
        logger.warning("Outreach: reply from %s for deal %s matches no candidate", from_address, deal_id)
        return {"verdict": verdict, "candidate_id": None, "matched": False}
    if not sender_matches(cand, from_address):
        # The subject token names the candidate, but someone else answered (a
        # forwarded mail, another company): never make them "the buyer" or read
        # their words as this candidate's requirement — an operator decides.
        logger.warning("Outreach: reply on candidate %s (%s) came from %s — held for an operator",
                       cand.candidate_id, getattr(cand, "email", None), from_address)
        return {"verdict": verdict, "candidate_id": cand.candidate_id, "matched": False, "sender_mismatch": True}

    from agents.negotiation_agent.email_history import record_deal_email  # type: ignore[import]
    await record_deal_email(deal_id=deal_id, direction="inbound", party="buyer", to_address=_entity(), from_address=from_address,
                            subject=f"Reply from {cand.legal_name}", body=body, kind="outreach_reply")
    if verdict != "declined":
        from shared.orchestration import samples
        await samples.capture_from_reply(deal_id, body, buyer=cand.candidate_id)
    from shared.orchestration import matchmaking
    if matchmaking.enabled():
        # Prospect matching: the reply fills the buyer's requirement and the match
        # board decides — nobody becomes "the buyer" until CONFIRM_MATCH.
        return await matchmaking.handle_buyer_reply(deal, cand, from_address, body, verdict)

    preview = (body or "")[:200]
    if verdict == "interested":
        await update_buyer_candidate(deal_id, cand.candidate_id, {
            "status": "selected", "replied_at": now, "reply_preview": preview,
        })
        current = next((p for p in getattr(deal, "parties", None) or []
                        if str(getattr(getattr(p, "role", ""), "value", getattr(p, "role", ""))).lower() == "buyer"), None)
        deal = await update_party(deal_id, "buyer", {
            "legal_name": cand.legal_name, "country": cand.country, "email": from_address,
            "website": getattr(cand, "website", None), "phone": getattr(cand, "phone", None),
            "contact_source": f"outreach:{getattr(cand, 'source', None) or 'reply'}",
            "email_status": "ok", "party_id": cand.candidate_id, "sanctions_status": "unchecked",
        }, source=None, replace=current is not None and getattr(current, "party_id", None) != cand.candidate_id)
        await _buyer_confirmed(deal, from_address)
        logger.info("Outreach: %s (%s) is INTERESTED in deal %s — buyer party set", cand.legal_name, from_address, deal_id)
        return {"verdict": verdict, "candidate_id": cand.candidate_id, "matched": True, "buyer_set": True}

    if verdict == "declined":
        await update_buyer_candidate(deal_id, cand.candidate_id, {
            "status": "declined", "replied_at": now, "reply_preview": preview,
        })
        await _mark_do_not_contact(cand, deal_id, preview)
        nxt = await advance(deal_id)
        return {"verdict": verdict, "candidate_id": cand.candidate_id, "matched": True, **nxt}

    await update_buyer_candidate(deal_id, cand.candidate_id, {"replied_at": now, "reply_preview": preview})
    return {"verdict": verdict, "candidate_id": cand.candidate_id, "matched": True}


async def _buyer_confirmed(deal: Any, buyer_email: str) -> None:
    """An interested buyer is on the deal: open / re-address the negotiation."""
    status = getattr(getattr(deal, "status", ""), "value", getattr(deal, "status", "")) or ""
    try:
        from agents.negotiation_agent.repository import get_repository as _neg_repo  # type: ignore[import]
        repo = _neg_repo()
        session = await repo.get_session_by_deal(deal.deal_id)
        if session is not None and (not session.buyer_email or session.buyer_email.endswith("@portless.placeholder")):
            session.buyer_email = buyer_email
            session.updated_at = datetime.now(timezone.utc)
            await repo.save_session(session)
            logger.info("Outreach: negotiation %s re-addressed to %s", session.negotiation_id, buyer_email)
            return
        if session is not None:
            return
    except Exception as exc:  # noqa: BLE001
        logger.debug("Outreach: negotiation session lookup failed for %s: %s", deal.deal_id, exc)
    if str(status) == "NEGOTIATING":
        try:
            from shared.domain.events import DomainEvent, EventTopic
            from shared.orchestration.continuations import on_negotiation_started
            await on_negotiation_started(DomainEvent(
                topic=EventTopic.NEGOTIATION_STARTED, deal_id=deal.deal_id, payload={"resumed": "buyer_interested"},
            ))
        except Exception as exc:  # noqa: BLE001
            logger.error("Outreach: could not open the negotiation for %s: %s", deal.deal_id, exc)


async def advance(deal_id: str) -> dict[str, Any]:
    """Contact the next pending candidate(s); raise an exception when exhausted."""
    from services.deals.service import get_deal  # type: ignore[import]
    deal = await get_deal(deal_id)
    cands = _candidates(deal)
    if any(_status(c) in ("interested", "selected") for c in cands):
        return {"advanced": 0, "exhausted": False}
    sent = await start_outreach(deal)
    open_ = [c for c in cands if _status(c) in ("pending", "contacted", "followed_up")]
    exhausted = sent == 0 and not open_ and bool(cands)
    from shared.orchestration import composition
    if exhausted and composition.keeps_open(deal):
        logger.info("Outreach: deal %s — funnel ran out, but live offers keep the prospect open", deal_id)
        return {"advanced": 0, "exhausted": False, "kept_open": True}
    if exhausted:
        try:
            from shared.bus import get_publisher
            from shared.domain.events import DomainEvent, EventTopic
            await get_publisher().publish(DomainEvent(
                topic=EventTopic.DEAL_EXCEPTION, deal_id=deal_id,
                payload={
                    "source": "outreach", "stage": "OUTREACH:exhausted", "category": "NEGOTIATION_FAILED",
                    "error": f"none of the {len(cands)} identified buyers is interested",
                    "action_required": "find_new_buyers_or_cancel",
                    "candidates": [{"name": c.legal_name, "status": _status(c)} for c in cands],
                },
            ))
        except Exception:  # noqa: BLE001
            logger.exception("Outreach: could not emit exhausted exception for %s", deal_id)
        logger.warning("Outreach: deal %s — every buyer candidate declined or never replied", deal_id)
    return {"advanced": sent, "exhausted": exhausted}


# ---------------------------------------------------------------------------
# Follow-ups (deal watcher)
# ---------------------------------------------------------------------------

async def sweep_followups(now: datetime | None = None) -> dict[str, int]:
    """One follow-up after ``OUTREACH_FOLLOWUP_DAYS`` of silence, ``no_reply``
    after ``OUTREACH_NO_REPLY_DAYS`` more, then the next candidate."""
    counts = {"followups": 0, "no_reply": 0, "advanced": 0}
    if not enabled():
        return counts
    now = now or datetime.now(timezone.utc)
    try:
        from services.deals.repository import get_repository  # type: ignore[import]
        deals = await get_repository().list_active(limit=1000)
    except Exception as exc:  # noqa: BLE001
        logger.error("Outreach: could not list deals: %s", exc)
        return counts
    for deal in deals:
        status = getattr(getattr(deal, "status", ""), "value", getattr(deal, "status", "")) or ""
        if str(status) not in ("MATCHING", "NEGOTIATING") or not waiting_for_buyer(deal):
            continue
        from shared.orchestration.prospect_actions import is_parked
        if is_parked(deal, now):
            continue  # parked from the desk: no follow-ups
        changed = False
        for c in _candidates(deal):
            try:
                if _status(c) == "contacted" and c.contacted_at and _aware(c.contacted_at) + timedelta(days=followup_days()) <= now:
                    await _gate(deal, c, followup=True)
                    counts["followups"] += 1
                elif _status(c) == "followed_up" and (c.followed_up_at or c.contacted_at) and \
                        _aware(c.followed_up_at or c.contacted_at) + timedelta(days=no_reply_days()) <= now:
                    from services.deals.service import update_buyer_candidate  # type: ignore[import]
                    await update_buyer_candidate(deal.deal_id, c.candidate_id, {"status": "no_reply"})
                    counts["no_reply"] += 1
                    changed = True
            except Exception as exc:  # noqa: BLE001
                logger.error("Outreach: follow-up for %s/%s failed: %s", deal.deal_id, c.candidate_id, exc)
        if changed:
            res = await advance(deal.deal_id)
            counts["advanced"] += int(res.get("advanced") or 0)
    return counts


def _aware(dt: datetime) -> datetime:
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
