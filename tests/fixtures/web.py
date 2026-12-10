"""Web client fixture: the real app factory wired to fakes and a temporary database.

``web_client`` is a factory so one test can hold several signed-in users::

    admin = web_client()               # Administrator
    reader = web_client(STANDARD)      # Standard_User
    anonymous = web_client(None)       # no session cookie
"""
from __future__ import annotations

import hashlib
import secrets
from datetime import timedelta
from typing import Any, Optional

import bcrypt
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app import create_app
from app.constants import CSRF_HEADER_NAME, SESSION_COOKIE_NAME
from config.settings import Settings, load_settings
from models.models import User, UserSession, utc_now
from services import worker_requests
from services.interfaces import AppServices
from tests.fakes import FakeCoverCache, FakeDownloadQueue, FakeMangaDexClient

ADMIN = "admin"
STANDARD = "standard"
TEST_PASSWORD = "mangarr-test-password"
# Stands in for the Secret_Key that create_web_app() loads from the Data_Directory.
TEST_SECRET_KEY = b"mangarr-test-secret-key-0123456789"
SESSION_LIFETIME = timedelta(days=7)


class WebClient(TestClient):
    """A TestClient that remembers who it is signed in as."""

    user: Optional[User] = None
    session_token: Optional[str] = None
    csrf_token: Optional[str] = None
    password: Optional[str] = None


def hash_session_token(token: str) -> str:
    # Must match how the Auth_Service stores tokens, or the session gate will not find the row.
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def create_signed_in_user(session_factory, role: str = ADMIN, username: Optional[str] = None, **user_fields: Any):
    """Insert an active user with a valid session; return ``(user, raw_token, csrf_token)``."""
    if role not in (ADMIN, STANDARD):
        raise ValueError(f"unknown role {role!r}; use {ADMIN!r} or {STANDARD!r}")
    token = secrets.token_urlsafe(32)
    csrf_token = secrets.token_urlsafe(32)
    # Naive UTC, matching the model column defaults.
    now = utc_now()
    with session_factory() as session:
        username = username or f"{role}-{secrets.token_hex(4)}"
        user = User(
            username=username,
            email=f"{username}@example.test",
            # Minimum cost keeps the suite fast; the hash format is what the real code checks.
            password_hash=bcrypt.hashpw(TEST_PASSWORD.encode("utf-8"), bcrypt.gensalt(rounds=4)).decode("ascii"),
            is_active=True,
            is_superuser=role == ADMIN,
        )
        for name, value in user_fields.items():
            setattr(user, name, value)
        session.add(user)
        session.flush()
        session.add(
            UserSession(
                user_id=user.id,
                token_hash=hash_session_token(token),
                csrf_token=csrf_token,
                ip_address="testclient",
                is_valid=True,
                expires_at=now + SESSION_LIFETIME,
            )
        )
        session.commit()
        session.expunge(user)
    return user, token, csrf_token


@pytest.fixture
def web_config(tmp_dir) -> Settings:
    # An explicit environment so the developer's MANGARR_* variables cannot leak in.
    return load_settings({"MANGARR_DATA_DIR": str(tmp_dir)})


@pytest.fixture
def web_services() -> AppServices:
    return AppServices(
        mangadex_client=FakeMangaDexClient(),
        cover_cache=FakeCoverCache(),
        download_queue=FakeDownloadQueue(),
        worker_requests=worker_requests,
    )


@pytest.fixture
def web_app(db_session_factory, web_config, web_services) -> FastAPI:
    return create_app(web_config, web_services, secret_key=TEST_SECRET_KEY)


@pytest.fixture
def web_client(web_app, db_session_factory):
    """Factory returning a ``WebClient`` signed in as ``role`` (``None`` for no session)."""
    clients: list[WebClient] = []

    def build(
        role: Optional[str] = ADMIN,
        *,
        username: Optional[str] = None,
        raise_server_exceptions: bool = True,
        **user_fields: Any,
    ) -> WebClient:
        client = WebClient(web_app, raise_server_exceptions=raise_server_exceptions)
        clients.append(client)
        if role is not None:
            user, token, csrf_token = create_signed_in_user(db_session_factory, role, username, **user_fields)
            client.cookies.set(SESSION_COOKIE_NAME, token)
            client.headers[CSRF_HEADER_NAME] = csrf_token
            client.user = user
            client.session_token = token
            client.csrf_token = csrf_token
            client.password = TEST_PASSWORD
        return client

    yield build
    for client in clients:
        client.close()
