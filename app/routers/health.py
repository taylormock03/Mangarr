"""The health endpoint."""
from __future__ import annotations

import logging
from datetime import datetime, timezone

from fastapi import APIRouter
from fastapi.responses import JSONResponse
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError

from app import constants
from services.database_utils import session_scope
from services.worker_status import get_worker_status

logger = logging.getLogger(__name__)

router = APIRouter()


@router.get(
    constants.HEALTH,
    summary="Health check",
    description=(
        "Used by the container health check and by monitoring tools to tell whether Mangarr can serve "
        "requests. The status code reflects whether the database answers, since nothing works without it. "
        "The body also says whether the background worker is online, so a monitor can alert when downloads "
        "and checks stop progressing while the web pages still work."
    ),
)
def health() -> JSONResponse:
    """Report database reachability in the status code and the worker status in the body."""
    database_ok = False
    worker_online = False
    try:
        with session_scope() as session:
            session.execute(text("SELECT 1"))
            database_ok = True
            # A failed heartbeat read must not turn a reachable database into a 503.
            try:
                worker_online = get_worker_status(session, datetime.now(timezone.utc)).online
            except SQLAlchemyError:
                logger.warning("Could not read the worker heartbeat", exc_info=True)
                session.rollback()
    except (SQLAlchemyError, RuntimeError):
        # RuntimeError covers a session factory that was never initialised.
        logger.warning("Health check could not reach the database", exc_info=True)
    return JSONResponse(
        {
            "status": "ok" if database_ok else "unavailable",
            "database": "reachable" if database_ok else "unreachable",
            "worker": "online" if worker_online else "offline",
        },
        status_code=200 if database_ok else 503,
    )
