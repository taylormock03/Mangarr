"""Supervisor: runs the migrate step once, then starts, restarts and stops the
Web_Process and the Background_Worker as child processes.

Kept free of FastAPI and SQLAlchemy imports because this process stays resident
for the whole container lifetime.
"""
from __future__ import annotations

import logging
import os
import re
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any, Callable, Mapping, Optional, Protocol, Sequence

from config.settings import DEFAULT_WEB_WORKERS, DEFAULT_WORKER_NICE

logger = logging.getLogger(__name__)

WEB_WORKERS_ENV = "MANGARR_WEB_WORKERS"
WORKER_NICE_ENV = "MANGARR_WORKER_NICE"
WEB_WORKERS_RANGE = (1, 8)
WORKER_NICE_RANGE = (0, 19)

INITIAL_BACKOFF_SECONDS = 1.0
MAX_BACKOFF_SECONDS = 60.0
BACKOFF_RESET_UPTIME_SECONDS = 600.0
# Leaves headroom inside the container's 10-second stop limit.
STOP_TIMEOUT_SECONDS = 8.0
POLL_INTERVAL_SECONDS = 0.2

MIGRATE = "migrate step"
WEB = "web process"
WORKER = "background worker"

_COMMANDS = {MIGRATE: "migrate", WEB: "web", WORKER: "worker"}
_STOP_SIGNALS = (signal.SIGTERM, signal.SIGINT)
_MAIN_SCRIPT = Path(__file__).resolve().parent.parent / "main.py"
_WHOLE_NUMBER_RE = re.compile(r"[0-9]+")


class ChildProcess(Protocol):
    """The subset of ``subprocess.Popen`` the Supervisor uses."""

    pid: int

    def poll(self) -> Optional[int]: ...

    def wait(self) -> int: ...

    def send_signal(self, sig: int) -> None: ...

    def kill(self) -> None: ...


ProcessFactory = Callable[[Sequence[str]], ChildProcess]


class SystemClock:
    def monotonic(self) -> float:
        return time.monotonic()

    def sleep(self, seconds: float) -> None:
        time.sleep(seconds)


def _popen(argv: Sequence[str]) -> ChildProcess:
    # Children inherit the environment and stdout/stderr so their logs reach the container log.
    return subprocess.Popen(list(argv))


def _read_whole_number(
    environ: Mapping[str, str], name: str, default: int, bounds: tuple[int, int]
) -> int:
    low, high = bounds
    # Empty counts as unset, matching load_settings.
    raw = environ.get(name, "").strip()
    if not raw:
        return default
    if _WHOLE_NUMBER_RE.fullmatch(raw) and low <= int(raw) <= high:
        return int(raw)
    raise ValueError(f"{name} must be a whole number from {low} to {high}.")


class RestartBackoff:
    """Delay before each Background_Worker restart: 1, 2, 4, ... seconds, capped at 60."""

    def __init__(
        self,
        initial: float = INITIAL_BACKOFF_SECONDS,
        maximum: float = MAX_BACKOFF_SECONDS,
        reset_after: float = BACKOFF_RESET_UPTIME_SECONDS,
    ) -> None:
        self.initial = initial
        self.maximum = maximum
        self.reset_after = reset_after
        self.delay = initial

    def reset(self) -> None:
        self.delay = self.initial

    def record_exit(self, uptime: float) -> float:
        """Return the delay for this restart and double the next one."""
        if uptime >= self.reset_after:
            self.reset()
        delay = self.delay
        self.delay = min(self.delay * 2, self.maximum)
        return delay


class Supervisor:
    def __init__(
        self,
        process_factory: Optional[ProcessFactory] = None,
        clock: Any = None,
        environ: Optional[Mapping[str, str]] = None,
        python: Optional[str] = None,
        main_script: Optional[os.PathLike[str] | str] = None,
        poll_interval: float = POLL_INTERVAL_SECONDS,
    ) -> None:
        self._factory = process_factory or _popen
        self._clock = clock or SystemClock()
        self._environ = os.environ if environ is None else environ
        self._command_prefix = [python or sys.executable, str(main_script or _MAIN_SCRIPT)]
        self._poll_interval = poll_interval
        self.backoff = RestartBackoff()
        self.children: dict[str, ChildProcess] = {}
        self._started_at: dict[str, float] = {}
        self._stop_signal: Optional[int] = None
        self.web_workers: Optional[int] = None
        self.worker_nice: Optional[int] = None

    @property
    def stopping(self) -> bool:
        return self._stop_signal is not None

    def run(self) -> int:
        try:
            self.web_workers = _read_whole_number(
                self._environ, WEB_WORKERS_ENV, DEFAULT_WEB_WORKERS, WEB_WORKERS_RANGE
            )
            self.worker_nice = _read_whole_number(
                self._environ, WORKER_NICE_ENV, DEFAULT_WORKER_NICE, WORKER_NICE_RANGE
            )
        except ValueError as exc:
            logger.error("%s", exc)
            return 1

        previous_handlers = self._install_signal_handlers()
        try:
            if not self._run_migrate_step():
                return 1
            if self.stopping:
                return 0
            if self._start_child(WEB) is None or self._start_child(WORKER) is None:
                logger.error("could not start every child process; stopping")
                self._stop_children(signal.SIGTERM)
                return 1
            return self._supervise_loop()
        finally:
            # Never leave a child unreaped, whatever path led here.
            if self.children:
                self._stop_children(signal.SIGTERM)
            for signum, handler in previous_handlers.items():
                signal.signal(signum, handler)

    def _install_signal_handlers(self) -> dict[int, Any]:
        # signal.signal only works on the main thread; tests drive _handle_signal directly.
        if threading.current_thread() is not threading.main_thread():
            return {}
        previous = {}
        for signum in _STOP_SIGNALS:
            previous[signum] = signal.signal(signum, lambda num, _frame: self._handle_signal(num))
        return previous

    def _handle_signal(self, signum: int) -> None:
        # Only record it: the loop forwards on its next tick, outside the handler.
        if self._stop_signal is None:
            logger.info("received %s; stopping", signal.Signals(signum).name)
            self._stop_signal = signum

    def _run_migrate_step(self) -> bool:
        child = self._start_child(MIGRATE)
        if child is None:
            return False
        while True:
            if self.stopping:
                self._stop_children(self._stop_signal)
                return False
            code = child.poll()
            if code is not None:
                self._record_exit(MIGRATE, code)
                if code != 0:
                    logger.error("migrate step failed; not starting the other processes")
                    return False
                return True
            self._clock.sleep(self._poll_interval)

    def _start_child(self, name: str) -> Optional[ChildProcess]:
        argv = [*self._command_prefix, _COMMANDS[name]]
        try:
            child = self._factory(argv)
        except OSError as exc:
            logger.error("could not start %s: %s", name, exc)
            return None
        self.children[name] = child
        self._started_at[name] = self._clock.monotonic()
        logger.info("started %s (pid %s)", name, child.pid)
        return child

    def _record_exit(self, name: str, code: int) -> float:
        child = self.children.pop(name)
        uptime = self._clock.monotonic() - self._started_at.pop(name)
        logger.info("%s (pid %s) exited with status %s", name, child.pid, code)
        return uptime

    def _supervise_loop(self) -> int:
        restart_at: Optional[float] = None
        while True:
            if self.stopping:
                self._stop_children(self._stop_signal)
                return 0

            web_code = self.children[WEB].poll()
            if web_code is not None:
                self._record_exit(WEB, web_code)
                logger.error("web process exited; stopping the background worker")
                self._stop_children(signal.SIGTERM)
                return 1

            now = self._clock.monotonic()
            worker = self.children.get(WORKER)
            if worker is not None:
                worker_code = worker.poll()
                if worker_code is not None:
                    uptime = self._record_exit(WORKER, worker_code)
                    restart_at = self._schedule_restart(uptime)
                elif now - self._started_at[WORKER] >= self.backoff.reset_after:
                    self.backoff.reset()
            elif restart_at is not None and now >= restart_at:
                restart_at = None
                if self._start_child(WORKER) is None:
                    restart_at = self._schedule_restart(0.0)

            self._clock.sleep(self._poll_interval)

    def _schedule_restart(self, uptime: float) -> float:
        delay = self.backoff.record_exit(uptime)
        logger.warning("restarting background worker after a backoff of %g s", delay)
        return self._clock.monotonic() + delay

    def _stop_children(self, signum: int) -> None:
        for name, child in list(self.children.items()):
            logger.info("sending %s to %s (pid %s)", signal.Signals(signum).name, name, child.pid)
            try:
                child.send_signal(signum)
            except ProcessLookupError:
                pass

        deadline = self._clock.monotonic() + STOP_TIMEOUT_SECONDS
        while self.children:
            for name, child in list(self.children.items()):
                code = child.poll()
                if code is not None:
                    self._record_exit(name, code)
            if not self.children or self._clock.monotonic() >= deadline:
                break
            self._clock.sleep(self._poll_interval)

        for name, child in list(self.children.items()):
            logger.warning(
                "%s (pid %s) still running after %g seconds; killing it",
                name,
                child.pid,
                STOP_TIMEOUT_SECONDS,
            )
            try:
                child.kill()
            except ProcessLookupError:
                pass
            # wait() collects the exit status so the killed child leaves no zombie.
            self._record_exit(name, child.wait())


def run(
    process_factory: Optional[ProcessFactory] = None,
    clock: Any = None,
    environ: Optional[Mapping[str, str]] = None,
) -> int:
    return Supervisor(process_factory=process_factory, clock=clock, environ=environ).run()
