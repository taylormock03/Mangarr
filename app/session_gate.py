"""Session resolution and authentication gate for the Web_App."""
from __future__ import annotations
from typing import Optional
from fastapi import FastAPI
from fastapi.responses import RedirectResponse, Response
from sqlalchemy import select
from starlette.concurrency import run_in_threadpool
from starlette.requests import Request
from starlette.types import ASGIApp, Receive, Scope, Send
from app.auth import resolve_session
from app.constants import HEALTH, SESSION_COOKIE_NAME
from app.dependencies import is_htmx
from models.models import User
from services.database_utils import session_scope
SIGN_IN_PATH = "/sign-in"
SETUP_PATH = "/setup"
STATIC_PATH = "/static"
# Health checks and assets must work before the first user exists, so they skip the setup redirect too.
ALWAYS_OPEN_PATHS = (STATIC_PATH, HEALTH)
ANONYMOUS_PATHS = (SIGN_IN_PATH, SETUP_PATH) + ALWAYS_OPEN_PATHS
def _under(path: str, prefixes: tuple[str, ...]) -> bool:
    return any(path == prefix or path.startswith(prefix + "/") for prefix in prefixes)
def _resolve(token: Optional[str]) -> tuple[Optional[User], Optional[str], bool]:
    """Return the signed-in user, their CSRF_Token and whether any user account exists."""
    with session_scope() as session:
        record = resolve_session(session, token)
        if record is not None:
            user = record.user
            # Detached so templates and routes can read it after this session closes.
            session.expunge(user)
            return user, record.csrf_token, True
        users_exist = session.scalar(select(User.id).limit(1)) is not None
        return None, None, users_exist
class SessionGateMiddleware:
    """Pure ASGI middleware so the gate also covers static files and unmatched paths."""
    def __init__(self, app: ASGIApp) -> None:
        self.app = app
    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        request = Request(scope)
        path = scope["path"]
        if _under(path, ALWAYS_OPEN_PATHS):
            request.state.user = None
            request.state.csrf_token = None
            await self.app(scope, receive, send)
            return
        # The database calls are synchronous, so they run off the event loop.
        user, csrf_token, users_exist = await run_in_threadpool(
            _resolve, request.cookies.get(SESSION_COOKIE_NAME)
        )
        request.state.user = user
        request.state.csrf_token = csrf_token
        response = None if user is not None else self._unauthenticated_response(request, path, users_exist)
        if response is not None:
            await response(scope, receive, send)
            return
        await self.app(scope, receive, send)
    @staticmethod
    def _unauthenticated_response(request: Request, path: str, users_exist: bool) -> Optional[Response]:
        target = SIGN_IN_PATH if users_exist else SETUP_PATH
        htmx = is_htmx(request)
        if not users_exist and not htmx and not _under(path, (SETUP_PATH,)):
            return RedirectResponse(SETUP_PATH, status_code=303)
        if _under(path, ANONYMOUS_PATHS):
            return None
        if htmx:
            # HX-Redirect makes htmx load the page instead of swapping an error in, so a poll after the
            # Session expires does not stack a notification every interval.
            return Response(status_code=401, headers={"HX-Redirect": target})
        return RedirectResponse(target, status_code=303)
def install(app: FastAPI) -> None:
    """Resolve the session cookie into ``request.state`` and stop anonymous requests outside the allowlist."""
    app.add_middleware(SessionGateMiddleware)
