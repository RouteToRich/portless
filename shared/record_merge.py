"""Saving a record without undoing what someone else saved in the meantime.

A service reads a record, waits for a provider or another service, and saves its copy. When a second
worker saved the same record during that wait, writing the whole old copy back undoes that work: an
escrow stage already paid out was shown as unreleased again. So a record remembers how it looked when it
was read (``remember``), and a save writes only what its owner changed (``changes``).
"""
from __future__ import annotations

from typing import Any

from pydantic import BaseModel, PrivateAttr


class Remembering(BaseModel):
    """A stored record that knows how it looked when it was read; copies carry it along."""

    _as_read: dict[str, Any] | None = PrivateAttr(default=None)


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
