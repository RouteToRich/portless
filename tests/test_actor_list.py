"""TRACKER.md, section "Apify actors in PortLess", names every actor of the code, in the right group."""
from __future__ import annotations

import re
from pathlib import Path

from shared.connectors import apify, apify_more

DOC = re.split(r"^# ", (Path(__file__).parent.parent / "TRACKER.md").read_text(encoding="utf-8")
               .split("# Apify actors in PortLess")[1], flags=re.M)[0]


def _connectors(cls=apify.ApifyActorConnector):
    for sub in cls.__subclasses__():
        if sub.default_slug and sub.__module__.startswith("shared.connectors."):
            yield sub
        yield from _connectors(sub)


def _groups() -> dict[str, dict[str, set[str]]]:
    """Section title → actor → code names."""
    out = {}
    for part in DOC.split("\n## ")[1:]:
        rows = [line for line in part.splitlines() if re.match(r"\| `", line)]
        out[part.splitlines()[0]] = {re.match(r"\| `([^`]+)`", r)[1]: set(re.findall(r"`([A-Z0-9_]+)`", r.split("|")[-2])) for r in rows}
    return out


def test_every_actor_of_the_code_is_listed_once():
    listed = [(slug, key) for group in _groups().values() for slug, keys in group.items() for key in keys]
    assert sorted(listed) == sorted({(c.default_slug, c.actor_key) for c in _connectors()})
    counts = {k.strip(): int(n) for k, n in re.findall(r"^\| ([A-Z][^|*]+?) \| (\d+) \|$", DOC, re.M)}
    assert counts == {title: len(rows) for title, rows in _groups().items()}
    assert f"| **{sum(counts.values())}** |" in DOC


def test_switched_on_means_switched_on(monkeypatch):
    groups = _groups()
    on = {k for keys in groups["Switched on"].values() for k in keys}
    active = {c.actor_key for c in apify.APIFY_CONNECTORS} - {"CARRIER_TRACKING"}
    assert on == active | apify_more.VERIFIED
