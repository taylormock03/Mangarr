"""Background_Worker offline banner for signed-in pages."""
from __future__ import annotations
import logging
from datetime import datetime, timezone
from typing import Any, Optional
from fastapi import FastAPI, Request
from fastapi.responses import Response
from sqlalchemy.exc import SQLAlchemyError
from app import render
from services.database_utils import session_scope
from services.interfaces import WorkerStatus
from services.worker_status import get_worker_status
logger = logging.getLogger(__name__)
WORKER_BANNER_PATH = "/partials/worker-banner"
WORKER_BANNER_TEMPLATE = "partials/worker_banner.html"
WORKER_BANNER_REFRESH_SECONDS = 30
def _read_worker_status() -> Optional[WorkerStatus]:
    try:
        with session_scope() as session:
            return get_worker_status(session, datetime.now(timezone.utc))
    except (SQLAlchemyError, RuntimeError):
        # Error pages render through here too, so a database fault must not break them.
        logger.warning("Could not read the worker heartbeat for the banner", exc_info=True)
        return None
def _worker_status_for(request: Request) -> Optional[WorkerStatus]:
    # Cached so the banner route and the template it renders read the heartbeat once.
    if not hasattr(request.state, "worker_status"):
        request.state.worker_status = _read_worker_status()
    return request.state.worker_status
def _is_signed_in(request: Request) -> bool:
    return getattr(request.state, "user", None) is not None
def _banner_context(request: Request) -> dict[str, Any]:
    if not _is_signed_in(request):
        return {}
    return {
        "worker_status": _worker_status_for(request),
        "worker_banner_url": WORKER_BANNER_PATH,
        "worker_banner_refresh_seconds": WORKER_BANNER_REFRESH_SECONDS,
    }
def worker_banner(request: Request) -> Response:
    """Render the banner partial that signed-in pages poll."""
    if _is_signed_in(request) and _worker_status_for(request) is None:
        # A 204 makes htmx keep the banner it already shows instead of guessing a state.
        return Response(status_code=204)
    return render(request, WORKER_BANNER_TEMPLATE)
def install(app: FastAPI) -> None:
    """Add the worker status to signed-in template contexts and register the banner route."""
    app.state.templates.context_processors.append(_banner_context)
    app.add_api_route(
        WORKER_BANNER_PATH,
        worker_banner,
        methods=["GET"],
        include_in_schema=False,
        summary="Background worker status banner",
        description=(
            "Polled by every signed-in page so users notice when the background worker is offline, "
            "because downloads, checks and other queued work make no progress until it returns."
        ),
    )
