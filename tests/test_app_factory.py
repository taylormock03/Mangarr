"""Unit tests for the Web_App factory: router registration, error mapping and live settings."""
import importlib
import logging
import pkgutil
import sqlite3

import jinja2
import pytest
from fastapi import Depends, FastAPI, Request
from fastapi.testclient import TestClient
from sqlalchemy import func, select
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session

import app.routers
from app import DATABASE_BUSY_MESSAGE, GENERIC_ERROR_MESSAGE, create_app
from app.constants import SESSION_COOKIE_NAME
from app.dependencies import get_db, get_settings
from app.validators import ValidationError
from models.models import AppSettings, User
from services.database_utils import run_write
from services.errors import DatabaseBusyError
from tests.fixtures.web import TEST_SECRET_KEY, create_signed_in_user

ROUTER_MODULES = (
    "setup",
    "auth_routes",
    "users",
    "profile",
    "search",
    "library_add",
    "library_dashboard",
    "manga_detail",
    "library_manage",
    "downloads",
    "activity",
    "checks",
    "settings_routes",
    "health",
)

HTMX = {"HX-Request": "true"}
SECRET_DETAIL = "secret-detail-7f3a"
FORM_TEMPLATE = "test_form.html"


def _locked_error():
    return OperationalError("UPDATE app_settings", {}, sqlite3.OperationalError("database is locked"))


@pytest.fixture
def probe_app(web_app, db_session_factory):
    """The real app plus routes that raise each mapped error."""
    # Routers do not exist yet, so a stand-in form template exercises the redisplay path.
    env = web_app.state.templates.env
    env.loader = jinja2.ChoiceLoader(
        [
            env.loader,
            jinja2.DictLoader(
                {FORM_TEMPLATE: "<form>value={{ value }} error={{ errors.username }}</form>"}
            ),
        ]
    )

    @web_app.post("/probe/validation")
    def validation(request: Request):
        raise ValidationError("username", "Username is <not> valid.")

    @web_app.post("/probe/form")
    def form(request: Request):
        request.state.form_template = FORM_TEMPLATE
        request.state.form_context = {"value": "<script>x</script>"}
        raise ValidationError("username", "Username is too short.")

    @web_app.post("/probe/validation-after-write")
    def validation_after_write(session: Session = Depends(get_db)):
        session.add(User(username="half-written", email="half@example.test", password_hash="x"))
        session.flush()
        raise ValidationError("username", "Username is too short.")

    @web_app.post("/probe/busy")
    def busy():
        def always_locked(session):
            raise _locked_error()

        run_write(always_locked)

    @web_app.get("/probe/boom")
    def boom():
        raise RuntimeError(SECRET_DETAIL)

    @web_app.get("/probe/settings")
    def settings(snapshot=Depends(get_settings)):
        return {"default_format": snapshot.default_format, "revision": snapshot.revision}

    return web_app


def _save_settings(session_factory, **values):
    with session_factory() as session:
        row = session.get(AppSettings, 1)
        for name, value in values.items():
            setattr(row, name, value)
        row.revision += 1
        session.commit()


def test_create_app_registers_every_router_module(monkeypatch, db_session_factory, web_config, web_services):
    registered = []
    real_include_router = FastAPI.include_router

    def recording_include_router(self, router, *args, **kwargs):
        registered.append(router)
        return real_include_router(self, router, *args, **kwargs)

    # The routers are still empty, so app.routes cannot show which ones were included.
    monkeypatch.setattr(FastAPI, "include_router", recording_include_router)
    create_app(web_config, web_services, secret_key=TEST_SECRET_KEY)

    for name in ROUTER_MODULES:
        module = importlib.import_module(f"app.routers.{name}")
        assert any(router is module.router for router in registered), f"app.routers.{name} is not registered"

    # A router module added later must not be forgotten in the factory.
    for info in pkgutil.iter_modules(app.routers.__path__):
        module = importlib.import_module(f"app.routers.{info.name}")
        if hasattr(module, "router"):
            assert any(router is module.router for router in registered), f"app.routers.{info.name} is not registered"


def test_api_docs_are_not_served(web_client):
    # Signed in, so the session gate lets the request reach routing.
    client = web_client()
    for path in ("/docs", "/redoc", "/openapi.json"):
        assert client.get(path).status_code == 404


def test_validation_error_on_htmx_request_returns_422_notification(probe_app, web_client):
    response = web_client().post("/probe/validation", headers=HTMX)

    assert response.status_code == 422
    assert "Username is &lt;not&gt; valid." in response.text
    # HTMX swaps the body into the notifications area, so it must not be a whole page.
    assert "<html" not in response.text


def test_validation_error_on_full_page_redisplays_form_with_field_error(probe_app, web_client):
    response = web_client().post("/probe/form")

    assert response.status_code == 200
    assert "error=Username is too short." in response.text
    assert "value=&lt;script&gt;x&lt;/script&gt;" in response.text


def test_validation_error_on_htmx_request_returns_422_even_when_form_is_named(probe_app, web_client):
    response = web_client().post("/probe/form", headers=HTMX)

    assert response.status_code == 422
    assert "Username is too short." in response.text
    assert "<form>" not in response.text


def test_validation_error_on_full_page_without_form_shows_invalid_input_page(probe_app, web_client):
    response = web_client().post("/probe/validation")

    assert response.status_code == 422
    assert "<html" in response.text
    assert "Invalid input" in response.text
    assert "Username is &lt;not&gt; valid." in response.text


def test_validation_error_leaves_stored_data_unchanged(probe_app, web_client, db_session_factory):
    response = web_client().post("/probe/validation-after-write", headers=HTMX)

    assert response.status_code == 422
    with db_session_factory() as session:
        assert session.scalar(select(func.count()).select_from(User).where(User.username == "half-written")) == 0


@pytest.mark.parametrize("headers", [HTMX, {}], ids=["htmx", "full-page"])
def test_database_busy_asks_user_to_retry(probe_app, web_client, headers):
    response = web_client().post("/probe/busy", headers=headers)

    assert response.status_code == 503
    assert DATABASE_BUSY_MESSAGE in response.text
    assert "retry" in DATABASE_BUSY_MESSAGE.lower()


def test_database_busy_error_raised_directly_is_mapped(web_app, web_client):
    @web_app.get("/probe/busy-direct")
    def busy_direct():
        raise DatabaseBusyError("locked")

    response = web_client().get("/probe/busy-direct")

    assert response.status_code == 503
    assert DATABASE_BUSY_MESSAGE in response.text


def test_unhandled_error_shows_generic_page_without_stack_trace(probe_app, web_client, caplog):
    client = web_client(raise_server_exceptions=False)

    with caplog.at_level(logging.ERROR):
        response = client.get("/probe/boom")

    assert response.status_code == 500
    assert "<html" in response.text
    assert GENERIC_ERROR_MESSAGE in response.text
    for leak in (SECRET_DETAIL, "Traceback", "RuntimeError", 'File "'):
        assert leak not in response.text
    # The detail belongs in the log, so the operator can still diagnose the failure.
    logged = [record for record in caplog.records if record.exc_info and SECRET_DETAIL in str(record.exc_info[1])]
    assert logged, "the unhandled error was not logged with its exception"
    assert "/probe/boom" in logged[0].getMessage()


def test_unhandled_error_on_htmx_request_returns_generic_notification(probe_app, web_client):
    response = web_client(raise_server_exceptions=False).get("/probe/boom", headers=HTMX)

    assert response.status_code == 500
    assert "<html" not in response.text
    assert GENERIC_ERROR_MESSAGE in response.text
    assert SECRET_DETAIL not in response.text
    assert "Traceback" not in response.text


def test_settings_are_read_fresh_on_every_request(probe_app, web_client, db_session_factory):
    client = web_client()
    before = client.get("/probe/settings").json()

    _save_settings(db_session_factory, default_format="mobi")

    after = client.get("/probe/settings").json()
    assert before["default_format"] == "epub"
    assert after == {"default_format": "mobi", "revision": before["revision"] + 1}


def test_settings_save_reaches_every_web_worker(db_session_factory, web_config, web_services):
    # Two apps over one database stand in for two Web_Worker processes.
    workers = [create_app(web_config, web_services, secret_key=TEST_SECRET_KEY) for _ in range(2)]
    for worker in workers:

        @worker.get("/probe/settings")
        def settings(snapshot=Depends(get_settings)):
            return {"default_format": snapshot.default_format}

    _, token, _ = create_signed_in_user(db_session_factory)
    clients = [TestClient(worker, cookies={SESSION_COOKIE_NAME: token}) for worker in workers]
    try:
        assert [c.get("/probe/settings").json()["default_format"] for c in clients] == ["epub", "epub"]
        _save_settings(db_session_factory, default_format="cbz")
        assert [c.get("/probe/settings").json()["default_format"] for c in clients] == ["cbz", "cbz"]
    finally:
        for client in clients:
            client.close()
