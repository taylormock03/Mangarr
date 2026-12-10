"""Background_Worker handler for bulk-add Worker_Requests."""
from __future__ import annotations

import logging
from datetime import datetime
from typing import Optional

from app.validators import ValidationError
from models.models import WorkerRequest
from services import worker_requests
from services.database_utils import read_settings_snapshot
from services.errors import DatabaseBusyError, MangaDexError
from services.interfaces import WorkerContext
from services.library_add import OUTCOME_NOT_FOUND, PAYLOAD_MANGADEX_ID, add_manga
from services.worker.registry import register_request_handler

logger = logging.getLogger(__name__)

# Shown in the bulk-add status view as the failure reason.
MANGADEX_UNAVAILABLE_REASON = "MangaDex is unavailable. Please try again later."
DATABASE_BUSY_REASON = "The database was busy. Add this manga again."
ADD_FAILED_REASON = "The add failed. Add this manga again."


def _now(ctx: WorkerContext) -> Optional[datetime]:
    clock = getattr(ctx, "clock", None)
    return clock.now() if clock is not None else None


async def handle_bulk_add(req: WorkerRequest, ctx: WorkerContext) -> None:
    """Add the manga of one bulk-add request and finish the request with the outcome."""
    payload = req.payload or {}
    mangadex_id = payload.get(PAYLOAD_MANGADEX_ID)
    try:
        # Read per request, so a settings change made during a long bulk add applies to the rest.
        settings = read_settings_snapshot()
        result = await add_manga(
            mangadex_id,
            payload.get("user_id"),
            ctx.mangadex_client,
            settings,
            ctx.download_manager,
        )
    except ValidationError as exc:
        state, message = worker_requests.STATE_FAILED, exc.message
    except MangaDexError as exc:
        logger.warning("Bulk add of manga %s failed on MangaDex: %s", mangadex_id, exc)
        state, message = worker_requests.STATE_FAILED, MANGADEX_UNAVAILABLE_REASON
    except DatabaseBusyError:
        logger.warning("Bulk add of manga %s failed: the database is busy", mangadex_id)
        state, message = worker_requests.STATE_FAILED, DATABASE_BUSY_REASON
    except Exception:
        # One broken item must not stop the worker from processing the rest of the batch.
        logger.exception("Bulk add of manga %s failed", mangadex_id)
        state, message = worker_requests.STATE_FAILED, ADD_FAILED_REASON
    else:
        # Nothing was added, so the item counts as a failure for the batch.
        failed = result.outcome == OUTCOME_NOT_FOUND
        state = worker_requests.STATE_FAILED if failed else worker_requests.STATE_COMPLETED
        message = result.outcome
    worker_requests.finish(req, state, message, now=_now(ctx))


register_request_handler(worker_requests.KIND_BULK_ADD, handle_bulk_add)
