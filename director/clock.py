"""Clocks. The director never reads the system time directly: it asks a clock.

`RealClock` is monotonic and starts at zero when it is created. `VirtualClock` only
moves when a test or a replay moves it, so a 25 minute talk replays in milliseconds
and every run gives the same result.
"""

from __future__ import annotations

import asyncio
import heapq
import itertools
import time


class RealClock:
    """Seconds since this clock was created, from the monotonic system clock."""

    def __init__(self) -> None:
        self._start = time.monotonic()

    def now(self) -> float:
        return time.monotonic() - self._start

    async def sleep(self, seconds: float) -> None:
        await asyncio.sleep(max(0.0, seconds))


class VirtualClock:
    """A clock that stands still until `advance` or `set` moves it.

    `sleep` waits until the clock has been moved past the wake-up time. `advance`
    wakes sleepers in time order and gives each one a chance to run before it moves
    on, so code that sleeps in a loop behaves as it would on a real clock.
    """

    def __init__(self, start: float = 0.0, *, settle: int = 20) -> None:
        self._now = float(start)
        self._settle = settle
        self._order = itertools.count()
        self._sleepers: list[tuple[float, int, asyncio.Future[None]]] = []

    def now(self) -> float:
        return self._now

    def set(self, t: float) -> None:
        """Jump to time `t` without waking anyone. Time never moves backwards."""
        if t < self._now:
            raise ValueError(f"time cannot move backwards: {t} < {self._now}")
        self._now = float(t)

    async def sleep(self, seconds: float) -> None:
        if seconds <= 0:
            await asyncio.sleep(0)
            return
        future: asyncio.Future[None] = asyncio.get_running_loop().create_future()
        heapq.heappush(self._sleepers, (self._now + seconds, next(self._order), future))
        await future

    async def settle(self) -> None:
        """Let every task that is ready to run, run."""
        for _ in range(self._settle):
            await asyncio.sleep(0)

    async def advance(self, seconds: float) -> None:
        """Move time forward by `seconds`, waking each sleeper at its own wake-up time."""
        if seconds < 0:
            raise ValueError("time cannot move backwards")
        target = self._now + seconds
        await self.settle()
        while self._sleepers and self._sleepers[0][0] <= target:
            wake_at, _, future = heapq.heappop(self._sleepers)
            self._now = max(self._now, wake_at)
            if not future.done():
                future.set_result(None)
            await self.settle()
        self._now = target
        await self.settle()

    @property
    def sleeping(self) -> int:
        """How many sleepers are waiting. Useful in tests."""
        return sum(1 for _, _, future in self._sleepers if not future.done())
