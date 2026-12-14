"""Background_Worker process entrypoint: Worker_Lock, priority, startup recovery, Scheduler and the poll loop."""
from __future__ import annotations

import asyncio
import logging
import signal
import time
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Optional

from sqlalchemy.orm import sessionmaker

from services import worker_requests
from services.database_utils import read_settings_snapshot, run_write
from services.interfaces import WorkerContext
from services.worker import registry
from services.worker.lock import worker_lock
from services.worker.poller import POLL_INTERVAL_SECONDS, Poller, call
from services.worker.priority import apply_priority

logger = logging.getLogger(__name__)

# How often a poll iteration that is still running gets a heartbeat check, in real seconds.
HEARTBEAT_KEEPALIVE_SECONDS = 1.0
STOP_TIMEOUT_SECONDS = 5.0
# Part of the stop budget for cancelling leftover tasks; the rest covers the lock release and loop close.
SHUTDOWN_DRAIN_SECONDS = 3.5
STEP_CANCEL_SECONDS = 1.0

EXIT_OK = 0
EXIT_LOCK_HELD = 1
EXIT_STARTUP_FAILED = 2

STOP_SIGNALS = (signal.SIGTERM, signal.SIGINT)


class _SystemClock:
    def now(self) -> datetime:
        # Naive UTC, matching the naive DateTime columns the models store.
        return datetime.now(timezone.utc).replace(tzinfo=None)

    async def asleep(self, seconds: float) -> None:
        await asyncio.sleep(seconds)


class WorkerRunner:
    """Owns one Background_Worker run, from taking the Worker_Lock to releasing it."""

    def __init__(
        self,
        ctx: WorkerContext,
        session_factory: Optional[sessionmaker] = None,
        poller: Optional[Poller] = None,
        after_stop: Optional[Callable[[WorkerContext], Any]] = None,
    ) -> None:
        self.ctx = ctx
        self._after_stop = after_stop
        self.clock = ctx.clock if ctx.clock is not None else _SystemClock()
        self.poller = poller or Poller(ctx, session_factory)
        self._session_factory = session_factory
        self._stop: Optional[asyncio.Event] = None
        self._stop_requested = False
        self._stop_started_at: Optional[float] = None
        self._scheduler_started = False
        self._signals_installed: list[int] = []

    @property
    def stop_requested(self) -> bool:
        return self._stop_requested

    def request_stop(self) -> None:
        """Ask the poll loop to stop; safe from a signal handler or from code running in the loop."""
        self._stop_requested = True
        if self._stop_started_at is None:
            # Real time, because the stop deadline is a wall-clock promise to the Supervisor.
            self._stop_started_at = time.monotonic()
        if self._stop is not None:
            self._stop.set()

    def run(self) -> int:
        """Run the worker until a stop signal and return the process exit code."""
        config = self.ctx.config
        with worker_lock(config.data_dir) as acquired:
            if not acquired:
                logger.error(
                    "Another Background_Worker holds the Worker_Lock in %s; this one exits", config.data_dir
                )
                return EXIT_LOCK_HELD
            apply_priority(nice=config.worker_nice, io_class=config.worker_io_class)
            code = self._run_loop()
        logger.info("Background_Worker stopped and released the Worker_Lock")
        return code

    def _run_loop(self) -> int:
        # Managed by hand instead of asyncio.run, whose task cleanup waits without a time limit.
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        try:
            return loop.run_until_complete(self._serve())
        finally:
            try:
                self._drain(loop)
                if self._after_stop is not None:
                    loop.run_until_complete(self._run_after_stop())
            finally:
                asyncio.set_event_loop(None)
                loop.close()

    async def _run_after_stop(self) -> None:
        # After the drain, so work the stop cut short (such as a scheduled check) no longer uses what this releases.
        try:
            await asyncio.wait_for(call(self._after_stop, self.ctx), timeout=max(self._remaining(), 0.1))
        except Exception:
            logger.exception("After-stop step %s failed", getattr(self._after_stop, "__qualname__", self._after_stop))

    async def _serve(self) -> int:
        self._stop = asyncio.Event()
        if self._stop_requested:
            self._stop.set()
        self._install_signal_handlers()
        # Lets a poll hook stop the worker the same way a signal does, such as for a database restore.
        registry.set_stop_requester(self.request_stop)
        try:
            try:
                await self._startup()
            except Exception:
                logger.exception("Background_Worker startup failed")
                return EXIT_STARTUP_FAILED
            logger.info("Background_Worker started; polling every %s seconds", POLL_INTERVAL_SECONDS)
            await self._poll_until_stopped()
            return EXIT_OK
        finally:
            registry.set_stop_requester(None)
            await self._shutdown()
            self._remove_signal_handlers()

    async def _startup(self) -> None:
        # Anything still running belongs to a worker that stopped mid-way, so it is safe to requeue.
        recovered = worker_requests.recover_running(session_factory=self._session_factory)
        if recovered:
            logger.info("Returned %d interrupted worker request(s) to pending", recovered)
        for hook in registry.startup_recovery_hooks():
            await call(hook, self.ctx)
        # run_write because the read inserts the default row on a fresh database.
        settings = run_write(read_settings_snapshot, self._session_factory)
        self.ctx.scheduler.start(settings.check_interval)
        self._scheduler_started = True

    async def _poll_until_stopped(self) -> None:
        while not self._stop.is_set():
            await self._step_once()
            if self._stop.is_set():
                break
            await self._sleep(POLL_INTERVAL_SECONDS)

    async def _step_once(self) -> None:
        step = asyncio.ensure_future(self.poller.step(self.clock.now()))
        stop_wait = asyncio.ensure_future(self._stop.wait())
        try:
            while True:
                done, _ = await asyncio.wait(
                    {step, stop_wait}, timeout=HEARTBEAT_KEEPALIVE_SECONDS, return_when=asyncio.FIRST_COMPLETED
                )
                if step in done:
                    break
                if stop_wait in done:
                    # The interrupted request stays running, and startup recovery requeues it.
                    step.cancel()
                    await asyncio.wait({step}, timeout=STEP_CANCEL_SECONDS)
                    return
                # A long request handler holds up the iteration, and the heartbeat must not go stale meanwhile.
                self.poller.touch_heartbeat(self.clock.now(), timedelta(seconds=HEARTBEAT_KEEPALIVE_SECONDS))
        finally:
            stop_wait.cancel()
        if not step.cancelled() and step.exception() is not None:
            logger.error("A poll iteration failed", exc_info=step.exception())
        # The iteration may have used up the margin its first check allowed, and the next check is a poll away.
        self.poller.touch_heartbeat(self.clock.now(), timedelta(seconds=POLL_INTERVAL_SECONDS))

    async def _sleep(self, seconds: float) -> None:
        sleeper = asyncio.ensure_future(self._clock_sleep(seconds))
        stop_wait = asyncio.ensure_future(self._stop.wait())
        try:
            await asyncio.wait({sleeper, stop_wait}, return_when=asyncio.FIRST_COMPLETED)
        finally:
            sleeper.cancel()
            stop_wait.cancel()

    async def _clock_sleep(self, seconds: float) -> None:
        asleep = getattr(self.clock, "asleep", None)
        if asleep is not None:
            await asleep(seconds)
        else:
            await asyncio.sleep(seconds)

    async def _shutdown(self) -> None:
        if self._stop_started_at is None:
            self._stop_started_at = time.monotonic()
        logger.info("Background_Worker stopping")
        for hook in registry.shutdown_hooks():
            try:
                await asyncio.wait_for(call(hook, self.ctx), timeout=max(self._remaining(), 0.1))
            except Exception:
                logger.exception("Shutdown hook %s failed", getattr(hook, "__qualname__", hook))
        if self._scheduler_started:
            try:
                self.ctx.scheduler.shutdown()
            except Exception:
                logger.exception("Could not shut down the Scheduler")
            self._scheduler_started = False

    def _drain(self, loop: asyncio.AbstractEventLoop) -> None:
        pending = [task for task in asyncio.all_tasks(loop) if not task.done()]
        for task in pending:
            task.cancel()
        if pending:
            loop.run_until_complete(asyncio.wait(pending, timeout=max(self._remaining(), 0.05)))
            left = [task for task in pending if not task.done()]
            if left:
                # Abandoned so the worker still exits on time; the kernel reaps what they held.
                logger.warning("%d task(s) did not stop in time and were abandoned", len(left))
        loop.run_until_complete(loop.shutdown_asyncgens())

    def _remaining(self) -> float:
        started = self._stop_started_at if self._stop_started_at is not None else time.monotonic()
        return started + SHUTDOWN_DRAIN_SECONDS - time.monotonic()

    def _install_signal_handlers(self) -> None:
        loop = asyncio.get_running_loop()
        for sig in STOP_SIGNALS:
            try:
                loop.add_signal_handler(sig, self._on_signal, sig)
            except (NotImplementedError, RuntimeError, ValueError):
                # Only the main thread can take signals; a runner started elsewhere stops through request_stop.
                continue
            self._signals_installed.append(sig)

    def _remove_signal_handlers(self) -> None:
        loop = asyncio.get_running_loop()
        for sig in self._signals_installed:
            loop.remove_signal_handler(sig)
        self._signals_installed.clear()

    def _on_signal(self, sig: int) -> None:
        logger.info("Received %s; stopping the Background_Worker", signal.Signals(sig).name)
        self.request_stop()


def run(
    ctx: WorkerContext,
    *,
    session_factory: Optional[sessionmaker] = None,
    after_stop: Optional[Callable[[WorkerContext], Any]] = None,
) -> int:
    """Run the Background_Worker with ``ctx`` until a stop signal and return the exit code.

    ``after_stop(ctx)`` runs last, once the Scheduler is shut down and every leftover task has ended.
    """
    return WorkerRunner(ctx, session_factory=session_factory, after_stop=after_stop).run()
