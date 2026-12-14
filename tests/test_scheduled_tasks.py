"""Scheduled task run history, the tasks overview, the request cleanup run and the run-task handler."""
import logging
from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest
from sqlalchemy import select

from models.models import ScheduledTask, TaskRun, WorkerRequest
from services import scheduled_tasks, worker_requests
from services.errors import DatabaseBusyError
from services.scheduled_tasks import (
    INTERRUPTED_MESSAGE,
    NEXT_RUN_DUE,
    NEXT_RUN_ON_WORKER_START,
    OUTCOME_FAILED,
    OUTCOME_INTERRUPTED,
    OUTCOME_RUNNING,
    OUTCOME_SUCCEEDED,
    RUNS_KEPT,
    RUNS_SHOWN,
    TASK_REQUEST_CLEANUP,
    TASK_UPDATE_CHECK,
    TRIGGER_MANUAL,
    TRIGGER_SCHEDULED,
)
from services.worker import poller as poller_module
from services.worker import registry
from services.worker.handlers import scheduled_tasks as handler
from tests.fakes import FakeScheduler, make_settings

T0 = datetime(2024, 1, 1, 0, 0, 0)
CLEANUP_LOGGER = "services.worker.poller.cleanup"


def _runs(factory, task_key=None):
    with factory() as session:
        query = select(TaskRun).order_by(TaskRun.id)
        if task_key is not None:
            query = query.where(TaskRun.task_key == task_key)
        rows = session.scalars(query).all()
        session.expunge_all()
        return rows


def _add_run(factory, task_key, started_at, outcome=OUTCOME_SUCCEEDED, trigger=TRIGGER_SCHEDULED, message=None):
    finished = outcome != OUTCOME_RUNNING
    with factory() as session:
        run = TaskRun(
            task_key=task_key,
            trigger=trigger,
            started_at=started_at,
            finished_at=started_at + timedelta(seconds=30) if finished else None,
            duration_seconds=30.0 if finished else None,
            outcome=outcome,
            message=message,
        )
        session.add(run)
        session.commit()
        return run.id


def _add_update_check_row(factory, **fields):
    fields.setdefault("failure_count", 0)
    with factory() as session:
        session.add(ScheduledTask(task_type=scheduled_tasks.UPDATE_CHECK_TASK_TYPE, **fields))
        session.commit()


def _add_request(factory, state, finished_at):
    with factory() as session:
        row = WorkerRequest(
            kind=worker_requests.KIND_RENAME, scope="1", state=state, created_at=finished_at, updated_at=finished_at
        )
        session.add(row)
        session.commit()
        return row.id


def _request(factory, request_id):
    with factory() as session:
        row = session.get(WorkerRequest, request_id)
        if row is not None:
            session.expunge(row)
        return row


def _overview(factory, now=T0, online=True, **settings):
    with factory() as session:
        views = scheduled_tasks.overview(session, make_settings(**settings), now, worker_online=online)
    return {view.key: view for view in views}


# --- Run history ---------------------------------------------------------------


def test_start_run_records_an_open_run(db_session_factory):
    run_id = scheduled_tasks.start_run(TASK_UPDATE_CHECK, TRIGGER_SCHEDULED, T0, db_session_factory)

    [run] = _runs(db_session_factory)
    assert run.id == run_id
    assert (run.task_key, run.trigger, run.started_at, run.outcome) == (
        TASK_UPDATE_CHECK,
        TRIGGER_SCHEDULED,
        T0,
        OUTCOME_RUNNING,
    )
    assert run.finished_at is None and run.duration_seconds is None and run.message is None


def test_finish_run_sets_the_finish_time_duration_outcome_and_message(db_session_factory):
    run_id = scheduled_tasks.start_run(TASK_REQUEST_CLEANUP, TRIGGER_MANUAL, T0, db_session_factory)

    scheduled_tasks.finish_run(
        run_id, OUTCOME_FAILED, T0 + timedelta(minutes=2, seconds=5), "disk gone", db_session_factory
    )

    [run] = _runs(db_session_factory)
    assert run.finished_at == T0 + timedelta(minutes=2, seconds=5)
    assert run.duration_seconds == 125.0
    assert (run.outcome, run.message) == (OUTCOME_FAILED, "disk gone")


def test_start_run_refuses_an_unknown_task_or_trigger(db_session_factory):
    with pytest.raises(ValueError):
        scheduled_tasks.start_run("nope", TRIGGER_MANUAL, T0, db_session_factory)
    with pytest.raises(ValueError):
        scheduled_tasks.start_run(TASK_UPDATE_CHECK, "sometimes", T0, db_session_factory)
    assert _runs(db_session_factory) == []


def test_finish_run_refuses_an_outcome_that_is_not_an_end(db_session_factory):
    run_id = scheduled_tasks.start_run(TASK_UPDATE_CHECK, TRIGGER_MANUAL, T0, db_session_factory)

    for outcome in (OUTCOME_RUNNING, OUTCOME_INTERRUPTED, "done"):
        with pytest.raises(ValueError):
            scheduled_tasks.finish_run(run_id, outcome, T0, None, db_session_factory)

    assert _runs(db_session_factory)[0].outcome == OUTCOME_RUNNING


def test_finishing_a_run_that_no_longer_exists_does_nothing(db_session_factory):
    scheduled_tasks.finish_run(999, OUTCOME_SUCCEEDED, T0, "done", db_session_factory)

    assert _runs(db_session_factory) == []


def test_finishing_a_run_keeps_the_newest_runs_of_its_task_and_leaves_the_other_task_alone(db_session_factory):
    for minute in range(RUNS_KEPT + 5):
        _add_run(db_session_factory, TASK_UPDATE_CHECK, T0 + timedelta(minutes=minute))
    for day in range(3):
        _add_run(db_session_factory, TASK_REQUEST_CLEANUP, T0 - timedelta(days=day + 1))
    started_at = T0 + timedelta(hours=2)
    run_id = scheduled_tasks.start_run(TASK_UPDATE_CHECK, TRIGGER_SCHEDULED, started_at, db_session_factory)

    scheduled_tasks.finish_run(run_id, OUTCOME_SUCCEEDED, started_at, "ok", db_session_factory)

    kept = _runs(db_session_factory, TASK_UPDATE_CHECK)
    assert len(kept) == RUNS_KEPT
    assert min(run.started_at for run in kept) == T0 + timedelta(minutes=6)
    assert run_id in {run.id for run in kept}
    assert len(_runs(db_session_factory, TASK_REQUEST_CLEANUP)) == 3


def test_mark_interrupted_closes_only_the_open_runs(db_session_factory):
    open_check = _add_run(db_session_factory, TASK_UPDATE_CHECK, T0, outcome=OUTCOME_RUNNING)
    open_cleanup = _add_run(db_session_factory, TASK_REQUEST_CLEANUP, T0, outcome=OUTCOME_RUNNING)
    finished = _add_run(db_session_factory, TASK_UPDATE_CHECK, T0 - timedelta(hours=6), message="ok")
    now = T0 + timedelta(hours=1)

    assert scheduled_tasks.mark_interrupted(now, db_session_factory) == 2

    runs = {run.id: run for run in _runs(db_session_factory)}
    for run_id in (open_check, open_cleanup):
        assert runs[run_id].outcome == OUTCOME_INTERRUPTED
        assert runs[run_id].message == INTERRUPTED_MESSAGE
        assert runs[run_id].finished_at == now
        assert runs[run_id].duration_seconds is None
    assert (runs[finished].outcome, runs[finished].message) == (OUTCOME_SUCCEEDED, "ok")
    assert scheduled_tasks.mark_interrupted(now, db_session_factory) == 0


@pytest.mark.parametrize(
    ("seconds", "text"),
    [(None, "—"), (0.2, "Under 1 s"), (42.4, "42 s"), (125, "2 min 5 s"), (3 * 3600 + 7 * 60 + 9, "3 h 7 min")],
)
def test_durations_read_as_plain_text(seconds, text):
    assert scheduled_tasks.format_duration(seconds) == text


# --- Overview ------------------------------------------------------------------


def test_overview_lists_both_tasks_in_order_with_their_intervals(db_session_factory):
    with db_session_factory() as session:
        views = scheduled_tasks.overview(session, make_settings(check_interval=6), T0)

    assert [view.key for view in views] == [TASK_UPDATE_CHECK, TASK_REQUEST_CLEANUP]
    assert [view.name for view in views] == ["Library update check", "Worker request cleanup"]
    assert views[0].interval_text == "Every 6 hours"
    assert views[1].interval_text == "Every day"
    assert _overview(db_session_factory, check_interval=1)[TASK_UPDATE_CHECK].interval_text == "Every hour"


def test_overview_before_any_run_waits_for_the_worker(db_session_factory):
    views = _overview(db_session_factory)

    for view in views.values():
        assert view.last_run is None and view.last_run_at is None
        assert view.next_run_at is None
        assert view.next_run_text == NEXT_RUN_ON_WORKER_START
        assert view.running is False
        assert view.failure_count == 0
        assert view.runs == []


def test_update_check_next_run_comes_from_the_scheduler_row(db_session_factory):
    _add_update_check_row(db_session_factory, next_run_at=T0 + timedelta(hours=6))

    view = _overview(db_session_factory)[TASK_UPDATE_CHECK]

    assert view.next_run_at == T0 + timedelta(hours=6)
    assert view.next_run_text is None


def test_a_passed_next_run_is_due_now_or_waits_for_an_offline_worker(db_session_factory):
    _add_update_check_row(db_session_factory, next_run_at=T0 - timedelta(minutes=1))

    assert _overview(db_session_factory)[TASK_UPDATE_CHECK].next_run_text == NEXT_RUN_DUE
    assert _overview(db_session_factory, online=False)[TASK_UPDATE_CHECK].next_run_text == NEXT_RUN_ON_WORKER_START


def test_update_check_last_run_falls_back_to_the_scheduler_row_until_a_run_is_recorded(db_session_factory):
    finished_at = T0 - timedelta(hours=2)
    _add_update_check_row(db_session_factory, last_run_at=finished_at, failure_count=2)

    view = _overview(db_session_factory)[TASK_UPDATE_CHECK]
    assert view.last_run is None
    assert view.last_run_at == finished_at
    assert view.failure_count == 2

    started_at = T0 - timedelta(hours=1)
    _add_run(db_session_factory, TASK_UPDATE_CHECK, started_at, message="Checked 3 manga")
    view = _overview(db_session_factory)[TASK_UPDATE_CHECK]
    assert view.last_run.message == "Checked 3 manga"
    assert view.last_run_at == started_at
    assert view.failure_count == 0


def test_cleanup_next_run_is_a_day_after_the_newest_scheduled_run(db_session_factory):
    _add_run(db_session_factory, TASK_REQUEST_CLEANUP, T0 - timedelta(days=1, hours=3))
    _add_run(db_session_factory, TASK_REQUEST_CLEANUP, T0 - timedelta(hours=3))
    _add_run(db_session_factory, TASK_REQUEST_CLEANUP, T0 - timedelta(hours=1), trigger=TRIGGER_MANUAL)

    view = _overview(db_session_factory)[TASK_REQUEST_CLEANUP]

    assert view.next_run_at == T0 + timedelta(hours=21)
    assert view.next_run_text is None
    assert view.last_run.trigger == TRIGGER_MANUAL


def test_a_cleanup_with_only_manual_runs_waits_for_the_worker(db_session_factory):
    _add_run(db_session_factory, TASK_REQUEST_CLEANUP, T0 - timedelta(hours=1), trigger=TRIGGER_MANUAL)

    view = _overview(db_session_factory)[TASK_REQUEST_CLEANUP]

    assert view.next_run_at is None
    assert view.next_run_text == NEXT_RUN_ON_WORKER_START


def test_update_check_is_running_while_the_scheduler_marks_it_and_the_worker_is_online(db_session_factory):
    _add_update_check_row(db_session_factory, running_since=T0 - timedelta(minutes=1))

    assert _overview(db_session_factory)[TASK_UPDATE_CHECK].running is True
    assert _overview(db_session_factory, online=False)[TASK_UPDATE_CHECK].running is False
    assert _overview(db_session_factory)[TASK_REQUEST_CLEANUP].running is False


def test_an_open_run_shows_the_task_running_but_not_as_its_last_run(db_session_factory):
    _add_run(db_session_factory, TASK_REQUEST_CLEANUP, T0 - timedelta(days=1), message="Deleted 2")
    _add_run(db_session_factory, TASK_REQUEST_CLEANUP, T0, outcome=OUTCOME_RUNNING)

    view = _overview(db_session_factory)[TASK_REQUEST_CLEANUP]
    assert view.running is True
    assert view.last_run.message == "Deleted 2"
    assert view.runs[0].outcome == OUTCOME_RUNNING
    assert _overview(db_session_factory, online=False)[TASK_REQUEST_CLEANUP].running is False


def test_history_is_newest_first_and_limited(db_session_factory):
    for hour in range(RUNS_SHOWN + 3):
        _add_run(db_session_factory, TASK_UPDATE_CHECK, T0 + timedelta(hours=hour), message=f"run {hour}")

    view = _overview(db_session_factory, now=T0 + timedelta(days=1))[TASK_UPDATE_CHECK]

    assert [run.message for run in view.runs] == [f"run {hour}" for hour in range(RUNS_SHOWN + 2, 2, -1)]
    assert view.runs[0].outcome_label == "Succeeded"
    assert view.runs[0].trigger_label == "Scheduled"
    assert view.runs[0].duration_text == "30 s"


def test_failure_count_counts_the_newest_failed_runs_in_a_row(db_session_factory):
    _add_run(db_session_factory, TASK_REQUEST_CLEANUP, T0 - timedelta(days=3), outcome=OUTCOME_FAILED)
    _add_run(db_session_factory, TASK_REQUEST_CLEANUP, T0 - timedelta(days=2))
    _add_run(db_session_factory, TASK_REQUEST_CLEANUP, T0 - timedelta(days=1), outcome=OUTCOME_FAILED)
    _add_run(db_session_factory, TASK_REQUEST_CLEANUP, T0 - timedelta(hours=1), outcome=OUTCOME_FAILED)
    _add_run(db_session_factory, TASK_REQUEST_CLEANUP, T0, outcome=OUTCOME_RUNNING)

    assert _overview(db_session_factory)[TASK_REQUEST_CLEANUP].failure_count == 2


# --- Request cleanup ---------------------------------------------------------------


def test_request_cleanup_deletes_old_finished_requests_and_records_the_run(db_session_factory):
    old = _add_request(db_session_factory, "completed", T0 - timedelta(days=8))
    recent = _add_request(db_session_factory, "completed", T0 - timedelta(days=6))

    deleted = poller_module.run_request_cleanup(T0, TRIGGER_MANUAL, db_session_factory)

    assert deleted == 1
    assert _request(db_session_factory, old) is None
    assert _request(db_session_factory, recent) is not None
    [run] = _runs(db_session_factory)
    assert (run.task_key, run.trigger, run.outcome) == (TASK_REQUEST_CLEANUP, TRIGGER_MANUAL, OUTCOME_SUCCEEDED)
    assert run.message == "Deleted 1 finished worker request."
    assert run.started_at == T0
    assert run.finished_at >= T0
    assert 0 <= run.duration_seconds < 60


def test_request_cleanup_logs_through_its_own_logger(db_session_factory, caplog):
    _add_request(db_session_factory, "failed", T0 - timedelta(days=9))
    _add_request(db_session_factory, "completed", T0 - timedelta(days=9))

    with caplog.at_level(logging.INFO, logger=CLEANUP_LOGGER):
        poller_module.run_request_cleanup(T0, TRIGGER_SCHEDULED, db_session_factory)

    [record] = [record for record in caplog.records if "Deleted 2" in record.getMessage()]
    assert record.name == CLEANUP_LOGGER


def test_a_failed_request_cleanup_is_recorded_and_raised(db_session_factory, monkeypatch):
    def broken(days, **kwargs):
        raise RuntimeError("disk gone")

    monkeypatch.setattr(worker_requests, "cleanup_older_than", broken)

    with pytest.raises(RuntimeError, match="disk gone"):
        poller_module.run_request_cleanup(T0, TRIGGER_SCHEDULED, db_session_factory)

    [run] = _runs(db_session_factory)
    assert (run.outcome, run.message, run.trigger) == (OUTCOME_FAILED, "disk gone", TRIGGER_SCHEDULED)


def test_request_cleanup_still_runs_when_its_run_cannot_be_recorded(db_session_factory, monkeypatch, caplog):
    def broken(*args, **kwargs):
        raise RuntimeError("history unavailable")

    monkeypatch.setattr(scheduled_tasks, "start_run", broken)
    old = _add_request(db_session_factory, "completed", T0 - timedelta(days=8))

    with caplog.at_level(logging.WARNING, logger=CLEANUP_LOGGER):
        assert poller_module.run_request_cleanup(T0, TRIGGER_SCHEDULED, db_session_factory) == 1

    assert _request(db_session_factory, old) is None
    assert _runs(db_session_factory) == []
    assert any("run history" in record.getMessage() for record in caplog.records)


async def test_the_poll_loop_records_its_daily_cleanup_as_a_scheduled_run(db_session_factory, fake_clock, monkeypatch):
    # Other tracks' registrations must not run in this poll.
    monkeypatch.setattr(registry, "_request_handlers", {})
    monkeypatch.setattr(registry, "_poll_hooks", [])
    monkeypatch.setattr(registry, "_before_next_job", [])
    monkeypatch.setattr(registry, "_job_handler", None)
    ctx = SimpleNamespace(scheduler=FakeScheduler(), clock=fake_clock)
    poller = poller_module.Poller(ctx, db_session_factory)

    await poller.step(fake_clock.now())
    fake_clock.advance(3)
    await poller.step(fake_clock.now())

    [run] = _runs(db_session_factory)
    assert (run.task_key, run.trigger, run.outcome) == (TASK_REQUEST_CLEANUP, TRIGGER_SCHEDULED, OUTCOME_SUCCEEDED)
    assert run.started_at == T0
    assert poller.last_cleanup == T0


# --- Run-task handler ----------------------------------------------------------------


def _claimed_request(factory, scope, now):
    worker_requests.create(worker_requests.KIND_RUN_TASK, scope, session_factory=factory)
    return worker_requests.claim_next(now, session_factory=factory)


def test_run_task_requests_and_the_startup_hook_are_registered():
    assert registry.get_request_handler(worker_requests.KIND_RUN_TASK) is handler.handle_run_task
    assert handler.recover_interrupted_runs in registry.startup_recovery_hooks()


def test_a_run_task_request_for_the_cleanup_runs_it_as_a_manual_run(db_session_factory, fake_clock):
    old = _add_request(db_session_factory, "completed", fake_clock.now() - timedelta(days=8))
    req = _claimed_request(db_session_factory, TASK_REQUEST_CLEANUP, fake_clock.now())

    handler.handle_run_task(req, SimpleNamespace(clock=fake_clock))

    stored = _request(db_session_factory, req.id)
    assert (stored.state, stored.result_message) == (
        worker_requests.STATE_COMPLETED,
        "Deleted 1 finished worker request.",
    )
    assert _request(db_session_factory, old) is None
    [run] = _runs(db_session_factory)
    assert (run.task_key, run.trigger, run.outcome) == (TASK_REQUEST_CLEANUP, TRIGGER_MANUAL, OUTCOME_SUCCEEDED)


def test_a_run_task_request_for_an_unknown_task_fails(db_session_factory, fake_clock):
    req = _claimed_request(db_session_factory, "defragment", fake_clock.now())

    handler.handle_run_task(req, SimpleNamespace(clock=fake_clock))

    stored = _request(db_session_factory, req.id)
    assert (stored.state, stored.result_message) == (
        worker_requests.STATE_FAILED,
        "Mangarr has no scheduled task called defragment.",
    )
    assert _runs(db_session_factory) == []


@pytest.mark.parametrize(
    ("error", "message"),
    [(DatabaseBusyError(), handler.DATABASE_BUSY_MESSAGE), (RuntimeError("disk gone"), handler.TASK_FAILED_MESSAGE)],
)
def test_a_failed_cleanup_fails_its_run_task_request(db_session_factory, fake_clock, monkeypatch, error, message):
    req = _claimed_request(db_session_factory, TASK_REQUEST_CLEANUP, fake_clock.now())

    def broken(days, **kwargs):
        raise error

    monkeypatch.setattr(worker_requests, "cleanup_older_than", broken)

    handler.handle_run_task(req, SimpleNamespace(clock=fake_clock))

    stored = _request(db_session_factory, req.id)
    assert (stored.state, stored.result_message) == (worker_requests.STATE_FAILED, message)
    [run] = _runs(db_session_factory)
    assert run.outcome == OUTCOME_FAILED


def test_the_startup_hook_marks_the_runs_a_stopped_worker_left_open(db_session_factory, fake_clock):
    run_id = _add_run(db_session_factory, TASK_UPDATE_CHECK, fake_clock.now() - timedelta(hours=1), outcome=OUTCOME_RUNNING)

    assert handler.recover_interrupted_runs(SimpleNamespace(clock=fake_clock)) is None

    [run] = _runs(db_session_factory)
    assert run.id == run_id
    assert run.outcome == OUTCOME_INTERRUPTED
    assert run.finished_at == fake_clock.now()


def test_the_startup_hook_does_not_stop_the_worker_when_the_history_cannot_be_written(monkeypatch, fake_clock, caplog):
    def broken(now, session_factory=None):
        raise DatabaseBusyError()

    monkeypatch.setattr(scheduled_tasks, "mark_interrupted", broken)

    with caplog.at_level(logging.WARNING, logger=handler.__name__):
        handler.recover_interrupted_runs(SimpleNamespace(clock=fake_clock))

    assert any("interrupted" in record.getMessage() for record in caplog.records)
