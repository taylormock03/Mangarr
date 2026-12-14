"""Unit tests for the Update_Checker Scheduler wrapper."""
from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timedelta, timezone

import pytest

from models.models import ScheduledTask, TaskRun
from services import scheduled_tasks
from services.errors import ConflictError
from services.scheduler import (
    CHECK_ALREADY_RUNNING_MESSAGE,
    CHECK_FINISHED_MESSAGE,
    JOB_ID,
    TASK_TYPE,
    CheckAlreadyRunningError,
    Scheduler,
)
from services.update_checker import RunSummary

T0 = datetime(2024, 1, 1, 0, 0, 0)
RUN_TIME = timedelta(minutes=5)
# Slack for the real-time conversion of fake-clock delays handed to APScheduler.
REAL_TIME_SLACK = timedelta(seconds=5)


class CheckerAborted(RuntimeError):
    pass


class GatedChecker:
    """Update_Checker stand-in whose runs block until the test releases them."""

    def __init__(self, clock, run_time: timedelta = RUN_TIME) -> None:
        self.clock = clock
        self.run_time = run_time
        self.scopes: list = []
        self.failures: list = []
        self.started = asyncio.Event()
        self.release = asyncio.Event()
        self.release.set()
        # What run() returns; None stands for a checker that reports no summary.
        self.summary = None

    def hold(self) -> None:
        self.release.clear()
        self.started.clear()

    def fail_next(self, message: str = "MangaDex unavailable") -> None:
        self.failures.append(message)

    async def run(self, scope=None) -> None:
        self.scopes.append(scope)
        self.started.set()
        await self.release.wait()
        self.clock.advance(self.run_time)
        if self.failures:
            raise CheckerAborted(self.failures.pop(0))
        return self.summary


@pytest.fixture
def checker(fake_clock):
    return GatedChecker(fake_clock)


@pytest.fixture
async def scheduler(checker, db_session_factory, fake_clock):
    instance = Scheduler(checker, db_session_factory, fake_clock)
    yield instance
    instance.shutdown()


@pytest.fixture
def read_task(db_session_factory):
    def read() -> ScheduledTask | None:
        session = db_session_factory()
        try:
            task = session.query(ScheduledTask).filter(ScheduledTask.task_type == TASK_TYPE).one_or_none()
            if task is not None:
                session.expunge(task)
            return task
        finally:
            session.close()

    return read


@pytest.fixture
def read_runs(db_session_factory):
    def read() -> list[TaskRun]:
        with db_session_factory() as session:
            rows = session.query(TaskRun).order_by(TaskRun.id).all()
            session.expunge_all()
            return rows

    return read


def _job(scheduler: Scheduler):
    return scheduler._scheduler.get_job(JOB_ID)


def _assert_fires_after(job, delay: timedelta) -> None:
    expected = datetime.now(timezone.utc) + delay
    assert abs(job.next_run_time - expected) <= REAL_TIME_SLACK


async def _start_held_run(checker: GatedChecker, coroutine) -> asyncio.Task:
    checker.hold()
    task = asyncio.create_task(coroutine)
    await asyncio.wait_for(checker.started.wait(), timeout=5)
    return task


async def _finish(checker: GatedChecker, task: asyncio.Task) -> None:
    checker.release.set()
    await asyncio.wait_for(task, timeout=5)


# --- Overlap skipping --------------------------------------------------------


async def test_check_now_during_a_run_raises_without_starting_another(scheduler, checker, read_task):
    running = await _start_held_run(checker, scheduler.run_scheduled())

    with pytest.raises(CheckAlreadyRunningError) as caught:
        await scheduler.run_now(7)

    assert isinstance(caught.value, ConflictError)
    assert str(caught.value) == CHECK_ALREADY_RUNNING_MESSAGE
    assert checker.scopes == [None]
    assert scheduler.is_running

    await _finish(checker, running)
    assert checker.scopes == [None]
    assert read_task().failure_count == 0


async def test_interval_fire_during_a_check_now_is_skipped_quietly(scheduler, checker, read_task):
    running = await _start_held_run(checker, scheduler.run_now(3))

    await scheduler.run_scheduled()

    assert checker.scopes == [3]
    await _finish(checker, running)
    assert checker.scopes == [3]
    assert read_task().failure_count == 0


async def test_skipped_run_leaves_run_tracking_of_the_active_run(scheduler, checker, read_task):
    running = await _start_held_run(checker, scheduler.run_now(None))
    before = read_task()

    with pytest.raises(CheckAlreadyRunningError):
        await scheduler.run_now(None)

    after = read_task()
    assert after.running_since == before.running_since == T0
    assert after.last_run_at is None
    assert after.failure_count == before.failure_count
    await _finish(checker, running)


async def test_a_new_run_can_start_once_the_previous_one_ends(scheduler, checker):
    await scheduler.run_now(1)
    assert not scheduler.is_running

    await scheduler.run_now(2)

    assert checker.scopes == [1, 2]


async def test_a_new_run_can_start_after_an_aborted_run(scheduler, checker):
    checker.fail_next()
    with pytest.raises(CheckerAborted):
        await scheduler.run_now(None)
    assert not scheduler.is_running

    await scheduler.run_now(None)

    assert checker.scopes == [None, None]


async def test_interval_job_is_registered_to_never_overlap(scheduler):
    scheduler.start(6)

    job = _job(scheduler)
    assert job.max_instances == 1
    assert job.coalesce is True
    assert job.trigger.interval == timedelta(hours=6)


# --- Run tracking ------------------------------------------------------------


async def test_running_mark_is_set_for_the_run_and_cleared_at_its_end(scheduler, checker, fake_clock, read_task):
    fake_clock.advance(timedelta(minutes=30))
    running = await _start_held_run(checker, scheduler.run_now(None))

    assert read_task().running_since == T0 + timedelta(minutes=30)

    await _finish(checker, running)
    assert read_task().running_since is None


async def test_start_plans_the_first_run_one_interval_ahead(scheduler, read_task):
    scheduler.start(6)

    task = read_task()
    assert task.last_run_at is None
    assert task.next_run_at == T0 + timedelta(hours=6)
    assert scheduler.next_run_at == T0 + timedelta(hours=6)
    _assert_fires_after(_job(scheduler), timedelta(hours=6))


async def test_scheduled_run_records_end_time_and_next_run(scheduler, fake_clock, read_task):
    scheduler.start(6)
    fake_clock.advance(timedelta(hours=6))

    await scheduler.run_scheduled()

    task = read_task()
    assert task.last_run_at == T0 + timedelta(hours=6) + RUN_TIME
    assert task.next_run_at == T0 + timedelta(hours=12)
    assert task.running_since is None
    assert scheduler.next_run_at == T0 + timedelta(hours=12)


async def test_check_now_records_the_run_but_keeps_the_schedule(scheduler, checker, fake_clock, read_task):
    scheduler.start(6)
    fake_clock.advance(timedelta(hours=1))

    await scheduler.run_now(5)

    task = read_task()
    assert checker.scopes == [5]
    assert task.last_run_at == T0 + timedelta(hours=1) + RUN_TIME
    assert task.next_run_at == T0 + timedelta(hours=6)


async def test_late_run_collapses_missed_fires_into_one(scheduler, fake_clock, read_task):
    scheduler.start(6)
    fake_clock.advance(timedelta(hours=20))

    await scheduler.run_scheduled()

    assert read_task().next_run_at == T0 + timedelta(hours=24)


async def test_restart_counts_from_the_last_run(checker, db_session_factory, fake_clock, read_task):
    first = Scheduler(checker, db_session_factory, fake_clock)
    try:
        first.start(6)
        fake_clock.advance(timedelta(hours=6))
        await first.run_scheduled()
    finally:
        first.shutdown()
    last_run = read_task().last_run_at
    fake_clock.advance(timedelta(hours=2))

    second = Scheduler(checker, db_session_factory, fake_clock)
    try:
        second.start(6)
        assert read_task().next_run_at == last_run + timedelta(hours=6)
        _assert_fires_after(_job(second), last_run + timedelta(hours=6) - fake_clock.now())
    finally:
        second.shutdown()


async def test_overdue_run_after_restart_is_planned_straight_away(scheduler, db_session_factory, fake_clock, read_task):
    with db_session_factory() as session:
        session.add(ScheduledTask(task_type=TASK_TYPE, last_run_at=T0 - timedelta(days=2), failure_count=0))
        session.commit()

    scheduler.start(6)

    assert read_task().next_run_at == T0
    _assert_fires_after(_job(scheduler), timedelta(0))


async def test_start_clears_a_mark_left_by_a_stopped_worker(scheduler, db_session_factory, read_task):
    with db_session_factory() as session:
        session.add(ScheduledTask(task_type=TASK_TYPE, running_since=T0 - timedelta(hours=1), failure_count=0))
        session.commit()

    scheduler.start(6)

    assert read_task().running_since is None


# --- Failure counting --------------------------------------------------------


async def test_aborted_run_increases_failure_count_and_logs_the_reason(scheduler, checker, fake_clock, read_task, caplog):
    scheduler.start(6)
    fake_clock.advance(timedelta(hours=6))
    checker.fail_next("MangaDex returned 503")

    with caplog.at_level(logging.ERROR, logger="services.scheduler"):
        await scheduler.run_scheduled()

    task = read_task()
    assert task.failure_count == 1
    assert task.last_run_at == T0 + timedelta(hours=6) + RUN_TIME
    assert task.next_run_at == T0 + timedelta(hours=12)
    assert task.running_since is None
    assert any("MangaDex returned 503" in record.getMessage() for record in caplog.records)


async def test_consecutive_aborts_keep_counting(scheduler, checker, read_task):
    for _ in range(3):
        checker.fail_next()
        await scheduler.run_scheduled()

    assert read_task().failure_count == 3


async def test_completed_run_resets_failure_count(scheduler, checker, read_task):
    checker.fail_next()
    checker.fail_next()
    await scheduler.run_scheduled()
    await scheduler.run_scheduled()
    assert read_task().failure_count == 2

    await scheduler.run_scheduled()

    assert read_task().failure_count == 0


async def test_aborted_check_now_is_counted_and_reraised(scheduler, checker, read_task):
    checker.fail_next("bad response")

    with pytest.raises(CheckerAborted, match="bad response"):
        await scheduler.run_now(4)

    assert read_task().failure_count == 1


async def test_skipped_run_is_not_counted_as_a_failure(scheduler, checker, read_task):
    checker.fail_next()
    await scheduler.run_scheduled()
    running = await _start_held_run(checker, scheduler.run_now(None))

    with pytest.raises(CheckAlreadyRunningError):
        await scheduler.run_now(None)
    await scheduler.run_scheduled()

    assert read_task().failure_count == 1
    await _finish(checker, running)
    assert read_task().failure_count == 0


# --- Live reschedule ---------------------------------------------------------


async def test_reschedule_moves_the_job_to_the_new_interval(scheduler, fake_clock, read_task):
    scheduler.start(6)
    fake_clock.advance(timedelta(hours=1))

    scheduler.reschedule(2)

    job = _job(scheduler)
    assert job.trigger.interval == timedelta(hours=2)
    assert read_task().next_run_at == T0 + timedelta(hours=3)
    assert scheduler.next_run_at == T0 + timedelta(hours=3)
    _assert_fires_after(job, timedelta(hours=2))


async def test_reschedule_counts_from_the_last_run(scheduler, fake_clock, read_task):
    scheduler.start(6)
    fake_clock.advance(timedelta(hours=6))
    await scheduler.run_scheduled()
    last_run = read_task().last_run_at
    fake_clock.advance(timedelta(hours=1))

    scheduler.reschedule(12)

    assert read_task().next_run_at == last_run + timedelta(hours=12)
    _assert_fires_after(_job(scheduler), last_run + timedelta(hours=12) - fake_clock.now())


async def test_shorter_interval_already_elapsed_runs_straight_away(scheduler, fake_clock, read_task):
    scheduler.start(6)
    fake_clock.advance(timedelta(hours=6))
    await scheduler.run_scheduled()
    fake_clock.advance(timedelta(hours=3))

    scheduler.reschedule(1)

    assert read_task().next_run_at == fake_clock.now()
    _assert_fires_after(_job(scheduler), timedelta(0))


async def test_runs_after_reschedule_advance_by_the_new_interval(scheduler, fake_clock, read_task):
    scheduler.start(6)
    scheduler.reschedule(2)
    fake_clock.advance(timedelta(hours=2))

    await scheduler.run_scheduled()

    assert read_task().next_run_at == T0 + timedelta(hours=4)


async def test_reschedule_during_a_run_keeps_the_running_mark(scheduler, checker, fake_clock, read_task):
    scheduler.start(6)
    running = await _start_held_run(checker, scheduler.run_now(None))

    scheduler.reschedule(3)

    assert read_task().running_since == T0
    await _finish(checker, running)
    task = read_task()
    assert task.running_since is None
    assert task.next_run_at == T0 + timedelta(hours=3)


async def test_reschedule_before_start_only_plans_the_next_run(scheduler, read_task):
    scheduler.reschedule(4)

    assert _job(scheduler) is None
    assert read_task().next_run_at == T0 + timedelta(hours=4)


# --- Run history ---------------------------------------------------------------


async def test_scheduled_library_run_records_a_scheduled_run_with_its_summary(scheduler, checker, fake_clock, read_runs):
    scheduler.start(6)
    fake_clock.advance(timedelta(hours=6))
    checker.summary = RunSummary(checked=40, failed=["a", "b"], new_volumes=3, queued=3)

    await scheduler.run_scheduled()

    [run] = read_runs()
    assert (run.task_key, run.trigger, run.outcome) == (
        scheduled_tasks.TASK_UPDATE_CHECK,
        scheduled_tasks.TRIGGER_SCHEDULED,
        scheduled_tasks.OUTCOME_SUCCEEDED,
    )
    assert run.started_at == T0 + timedelta(hours=6)
    assert run.finished_at == T0 + timedelta(hours=6) + RUN_TIME
    assert run.duration_seconds == RUN_TIME.total_seconds()
    assert run.message == "Checked 40 manga, 2 failed, 3 new volumes, 3 queued."


async def test_a_summary_with_one_new_volume_reads_in_the_singular(scheduler, checker, read_runs):
    checker.summary = RunSummary(checked=1, failed=[], new_volumes=1, queued=0)

    await scheduler.run_scheduled()

    assert read_runs()[0].message == "Checked 1 manga, 0 failed, 1 new volume, 0 queued."


async def test_library_check_now_records_a_manual_run(scheduler, read_runs):
    await scheduler.run_now(None)

    [run] = read_runs()
    assert run.trigger == scheduled_tasks.TRIGGER_MANUAL
    assert run.outcome == scheduled_tasks.OUTCOME_SUCCEEDED
    # The fake checker returns no summary.
    assert run.message == CHECK_FINISHED_MESSAGE


async def test_one_manga_check_now_is_not_a_task_run(scheduler, checker, read_runs, read_task):
    await scheduler.run_now(5)

    assert checker.scopes == [5]
    assert read_runs() == []
    assert read_task().last_run_at is not None


async def test_aborted_library_run_records_a_failed_run_with_the_error(scheduler, checker, read_runs):
    checker.fail_next("MangaDex returned 503")

    await scheduler.run_scheduled()

    [run] = read_runs()
    assert run.outcome == scheduled_tasks.OUTCOME_FAILED
    assert run.message == "MangaDex returned 503"
    assert run.duration_seconds == RUN_TIME.total_seconds()


async def test_refused_overlapping_run_records_nothing(scheduler, checker, read_runs):
    running = await _start_held_run(checker, scheduler.run_now(None))

    with pytest.raises(CheckAlreadyRunningError):
        await scheduler.run_now(None)
    await scheduler.run_scheduled()

    [run] = read_runs()
    assert run.outcome == scheduled_tasks.OUTCOME_RUNNING
    await _finish(checker, running)
    [run] = read_runs()
    assert run.outcome == scheduled_tasks.OUTCOME_SUCCEEDED
    assert run.trigger == scheduled_tasks.TRIGGER_MANUAL


async def test_a_run_history_that_cannot_be_written_does_not_stop_the_check(
    scheduler, checker, read_runs, read_task, monkeypatch, caplog
):
    def broken(*args, **kwargs):
        raise RuntimeError("history unavailable")

    monkeypatch.setattr(scheduled_tasks, "start_run", broken)

    with caplog.at_level(logging.WARNING, logger="services.scheduler"):
        await scheduler.run_scheduled()

    assert checker.scopes == [None]
    assert read_runs() == []
    task = read_task()
    assert task.last_run_at == T0 + RUN_TIME
    assert task.failure_count == 0
    assert any("run history" in record.getMessage() for record in caplog.records)


async def test_a_run_end_that_cannot_be_written_leaves_the_run_open_and_the_check_counted(
    scheduler, checker, read_runs, read_task, monkeypatch
):
    def broken(*args, **kwargs):
        raise RuntimeError("history unavailable")

    monkeypatch.setattr(scheduled_tasks, "finish_run", broken)

    await scheduler.run_scheduled()

    [run] = read_runs()
    assert run.outcome == scheduled_tasks.OUTCOME_RUNNING
    assert read_task().last_run_at == T0 + RUN_TIME
