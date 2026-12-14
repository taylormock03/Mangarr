"""Scheduled tasks page (Administrators only)."""
from __future__ import annotations

from fastapi import APIRouter, Depends, Path, Request
from fastapi.responses import RedirectResponse, Response
from sqlalchemy import select
from sqlalchemy.orm import Session

from app import constants, error_response, render
from app.dependencies import get_db, get_services, get_settings, is_htmx, require_admin
from app.routers.checks import CHECK_RUNNING_MESSAGE
from models.models import ScheduledTask, User, utc_now
from services import log_files, scheduled_tasks
from services.interfaces import AppServices, SettingsSnapshot
from services.worker_requests import KIND_CHECK_NOW, KIND_RUN_TASK, STATE_RUNNING
from services.worker_status import get_worker_status

# Router-level, so no tasks route can be added without the Administrator check.
router = APIRouter(dependencies=[Depends(require_admin)])

TASKS_LIST = constants.TASKS + "/list"
TASK_RUN = constants.TASKS + "/{task_key}/run"
URLS = {"tasks": constants.TASKS, "list": TASKS_LIST, "run": TASK_RUN}

PAGE_TEMPLATE = "tasks/index.html"
LIST_TEMPLATE = "tasks/_list.html"

REFRESH_SECONDS = 10
LOG_LINES_SHOWN = 50

OFFLINE_NOTICE = "The task starts when the background worker is back online."
TASK_NOT_FOUND_MESSAGE = "Mangarr has no scheduled task with that name."


def _context(request: Request, db: Session, settings: SettingsSnapshot, **extra) -> dict:
    now = utc_now()
    online = get_worker_status(db, now).online
    tasks = scheduled_tasks.overview(db, settings, now, worker_online=online)
    data_dir = request.app.state.config.data_dir
    cards = [
        {
            "task": task,
            # Newest first, so the latest lines are the ones in view after each refresh.
            "log_lines": list(
                reversed(
                    log_files.read_recent(
                        data_dir, log_files.PROCESS_WORKER, loggers=task.loggers, limit=LOG_LINES_SHOWN
                    )
                )
            ),
        }
        for task in tasks
    ]
    return {"cards": cards, "urls": URLS, "refresh_seconds": REFRESH_SECONDS, **extra}


def _notice(name: str, reused: bool, running: bool, online: bool) -> tuple[str, str]:
    if not reused:
        message, level = f"{name} queued.", "success"
    elif running:
        message, level = f"{name} is already running.", "warning"
    else:
        message, level = f"{name} is already queued.", "info"
    if not online:
        # The request is still stored so the worker picks it up when it returns.
        return f"{message} {OFFLINE_NOTICE}", "info"
    return message, level


def _check_running(db: Session) -> bool:
    # The Scheduler marks its task row for the length of every run, scheduled or check-now.
    query = select(ScheduledTask.id).where(ScheduledTask.running_since.is_not(None)).limit(1)
    return db.scalar(query) is not None


def _request_task(
    db: Session, services: AppServices, user: User, task: scheduled_tasks.TaskDefinition
) -> tuple[str, str]:
    worker_requests = services.worker_requests
    online = get_worker_status(db, utc_now()).online
    if task.key == scheduled_tasks.TASK_UPDATE_CHECK:
        # The same request as Check Library now, so both buttons share one queued check.
        kind, scope = KIND_CHECK_NOW, None
    else:
        kind, scope = KIND_RUN_TASK, task.key
    # Looked up first only to word the notice; create() itself does the race-free reuse.
    existing = worker_requests.find_active(kind, scope)
    if existing is not None and existing.state == STATE_RUNNING:
        return _notice(task.name, True, True, online)
    if kind == KIND_CHECK_NOW and online and _check_running(db):
        # The worker runs one check at a time and would refuse this one, so nothing is queued.
        return CHECK_RUNNING_MESSAGE, "warning"
    req = worker_requests.create(kind, scope, None, user.id)
    reused = existing is not None and existing.id == req.id
    return _notice(task.name, reused, req.state == STATE_RUNNING, online)


@router.get(
    constants.TASKS,
    summary="Scheduled tasks",
    description=(
        "The tasks page, where an Administrator sees when Mangarr's background jobs, such as the Library "
        "update check, last ran, how each run went, when they run next and what they recently wrote to the "
        "log, so a problem with them can be spotted and looked into."
    ),
)
def tasks_page(
    request: Request,
    db: Session = Depends(get_db),
    settings: SettingsSnapshot = Depends(get_settings),
) -> Response:
    return render(request, PAGE_TEMPLATE, _context(request, db, settings))


@router.get(
    TASKS_LIST,
    summary="Scheduled tasks list",
    description=(
        "Used by the tasks page to stay current while it is open, so new runs, their outcomes and new log "
        "lines show up without a reload."
    ),
)
def tasks_list(
    request: Request,
    db: Session = Depends(get_db),
    settings: SettingsSnapshot = Depends(get_settings),
) -> Response:
    return render(request, LIST_TEMPLATE, _context(request, db, settings))


@router.post(
    TASK_RUN,
    summary="Run a scheduled task now",
    description=(
        "Used by the Run now button of a task, so an Administrator can start a scheduled task straight away "
        "instead of waiting for its next run, for example to see whether a fix worked. The background worker "
        "runs it; the notification tells whether it was queued, is already queued or running, or starts once "
        "the worker is back online."
    ),
)
def run_task(
    request: Request,
    task_key: str = Path(description="Which scheduled task to start, as listed on the tasks page."),
    db: Session = Depends(get_db),
    services: AppServices = Depends(get_services),
    settings: SettingsSnapshot = Depends(get_settings),
    user: User = Depends(require_admin),
) -> Response:
    task = scheduled_tasks.get_task(task_key)
    if task is None:
        return error_response(request, 404, TASK_NOT_FOUND_MESSAGE, title="Task not found")
    message, level = _request_task(db, services, user, task)
    if not is_htmx(request):
        # Without htmx there is no swap target; the page's worker banner still shows an offline worker.
        return RedirectResponse(constants.TASKS, status_code=303)
    return render(request, LIST_TEMPLATE, _context(request, db, settings, notice=message, notice_level=level))
