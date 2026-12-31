"""A list over many deals reads each thing once, and its deals side by side.

The prospect desk, the daily list and the books ask the database a few questions per deal. One after the
other, with a database in another data centre, 300 deals meant 700 waits, and every prospect read all the
deals again for its match board. Inside ``one_reading()`` a function marked ``@once_per_reading`` is asked
once per set of arguments; ``side_by_side`` runs the per-deal work with a fixed number at a time.
"""
from __future__ import annotations

import asyncio
import contextlib
import functools
from collections.abc import Awaitable, Callable, Iterable, Iterator
from contextvars import ContextVar
from typing import Any, TypeVar

T = TypeVar("T")
R = TypeVar("R")

WIDTH = 12
"""Deals at a time: far below the database driver's 100 connections."""

_answers: ContextVar[dict[Any, asyncio.Future[Any]] | None] = ContextVar("one_reading", default=None)


@contextlib.contextmanager
def one_reading() -> Iterator[None]:
    """Within this block every marked question is asked once. A block inside another one shares its answers."""
    if _answers.get() is not None:
        yield
        return
    mark = _answers.set({})
    try:
        yield
    finally:
        _answers.reset(mark)


def once_per_reading(fn: Callable[..., Awaitable[T]]) -> Callable[..., Awaitable[T]]:
    """The answer is shared: whoever gets it must not change it (a list is handed out as a copy)."""
    @functools.wraps(fn)
    async def asked(*args: Any, **kwargs: Any) -> Any:
        known = _answers.get()
        if known is None:
            return await fn(*args, **kwargs)
        key = (fn.__module__, fn.__qualname__, args, tuple(sorted(kwargs.items())))
        if key not in known:
            known[key] = asyncio.ensure_future(fn(*args, **kwargs))
        answer = await asyncio.shield(known[key])
        return list(answer) if isinstance(answer, list) else answer
    return asked


async def side_by_side(fn: Callable[[T], Awaitable[R]], items: Iterable[T], *, width: int = WIDTH) -> list[R]:
    """``fn`` of every item, ``width`` at a time, answers in the order of the items."""
    gate = asyncio.Semaphore(width)

    async def one(item: T) -> R:
        async with gate:
            return await fn(item)
    return list(await asyncio.gather(*(one(i) for i in items)))
