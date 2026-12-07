"""Rename Worker_Requests: renames postponed while a job of the manga ran, and renames after a Title_Preference change."""
from __future__ import annotations

import logging
from typing import Any, Iterable, Optional

from sqlalchemy import select, update

from models.models import DownloadJob, Manga, WorkerRequest
from services import library_manage, worker_requests
from services.database_utils import run_write, session_scope
from services.errors import NotFoundError
from services.worker import registry

logger = logging.getLogger(__name__)

RENAMED_MESSAGE = "Renamed to {folder}."
UNCHANGED_MESSAGE = "The folder name was already up to date."
POSTPONED_MESSAGE = "A download of this manga is running. The rename runs when it ends."
MANGA_DELETED_MESSAGE = "The manga was deleted before it could be renamed."
NO_MANGA_MESSAGE = "The rename request does not name a manga."
RENAME_FAILED_MESSAGE = "The rename failed. The worker log has the details."


def _now(ctx: Any):
    clock = getattr(ctx, "clock", None)
    return clock.now() if clock is not None else None


def _manga_id(req: Any) -> Optional[int]:
    try:
        return int(req.scope)
    except (TypeError, ValueError):
        return None


def _job_running(manga_id: int) -> bool:
    query = select(DownloadJob.id).where(
        DownloadJob.manga_id == manga_id,
        DownloadJob.state.in_(library_manage.RUNNING_JOB_STATES),
    )
    with session_scope() as session:
        return session.scalars(query.limit(1)).first() is not None


def _claim(request_ids: list[int], now: Any) -> None:
    # Claimed first so a postponed result creates a new pending request instead of reusing one of these.
    values = {"state": worker_requests.STATE_RUNNING}
    if now is not None:
        values["updated_at"] = now
    run_write(
        lambda s: s.execute(
            update(WorkerRequest)
            .where(WorkerRequest.id.in_(request_ids), WorkerRequest.state == worker_requests.STATE_PENDING)
            .values(**values)
        )
    )


def _rename(manga_id: int) -> tuple[str, str]:
    try:
        outcome = library_manage.apply_rename(manga_id)
    except NotFoundError:
        return worker_requests.STATE_FAILED, MANGA_DELETED_MESSAGE
    except Exception:
        logger.exception("Rename of manga %s failed", manga_id)
        return worker_requests.STATE_FAILED, RENAME_FAILED_MESSAGE
    if outcome.status == library_manage.RENAME_RENAMED:
        return worker_requests.STATE_COMPLETED, RENAMED_MESSAGE.format(folder=outcome.folder)
    if outcome.status == library_manage.RENAME_POSTPONED:
        return worker_requests.STATE_COMPLETED, POSTPONED_MESSAGE
    return worker_requests.STATE_COMPLETED, UNCHANGED_MESSAGE


def _rename_and_finish(manga_id: int, requests: Iterable[Any], ctx: Any) -> None:
    requests = list(requests)
    _claim([req.id for req in requests], _now(ctx))
    state, message = _rename(manga_id)
    # One rename covers every request of the manga, because it always reads the latest Display_Title.
    for req in requests:
        worker_requests.finish(req, state, message, now=_now(ctx))


def handle_rename(req: Any, ctx: Any) -> None:
    """Rename the manga now, or leave the request running for the before-next-job hook while its job runs."""
    manga_id = _manga_id(req)
    if manga_id is None:
        worker_requests.finish(req, worker_requests.STATE_FAILED, NO_MANGA_MESSAGE, now=_now(ctx))
        return
    if _job_running(manga_id):
        # Returning it to pending would make the poll loop claim it again on every iteration.
        logger.info("Rename request %s waits for the running job of manga %s", req.id, manga_id)
        return
    _rename_and_finish(manga_id, [req], ctx)


def perform_pending_renames(ctx: Any = None) -> None:
    """Run every waiting rename while no job runs, so the next job downloads into the renamed folder."""
    query = (
        select(WorkerRequest)
        .where(
            WorkerRequest.kind == worker_requests.KIND_RENAME,
            WorkerRequest.state.in_(worker_requests.ACTIVE_STATES),
        )
        .order_by(WorkerRequest.created_at, WorkerRequest.id)
    )
    with session_scope() as session:
        waiting = list(session.scalars(query))
    by_manga: dict[Optional[int], list[Any]] = {}
    for req in waiting:
        by_manga.setdefault(_manga_id(req), []).append(req)
    for manga_id, requests in by_manga.items():
        try:
            if manga_id is None:
                for req in requests:
                    worker_requests.finish(req, worker_requests.STATE_FAILED, NO_MANGA_MESSAGE, now=_now(ctx))
            else:
                _rename_and_finish(manga_id, requests, ctx)
        except Exception:
            # One manga's failure must not hold back the others or the next job.
            logger.exception("Could not process the rename requests of manga %s", manga_id)


def rename_all_on_title_preference_change(old: Any, new: Any) -> None:
    """Rename every manga when the Title_Preference changes, because each Display_Title may change with it."""
    if old is None or getattr(old, "title_preference", None) == getattr(new, "title_preference", None):
        return
    with session_scope() as session:
        manga_ids = list(session.scalars(select(Manga.id).order_by(Manga.id)))
    for manga_id in manga_ids:
        try:
            # A manga with a running job gets a pending rename request, which the hook performs later.
            library_manage.apply_rename(manga_id)
        except NotFoundError:
            pass
        except Exception:
            logger.exception("Rename of manga %s after the Title_Preference change failed", manga_id)


registry.register_request_handler(worker_requests.KIND_RENAME, handle_rename)
registry.register_before_next_job(perform_pending_renames)
registry.register_settings_listener(rename_all_on_title_preference_change)
