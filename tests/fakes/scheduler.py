"""Scheduler fake that records calls instead of starting APScheduler."""
from __future__ import annotations

from tests.fakes._recorder import Recorder


class FakeScheduler(Recorder):
    def __init__(self) -> None:
        super().__init__()
        self.running = False
        self.interval_hours: int | None = None

    def start(self, interval_hours: int) -> None:
        self._record("start", interval_hours=interval_hours)
        self.running = True
        self.interval_hours = interval_hours

    def reschedule(self, hours: int) -> None:
        self._record("reschedule", hours=hours)
        self.interval_hours = hours

    async def run_now(self, scope: int | None = None) -> None:
        self._record("run_now", scope=scope)

    def shutdown(self) -> None:
        self._record("shutdown")
        self.running = False
