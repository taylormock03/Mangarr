"""Controllable clock for code that takes an injected ``clock``."""
from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from typing import Union

Duration = Union[int, float, timedelta]

DEFAULT_START = datetime(2024, 1, 1, 0, 0, 0)


def _seconds(duration: Duration) -> float:
    return duration.total_seconds() if isinstance(duration, timedelta) else float(duration)


class FakeClock:
    """Time only moves when a test advances it or the code under test sleeps."""

    def __init__(self, start: datetime = DEFAULT_START) -> None:
        # Naive UTC, matching the datetime.utcnow defaults stored by the models.
        self._now = start
        self._monotonic = 0.0
        self.sleeps: list[float] = []

    def now(self) -> datetime:
        return self._now

    def time(self) -> float:
        return self._now.replace(tzinfo=timezone.utc).timestamp()

    def monotonic(self) -> float:
        return self._monotonic

    def advance(self, duration: Duration) -> None:
        seconds = _seconds(duration)
        if seconds < 0:
            raise ValueError("a clock cannot move backwards")
        self._now += timedelta(seconds=seconds)
        self._monotonic += seconds

    def sleep(self, duration: Duration) -> None:
        seconds = _seconds(duration)
        self.sleeps.append(seconds)
        self.advance(seconds)

    async def asleep(self, duration: Duration) -> None:
        self.sleep(duration)
        # Still yield to the loop so other tasks get the turn a real sleep would give them.
        await asyncio.sleep(0)
