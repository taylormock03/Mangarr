"""Background_Worker poll iteration and runner lifecycle."""
import asyncio
import logging
import os
import signal
import subprocess
import sys
import textwrap
import threading
import time
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest

from config.settings import Settings
from models.models import AppSettings, WorkerHeartbeat, WorkerRequest
from services import worker_requests
from services.errors import DatabaseBusyError
from services.interfaces import WorkerContext
from services.worker import registry
from services.worker import runner as runner_mod
from services.worker.handlers.download_jobs import DownloadJobHandler
from services.worker.lock import worker_lock
from services.worker.poller import ACTIVITY_UPDATE_CHECK, Poller
from services.worker.runner import EXIT_LOCK_HELD, EXIT_OK, WorkerRunner
from tests.fakes import (
    FakeConverterRunner,
    FakeDownloaderRunner,
    FakeFileRegistrar,
    FakeMangaDexClient,
    FakeScheduler,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
STOP_DEADLINE_SECONDS = 5


@pytest.fixture(autouse=True)
def isolated_registry(monkeypatch):
    # Fresh containers instead of registry.clear(), so import-time registrations other tests rely on survive.
    for name, empty in (
        ("_request_handlers", {}),
        ("_before_next_job", []),
        ("_poll_hooks", []),
        ("_startup_recovery", []),
        ("_shutdown_hooks", []),
        ("_settings_listeners", []),
    ):
        monkeypatch.setattr(registry, name, empty)
    monkeypatch.setattr(registry, "_job_handler", None)


@pytest.fixture(autouse=True)
def priority_calls(monkeypatch):
    # A real nice value cannot be lowered again, so the test process must never be reniced.
    calls = []
    monkeypatch.setattr(runner_mod, "apply_priority", lambda **kwargs: calls.append(kwargs))
    return calls


@pytest.fixture
def guarded_stop_signals():
    # A stop signal that reaches the process outside the runner would otherwise end the test session.
    previous = {sig: signal.getsignal(sig) for sig in runner_mod.STOP_SIGNALS}
    stray = []

    def guard(sig, frame):
        stray.append(sig)

    def install():
        for sig in previous:
            signal.signal(sig, guard)

    install()
    yield SimpleNamespace(stray=stray, reinstall=install)
    for sig, handler in previous.items():
        signal.signal(sig, handler)


class RunAwareScheduler(FakeScheduler):
    """Adds the ``is_running`` flag the poller reads for the activity label."""

    def __init__(self):
        super().__init__()
        self.is_running = False


class FakeJobHandler:
    """A Download_Job handler whose job runs as a background task until the test releases it."""

    def __init__(self, events, jobs=0, title="Blue Sky"):
        self.events = events
        self.jobs = jobs
        self.title = title
        self.phase = "Downloading"
        self.release = None
        self._task = None

    def is_running(self):
        return self._task is not None and not self._task.done()

    def check_cancel(self, ctx, now):
        self.events.append(("check_cancel", now))
        return False

    def start_next(self, ctx, now):
        self.events.append(("start_next", now))
        if self.jobs <= 0:
            return None
        self.jobs -= 1
        self.release = asyncio.Event()
        self._task = asyncio.get_running_loop().create_task(self.release.wait())
        return 1

    def current_activity(self):
        return f"{self.phase} {self.title}" if self.is_running() else None


class FakeDownloadManager:
    """Worker side of the Download_Manager, holding job states in memory."""

    def __init__(self):
        self.states = {1: "queued"}
        self.recover_calls = 0

    def claim_next_job(self, now):
        for job_id, state in self.states.items():
            if state == "queued":
                self.states[job_id] = "downloading"
                return SimpleNamespace(id=job_id)
        return None

    async def run_job(self, job, ctx):
        result = await ctx.downloader.run(None, None)
        self.states[job.id] = "queued" if result.terminated else "completed"
        return self.states[job.id]

    def check_cancel(self):
        return False

    def recover_on_startup(self):
        self.recover_calls += 1
        running = [job_id for job_id, state in self.states.items() if state in ("downloading", "converting")]
        for job_id in running:
            self.states[job_id] = "queued"
        return len(running)


def _ctx(data_dir, clock=None, scheduler=None, download_manager=None, downloader=None):
    return WorkerContext(
        config=Settings(data_dir=data_dir, port=8000, web_workers=2, worker_nice=10, worker_io_class="best-effort"),
        mangadex_client=FakeMangaDexClient(),
        download_manager=download_manager,
        downloader=downloader or FakeDownloaderRunner(),
        converter=FakeConverterRunner(),
        file_registrar=FakeFileRegistrar(),
        update_checker=None,
        scheduler=scheduler or RunAwareScheduler(),
        clock=clock,
    )


def _seed_settings(factory, check_interval=12):
    with factory() as session:
        session.add(AppSettings(id=1, check_interval=check_interval))
        session.commit()


def _heartbeat(factory):
    with factory() as session:
        row = session.get(WorkerHeartbeat, 1)
        if row is not None:
            session.expunge(row)
        return row


def _request(factory, request_id):
    with factory() as session:
        row = session.get(WorkerRequest, request_id)
        if row is not None:
            session.expunge(row)
        return row


def _add_request(factory, state, finished_at, kind=worker_requests.KIND_RENAME):
    with factory() as session:
        row = WorkerRequest(kind=kind, scope="1", state=state, created_at=finished_at, updated_at=finished_at)
        session.add(row)
        session.commit()
        return row.id


def _record_touches(heartbeat, factory):
    """Wrap ``heartbeat.touch`` to keep the stored row after every write."""
    stored = []
    real_touch = heartbeat.touch

    def touch(now, activity=None):
        written = real_touch(now, activity)
        if written:
            row = _heartbeat(factory)
            stored.append((row.last_seen_at, row.current_activity))
        return written

    heartbeat.touch = touch
    return stored


async def _wait_for_heartbeat(factory, expected, timeout=2.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        row = _heartbeat(factory)
        if row is not None and row.last_seen_at == expected:
            return True
        await asyncio.sleep(0.01)
    return False


# --- One poll iteration -------------------------------------------------------


async def test_one_poll_iteration_runs_every_part_at_the_fake_clock_time(db_session_factory, fake_clock, tmp_dir):
    events = []
    ctx = _ctx(tmp_dir, fake_clock)
    registry.set_job_handler(FakeJobHandler(events))
    registry.register_poll_hook(lambda c, now: events.append(("poll", now, c is ctx)))
    registry.register_before_next_job(lambda c: events.append(("before_next_job", c is ctx)))

    def rename(req, c):
        events.append(("request", req.id))
        worker_requests.finish(
            req, worker_requests.STATE_COMPLETED, "Renamed", now=c.clock.now(), session_factory=db_session_factory
        )

    registry.register_request_handler(worker_requests.KIND_RENAME, rename)
    req = worker_requests.create(worker_requests.KIND_RENAME, 1, session_factory=db_session_factory)
    now = fake_clock.now()
    poller = Poller(ctx, db_session_factory)

    await poller.step(now)

    assert events == [
        ("poll", now, True),
        ("check_cancel", now),
        ("before_next_job", True),
        ("start_next", now),
        ("request", req.id),
    ]
    beat = _heartbeat(db_session_factory)
    assert (beat.last_seen_at, beat.worker_pid, beat.current_activity) == (now, os.getpid(), "idle")
    stored = _request(db_session_factory, req.id)
    assert (stored.state, stored.result_message, stored.updated_at) == ("completed", "Renamed", now)
    assert poller.last_cleanup == now
    # The step itself never sleeps; the runner owns the Poll_Interval.
    assert fake_clock.sleeps == []


async def test_one_poll_iteration_processes_only_the_oldest_request(db_session_factory, fake_clock, tmp_dir):
    seen = []
    registry.register_request_handler(
        worker_requests.KIND_RENAME,
        lambda req, c: seen.append(req.id),
    )
    first = worker_requests.create(worker_requests.KIND_RENAME, 1, session_factory=db_session_factory)
    second = worker_requests.create(worker_requests.KIND_RENAME, 2, session_factory=db_session_factory)

    await Poller(_ctx(tmp_dir, fake_clock), db_session_factory).step(fake_clock.now())

    assert seen == [first.id]
    assert _request(db_session_factory, second.id).state == "pending"


def test_runner_polls_on_the_fake_clock_without_real_waiting(db_session_factory, fake_clock, tmp_dir, priority_calls):
    _seed_settings(db_session_factory, check_interval=12)
    scheduler = RunAwareScheduler()
    runner = WorkerRunner(_ctx(tmp_dir, fake_clock, scheduler), session_factory=db_session_factory)
    steps = []

    def poll(c, now):
        steps.append(now)
        if len(steps) == 4:
            runner.request_stop()

    registry.register_poll_hook(poll)
    start = fake_clock.now()
    began = time.monotonic()

    assert runner.run() == EXIT_OK

    # Four 3-second polls would take 9 real seconds if the runner slept for real.
    assert time.monotonic() - began < 3
    assert steps == [start + timedelta(seconds=3 * i) for i in range(4)]
    assert fake_clock.sleeps == [3, 3, 3]
    assert priority_calls == [{"nice": 10, "io_class": "best-effort"}]
    assert scheduler.calls_to("start") == [{"interval_hours": 12}]
    assert scheduler.calls_to("shutdown") == [{}]


# --- Before-next-job hooks ----------------------------------------------------


async def test_before_next_job_hooks_run_in_registration_order_before_start_next(
    db_session_factory, fake_clock, tmp_dir
):
    events = []
    registry.set_job_handler(FakeJobHandler(events))
    registry.register_poll_hook(lambda c, now: events.append("poll"))

    async def second(c):
        await asyncio.sleep(0)
        events.append("second")

    registry.register_before_next_job(lambda c: events.append("first"))
    registry.register_before_next_job(second)
    registry.register_before_next_job(lambda c: events.append("third"))

    await Poller(_ctx(tmp_dir, fake_clock), db_session_factory).step(fake_clock.now())

    names = [event if isinstance(event, str) else event[0] for event in events]
    assert names == ["poll", "check_cancel", "first", "second", "third", "start_next"]


async def test_before_next_job_hooks_wait_while_a_job_runs(db_session_factory, fake_clock, tmp_dir):
    events = []
    job = FakeJobHandler(events, jobs=1)
    registry.set_job_handler(job)
    registry.register_before_next_job(lambda c: events.append("before_next_job"))
    poller = Poller(_ctx(tmp_dir, fake_clock), db_session_factory)

    await poller.step(fake_clock.now())
    assert job.is_running()
    events.clear()

    fake_clock.advance(3)
    await poller.step(fake_clock.now())
    assert [event[0] for event in events] == ["check_cancel"]

    job.release.set()
    await asyncio.sleep(0)
    events.clear()
    fake_clock.advance(3)
    await poller.step(fake_clock.now())
    names = [event if isinstance(event, str) else event[0] for event in events]
    assert names == ["check_cancel", "before_next_job", "start_next"]


async def test_failing_before_next_job_hook_does_not_hold_back_the_next_job(
    db_session_factory, fake_clock, tmp_dir, caplog
):
    events = []
    registry.set_job_handler(FakeJobHandler(events))

    def broken(c):
        raise RuntimeError("hook failed")

    registry.register_before_next_job(lambda c: events.append("first"))
    registry.register_before_next_job(broken)
    registry.register_before_next_job(lambda c: events.append("third"))

    with caplog.at_level(logging.ERROR, logger="services.worker.poller"):
        await Poller(_ctx(tmp_dir, fake_clock), db_session_factory).step(fake_clock.now())

    names = [event if isinstance(event, str) else event[0] for event in events]
    assert names == ["check_cancel", "first", "third", "start_next"]
    assert any("Before-next-job hook" in record.getMessage() for record in caplog.records)


# --- Heartbeat during long work -----------------------------------------------


def test_heartbeat_keeps_its_cadence_and_activity_through_a_long_job(db_session_factory, fake_clock, tmp_dir):
    _seed_settings(db_session_factory)
    events = []
    job = FakeJobHandler(events, jobs=1)
    registry.set_job_handler(job)
    runner = WorkerRunner(_ctx(tmp_dir, fake_clock), session_factory=db_session_factory)
    stored = _record_touches(runner.poller.heartbeat, db_session_factory)
    steps = []

    def poll(c, now):
        steps.append(now)
        index = len(steps) - 1
        if index == 5:
            job.phase = "Converting"
        elif index == 8:
            job.release.set()
        elif index == 10:
            runner.request_stop()

    registry.register_poll_hook(poll)
    start = fake_clock.now()

    assert runner.run() == EXIT_OK

    # On 3-second polls the poll at 9 seconds is the last one before the beat would turn 10 seconds old.
    assert stored == [
        (start, "idle"),
        (start + timedelta(seconds=9), "Downloading Blue Sky"),
        (start + timedelta(seconds=18), "Converting Blue Sky"),
        (start + timedelta(seconds=27), "idle"),
    ]
    assert all(later - earlier <= timedelta(seconds=10) for (earlier, _), (later, _) in zip(stored, stored[1:]))


async def test_heartbeat_reports_a_long_update_check_run(db_session_factory, fake_clock, tmp_dir):
    scheduler = RunAwareScheduler()
    poller = Poller(_ctx(tmp_dir, fake_clock, scheduler), db_session_factory)
    stored = _record_touches(poller.heartbeat, db_session_factory)
    start = fake_clock.now()

    scheduler.is_running = True
    for _ in range(8):
        await poller.step(fake_clock.now())
        fake_clock.advance(3)
    scheduler.is_running = False
    for _ in range(4):
        await poller.step(fake_clock.now())
        fake_clock.advance(3)

    assert stored == [
        (start, ACTIVITY_UPDATE_CHECK),
        (start + timedelta(seconds=9), ACTIVITY_UPDATE_CHECK),
        (start + timedelta(seconds=18), ACTIVITY_UPDATE_CHECK),
        (start + timedelta(seconds=27), "idle"),
    ]


def test_heartbeat_stays_fresh_while_a_request_handler_holds_up_the_poll(
    db_session_factory, fake_clock, tmp_dir, monkeypatch
):
    # A shorter keepalive keeps the test fast; the fake clock decides when a beat is due.
    monkeypatch.setattr(runner_mod, "HEARTBEAT_KEEPALIVE_SECONDS", 0.02)
    _seed_settings(db_session_factory)
    runner = WorkerRunner(_ctx(tmp_dir, fake_clock), session_factory=db_session_factory)
    seen = []

    async def long_rename(req, c):
        for _ in range(3):
            fake_clock.advance(10)
            seen.append(await _wait_for_heartbeat(db_session_factory, fake_clock.now()))
        worker_requests.finish(
            req, worker_requests.STATE_COMPLETED, "Renamed", now=fake_clock.now(), session_factory=db_session_factory
        )

    polls = []

    def poll(c, now):
        polls.append(now)
        if len(polls) == 2:
            runner.request_stop()

    registry.register_request_handler(worker_requests.KIND_RENAME, long_rename)
    registry.register_poll_hook(poll)
    req = worker_requests.create(worker_requests.KIND_RENAME, 1, session_factory=db_session_factory)

    assert runner.run() == EXIT_OK

    assert seen == [True, True, True]
    assert _request(db_session_factory, req.id).state == "completed"


def test_heartbeat_is_written_when_a_long_poll_ends_shortly_before_the_beat_turns_ten_seconds_old(
    db_session_factory, fake_clock, tmp_dir, monkeypatch
):
    # A shorter keepalive keeps the test fast; the fake clock decides when a beat is due.
    monkeypatch.setattr(runner_mod, "HEARTBEAT_KEEPALIVE_SECONDS", 0.02)
    _seed_settings(db_session_factory)
    runner = WorkerRunner(_ctx(tmp_dir, fake_clock), session_factory=db_session_factory)
    stored = _record_touches(runner.poller.heartbeat, db_session_factory)
    checks = []
    real_check = runner.poller.touch_heartbeat

    def check(now, next_check_in=timedelta(0)):
        checks.append(now)
        return real_check(now, next_check_in)

    runner.poller.touch_heartbeat = check

    async def slow_rename(req, c):
        # Picked up by the poll at 6 seconds; keepalive checks run at 7, 8 and 9, and the request ends at 9.5.
        for _ in range(3):
            fake_clock.advance(1)
            seen = len(checks)
            deadline = time.monotonic() + 2
            while len(checks) == seen and time.monotonic() < deadline:
                await asyncio.sleep(0.005)
        fake_clock.advance(0.5)
        worker_requests.finish(
            req, worker_requests.STATE_COMPLETED, "Renamed", now=fake_clock.now(), session_factory=db_session_factory
        )

    polls = []

    def poll(c, now):
        polls.append(now)
        if len(polls) == 3:
            worker_requests.create(worker_requests.KIND_RENAME, 1, session_factory=db_session_factory)
        elif len(polls) == 4:
            runner.request_stop()

    registry.register_request_handler(worker_requests.KIND_RENAME, slow_rename)
    registry.register_poll_hook(poll)
    start = fake_clock.now()

    assert runner.run() == EXIT_OK

    assert polls[-1] == start + timedelta(seconds=12.5)
    written = [at for at, _ in stored]
    assert written == [start, start + timedelta(seconds=9.5)]
    assert all(later - earlier <= timedelta(seconds=10) for earlier, later in zip(written, written[1:] + polls[-1:]))


# --- Daily cleanup ------------------------------------------------------------


async def test_cleanup_deletes_finished_requests_older_than_seven_days(db_session_factory, fake_clock, tmp_dir):
    now = fake_clock.now()
    old_completed = _add_request(db_session_factory, "completed", now - timedelta(days=8))
    old_failed = _add_request(db_session_factory, "failed", now - timedelta(days=7, seconds=1))
    recent = _add_request(db_session_factory, "completed", now - timedelta(days=6))
    old_running = _add_request(db_session_factory, "running", now - timedelta(days=30))

    await Poller(_ctx(tmp_dir, fake_clock), db_session_factory).step(now)

    assert _request(db_session_factory, old_completed) is None
    assert _request(db_session_factory, old_failed) is None
    assert _request(db_session_factory, recent) is not None
    assert _request(db_session_factory, old_running).state == "running"


async def test_cleanup_runs_once_per_day(db_session_factory, fake_clock, tmp_dir, monkeypatch):
    calls = []
    real_cleanup = worker_requests.cleanup_older_than

    def spy(days, **kwargs):
        calls.append(kwargs["now"])
        return real_cleanup(days, **kwargs)

    monkeypatch.setattr(worker_requests, "cleanup_older_than", spy)
    start = fake_clock.now()
    # Old enough to go once a day has passed, but not on the first poll.
    ageing = _add_request(db_session_factory, "completed", start - timedelta(days=6, hours=12))
    poller = Poller(_ctx(tmp_dir, fake_clock), db_session_factory)

    await poller.step(fake_clock.now())
    fake_clock.advance(timedelta(hours=23, minutes=59, seconds=57))
    await poller.step(fake_clock.now())
    assert calls == [start]
    assert _request(db_session_factory, ageing) is not None

    fake_clock.advance(3)
    await poller.step(fake_clock.now())
    assert calls == [start, start + timedelta(days=1)]
    assert _request(db_session_factory, ageing) is None

    fake_clock.advance(timedelta(hours=12))
    await poller.step(fake_clock.now())
    fake_clock.advance(timedelta(hours=12))
    await poller.step(fake_clock.now())
    assert calls == [start, start + timedelta(days=1), start + timedelta(days=2)]


async def test_cleanup_retries_on_the_next_poll_when_the_database_is_busy(
    db_session_factory, fake_clock, tmp_dir, monkeypatch
):
    real_cleanup = worker_requests.cleanup_older_than
    attempts = []

    def busy_once(days, **kwargs):
        attempts.append(kwargs["now"])
        if len(attempts) == 1:
            raise DatabaseBusyError()
        return real_cleanup(days, **kwargs)

    monkeypatch.setattr(worker_requests, "cleanup_older_than", busy_once)
    old = _add_request(db_session_factory, "completed", fake_clock.now() - timedelta(days=8))
    poller = Poller(_ctx(tmp_dir, fake_clock), db_session_factory)

    await poller.step(fake_clock.now())
    assert _request(db_session_factory, old) is not None

    fake_clock.advance(3)
    await poller.step(fake_clock.now())
    assert len(attempts) == 2
    assert _request(db_session_factory, old) is None


# --- Worker_Lock held ---------------------------------------------------------


def test_runner_exits_non_zero_without_doing_work_when_the_lock_is_held(
    db_session_factory, fake_clock, tmp_dir, priority_calls, caplog
):
    _seed_settings(db_session_factory)
    stuck = _add_request(db_session_factory, "running", fake_clock.now())
    startup_calls = []
    registry.register_startup_recovery(lambda c: startup_calls.append(c))
    scheduler = RunAwareScheduler()
    runner = WorkerRunner(_ctx(tmp_dir, fake_clock, scheduler), session_factory=db_session_factory)

    with worker_lock(tmp_dir) as acquired:
        assert acquired
        with caplog.at_level(logging.ERROR, logger="services.worker.runner"):
            code = runner.run()

    assert code == EXIT_LOCK_HELD
    assert code != 0
    assert any("Another Background_Worker" in record.getMessage() for record in caplog.records)
    assert priority_calls == []
    assert startup_calls == []
    assert scheduler.calls == []
    assert _request(db_session_factory, stuck).state == "running"
    assert _heartbeat(db_session_factory) is None


def test_second_worker_process_exits_non_zero_while_the_lock_is_held(tmp_dir):
    # A real second process, so the flock conflict is the one the Supervisor would see.
    script = textwrap.dedent(
        """
        import sys
        from types import SimpleNamespace
        from services.worker import runner

        runner.apply_priority = lambda **kwargs: sys.exit(99)
        config = SimpleNamespace(data_dir=sys.argv[1], worker_nice=10, worker_io_class="best-effort")
        sys.exit(runner.run(SimpleNamespace(config=config, clock=None, scheduler=None)))
        """
    )
    env = dict(os.environ, PYTHONPATH=str(REPO_ROOT))

    with worker_lock(tmp_dir) as acquired:
        assert acquired
        result = subprocess.run(
            [sys.executable, "-c", script, str(tmp_dir)],
            cwd=REPO_ROOT,
            env=env,
            capture_output=True,
            text=True,
            timeout=60,
        )

    assert result.returncode == EXIT_LOCK_HELD
    assert "Another Background_Worker holds the Worker_Lock" in result.stderr


# --- Stop signal ----------------------------------------------------------------


def _signal_when(started, sig):
    """Send ``sig`` to this process once ``started`` is set; returns the thread and the send time holder."""
    sent = {}

    def fire():
        # Sent even if the work never starts, so a broken setup fails instead of hanging.
        started.wait(10)
        sent["at"] = time.monotonic()
        os.kill(os.getpid(), sig)

    thread = threading.Thread(target=fire, daemon=True)
    thread.start()
    return thread, sent


@pytest.mark.parametrize("sig", [signal.SIGTERM, signal.SIGINT], ids=["sigterm", "sigint"])
def test_stop_signal_stops_the_running_job_and_exits_within_five_seconds(
    db_session_factory, tmp_dir, guarded_stop_signals, sig
):
    _seed_settings(db_session_factory)
    started = threading.Event()
    downloader = FakeDownloaderRunner(block=True, on_run=lambda *args: started.set())
    manager = FakeDownloadManager()
    scheduler = RunAwareScheduler()
    handler = DownloadJobHandler(db_session_factory)
    registry.set_job_handler(handler)
    registry.register_startup_recovery(handler.recover)
    registry.register_shutdown_hook(handler.stop)

    async def long_rename(req, c):
        await asyncio.sleep(3600)

    registry.register_request_handler(worker_requests.KIND_RENAME, long_rename)
    req = worker_requests.create(worker_requests.KIND_RENAME, 1, session_factory=db_session_factory)
    runner = WorkerRunner(
        _ctx(tmp_dir, None, scheduler, download_manager=manager, downloader=downloader),
        session_factory=db_session_factory,
    )
    thread, sent = _signal_when(started, sig)

    code = runner.run()
    returned_at = time.monotonic()
    guarded_stop_signals.reinstall()
    thread.join(1)

    assert code == EXIT_OK
    assert started.is_set()
    assert returned_at - sent["at"] < STOP_DEADLINE_SECONDS
    assert guarded_stop_signals.stray == []
    assert downloader.terminate_count == 1
    assert manager.states == {1: "queued"}
    assert scheduler.calls_to("shutdown") == [{}]
    # Left running on purpose: startup recovery returns it to pending on the next start.
    assert _request(db_session_factory, req.id).state == "running"
    with worker_lock(tmp_dir) as acquired:
        assert acquired


def test_stop_signal_exits_within_five_seconds_despite_work_that_will_not_stop(
    db_session_factory, tmp_dir, guarded_stop_signals
):
    _seed_settings(db_session_factory)
    started = threading.Event()

    async def stubborn():
        while True:
            try:
                await asyncio.sleep(3600)
            except asyncio.CancelledError:
                continue

    abandoned = []

    def spawn_stubborn(c, now):
        if not started.is_set():
            abandoned.append(asyncio.get_running_loop().create_task(stubborn()))
            started.set()

    async def hanging_shutdown(c):
        await asyncio.sleep(3600)

    async def long_rename(req, c):
        await asyncio.sleep(3600)

    registry.register_poll_hook(spawn_stubborn)
    registry.register_shutdown_hook(hanging_shutdown)
    registry.register_request_handler(worker_requests.KIND_RENAME, long_rename)
    worker_requests.create(worker_requests.KIND_RENAME, 1, session_factory=db_session_factory)
    runner = WorkerRunner(_ctx(tmp_dir), session_factory=db_session_factory)
    thread, sent = _signal_when(started, signal.SIGTERM)

    code = runner.run()
    returned_at = time.monotonic()
    guarded_stop_signals.reinstall()
    thread.join(1)

    # Abandoning the task is the expected outcome, so its pending-task warning at collection is noise.
    for task in abandoned:
        task._log_destroy_pending = False

    assert code == EXIT_OK
    assert returned_at - sent["at"] < STOP_DEADLINE_SECONDS
    assert guarded_stop_signals.stray == []
    with worker_lock(tmp_dir) as acquired:
        assert acquired
