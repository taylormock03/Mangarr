"""Container stop: the Supervisor forwards the signal, the worker requeues its job, and everything ends in time.

The Supervisor runs on a fake clock with fake children. The Background_Worker child runs
the real WorkerRunner, built by ``bootstrap.build_context()``, in a thread, with a fake
Downloader whose download only ends when it is terminated. A second test runs
``bootstrap.run()`` itself to check the order in which the Background_Worker stops.
"""
import asyncio
import os
import signal
import threading
import time
from datetime import timedelta
from itertools import count

import pytest

from config.settings import load_settings
from models.models import ScheduledTask, utc_now
from services import scheduler as scheduler_module
from services.database_utils import session_scope
from services.download_manager import DownloadManager
from services.supervisor import Supervisor
from services.worker import bootstrap, registry
from services.worker import runner as runner_module
from services.worker.lock import worker_lock
from tests.fakes import FakeClock
from tests.worker_wiring import (  # noqa: F401 (fixtures)
    catalog,
    converter,
    data_dir,
    downloader,
    job_rows,
    manga_id,
    worker_clock,
    worker_context,
    worker_registry,
)

CONTAINER_STOP_LIMIT_SECONDS = 10.0
WORKER_STOP_LIMIT_SECONDS = runner_module.STOP_TIMEOUT_SECONDS
TICK = 0.25
SIGNAL_AT = 5.0
# Far past every limit, so a worker that never stops fails the test instead of hanging it.
JOIN_LIMIT_SECONDS = 30.0


class SupervisorClock(FakeClock):
    """Fake clock that runs scheduled callbacks once the Supervisor's sleeps reach them."""

    def __init__(self):
        super().__init__()
        self._events = []

    def call_at(self, when, callback):
        self._events.append((when, callback))

    def sleep(self, duration):
        super().sleep(duration)
        for event in [event for event in self._events if event[0] <= self.monotonic()]:
            self._events.remove(event)
            event[1]()


class FakeWebProcess:
    """Popen-style Web_Process that exits as soon as it gets a stop signal."""

    def __init__(self, clock, pid, exit_after=None):
        self.clock = clock
        self.pid = pid
        self.exit_at = None if exit_after is None else clock.monotonic() + exit_after
        self.returncode = None
        self.signals = []

    def poll(self):
        if self.returncode is None and self.exit_at is not None and self.clock.monotonic() >= self.exit_at:
            self.returncode = 0
        return self.returncode

    def wait(self):
        return self.returncode

    def send_signal(self, sig):
        self.signals.append((self.clock.monotonic(), sig))
        self.returncode = 0

    def kill(self):
        self.returncode = -signal.SIGKILL


class WorkerThreadProcess:
    """Popen-style Background_Worker: the real runner in a thread, stopped the way its signal handler stops it."""

    def __init__(self, clock, pid, ctx):
        self.clock = clock
        self.pid = pid
        self.runner = runner_module.WorkerRunner(ctx, after_stop=bootstrap.close_mangadex_client)
        self.loop = None
        self.started = threading.Event()
        self.exit_code = None
        self.signals = []
        self.stop_seconds = None
        self.killed = False
        registry.register_startup_recovery(self._started)
        self.thread = threading.Thread(target=self._run, name="background-worker", daemon=True)
        self.thread.start()

    def _started(self, ctx):
        self.loop = asyncio.get_running_loop()
        self.started.set()

    def _run(self):
        self.exit_code = self.runner.run()

    def poll(self):
        return None if self.thread.is_alive() else self.exit_code

    def wait(self):
        self.thread.join(JOIN_LIMIT_SECONDS)
        return self.exit_code

    def send_signal(self, sig):
        self.signals.append((self.clock.monotonic(), sig))
        began = time.monotonic()
        # The loop's signal handler calls _on_signal inside the loop; a thread cannot take real signals.
        self.loop.call_soon_threadsafe(self.runner._on_signal, sig)
        # Joined here so the real time the worker takes to stop moves the Supervisor's clock.
        self.thread.join(JOIN_LIMIT_SECONDS)
        self.stop_seconds = time.monotonic() - began
        self.clock.advance(self.stop_seconds)

    def kill(self):
        self.killed = True


class Processes:
    def __init__(self, clock, ctx):
        self.clock = clock
        self.ctx = ctx
        self.started = []
        self._pids = count(100)

    def __call__(self, argv):
        command = argv[-1]
        if command == "worker":
            child = WorkerThreadProcess(self.clock, next(self._pids), self.ctx)
        else:
            child = FakeWebProcess(self.clock, next(self._pids), exit_after=1.0 if command == "migrate" else None)
        self.started.append((command, child))
        return child

    def of(self, command):
        return [child for name, child in self.started if name == command]


@pytest.fixture(autouse=True)
def no_renice(monkeypatch):
    # A real nice value cannot be lowered again, so the test process must never be reniced.
    monkeypatch.setattr(runner_module, "apply_priority", lambda **kwargs: None)


def _queue_two_jobs(manga_id):
    manager = DownloadManager()
    return [asyncio.run(manager.enqueue(manga_id, "one", label)) for label in ("1", "2")]


@pytest.mark.parametrize("signum", [signal.SIGTERM, signal.SIGINT])
def test_a_container_stop_requeues_the_running_job_and_ends_within_ten_seconds(
    worker_context, manga_id, downloader, data_dir, signum
):
    downloader.block = True
    first, second = _queue_two_jobs(manga_id)
    clock = SupervisorClock()
    processes = Processes(clock, worker_context)
    sup = Supervisor(
        process_factory=processes, clock=clock, environ={}, python="python", main_script="main.py", poll_interval=TICK
    )
    stop = {}

    def stop_once_the_job_runs():
        (worker,) = processes.of("worker")
        assert worker.started.wait(JOIN_LIMIT_SECONDS), "the worker never started"
        deadline = time.monotonic() + JOIN_LIMIT_SECONDS
        while not downloader.calls_to("run"):
            assert time.monotonic() < deadline, "the worker never started the queued job"
            time.sleep(0.01)
        assert [job.state for job in job_rows()] == ["downloading", "queued"]
        stop["at"] = clock.monotonic()
        stop["real"] = time.monotonic()
        sup._handle_signal(signum)

    clock.call_at(SIGNAL_AT, stop_once_the_job_runs)

    assert sup.run() == 0

    stopped_after = clock.monotonic() - stop["at"]
    (web,) = processes.of("web")
    (worker,) = processes.of("worker")
    assert web.signals == [(stop["at"], signum)]
    assert worker.signals == [(stop["at"], signum)]
    assert worker.exit_code == runner_module.EXIT_OK
    assert not worker.killed
    assert worker.stop_seconds <= WORKER_STOP_LIMIT_SECONDS
    assert stopped_after <= CONTAINER_STOP_LIMIT_SECONDS
    assert time.monotonic() - stop["real"] <= CONTAINER_STOP_LIMIT_SECONDS
    # The interrupted job waits for the next start, and no new job was started during the stop.
    assert [(job.id, job.state) for job in job_rows()] == [(first, "queued"), (second, "queued")]
    assert len(downloader.calls_to("run")) == 1
    assert downloader.terminate_count >= 1
    with worker_lock(data_dir) as acquired:
        assert acquired, "the stopped worker still holds the Worker_Lock"


class InFlightCheck:
    """An Update_Checker run that the stop signal interrupts, as a scheduled check that is still fetching would be."""

    def __init__(self, events):
        self.events = events

    async def run(self, scope=None):
        self.events.append("check started")
        os.kill(os.getpid(), signal.SIGTERM)
        try:
            await asyncio.sleep(3600)
        finally:
            self.events.append("check stopped")


@pytest.fixture
def restored_stop_signals():
    previous = {sig: signal.getsignal(sig) for sig in runner_module.STOP_SIGNALS}
    yield
    for sig, handler in previous.items():
        signal.signal(sig, handler)


def test_the_worker_closes_its_mangadex_client_only_after_an_in_flight_check_has_stopped(
    data_dir, worker_registry, catalog, monkeypatch, restored_stop_signals
):
    events = []
    # Overdue, so the Scheduler starts a check as soon as the worker is up.
    with session_scope() as session:
        session.add(
            ScheduledTask(task_type=scheduler_module.TASK_TYPE, enabled=True, last_run_at=utc_now() - timedelta(days=1))
        )
    real_build = bootstrap.build_context

    def build(config):
        ctx = real_build(config)
        ctx.scheduler = scheduler_module.Scheduler(InFlightCheck(events))
        real_shutdown, real_aclose = ctx.scheduler.shutdown, ctx.mangadex_client.aclose

        def shutdown():
            events.append("scheduler shut down")
            real_shutdown()

        async def aclose():
            events.append("client closed")
            await real_aclose()

        ctx.scheduler.shutdown = shutdown
        ctx.mangadex_client.aclose = aclose
        return ctx

    monkeypatch.setattr(bootstrap, "MangaDexClient", catalog.client_factory())
    monkeypatch.setattr(bootstrap, "build_context", build)

    assert bootstrap.run(load_settings()) == runner_module.EXIT_OK

    assert events == ["check started", "scheduler shut down", "check stopped", "client closed"]
