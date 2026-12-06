"""Web_App factory.

``create_app()`` builds the web side only. It never constructs a Scheduler, a job
runner, a Downloader or a Converter; those live in the Background_Worker.
"""
from __future__ import annotations

import logging
from pathlib import Path
from typing import Any, Mapping, Optional

import jinja2
from fastapi import FastAPI, Request
from fastapi.responses import Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

from app import constants
from app.dependencies import is_htmx
from app.validators import ValidationError
from config.settings import Settings
from services.errors import DatabaseBusyError, MangaDexError
from services.interfaces import AppServices

logger = logging.getLogger(__name__)

FRONTEND_DIR = Path(__file__).resolve().parent.parent / "frontend"
TEMPLATES_DIR = FRONTEND_DIR / "templates"
STATIC_DIR = FRONTEND_DIR / "static"

DATABASE_BUSY_MESSAGE = "The database is busy. Please retry."
MANGADEX_UNAVAILABLE_MESSAGE = "MangaDex is unavailable. Please try again later."
GENERIC_ERROR_MESSAGE = "Mangarr could not complete the request. Please try again."


def create_templates() -> Jinja2Templates:
    # Autoescape every template, not only *.html, because MangaDex text is untrusted.
    env = jinja2.Environment(
        loader=jinja2.FileSystemLoader(str(TEMPLATES_DIR)),
        autoescape=True,
    )
    env.globals["constants"] = constants
    return Jinja2Templates(env=env)


def render(
    request: Request,
    name: str,
    context: Optional[Mapping[str, Any]] = None,
    status_code: int = 200,
    headers: Optional[Mapping[str, str]] = None,
) -> Response:
    """Render a template with the signed-in user and CSRF token that base.html expects."""
    full_context = {
        "user": getattr(request.state, "user", None),
        "csrf_token": getattr(request.state, "csrf_token", None),
    }
    full_context.update(context or {})
    return request.app.state.templates.TemplateResponse(
        request, name, full_context, status_code=status_code, headers=headers
    )


def _error_response(request: Request, status_code: int, message: str, title: Optional[str] = None) -> Response:
    # HTMX swaps error bodies into #notifications, so it gets the bare notification partial.
    if is_htmx(request):
        return render(
            request, "partials/notification.html", {"message": message, "level": "error"}, status_code=status_code
        )
    return render(
        request, "error.html", {"status_code": status_code, "title": title, "message": message}, status_code=status_code
    )


async def _validation_error_handler(request: Request, exc: ValidationError) -> Response:
    if is_htmx(request):
        return _error_response(request, 422, exc.message)
    # A router opts in to redisplay by naming its form template before validating.
    template = getattr(request.state, "form_template", None)
    if template is None:
        return _error_response(request, 422, exc.message, title="Invalid input")
    context = dict(getattr(request.state, "form_context", None) or {})
    context["errors"] = {exc.field: exc.message}
    return render(request, template, context)


async def _database_busy_handler(request: Request, exc: DatabaseBusyError) -> Response:
    return _error_response(request, 503, DATABASE_BUSY_MESSAGE, title="Database busy")


async def _mangadex_error_handler(request: Request, exc: MangaDexError) -> Response:
    logger.warning("MangaDex request failed on %s %s: %s", request.method, request.url.path, exc)
    return _error_response(request, 503, MANGADEX_UNAVAILABLE_MESSAGE, title="MangaDex is unavailable")


async def _unhandled_error_handler(request: Request, exc: Exception) -> Response:
    # Only the path is logged: query strings can carry values that must stay out of logs.
    logger.error("Unhandled error on %s %s", request.method, request.url.path, exc_info=exc)
    return _error_response(request, 500, GENERIC_ERROR_MESSAGE)


def _include_routers(app: FastAPI) -> None:
    # Imported here so router modules can import from the fully initialised app package.
    from app.routers import (
        activity,
        auth_routes,
        checks,
        downloads,
        health,
        library_add,
        library_dashboard,
        library_manage,
        manga_detail,
        profile,
        search,
        settings_routes,
        setup,
        users,
    )

    for module in (
        setup,
        auth_routes,
        users,
        profile,
        search,
        library_add,
        library_dashboard,
        manga_detail,
        library_manage,
        downloads,
        activity,
        checks,
        settings_routes,
        health,
    ):
        app.include_router(module.router)


def create_app(config: Settings, services: AppServices) -> FastAPI:
    """Build the Web_App around ``config`` and the web-safe ``services``."""
    # Deferred for the same reason as the routers: these modules may import from the app package.
    from app import security, session_gate, worker_banner

    # The interactive API docs load assets from a CDN, which the same-origin CSP forbids.
    app = FastAPI(title="Mangarr", docs_url=None, redoc_url=None, openapi_url=None)
    app.state.config = config
    app.state.services = services
    app.state.templates = create_templates()

    app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")

    # The last middleware added runs first, so security headers wrap every other layer.
    worker_banner.install(app)
    session_gate.install(app)
    security.install(app)

    app.add_exception_handler(ValidationError, _validation_error_handler)
    app.add_exception_handler(DatabaseBusyError, _database_busy_handler)
    app.add_exception_handler(MangaDexError, _mangadex_error_handler)
    app.add_exception_handler(Exception, _unhandled_error_handler)

    _include_routers(app)
    return app
