"""Saving a record without undoing what someone else saved in the meantime.

A service reads a record, waits for a provider or a model, and saves its copy. When a second job saved
the same record during that wait, writing the whole old copy back undoes that work: an escrow stage
already paid out was shown as unreleased again. So a record remembers how it looked when it was read
(``remember``), and a save writes only what its owner changed:

* a plain field: the owner's value, except that nobody moves a finished state (``FINAL``) back from a
  copy read before it was finished;
* a list or a nested part: both jobs' changes are kept (``merge``).

``save_document`` does this on Mongo, ``merged`` for the in-memory stores.
"""
from __future__ import annotations

from collections.abc import Mapping
from typing import Any, ClassVar

from pydantic import BaseModel, PrivateAttr

SAVE_TRIES = 8
_GONE = object()
_ROW_KEYS = frozenset({"id", "code", "name", "kind", "company_name", "url", "container"})


class SaveConflict(RuntimeError):
    """The record kept changing while it was saved; nothing was written."""


class Remembering(BaseModel):
    """A stored record that knows how it looked when it was read; copies carry it along."""

    FINAL: ClassVar[Mapping[str, frozenset[str]]] = {}
    """Field → values that end it, e.g. ``{"status": {"COMPLETED"}}``."""

    WHOLE: ClassVar[frozenset[str]] = frozenset()
    """Results that only make sense as one piece (a check, a scoring): the last one counts, never a mix."""

    _as_read: dict[str, Any] | None = PrivateAttr(default=None)

    def __eq__(self, other: Any) -> bool:  # two records are equal by content, whenever they were read
        return type(self) is type(other) and self.__dict__ == other.__dict__

    __hash__ = None  # type: ignore[assignment]


def remember(record: Any) -> Any:
    """``record`` as it now stands in the store. Returns the record."""
    record._as_read = record.model_dump(mode="json")
    return record


def changes(record: Any) -> dict[str, Any] | None:
    """The fields changed since the record was read; None for a record that was never read (write it whole)."""
    if record._as_read is None:
        return None
    now = record.model_dump(mode="json")
    return {k: v for k, v in now.items() if k not in record._as_read or v != record._as_read[k]}


def load(model: type, doc: dict[str, Any]) -> Any:
    """The record of a stored document, remembered as read."""
    return remember(model(**{k: v for k, v in doc.items() if k != "_id"}))


def merge(base: Any, mine: Any, now: Any) -> Any:
    """``now`` (as stored) with the difference between ``base`` (as read) and ``mine`` on top."""
    if now == base or mine == now:
        return mine
    if mine == base:
        return now
    if isinstance(mine, dict) and isinstance(now, dict):
        was = base if isinstance(base, dict) else {}
        out = {}
        for k in [*now, *(k for k in mine if k not in now)]:
            b, m, n = was.get(k, _GONE), mine.get(k, _GONE), now.get(k, _GONE)
            v = n if m == b else m if n == b or _GONE in (b, m, n) else merge(b, m, n)
            if v is not _GONE:
                out[k] = v
        return out
    if isinstance(mine, list) and isinstance(now, list):
        return _merge_list(base if isinstance(base, list) else [], mine, now)
    return mine


def _same_row(*rows: Any) -> bool:
    """The same row in three versions: dicts whose identifying fields agree."""
    if not all(isinstance(r, dict) for r in rows):
        return False
    return all(len({str(r.get(k)) for r in rows}) == 1 for k in rows[0] if k.endswith("_id") or k in _ROW_KEYS)


def _merge_list(base: list, mine: list, now: list) -> list:
    n = len(base)
    if len(mine) >= n and len(now) >= n and all(_same_row(b, m, c) for b, m, c in zip(base, mine, now)):
        # Rows are changed in place and added at the end (attempts, inspections, documents).
        head = [merge(b, m, c) for b, m, c in zip(base, mine, now)]
        return head + now[n:] + [x for x in mine[n:] if x not in now[n:]]
    out = [x for x in now if x in mine or x not in base]  # what I removed goes, what others added stays
    return out + [x for x in mine if x not in base and x not in out]


def _own_changes(record: Any, diff: dict[str, Any], now: dict[str, Any]) -> dict[str, Any]:
    """What to write on ``now``: my changes, merged with what changed meanwhile."""
    base, out = record._as_read or {}, {}
    for k, mine in diff.items():
        was, cur = base.get(k), now.get(k)
        if cur != was and mine != cur and cur in record.FINAL.get(k, ()):
            continue
        out[k] = mine if k in record.WHOLE else merge(was, mine, cur)
    return out


def merged(record: Any, current: Any) -> Any:
    """The record to keep in an in-memory store that holds ``current``."""
    diff = changes(record)
    if diff is None or current is None or current is record:
        return record
    now = current.model_dump(mode="json")
    own = _own_changes(record, diff, now)
    if all(own.get(k) == v for k, v in diff.items()):
        return current.model_copy(update={k: getattr(record, k) for k in own})
    return type(record)(**{**now, **own})


async def save_document(col: Any, key: str, record: Any, *, mode: str = "json") -> None:
    """Store ``record`` in the Mongo collection ``col`` under its field ``key``.

    A list, a nested part or a field with a final state is written only while the stored one is still
    the one that was merged; when somebody saved in between it is read and merged again."""
    ident = {key: getattr(record, key)}
    diff = changes(record)

    async def whole() -> None:
        await col.replace_one(ident, record.model_dump(mode=mode), upsert=True)

    if diff is None:
        await whole()
    elif diff:
        base = record._as_read
        guarded = [k for k, v in diff.items()
                   if k in record.FINAL or isinstance(v, (dict, list)) or isinstance(base.get(k), (dict, list))]
        for _ in range(SAVE_TRIES):
            sets, only_if = diff, {}
            if guarded:
                raw = await col.find_one(ident)
                if raw is None:
                    await whole()
                    break
                sets = _own_changes(record, diff, load(type(record), raw)._as_read)
                if not sets:
                    break
                only_if = {k: {"$eq": raw[k]} if k in raw else {"$exists": False} for k in guarded}
            if mode != "json":
                full = type(record)(**{**record.model_dump(mode="json"), **sets}).model_dump(mode=mode)
                sets = {k: full[k] for k in sets}
            if (await col.update_one({**ident, **only_if}, {"$set": sets})).matched_count:
                break
            if not guarded:  # the document is not there
                await whole()
                break
        else:
            raise SaveConflict(f"{type(record).__name__} {ident[key]} kept changing while it was saved")
    remember(record)
