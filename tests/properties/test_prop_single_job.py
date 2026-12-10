"""Driven through the poll loop, the worker runs at most one Download_Job at a time, in FIFO order, and a restart requeues interrupted jobs."""
import asyncio
import importlib
import sys
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st
from sqlalchemy import delete, select, update

import services.worker.handlers as handlers_package
from models.models import AppSettings, DownloadJob, Manga, Volume, WorkerHeartbeat, WorkerRequest
from services import download_manager
from services.errors import ConversionError
from services.database_utils import session_scope
from services.interfaces import DownloaderResult
from services.worker import registry
from services.worker.poller import Poller, call
from services.worker.runner import POLL_INTERVAL_SECONDS
from tests.fakes import FakeClock, FakeDownloaderRunner, FakeFileRegistrar, FakeScheduler

HANDLER_MODULE = "services.worker.handlers.download_jobs"
BASE_TIME = datetime(2030, 1, 1, 0, 0, 0)
# Later than every seeded created_at, so jobs keep the order the example gives them.
CLOCK_START = datetime(2030, 1, 2, 0, 0, 0)
# A job must start within this long of being queued while no other job runs.
START_LIMIT_SECONDS = 5
SETTLE_LIMIT = 200
# (title, format override, MangaDex_ID): one manga downloads straight to EPUB, the other converts to MOBI afterwards.
MANGA = [
    ("Blue Sky", None, "00000000-0000-4000-8000-000000000001"),
    ("Red Moon", "mobi", "00000000-0000-4000-8000-000000000002"),
]
VOLUME_LABELS = ["1", "2", "3"]

ALL_STATES = [
    download_manager.STATE_QUEUED,
    download_manager.STATE_DOWNLOADING,
    download_manager.STATE_CONVERTING,
    download_manager.STATE_COMPLETED,
    download_manager.STATE_FAILED,
    download_manager.STATE_CANCELLED,
]

# (state, manga index, volume index, created_at offset in seconds); shared offsets exercise the id tie-break.
seeded_jobs = st.lists(
    st.tuples(
        st.sampled_from(ALL_STATES),
        st.integers(min_value=0, max_value=len(MANGA) - 1),
        st.integers(min_value=0, max_value=len(VOLUME_LABELS) - 1),
        st.integers(min_value=0, max_value=4),
    ),
    max_size=6,
)
actions = st.lists(
    st.one_of(
        st.just(("poll",)),
        st.tuples(st.just("finish"), st.booleans()),
        st.tuples(
            st.just("enqueue"),
            st.integers(min_value=0, max_value=len(MANGA) - 1),
            st.integers(min_value=0, max_value=len(VOLUME_LABELS) - 1),
            st.integers(min_value=0, max_value=4),
        ),
    ),
    max_size=14,
)
# Each worker process ends with a clean stop or dies without requeueing its job.
worker_runs = st.lists(st.tuples(actions, st.sampled_from(["stop", "crash"])), min_size=1, max_size=3)


class Gate:
    """Holds the running subprocess until the test lets it finish, with the outcome the test picked."""

    def __init__(self):
        self._event = None
        self.succeed = True

    @property
    def waiting(self):
        return self._event is not None

    async def wait(self):
        event = self._event = asyncio.Event()
        try:
            await event.wait()
        finally:
            if self._event is event:
                self._event = None

    def open(self, succeed):
        # Cleared here, not when the waiter resumes, so a settle loop never mistakes the opened gate for a held one.
        event, self._event = self._event, None
        self.succeed = succeed
        event.set()


class GatedConverter:
    def __init__(self, gate):
        self.gate = gate

    async def convert(self, epub_path, target_format):
        await self.gate.wait()
        if not self.gate.succeed:
            raise ConversionError("Calibre failed")
        return epub_path.with_suffix("." + target_format)

    async def embed_cover(self, file_path, cover_path):
        return None


@pytest.fixture
def start_worker_process(monkeypatch):
    """Return a function that imports the handler module afresh, as a new worker process would."""
    # An empty registry keeps other tracks' hooks out of the poll steps, and teardown restores the real one.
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
    monkeypatch.setitem(sys.modules, HANDLER_MODULE, sys.modules.get(HANDLER_MODULE))
    monkeypatch.setattr(
        handlers_package, "download_jobs", getattr(handlers_package, "download_jobs", None), raising=False
    )

    def start():
        registry.clear()
        sys.modules.pop(HANDLER_MODULE, None)
        importlib.import_module(HANDLER_MODULE)
        handler = registry.get_job_handler()
        assert handler is not None, "importing the handler module registered no job handler"
        return handler

    return start


def _reset(session_factory, library_root, seeds):
    with session_scope(session_factory) as session:
        for model in (DownloadJob, Volume, Manga, WorkerRequest, WorkerHeartbeat, AppSettings):
            session.execute(delete(model))
        session.add(AppSettings(id=1, library_root=library_root, default_format="epub"))
        manga_ids = []
        for title, fmt, mangadex_id in MANGA:
            manga = Manga(mangadex_id=mangadex_id, title=title, format_override=fmt)
            session.add(manga)
            session.flush()
            manga_ids.append(manga.id)
            session.add_all(
                Volume(manga_id=manga.id, volume_label=label, sort_key=float(label), file_state="missing")
                for label in VOLUME_LABELS
            )
    for state, manga_index, volume_index, offset in seeds:
        _insert_job(session_factory, manga_ids[manga_index], VOLUME_LABELS[volume_index], offset, state)
    return manga_ids


def _insert_job(session_factory, manga_id, label, offset, state=download_manager.STATE_QUEUED):
    with session_scope(session_factory) as session:
        job = DownloadJob(
            manga_id=manga_id,
            scope=download_manager.SCOPE_ONE,
            volume_labels=[label],
            state=state,
            cancel_requested=False,
            created_at=BASE_TIME + timedelta(seconds=offset),
            updated_at=BASE_TIME,
        )
        session.add(job)
        session.flush()
        return job.id


def _states(session_factory):
    with session_scope(session_factory) as session:
        return {row.id: row.state for row in session.scalars(select(DownloadJob))}


def _running(session_factory):
    return {
        job_id: state
        for job_id, state in _states(session_factory).items()
        if state in download_manager.RUNNING_STATES
    }


def _fifo_head(session_factory):
    with session_scope(session_factory) as session:
        rows = session.execute(
            select(DownloadJob.created_at, DownloadJob.id).where(
                DownloadJob.state == download_manager.STATE_QUEUED
            )
        ).all()
    return min(rows)[1] if rows else None


class WorkerProcess:
    """One Background_Worker run: its own handler, Download_Manager, fakes and poll loop."""

    def __init__(self, handler, session_factory, clock):
        self.handler = handler
        self.session_factory = session_factory
        self.clock = clock
        self.download_gate = Gate()
        self.convert_gate = Gate()
        # Job ids in the order they reached the Downloader.
        self.downloads_started = []
        self.claims = []
        self.ctx = SimpleNamespace(
            download_manager=download_manager.DownloadManager(session_factory),
            downloader=FakeDownloaderRunner(on_run=self._on_download),
            converter=GatedConverter(self.convert_gate),
            # The same EPUB for every job: only the Red Moon target needs a file, and it converts it.
            file_registrar=FakeFileRegistrar([Path("Red Moon") / "Red Moon Vol. 1.epub"]),
            clock=clock,
            scheduler=FakeScheduler(),
        )
        self.poller = Poller(self.ctx, session_factory)

    def _on_download(self, manga, settings, volume_range):
        self.downloads_started.append(self.ctx.download_manager.current_job_id)
        return self.download_gate.wait()

    def check_single_job(self):
        running = _running(self.session_factory)
        assert len(running) <= 1, f"more than one job is running: {running}"
        return running

    def check_consistent(self):
        running = self.check_single_job()
        if self.handler.is_running():
            job_id = self.handler.current_job_id
            assert running.keys() == {job_id}
            expected = (
                download_manager.STATE_CONVERTING
                if self.convert_gate.waiting
                else download_manager.STATE_DOWNLOADING
            )
            assert running[job_id] == expected
        else:
            assert running == {}, f"a job is marked running while the handler is idle: {running}"

    async def settle(self, done):
        for _ in range(SETTLE_LIMIT):
            if done():
                return
            await asyncio.sleep(0)
            self.check_single_job()
        raise AssertionError("the running job never reached a subprocess or its end")

    def _parked(self):
        return not self.handler.is_running() or self.download_gate.waiting or self.convert_gate.waiting

    async def startup(self):
        leftovers = _running(self.session_factory)
        before = _states(self.session_factory)
        recovered = 0
        for hook in registry.startup_recovery_hooks():
            recovered += await call(hook, self.ctx) or 0
        after = _states(self.session_factory)
        assert recovered == len(leftovers)
        assert _running(self.session_factory) == {}, "a job is still running after startup recovery"
        for job_id, state in before.items():
            expected = download_manager.STATE_QUEUED if job_id in leftovers else state
            assert after[job_id] == expected

    async def poll(self):
        self.clock.advance(POLL_INTERVAL_SECONDS)
        was_running = self.handler.is_running()
        previous_job = self.handler.current_job_id
        head = _fifo_head(self.session_factory)
        await self.poller.step(self.clock.now())
        if was_running:
            assert self.handler.current_job_id == previous_job, "a job started while another was running"
        elif head is None:
            assert not self.handler.is_running()
        else:
            # Idle with a queued job: this very poll must start the oldest one.
            assert self.handler.current_job_id == head, "the started job is not the oldest queued job"
            self.claims.append(head)
        await self.settle(self._parked)
        self.check_consistent()

    async def finish(self, succeed):
        if self.download_gate.waiting:
            self.ctx.downloader.result = (
                DownloaderResult(returncode=0)
                if succeed
                else DownloaderResult(returncode=1, error_output="HTTP 503")
            )
            self.download_gate.open(succeed)
        elif self.convert_gate.waiting:
            self.convert_gate.open(succeed)
        await self.settle(self._parked)
        self.check_consistent()

    async def stop(self):
        running = self.check_single_job()
        for hook in registry.shutdown_hooks():
            await call(hook, self.ctx)
        await self.settle(lambda: not self.handler.is_running())
        assert _running(self.session_factory) == {}
        states = _states(self.session_factory)
        assert all(states[job_id] == download_manager.STATE_QUEUED for job_id in running)


async def _run_process(process, steps, ending, manga_ids):
    await process.startup()
    for step in steps:
        if step[0] == "poll":
            await process.poll()
        elif step[0] == "finish":
            await process.finish(step[1])
        else:
            _, manga_index, volume_index, offset = step
            _insert_job(process.session_factory, manga_ids[manga_index], VOLUME_LABELS[volume_index], offset)
            process.check_consistent()
    assert process.downloads_started == process.claims, "a claimed job did not reach the Downloader in order"
    if ending == "stop":
        await process.stop()
        return {}
    # Read before the loop closes, since closing it still lets the job requeue itself.
    return process.check_single_job()


@settings(deadline=None, suppress_health_check=[HealthCheck.function_scoped_fixture])
@given(seeds=seeded_jobs, runs=worker_runs)
def test_one_job_runs_at_a_time_in_fifo_order_and_restarts_requeue(
    db_session_factory, tmp_dir, start_worker_process, seeds, runs
):
    assert POLL_INTERVAL_SECONDS <= START_LIMIT_SECONDS
    manga_ids = _reset(db_session_factory, str(tmp_dir), seeds)
    clock = FakeClock(CLOCK_START)
    for steps, ending in runs:
        process = WorkerProcess(start_worker_process(), db_session_factory, clock)
        left_running = asyncio.run(_run_process(process, steps, ending, manga_ids))
        assert not process.handler.is_running()
        if left_running:
            # A killed worker never requeues, so put back what it would have left behind.
            with session_scope(db_session_factory) as session:
                for job_id, state in left_running.items():
                    session.execute(update(DownloadJob).where(DownloadJob.id == job_id).values(state=state))
    # The next start must recover whatever the last run left.
    final = WorkerProcess(start_worker_process(), db_session_factory, clock)
    asyncio.run(final.startup())
