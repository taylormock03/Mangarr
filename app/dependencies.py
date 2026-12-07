"""FastAPI dependencies shared by the routers."""
from __future__ import annotations

from typing import Iterator, Optional

from fastapi import Depends, HTTPException, Request
from sqlalchemy.orm import Session

from models.models import User
from services.database_utils import read_settings_snapshot, session_scope
from services.interfaces import AppServices, SettingsSnapshot


def get_db() -> Iterator[Session]:
    """Yield a database session that commits when the request succeeds and rolls back otherwise."""
    with session_scope() as session:
        yield session


def current_user(request: Request) -> Optional[User]:
    """Return the user the session gate resolved for this request, or None."""
    return getattr(request.state, "user", None)


class ForbiddenError(Exception):
    """A signed-in user lacks the role the requested route needs."""


def require_admin(user: Optional[User] = Depends(current_user)) -> User:
    # The session gate normally stops anonymous requests first; this keeps admin routes safe without it.
    if user is None:
        raise HTTPException(status_code=401)
    if not user.is_superuser:
        raise ForbiddenError()
    return user


def get_settings() -> SettingsSnapshot:
    # Read per request so a save in one Web_Worker reaches every worker without a restart.
    return read_settings_snapshot()


def get_services(request: Request) -> AppServices:
    return request.app.state.services


def is_htmx(request: Request) -> bool:
    return request.headers.get("HX-Request") == "true"
