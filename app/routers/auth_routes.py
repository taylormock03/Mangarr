"""Sign-in and sign-out pages."""
from __future__ import annotations

from typing import Optional

from fastapi import APIRouter, Form, Request
from fastapi.responses import RedirectResponse, Response
from sqlalchemy.orm import Session

from app import render
from app.auth import SESSION_LIFETIME, authenticate, create_session, invalidate_session
from app.constants import SESSION_COOKIE_NAME
from app.security import clear_pre_session_cookie, issue_pre_session_token, set_pre_session_cookie
from app.session_gate import SIGN_IN_PATH
from services.database_utils import run_write

router = APIRouter()

SIGN_OUT_PATH = "/sign-out"
SIGN_IN_TEMPLATE = "auth/sign_in.html"


def _cookie_attributes(request: Request) -> dict:
    # Clearing must repeat the attributes used to set the cookie, or some browsers keep it.
    return {
        "path": "/",
        "httponly": True,
        "samesite": "lax",
        "secure": request.app.state.config.secure_cookies,
    }


def set_session_cookie(request: Request, response: Response, token: str) -> None:
    """Put the Session_Token in the session cookie for as long as the Session lasts."""
    response.set_cookie(
        SESSION_COOKIE_NAME, token, max_age=int(SESSION_LIFETIME.total_seconds()), **_cookie_attributes(request)
    )


def _client_ip(request: Request) -> Optional[str]:
    return request.client.host if request.client else None


@router.get(
    SIGN_IN_PATH,
    summary="Show the sign-in form",
    description=(
        "The page every signed-out visitor is sent to, so only people with a Mangarr account can use the "
        "instance. Users who are already signed in go to the Library instead."
    ),
)
def sign_in_form(request: Request) -> Response:
    if getattr(request.state, "user", None) is not None:
        return RedirectResponse("/", status_code=303)
    token = issue_pre_session_token(request)
    response = render(request, SIGN_IN_TEMPLATE, {"username": ""})
    set_pre_session_cookie(request, response, token)
    return response


@router.post(
    SIGN_IN_PATH,
    summary="Sign in",
    description=(
        "Used by the sign-in form to start a Session for an active account, so the user stays signed in "
        "on this browser for up to 7 days. Every failure gets the same message, so the form does not "
        "reveal which accounts exist, and repeated failures for one username lock it out for a while to "
        "slow down password guessing."
    ),
)
def sign_in_submit(
    request: Request,
    username: str = Form("", description="Username of the account to sign in to."),
    password: str = Form("", description="Password of that account."),
) -> Response:
    ip = _client_ip(request)

    def sign_in(session: Session) -> tuple[Optional[str], Optional[str]]:
        # The attempt row and the new Session commit together, so the lockout count stays accurate.
        result = authenticate(session, username, password, ip=ip)
        if not result.success:
            return None, result.message
        token, _ = create_session(session, result.user.id, ip=ip)
        return token, None

    token, message = run_write(sign_in)
    if token is None:
        return render(request, SIGN_IN_TEMPLATE, {"username": username, "error": message})
    response = RedirectResponse("/", status_code=303)
    set_session_cookie(request, response, token)
    clear_pre_session_cookie(request, response)
    return response


@router.post(
    SIGN_OUT_PATH,
    summary="Sign out",
    description=(
        "Used by the sign-out button to end the current Session, so the session cookie on this browser "
        "can no longer be used even if it was copied. Other Sessions of the same account stay signed in."
    ),
)
def sign_out(request: Request) -> Response:
    token = request.cookies.get(SESSION_COOKIE_NAME)
    if token:
        run_write(lambda session: invalidate_session(session, token))
    response = RedirectResponse(SIGN_IN_PATH, status_code=303)
    response.delete_cookie(SESSION_COOKIE_NAME, **_cookie_attributes(request))
    return response
