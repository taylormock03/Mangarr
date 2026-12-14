"""Resync Worker_Requests: refresh one manga, its titles and its main cover from MangaDex."""
from __future__ import annotations

import logging
from typing import Any, Optional

from services import worker_requests
from services.errors import MangaDexError, MangaDexNotFoundError, NotFoundError
from services.update_checker import MangaCheckResult
from services.worker import registry

logger = logging.getLogger(__name__)

RESYNCED_MESSAGE = "Resynced from MangaDex."
NEW_VOLUME_MESSAGE = "Found 1 new volume."
NEW_VOLUMES_MESSAGE = "Found {count} new volumes."
COVER_FAILED_MESSAGE = "The cover could not be downloaded, so the old one was kept."
MANGA_DELETED_MESSAGE = "The manga was deleted before it could be resynced."
NOT_ON_MANGADEX_MESSAGE = "MangaDex no longer lists this manga."
MANGADEX_FAILED_MESSAGE = "MangaDex could not be reached. Try again later."
RESYNC_FAILED_MESSAGE = "The resync did not finish. The worker log has the details."
NO_MANGA_MESSAGE = "The resync request does not name a manga."


def _now(ctx: Any):
    clock = getattr(ctx, "clock", None)
    return clock.now() if clock is not None else None


def _manga_id(req: Any) -> Optional[int]:
    try:
        return int(req.scope)
    except (TypeError, ValueError):
        return None


def result_message(result: MangaCheckResult) -> str:
    parts = [RESYNCED_MESSAGE]
    count = len(result.new_volumes)
    if count == 1:
        parts.append(NEW_VOLUME_MESSAGE)
    elif count > 1:
        parts.append(NEW_VOLUMES_MESSAGE.format(count=count))
    if result.cover_failed:
        parts.append(COVER_FAILED_MESSAGE)
    return " ".join(parts)


async def _resync(manga_id: int, ctx: Any) -> tuple[str, str]:
    try:
        result = await ctx.update_checker.resync(manga_id)
    except NotFoundError:
        return worker_requests.STATE_FAILED, MANGA_DELETED_MESSAGE
    except MangaDexNotFoundError as exc:
        logger.warning("Resync of manga %s failed: %s", manga_id, exc)
        return worker_requests.STATE_FAILED, NOT_ON_MANGADEX_MESSAGE
    except MangaDexError as exc:
        # Expected now and then, so no traceback.
        logger.warning("Resync of manga %s failed: %s", manga_id, exc)
        return worker_requests.STATE_FAILED, MANGADEX_FAILED_MESSAGE
    except Exception:
        logger.exception("Resync of manga %s failed", manga_id)
        return worker_requests.STATE_FAILED, RESYNC_FAILED_MESSAGE
    return worker_requests.STATE_COMPLETED, result_message(result)


async def handle_resync(req: Any, ctx: Any) -> None:
    """Resync the manga named by the request's scope and finish the request with the outcome.

    Awaited in the poll loop: one manga takes only a few MangaDex calls.
    """
    manga_id = _manga_id(req)
    if manga_id is None:
        state, message = worker_requests.STATE_FAILED, NO_MANGA_MESSAGE
    else:
        state, message = await _resync(manga_id, ctx)
    # A cancelled resync (worker stopping) leaves the request running, so startup recovery requeues it.
    worker_requests.finish(req, state, message, now=_now(ctx))


registry.register_request_handler(worker_requests.KIND_RESYNC, handle_resync)
