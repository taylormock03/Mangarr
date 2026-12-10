"""Cancelling a queued Download_Job is one conditional update; a started job gets the cancel flag and stops soon after."""
import asyncio
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st
from sqlalchemy import delete, select

from models.models import AppSettings, DownloadJob, Manga, Volume
from services import download_manager
from services.database_utils import create_db_engine, create_session_factory, session_scope
from services.errors import ConflictError, NotFoundError
from tests.fakes import FakeDownloaderRunner, FakeFileRegistrar

BASE_TIME = datetime(2030, 1, 1, 0, 0, 0)
CLAIM_TIME = datetime(2030, 1, 1, 12, 0, 0)
MANGADEX_ID = "00000000-0000-4000-8000-000000000001"
STOP_LIMIT_SECONDS = 10.0
# Fine enough that a stop just after a poll is not rounded past the limit.
DRIVE_STEP_SECONDS = 0.25
# Far past the limit, so a job that never stops fails the assertion instead of hanging.
DRIVE_LIMIT_SECONDS = 60.0

ALL_STATES = [
    download_manager.STATE_QUEUED,
    download_manager.STATE_DOWNLOADING,
    download_manager.STATE_CONVERTING,
    download_manager.STATE_COMPLETED,
    download_manager.STATE_FAILED,
    download_manager.STATE_CANCELLED,
]

jobs = st.lists(st.tuples(st.sampled_from(ALL_STATES), st.booleans()), min_size=1, max_size=8)


class SteppedClock:
    """Sleepers wake only when the test moves time past their deadline, so elapsed time is measurable."""

    def __init__(self, start=BASE_TIME):
        self._now = start
        self._sleepers = []

    def now(self):
        return self._now

    async def asleep(self, seconds):
        waiter = asyncio.get_running_loop().create_future()
        self._sleepers.append((self._now + timedelta(seconds=seconds), waiter))
        await waiter

    def advance(self, seconds):
        self._now += timedelta(seconds=seconds)
        due = [entry for entry in self._sleepers if entry[0] <= self._now]
        for entry in due:
            self._sleepers.remove(entry)
            if not entry[1].done():
                entry[1].set_result(None)


class BlockingConverter:
    """Converts nothing until it is cancelled, standing in for a long Calibre run."""

    def __init__(self):
        self.started = []

    async def convert(self, epub_path, target_format):
        self.started.append(epub_path)
        await asyncio.Event().wait()

    async def embed_cover(self, file_path, cover_path):
        return None


def _reset(session_factory, library_root="", default_format="epub", volume_count=0):
    with session_scope(session_factory) as session:
        session.execute(delete(DownloadJob))
        session.execute(delete(Volume))
        session.execute(delete(Manga))
        session.execute(delete(AppSettings))
        session.add(AppSettings(id=1, library_root=library_root, default_format=default_format))
        manga = Manga(mangadex_id=MANGADEX_ID, title="Blue Sky")
        session.add(manga)
        session.flush()
        session.add_all(
            Volume(manga_id=manga.id, volume_label=str(n), sort_key=float(n), file_state="missing")
            for n in range(1, volume_count + 1)
        )
        return manga.id


def _add_jobs(session_factory, manga_id, specs):
    with session_scope(session_factory) as session:
        rows = [
            DownloadJob(
                manga_id=manga_id,
                scope=download_manager.SCOPE_ONE,
                volume_labels=[str(index + 1)],
                state=state,
                cancel_requested=flag,
                created_at=BASE_TIME + timedelta(seconds=index),
                updated_at=BASE_TIME,
            )
            for index, (state, flag) in enumerate(specs)
        ]
        session.add_all(rows)
        session.flush()
        return [row.id for row in rows]


def _rows(session_factory):
    with session_scope(session_factory) as session:
        return {
            row.id: (row.state, row.cancel_requested, row.updated_at)
            for row in session.scalars(select(DownloadJob))
        }


@settings(deadline=None, suppress_health_check=[HealthCheck.function_scoped_fixture])
@given(specs=jobs, target=st.integers(min_value=0, max_value=8))
def test_cancel_changes_only_a_queued_row_and_flags_a_started_one(db_session_factory, specs, target):
    manga_id = _reset(db_session_factory)
    ids = _add_jobs(db_session_factory, manga_id, specs)
    before = _rows(db_session_factory)
    manager = download_manager.DownloadManager(db_session_factory)

    # An index past the seeded rows stands for a job id that does not exist.
    job_id = ids[target] if target < len(ids) else max(ids) + 1
    state, flag = specs[target] if target < len(ids) else (None, None)
    if state is None:
        with pytest.raises(NotFoundError):
            asyncio.run(manager.cancel(job_id))
    elif state in (download_manager.STATE_COMPLETED, download_manager.STATE_FAILED):
        with pytest.raises(ConflictError):
            asyncio.run(manager.cancel(job_id))
    else:
        outcome = asyncio.run(manager.cancel(job_id))
        expected = "cancel_requested" if state in download_manager.RUNNING_STATES else "cancelled"
        assert outcome == expected

    after = _rows(db_session_factory)
    assert after.keys() == before.keys()
    for row_id, row in before.items():
        if row_id != job_id:
            assert after[row_id] == row, "a cancel touched another job"
    if state == download_manager.STATE_QUEUED:
        assert after[job_id][:2] == (download_manager.STATE_CANCELLED, flag)
    elif state in download_manager.RUNNING_STATES:
        # The started job keeps running until the worker sees the flag.
        assert after[job_id][:2] == (state, True)
    elif state is not None:
        assert after[job_id] == before[job_id]


@pytest.fixture
def racer_factories(db_session_factory, db_path):
    # Separate engines, so the cancel and the claim race over their own connections as two processes would.
    engines = [create_db_engine(db_path) for _ in range(2)]
    yield [create_session_factory(engine) for engine in engines]
    for engine in engines:
        engine.dispose()


@settings(deadline=None, suppress_health_check=[HealthCheck.function_scoped_fixture])
@given(queued_count=st.integers(min_value=1, max_value=4), data=st.data())
def test_cancel_racing_a_claim_either_cancels_or_flags(db_session_factory, racer_factories, queued_count, data):
    target = data.draw(st.integers(min_value=0, max_value=queued_count - 1))
    manga_id = _reset(db_session_factory)
    ids = _add_jobs(db_session_factory, manga_id, [(download_manager.STATE_QUEUED, False)] * queued_count)
    job_id = ids[target]
    claim_factory, cancel_factory = racer_factories
    barrier = threading.Barrier(2)

    def claim():
        manager = download_manager.DownloadManager(claim_factory)
        barrier.wait(timeout=30)
        job = manager.claim_next_job(CLAIM_TIME)
        return None if job is None else job.id

    def cancel():
        manager = download_manager.DownloadManager(cancel_factory)
        barrier.wait(timeout=30)
        return asyncio.run(manager.cancel(job_id))

    with ThreadPoolExecutor(max_workers=2) as pool:
        claimed_future, cancel_future = pool.submit(claim), pool.submit(cancel)
        claimed_id, outcome = claimed_future.result(timeout=60), cancel_future.result(timeout=60)

    stored = _rows(db_session_factory)[job_id]
    if claimed_id == job_id:
        assert outcome == "cancel_requested"
        assert stored[:2] == (download_manager.STATE_DOWNLOADING, True)
    else:
        assert outcome == "cancelled"
        assert stored[:2] == (download_manager.STATE_CANCELLED, False)
        # A cancelled job must never be the one a claimer took.
        assert claimed_id is None or _rows(db_session_factory)[claimed_id][0] == download_manager.STATE_DOWNLOADING


async def _settle():
    for _ in range(50):
        await asyncio.sleep(0)


async def _settle_until(predicate):
    for _ in range(20):
        if predicate():
            return
        await _settle()
    raise AssertionError("the job never reached the phase the example cancels in")


async def _cancel_and_measure(job_id, phase, lead_steps, ctx, manager):
    run = None
    if phase != "claimed":
        run = asyncio.ensure_future(manager.run_job(manager.claim_next_job(CLAIM_TIME), ctx))
        if phase == "downloading":
            await _settle_until(lambda: ctx.downloader.calls_to("run"))
        else:
            await _settle_until(lambda: ctx.converter.started)
    else:
        claimed = manager.claim_next_job(CLAIM_TIME)
    # Varies where the flag lands between two polls of the running job.
    for step in lead_steps:
        ctx.clock.advance(step)
        await _settle()
    assert run is None or not run.done(), "the job ended before it was cancelled"

    assert await manager.cancel(job_id) == "cancel_requested"
    flagged_at = ctx.clock.now()
    if run is None:
        run = asyncio.ensure_future(manager.run_job(claimed, ctx))
    await _settle()
    while not run.done() and (ctx.clock.now() - flagged_at).total_seconds() < DRIVE_LIMIT_SECONDS:
        ctx.clock.advance(DRIVE_STEP_SECONDS)
        await _settle()
    if not run.done():
        run.cancel()
        await asyncio.wait({run})
        return None, (ctx.clock.now() - flagged_at).total_seconds()
    return run.result(), (ctx.clock.now() - flagged_at).total_seconds()


@settings(deadline=None, suppress_health_check=[HealthCheck.function_scoped_fixture])
@given(
    phase=st.sampled_from(["claimed", "downloading", "converting"]),
    lead_steps=st.lists(st.floats(min_value=0.05, max_value=3.0), max_size=6),
    volume_count=st.integers(min_value=1, max_value=3),
)
def test_flagged_running_job_stops_and_is_cancelled_within_ten_seconds(
    db_session_factory, tmp_dir, phase, lead_steps, volume_count
):
    default_format = "mobi" if phase == "converting" else "epub"
    manga_id = _reset(db_session_factory, str(tmp_dir), default_format, volume_count)
    labels = [str(n) for n in range(1, volume_count + 1)]
    with session_scope(db_session_factory) as session:
        job = DownloadJob(
            manga_id=manga_id,
            scope=download_manager.SCOPE_ALL,
            volume_labels=labels,
            state=download_manager.STATE_QUEUED,
            cancel_requested=False,
            created_at=BASE_TIME,
            updated_at=BASE_TIME,
        )
        session.add(job)
        session.flush()
        job_id = job.id
    ctx = SimpleNamespace(
        downloader=FakeDownloaderRunner(block=phase == "downloading"),
        converter=BlockingConverter(),
        file_registrar=FakeFileRegistrar([Path(f"Blue Sky Vol. {label}.epub") for label in labels]),
        clock=SteppedClock(),
    )
    manager = download_manager.DownloadManager(db_session_factory)

    outcome, elapsed = asyncio.run(_cancel_and_measure(job_id, phase, lead_steps, ctx, manager))

    assert outcome == download_manager.STATE_CANCELLED
    assert elapsed <= STOP_LIMIT_SECONDS
    with session_scope(db_session_factory) as session:
        assert session.scalar(select(DownloadJob.state).where(DownloadJob.id == job_id)) == outcome
    if phase == "downloading":
        assert ctx.downloader.terminate_count == 1
        # Volumes finished before the cancel are still linked.
        assert len(ctx.file_registrar.calls_to("register_files")) == 1
    if phase == "claimed":
        assert not ctx.downloader.calls_to("run")
