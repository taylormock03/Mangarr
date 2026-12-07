"""Setup_Wizard pages."""
from __future__ import annotations

from typing import Optional

from fastapi import APIRouter, Form, Request
from fastapi.responses import RedirectResponse, Response
from sqlalchemy import select, text
from sqlalchemy.orm import Session

from app import error_response, render
from app.auth import create_session, hash_password
from app.routers.auth_routes import set_session_cookie
from app.security import clear_pre_session_cookie, issue_pre_session_token, set_pre_session_cookie
from app.session_gate import SETUP_PATH
from app.validators import ValidationError, validate_password, validate_username
from models.models import User
from services.database_utils import run_write, session_scope

router = APIRouter()

SETUP_TEMPLATE = "auth/setup.html"
PASSWORDS_DIFFER_MESSAGE = "The passwords do not match."
SETUP_DONE_MESSAGE = "This page does not exist."


def _users_exist(session: Session) -> bool:
    return session.scalar(select(User.id).limit(1)) is not None


def _not_found(request: Request) -> Response:
    return error_response(request, 404, SETUP_DONE_MESSAGE, title="Page not found")


@router.get(
    SETUP_PATH,
    summary="Show the first-run setup form",
    description=(
        "Shown on the first start, before any account exists, so the person installing Mangarr can "
        "create the first Administrator and nobody can use the instance without signing in. Once any "
        "account exists the page no longer exists."
    ),
)
def setup_form(request: Request) -> Response:
    with session_scope() as session:
        if _users_exist(session):
            return _not_found(request)
    token = issue_pre_session_token(request)
    response = render(request, SETUP_TEMPLATE, {"username": ""})
    set_pre_session_cookie(request, response, token)
    return response


@router.post(
    SETUP_PATH,
    summary="Create the first Administrator",
    description=(
        "Used by the first-run setup form to create the first Administrator account and sign that "
        "person in, so they can go straight on to configure Mangarr. Refused once any account exists, "
        "so nobody can add a second Administrator this way."
    ),
)
def setup_submit(
    request: Request,
    username: str = Form("", description="Username of the first Administrator, used to sign in."),
    password: str = Form("", description="Password of the first Administrator, used to sign in."),
    password_confirm: str = Form(
        "", description="The password typed a second time, so a typing mistake cannot lock the Administrator out."
    ),
) -> Response:
    request.state.form_template = SETUP_TEMPLATE
    request.state.form_context = {"username": username}
    with session_scope() as session:
        if _users_exist(session):
            return _not_found(request)
    validate_username(username)
    validate_password(password)
    if password != password_confirm:
        raise ValidationError("password_confirm", PASSWORDS_DIFFER_MESSAGE)
    # Hashed outside the write so the slow bcrypt step does not hold the write lock.
    password_hash = hash_password(password)

    def create_admin(session: Session) -> Optional[str]:
        # The sqlite3 driver starts a transaction only at the first write, so a no-op write takes the
        # write lock before the check. A submission in another Web_Worker waits here until this one
        # commits, and its check then sees this Administrator.
        session.execute(text("UPDATE users SET id = id WHERE 0"))
        if _users_exist(session):
            return None
        user = User(
            username=username,
            # Setup asks for no email address; NULL keeps the address free for a later account.
            email=None,
            password_hash=password_hash,
            is_active=True,
            is_superuser=True,
        )
        session.add(user)
        session.flush()
        token, _ = create_session(session, user.id, ip=request.client.host if request.client else None)
        return token

    token = run_write(create_admin)
    if token is None:
        return _not_found(request)
    response = RedirectResponse("/", status_code=303)
    set_session_cookie(request, response, token)
    clear_pre_session_cookie(request, response)
    return response
