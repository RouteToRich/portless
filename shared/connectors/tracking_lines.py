"""Which shipping line a container belongs to, and how PortLess learns where it is.

``multi-carrier-tracking-ai`` was tried on 2027-01-01 with real numbers: MSC answers without a key; Maersk,
Hapag-Lloyd and CMA CGM answer with the free key of their own developer page; COSCO and the other lines are not
read yet, so their milestones come from the forwarder or from staff. One line that refuses says nothing about
another, so each line is paused alone.

Keys (all free): ``MAERSK_CONSUMER_KEY``, ``HAPAG_LLOYD_CLIENT_ID`` + ``HAPAG_LLOYD_CLIENT_SECRET``,
``CMA_CGM_API_KEY``. They go to our own actor as its secret input ``carrierApiKeys`` and nowhere else.
"""
from __future__ import annotations

import os
from dataclasses import dataclass

from shared.integration_mode import configured


@dataclass(frozen=True)
class Line:
    slug: str
    name: str
    prefixes: tuple[str, ...]
    aliases: tuple[str, ...] = ()
    keys: tuple[str, ...] = ()
    """Settings that hold its free key."""
    signup: str = ""
    public: bool = False
    """Read without a key."""


LINES: tuple[Line, ...] = (
    Line("msc", "MSC", ("MSCU", "MEDU", "MSDU", "MSMU", "MSNU"), ("mediterranean shipping company",), public=True),
    Line("maersk", "Maersk", ("MAEU", "MSKU", "MRKU", "MCAU", "MRSU", "SUDU", "SEAU"),
         ("maersk line", "hamburg sud", "sealand"), ("MAERSK_CONSUMER_KEY",), "developer.maersk.com"),
    Line("hapag-lloyd", "Hapag-Lloyd", ("HLCU", "HLXU", "HLBU", "HAMU", "UACU"), ("hapag", "hapag lloyd", "hlag"),
         ("HAPAG_LLOYD_CLIENT_ID", "HAPAG_LLOYD_CLIENT_SECRET"), "api-portal.hlag.com"),
    Line("cma-cgm", "CMA CGM", ("CMAU", "CGMU", "APZU", "APHU", "ECMU", "CMDU"), ("cma", "cmacgm", "apl"),
         ("CMA_CGM_API_KEY",), "api-portal.cma-cgm.com"),
    Line("cosco", "COSCO", ("COSU", "CBHU", "CCLU", "CSNU"), ("coscon", "cosco shipping")),
    Line("oocl", "OOCL", ("OOLU", "OOCU"), ("orient overseas",)),
    Line("one", "ONE", ("ONEU", "ONEY", "NYKU", "MOLU", "KKFU"), ("ocean network express", "one line")),
    Line("evergreen", "Evergreen", ("EGLV", "EGHU", "EISU", "EMCU"), ("evergreen line",)),
    Line("hmm", "HMM", ("HDMU", "HMMU"), ("hyundai", "hyundai merchant marine")),
    Line("yang-ming", "Yang Ming", ("YMLU", "YMMU"), ("yangming",)),
    Line("zim", "ZIM", ("ZIMU", "ZCSU")),
    Line("wan-hai", "Wan Hai", ("WHLU", "WHSU", "WHLC"), ("wanhai", "wan hai lines")),
    Line("pil", "PIL", ("PCIU", "PILU"), ("pacific international lines",)),
)


def line_of(numbers: list[str], carrier: str | None = None) -> Line | None:
    """The line named for the booking, else the owner letters of the box. A leased box (unknown letters) has none."""
    named = " ".join((carrier or "").lower().replace("-", " ").split())
    for line in LINES:
        if named and named in {line.slug.replace("-", " "), line.name.lower().replace("-", " "), *line.aliases,
                               *(p.lower() for p in line.prefixes)}:
            return line
    for number in numbers:
        for line in LINES:
            if (number or "").strip().upper()[:4] in line.prefixes:
                return line
    return None


def has_key(line: Line) -> bool:
    return bool(line.keys) and configured(*line.keys)


def how(line: Line) -> str:
    """``automatic`` / ``needs_key`` / ``by_hand``."""
    if line.public or has_key(line):
        return "automatic"
    return "needs_key" if line.keys else "by_hand"


def what_to_do(line: Line | None) -> str:
    """One sentence for staff when this line gives no automatic tracking; empty when it does."""
    if line is None:
        return "the shipping line of this box is not known: name it on the booking, or record the milestones by hand"
    if how(line) == "needs_key":
        return f"{line.name} needs its free key ({line.signup}): set {' and '.join(line.keys)}"
    if how(line) == "by_hand":
        return f"{line.name} is not read automatically yet: record the milestones by hand or ask the forwarder"
    return ""


def key_lines() -> str:
    """The actor's secret input: one ``line: key`` per line that has its key set."""
    return "\n".join(f"{line.slug}: {':'.join(os.environ[k].strip() for k in line.keys)}" for line in LINES if has_key(line))


def overview() -> dict[str, list[str]]:
    out: dict[str, list[str]] = {"automatic": [], "needs_key": [], "by_hand": []}
    for line in LINES:
        out[how(line)].append(line.name)
    return out


# ── sample parcels ──────────────────────────────────────────────────────────

COURIERS: dict[str, tuple[str, tuple[str, ...], str]] = {
    "dhl": ("DHL", ("DHL_API_KEY",), "developer.dhl.com"),
    "fedex": ("FedEx", ("FEDEX_API_KEY", "FEDEX_API_SECRET"), "developer.fedex.com"),
    "ups": ("UPS", ("UPS_CLIENT_ID", "UPS_CLIENT_SECRET"), "developer.ups.com"),
    "aramex": ("Aramex", ("ARAMEX_API_ACCOUNT",), "your Aramex account, user:password:number:pin:entity:country"),
}
"""Couriers the actor reads, each only with our own free key: name, settings, where the key comes from."""


def courier_ready(courier: str | None) -> bool:
    row = COURIERS.get((courier or "").strip().lower())
    return bool(row) and configured(*row[1])


def courier_key_lines() -> str:
    return "\n".join(f"{slug}: {':'.join(os.environ[k].strip() for k in keys)}"
                     for slug, (_, keys, _) in COURIERS.items() if configured(*keys))


def courier_to_do(courier: str | None) -> str:
    """Why this parcel is not followed by itself; empty when it is."""
    if courier_ready(courier):
        return ""
    row = COURIERS.get((courier or "").strip().lower())
    if row is None:
        return "this courier is not read automatically: ask the buyer whether the sample has arrived"
    return f"{row[0]} needs its free key ({row[2]}): set {' and '.join(row[1])}"
