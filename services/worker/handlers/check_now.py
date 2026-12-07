"""Check-now Worker_Requests: start an Update_Checker run through the Scheduler."""
from __future__ import annotations

import asyncio
import logging
from typing import Any, Optional, Set

from services import worker_requests
from services.scheduler import CheckAlreadyRunningError
from services.worker import registry

logger = logging.getLogger(__name__)

LIBRARY_CHECK_FINISHED_MESSAGE = "The Library check finished."
MANGA_CHECK_FINISHED_MESSAGE = "The check finished."
CHECK_FAILED_MESSAGE = "The check did not finish. The worker log has the details."

# The event loop keeps only weak references to tasks, so a run could be collected mid-check.
_runs: Set["asyncio.Task[None]"] = set()


def _scope(req: Any) -> Optional[int]:
    # Stored as text by worker_requests; None means the whole Library.
    return None if req.scope is None else int(req.scope)


def _now(ctx: Any):
    clock = getattr(ctx, "clock", None)
    return clock.now() if clock is not None else None


async def _run_check(req: Any, ctx: Any) -> None:
    try:
        scope = _scope(req)
        await ctx.scheduler.run_now(scope)
    except CheckAlreadyRunningError as exc:
        state, message = worker_requests.STATE_FAILED, str(exc)
    except Exception:
        logger.exception("Check-now request %s failed", req.id)
        state, message = worker_requests.STATE_FAILED, CHECK_FAILED_MESSAGE
    else:
        state = worker_requests.STATE_COMPLETED
        message = LIBRARY_CHECK_FINISHED_MESSAGE if scope is None else MANGA_CHECK_FINISHED_MESSAGE
    # A cancelled run (worker stopping) leaves the request running, so startup recovery requeues it.
    worker_requests.finish(req, state, message, now=_now(ctx))


def _run_done(task: "asyncio.Task[None]") -> None:
    _runs.discard(task)
    if not task.cancelled() and task.exception() is not None:
        # Recording the result failed; the request stays running until the next worker start.
        logger.error("Could not record the check-now result", exc_info=task.exception())


def handle_check_now(req: Any, ctx: Any) -> None:
    """Start the check in the background and finish ``req`` when it ends.

    A Library check can take minutes, and awaiting it here would hold up the poll loop.
    """
    task = asyncio.get_running_loop().create_task(_run_check(req, ctx))
    _runs.add(task)
    task.add_done_callback(_run_done)


registry.register_request_handler(worker_requests.KIND_CHECK_NOW, handle_check_now)
