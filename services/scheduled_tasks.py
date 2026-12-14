"""Scheduled tasks: their definitions, their run history and the overview the tasks page shows.

Imported by the Web_App as well as the Background_Worker, so it uses only the models and the
database helpers, never the Scheduler or the worker.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Optional

from sqlalchemy import delete, select, update
from sqlalchemy.orm import Session, sessionmaker

from models.models import ScheduledTask, TaskRun
from services.database_utils import run_write
from services.interfaces import SettingsSnapshot

TASK_UPDATE_CHECK = "update_check"
TASK_REQUEST_CLEANUP = "request_cleanup"
# The ScheduledTask row the Scheduler keeps for the update check.
UPDATE_CHECK_TASK_TYPE = "check_chapters"

TRIGGER_SCHEDULED = "scheduled"
TRIGGER_MANUAL = "manual"
TRIGGERS = (TRIGGER_SCHEDULED, TRIGGER_MANUAL)

OUTCOME_RUNNING = "running"
OUTCOME_SUCCEEDED = "succeeded"
OUTCOME_FAILED = "failed"
OUTCOME_INTERRUPTED = "interrupted"
FINISHED_OUTCOMES = (OUTCOME_SUCCEEDED, OUTCOME_FAILED)

OUTCOME_LABELS = {
    OUTCOME_RUNNING: "Running",
    OUTCOME_SUCCEEDED: "Succeeded",
    OUTCOME_FAILED: "Failed",
    OUTCOME_INTERRUPTED: "Interrupted",
}
TRIGGER_LABELS = {TRIGGER_SCHEDULED: "Scheduled", TRIGGER_MANUAL: "Run now"}

RUNS_KEPT = 50
RUNS_SHOWN = 10
CLEANUP_INTERVAL = timedelta(days=1)

INTERRUPTED_MESSAGE = "The worker stopped before the run finished."
NEXT_RUN_ON_WORKER_START = "When the background worker next starts"
NEXT_RUN_DUE = "Due now"


@dataclass(frozen=True)
class TaskDefinition:
    key: str
    name: str
    description: str
    # Loggers whose lines the tasks page shows for this task, children included.
    loggers: tuple[str, ...]


TASKS = (
    TaskDefinition(
        key=TASK_UPDATE_CHECK,
        name="Library update check",
        description="Checks every monitored manga for new chapters and volumes.",
        loggers=("services.scheduler", "services.update_checker", "services.worker.handlers.check_now"),
    ),
    TaskDefinition(
        key=TASK_REQUEST_CLEANUP,
        name="Worker request cleanup",
        description="Deletes finished background requests older than 7 days.",
        loggers=("services.worker.poller.cleanup",),
    ),
)
_TASKS_BY_KEY = {task.key: task for task in TASKS}


def get_task(task_key: str) -> Optional[TaskDefinition]:
    return _TASKS_BY_KEY.get(task_key)


def format_duration(seconds: Optional[float]) -> str:
    if seconds is None:
        return "—"
    if seconds < 1:
        return "Under 1 s"
    whole = int(round(seconds))
    if whole < 60:
        return f"{whole} s"
    minutes, secs = divmod(whole, 60)
    if minutes < 60:
        return f"{minutes} min {secs} s"
    hours, minutes = divmod(minutes, 60)
    return f"{hours} h {minutes} min"


@dataclass(frozen=True)
class RunView:
    id: int
    trigger: str
    started_at: datetime
    finished_at: Optional[datetime]
    duration_seconds: Optional[float]
    outcome: str
    message: Optional[str]

    @property
    def outcome_label(self) -> str:
        return OUTCOME_LABELS.get(self.outcome, self.outcome)

    @property
    def trigger_label(self) -> str:
        return TRIGGER_LABELS.get(self.trigger, self.trigger)

    @property
    def duration_text(self) -> str:
        return format_duration(self.duration_seconds)


@dataclass(frozen=True)
class TaskView:
    key: str
    name: str
    description: str
    loggers: tuple[str, ...]
    interval_text: str
    running: bool
    # Newest finished run; None before the first one (or when only last_run_at is known).
    last_run: Optional[RunView]
    last_run_at: Optional[datetime]
    next_run_at: Optional[datetime]
    # Shown instead of the time when there is none yet or it has already passed.
    next_run_text: Optional[str]
    failure_count: int
    runs: list[RunView] = field(default_factory=list)


def _check(task_key: str, trigger: str) -> None:
    if task_key not in _TASKS_BY_KEY:
        raise ValueError(f"unknown scheduled task {task_key!r}")
    if trigger not in TRIGGERS:
        raise ValueError(f"unknown task trigger {trigger!r}")


def start_run(
    task_key: str, trigger: str, started_at: datetime, session_factory: Optional[sessionmaker] = None
) -> int:
    """Record the start of a run and return its id."""
    _check(task_key, trigger)

    def write(session: Session) -> int:
        run = TaskRun(task_key=task_key, trigger=trigger, started_at=started_at, outcome=OUTCOME_RUNNING)
        session.add(run)
        session.flush()
        return run.id

    return run_write(write, session_factory)


def _prune(session: Session, task_key: str) -> None:
    kept = (
        select(TaskRun.id)
        .where(TaskRun.task_key == task_key)
        .order_by(TaskRun.started_at.desc(), TaskRun.id.desc())
        .limit(RUNS_KEPT)
    )
    session.execute(
        delete(TaskRun)
        .where(TaskRun.task_key == task_key, TaskRun.id.not_in(kept))
        .execution_options(synchronize_session=False)
    )


def finish_run(
    run_id: int,
    outcome: str,
    finished_at: datetime,
    message: Optional[str],
    session_factory: Optional[sessionmaker] = None,
) -> None:
    """Record how a run ended, then drop the task's oldest runs beyond RUNS_KEPT."""
    if outcome not in FINISHED_OUTCOMES:
        raise ValueError(f"a task run finishes as succeeded or failed, not {outcome!r}")

    def write(session: Session) -> None:
        run = session.get(TaskRun, run_id)
        if run is None:
            # Pruned or replaced by a restore while it ran; there is nothing left to finish.
            return
        run.finished_at = finished_at
        run.duration_seconds = max(0.0, (finished_at - run.started_at).total_seconds())
        run.outcome = outcome
        run.message = message
        session.flush()
        _prune(session, run.task_key)

    run_write(write, session_factory)


def mark_interrupted(now: datetime, session_factory: Optional[sessionmaker] = None) -> int:
    """Close the runs a stopped worker left open at ``now``; return how many there were.

    The duration stays empty, because nobody knows when the run actually stopped.
    """
    return run_write(
        lambda session: session.execute(
            update(TaskRun)
            .where(TaskRun.outcome == OUTCOME_RUNNING)
            .values(outcome=OUTCOME_INTERRUPTED, finished_at=now, message=INTERRUPTED_MESSAGE)
            .execution_options(synchronize_session=False)
        ).rowcount,
        session_factory,
    )


def _view(run: TaskRun) -> RunView:
    return RunView(
        id=run.id,
        trigger=run.trigger,
        started_at=run.started_at,
        finished_at=run.finished_at,
        duration_seconds=run.duration_seconds,
        outcome=run.outcome,
        message=run.message,
    )


def _runs(session: Session, task_key: str) -> list[RunView]:
    query = (
        select(TaskRun)
        .where(TaskRun.task_key == task_key)
        .order_by(TaskRun.started_at.desc(), TaskRun.id.desc())
    )
    return [_view(run) for run in session.scalars(query)]


def _update_check_row(session: Session) -> Optional[ScheduledTask]:
    return session.scalars(
        select(ScheduledTask)
        .where(ScheduledTask.task_type == UPDATE_CHECK_TASK_TYPE)
        .order_by(ScheduledTask.id)
        .limit(1)
    ).first()


def _failures_in_a_row(runs: list[RunView]) -> int:
    count = 0
    for run in runs:
        if run.outcome == OUTCOME_RUNNING:
            continue
        if run.outcome != OUTCOME_FAILED:
            break
        count += 1
    return count


def _interval_text(hours: int) -> str:
    return "Every hour" if hours == 1 else f"Every {hours} hours"


def overview(
    session: Session, settings: SettingsSnapshot, now: datetime, *, worker_online: bool = True
) -> list[TaskView]:
    """Describe every scheduled task for the tasks page, in the order of TASKS.

    ``worker_online`` False shows nothing as running, because marks a stopped worker left behind
    would otherwise claim a run that is not happening.
    """
    views = []
    for task in TASKS:
        runs = _runs(session, task.key)
        finished = [run for run in runs if run.outcome != OUTCOME_RUNNING]
        last_run = finished[0] if finished else None
        last_run_at = last_run.started_at if last_run else None
        open_run = any(run.outcome == OUTCOME_RUNNING for run in runs)
        failure_count = _failures_in_a_row(runs)
        next_run_at: Optional[datetime] = None
        next_run_text: Optional[str] = None
        if task.key == TASK_UPDATE_CHECK:
            interval_text = _interval_text(settings.check_interval)
            row = _update_check_row(session)
            running = worker_online and (open_run or (row is not None and row.running_since is not None))
            if row is not None:
                next_run_at = row.next_run_at
                if last_run is None and row.last_run_at is not None:
                    # Runs before the history existed only left their finish time behind.
                    last_run_at = row.last_run_at
                if not runs:
                    failure_count = row.failure_count or 0
        else:
            interval_text = "Every day"
            running = worker_online and open_run
            scheduled = next((run for run in runs if run.trigger == TRIGGER_SCHEDULED), None)
            if scheduled is not None:
                # The poller counts the day from the start of its last cleanup.
                next_run_at = scheduled.started_at + CLEANUP_INTERVAL
        if next_run_at is None or (next_run_at <= now and not worker_online):
            next_run_text = NEXT_RUN_ON_WORKER_START
        elif next_run_at <= now:
            next_run_text = NEXT_RUN_DUE
        views.append(
            TaskView(
                key=task.key,
                name=task.name,
                description=task.description,
                loggers=task.loggers,
                interval_text=interval_text,
                running=running,
                last_run=last_run,
                last_run_at=last_run_at,
                next_run_at=next_run_at,
                next_run_text=next_run_text,
                failure_count=failure_count,
                runs=runs[:RUNS_SHOWN],
            )
        )
    return views
