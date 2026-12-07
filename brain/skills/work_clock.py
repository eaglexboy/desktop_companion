"""Time limits that do not count time spent waiting for the user.

A task (and a plan) may only work for so long, but a question to the user waits
for as long as they take. So the limit is a `WorkClock`: whatever asks the user
(`ApprovalDesk.ask`) wraps the wait in `waiting_for_user()`, which stops the
clocks of the work it is asked for.

Which clocks those are travels with the asyncio context (`counting`), so code in
between does not pass them along. Work started outside it is not affected.
"""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import AsyncIterator, Iterator
from contextvars import ContextVar


class WorkClock:
    """`limit_s` of work; None or 0 is no limit."""

    def __init__(self, limit_s: float | None) -> None:
        self._left = limit_s or None  # while stopped, or before it runs
        self._timeout: asyncio.Timeout | None = None
        self._waiting = 0  # questions open; it runs again when all are answered

    @contextlib.asynccontextmanager
    async def running(self) -> AsyncIterator[None]:
        """Like `asyncio.timeout`: TimeoutError once the work has had its time."""
        async with asyncio.timeout(None) as timeout:
            self._timeout = timeout
            if not self._waiting:
                self._start()
            try:
                yield
            finally:
                self._timeout = None

    def _start(self) -> None:
        if self._timeout is not None and self._left is not None:
            now = asyncio.get_running_loop().time()
            self._timeout.reschedule(now + self._left)

    def pause(self) -> None:
        self._waiting += 1
        if self._waiting > 1 or self._timeout is None:
            return
        when = self._timeout.when()
        if when is None or self._timeout.expired():
            return
        self._left = max(0.0, when - asyncio.get_running_loop().time())
        self._timeout.reschedule(None)

    def resume(self) -> None:
        self._waiting -= 1
        if self._waiting or self._timeout is None or self._timeout.expired():
            return
        self._start()


_clocks: ContextVar[tuple[WorkClock, ...]] = ContextVar(
    "work_clocks", default=()
)


@contextlib.contextmanager
def counting(*clocks: WorkClock) -> Iterator[None]:
    """What is done in here is on these clocks (and no others)."""
    token = _clocks.set(clocks)
    try:
        yield
    finally:
        _clocks.reset(token)


@contextlib.contextmanager
def waiting_for_user() -> Iterator[None]:
    clocks = _clocks.get()
    for clock in clocks:
        clock.pause()
    try:
        yield
    finally:
        for clock in clocks:
            clock.resume()
