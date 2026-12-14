"""Run-task Worker_Requests from the tasks page, and closing the task runs a stopped worker left open."""
from __future__ import annotations

import logging
from datetime import datetime
from typing import Any

from models.models import utc_now
from services import scheduled_tasks, worker_requests
from services.errors import DatabaseBusyError
from services.worker import registry
from services.worker.poller import cleanup_logger, cleanup_message, run_request_cleanup

logger = logging.getLogger(__name__)

UNKNOWN_TASK_MESSAGE = "Mangarr has no scheduled task called {scope}."
DATABASE_BUSY_MESSAGE = "The database is busy. Try again in a moment."
TASK_FAILED_MESSAGE = "The task did not finish. The worker log has the details."


def _now(ctx: Any) -> datetime:
    clock = getattr(ctx, "clock", None)
    return clock.now() if clock is not None else utc_now()


def handle_run_task(req: Any, ctx: Any) -> None:
    """Run the scheduled task named by the request's scope now and finish the request."""
    if req.scope != scheduled_tasks.TASK_REQUEST_CLEANUP:
        # The update check is started through a check-now request, so it never arrives here.
        state, message = worker_requests.STATE_FAILED, UNKNOWN_TASK_MESSAGE.format(scope=req.scope)
    else:
        try:
            deleted = run_request_cleanup(_now(ctx), scheduled_tasks.TRIGGER_MANUAL)
        except DatabaseBusyError:
            cleanup_logger.warning("Could not clean up old worker requests: the database is busy")
            state, message = worker_requests.STATE_FAILED, DATABASE_BUSY_MESSAGE
        except Exception:
            cleanup_logger.exception("Could not clean up old worker requests")
            state, message = worker_requests.STATE_FAILED, TASK_FAILED_MESSAGE
        else:
            state, message = worker_requests.STATE_COMPLETED, cleanup_message(deleted)
    worker_requests.finish(req, state, message, now=_now(ctx))


def recover_interrupted_runs(ctx: Any) -> None:
    """Mark the task runs the previous worker left running as interrupted."""
    try:
        interrupted = scheduled_tasks.mark_interrupted(_now(ctx))
    except Exception:
        # A failed startup hook stops the worker, which the run history is not worth.
        logger.warning("Could not mark interrupted scheduled task runs", exc_info=True)
        return
    if interrupted:
        logger.info("Marked %d interrupted scheduled task run(s)", interrupted)


registry.register_request_handler(worker_requests.KIND_RUN_TASK, handle_run_task)
registry.register_startup_recovery(recover_interrupted_runs)
