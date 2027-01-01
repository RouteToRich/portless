"""India's trade agreements: which countries, since when, and the certificate that gets the lower duty.

A lower duty counts only when three things hold: the agreement is **in force** on the day, the goods are
on its list (the India Trade Portal gives the rate per product, ``destination_rules``), and the shipment
carries the **certificate of origin** of that agreement. This table answers the first and the third:

* ``in_force(market)`` / ``waiting(market)``: agreements that count today, and those signed but not yet in
  force. A rate the portal already lists for a signed agreement (the European Union's, for example) is not
  the duty a buyer pays today, so ``believable`` refuses it.
* ``certificate(market)``: the certificate the buyer needs, used by ``export_certs`` and the
  certificate-of-origin application.

Sources: Ministry of Commerce (PIB 2353688 and 2290437, Lok Sabha question 3818 of 11 August 2026), DGFT
Handbook of Procedures 2.88 to 2.93 for the certificates. Read on 1 January 2027. When an agreement comes
into force, set ``TRADE_AGREEMENT_IN_FORCE_<ID>`` (for example ``TRADE_AGREEMENT_IN_FORCE_EU=2027-05-01``).
One-sided schemes of the importing country (GSP, the former DCTS) are not agreements and are not listed.
"""
from __future__ import annotations

import logging
import os
import re
from dataclasses import dataclass, replace
from datetime import date, datetime, timezone

logger = logging.getLogger(__name__)

EU = ("AT", "BE", "BG", "HR", "CY", "CZ", "DK", "EE", "FI", "FR", "DE", "GR", "HU", "IE", "IT", "LV", "LT", "LU",
      "MT", "NL", "PL", "PT", "RO", "SK", "SI", "ES", "SE")
ASEAN = ("BN", "KH", "ID", "LA", "MY", "MM", "PH", "SG", "TH", "VN")


@dataclass(frozen=True)
class Agreement:
    id: str
    name: str
    members: tuple[str, ...]
    since: date | None
    """In force since; None = signed, not in force."""
    words: tuple[str, ...]
    """How other sources name it (lower case)."""
    broad: bool = True
    """Covers most products. False: a short list, so the lower duty is only known per product."""
    self_declared: bool = False
    """The exporter may declare the origin itself instead of asking an agency."""

    @property
    def certificate(self) -> str:
        return f"Certificate of origin under the {self.name}"


TABLE: tuple[Agreement, ...] = (
    Agreement("AE", "India–UAE CEPA", ("AE",), date(2022, 5, 1), ("uae", "emirates")),
    Agreement("AU", "India–Australia ECTA", ("AU",), date(2022, 12, 29), ("australia", "ecta")),
    Agreement("EFTA", "India–EFTA TEPA", ("CH", "NO", "IS", "LI"), date(2025, 10, 1), ("efta", "tepa"), self_declared=True),
    Agreement("OM", "India–Oman CEPA", ("OM",), date(2026, 6, 1), ("oman",)),
    Agreement("GB", "India–UK CETA", ("GB",), date(2026, 7, 15), ("united kingdom", "uk", "ceta"), self_declared=True),
    Agreement("NZ", "India–New Zealand FTA", ("NZ",), date(2026, 10, 20), ("new zealand",)),
    Agreement("MU", "India–Mauritius CECPA", ("MU",), date(2021, 4, 1), ("mauritius",)),
    Agreement("JP", "India–Japan CEPA", ("JP",), date(2011, 8, 1), ("japan",)),
    Agreement("KR", "India–Korea CEPA", ("KR",), date(2010, 1, 1), ("korea",)),
    Agreement("SG", "India–Singapore CECA", ("SG",), date(2005, 8, 1), ("singapore",)),
    Agreement("MY", "India–Malaysia CECA", ("MY",), date(2011, 7, 1), ("malaysia",)),
    Agreement("ASEAN", "ASEAN–India FTA", ASEAN, date(2010, 1, 1), ("asean", "aifta")),
    Agreement("LK", "India–Sri Lanka FTA", ("LK",), date(2000, 3, 1), ("sri lanka", "isfta")),
    Agreement("SAFTA", "South Asian Free Trade Area", ("AF", "BD", "BT", "LK", "MV", "NP"), date(2006, 1, 1),
              ("safta", "south asian")),
    Agreement("TH", "India–Thailand early harvest", ("TH",), date(2004, 9, 1), ("thailand",), broad=False),
    Agreement("CL", "India–Chile PTA", ("CL",), date(2007, 9, 11), ("chile",), broad=False),
    Agreement("MERCOSUR", "India–MERCOSUR PTA", ("AR", "BR", "PY", "UY"), date(2009, 6, 1), ("mercosur",), broad=False),
    Agreement("EU", "India–EU FTA", EU, None, ("european union", "eu"), self_declared=True),
)

_NO_DUTY = frozenset({"SG", "HK", "MO"})
"""Markets that charge no import duty on ordinary goods anyway: no lower rate to win, no certificate to ask for."""


def _date_of(a: Agreement) -> date | None:
    raw = os.getenv(f"TRADE_AGREEMENT_IN_FORCE_{a.id}", "").strip()
    if not raw:
        return a.since
    try:
        return date.fromisoformat(raw)
    except ValueError:
        logger.warning("TRADE_AGREEMENT_IN_FORCE_%s is not a date (2027-05-01): %s", a.id, raw)
        return a.since


def _today(on: date | None) -> date:
    return on or datetime.now(timezone.utc).date()


def _of(market: str | None) -> list[Agreement]:
    cc = (market or "").strip().upper()
    return [replace(a, since=_date_of(a)) for a in TABLE if cc in a.members]


def in_force(market: str | None, on: date | None = None) -> list[Agreement]:
    """Agreements that count for this market on that day, the country's own before a group's."""
    return [a for a in _of(market) if a.since and a.since <= _today(on)]


def waiting(market: str | None, on: date | None = None) -> list[Agreement]:
    """Signed, but no buyer gets its lower duty yet."""
    return [a for a in _of(market) if not a.since or a.since > _today(on)]


def _named(a: Agreement, text: str) -> bool:
    return any(re.search(rf"\b{re.escape(w)}\b", text) for w in a.words)


def find(name: str | None, market: str | None, on: date | None = None) -> Agreement | None:
    """The agreement in force that another source means by ``name`` (its only one when the name says nothing)."""
    live = in_force(market, on)
    hit = next((a for a in live if _named(a, (name or "").lower())), None)
    return hit or (live[0] if len(live) == 1 else None)


def believable(name: str | None, market: str | None, on: date | None = None) -> bool:
    """False for a rate of an agreement that is signed but not in force. A market this table does not know,
    or a name it cannot place where something is in force, is left to the source that gave the rate."""
    text = (name or "").lower()
    if any(_named(a, text) for a in in_force(market, on)):
        return True
    early = waiting(market, on)
    if any(_named(a, text) for a in early):
        return False
    return not early or bool(in_force(market, on))


def certificate(market: str | None, *, agreement: str | None = None, on: date | None = None) -> Agreement | None:
    """The agreement whose certificate of origin this shipment should carry. ``agreement`` names the one the
    lower duty comes from; without it, the market's broad agreement. None where no duty is charged anyway."""
    if (market or "").strip().upper() in _NO_DUTY:
        return None
    if agreement:
        hit = find(agreement, market, on)
        if hit:
            return hit
    return next((a for a in in_force(market, on) if a.broad), None)


def started_after(market: str | None, read: date, on: date | None = None) -> bool:
    """An agreement came into force since ``read``: duty facts of that day are out of date."""
    return any(a.since and read <= a.since for a in in_force(market, on))


HINT = "Trade agreement: "


def hint(market: str | None, on: date | None = None) -> str | None:
    """What to know about the duty when no agreement rate was read for the product."""
    live = certificate(market, on=on)
    if live:
        return f"{HINT}a lower duty may apply under the {live.name} (in force since {live.since:%d %B %Y}); the rate was not read yet"
    early = waiting(market, on)
    if early:
        a = early[0]
        when = f"from {a.since:%d %B %Y}" if a.since else "once it is in force"
        return f"{HINT}the {a.name} is signed but not in force, so its lower duty counts {when}"
    return None

