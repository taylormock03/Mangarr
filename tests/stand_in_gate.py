"""Resolves the test client's session cookie into ``request.state`` the way the session gate does.

Tests of routes that need a signed-in user install it so they do not depend on the real
gate. Once the real gate runs, it resolves the same session and sets the same values.
"""
from __future__ import annotations

from fastapi import FastAPI
from sqlalchemy import select
from starlette.requests import Request
from starlette.types import ASGIApp, Receive, Scope, Send

from app.constants import SESSION_COOKIE_NAME
from models.models import User, UserSession
from tests.fixtures.web import hash_session_token


class StandInSessionGate:
    def __init__(self, app: ASGIApp, session_factory) -> None:
        self.app = app
        self.session_factory = session_factory

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "http":
            token = Request(scope).cookies.get(SESSION_COOKIE_NAME)
            if token:
                self._resolve(scope, token)
        await self.app(scope, receive, send)

    def _resolve(self, scope: Scope, token: str) -> None:
        with self.session_factory() as session:
            row = session.execute(
                select(User, UserSession.csrf_token)
                .join(UserSession, UserSession.user_id == User.id)
                .where(UserSession.token_hash == hash_session_token(token))
            ).first()
            if row is None:
                return
            user, csrf_token = row
            session.expunge(user)
        state = scope.setdefault("state", {})
        state["user"] = user
        state["csrf_token"] = csrf_token


def install(app: FastAPI, session_factory) -> None:
    # Added last, so it runs before every middleware the app factory installed.
    app.add_middleware(StandInSessionGate, session_factory=session_factory)
