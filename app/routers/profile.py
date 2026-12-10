"""The signed-in user's profile and password change."""
from __future__ import annotations

from typing import Optional

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import Response
from sqlalchemy.orm import Session

from app import auth, constants, render
from app.dependencies import current_user, get_db, is_htmx
from app.validators import ValidationError, validate_password
from models.models import User

router = APIRouter()

PASSWORD_PATH = constants.PROFILE + "/password"
PAGE_TEMPLATE = "profile/index.html"
FORM_TEMPLATE = "profile/_password_form.html"

ADMINISTRATOR_ROLE = "Administrator"
STANDARD_ROLE = "Standard user"
PASSWORD_CHANGED_MESSAGE = "Password changed. Your other sessions have been signed out."
WRONG_CURRENT_PASSWORD_MESSAGE = "The current password is incorrect."
PASSWORD_MISMATCH_MESSAGE = "The new passwords do not match."


def _require_user(user: Optional[User] = Depends(current_user)) -> User:
    # The session gate normally stops anonymous requests first; this keeps the page safe without it.
    if user is None:
        raise HTTPException(status_code=401)
    return user


def _page(request: Request, user: User, status_code: int = 200, **context) -> Response:
    return render(
        request,
        PAGE_TEMPLATE,
        {
            "profile": user,
            "role": ADMINISTRATOR_ROLE if user.is_superuser else STANDARD_ROLE,
            "password_url": PASSWORD_PATH,
            **context,
        },
        status_code=status_code,
    )


def _rejected(request: Request, user: User, status_code: int, field: str, message: str) -> Response:
    if is_htmx(request):
        # The form stays as typed so the user can correct it; the error lands in #notifications.
        return render(
            request, "partials/notification.html", {"message": message, "level": "error"}, status_code=status_code
        )
    return _page(request, user, status_code=status_code, errors={field: message})


@router.get(
    constants.PROFILE,
    summary="Show the signed-in user's profile",
    description=(
        "The profile page, where any signed-in user sees the username, email address and role of their own "
        "account and can change their own password without asking an Administrator."
    ),
)
def profile_page(request: Request, user: User = Depends(_require_user)) -> Response:
    return _page(request, user)


@router.post(
    PASSWORD_PATH,
    summary="Change the signed-in user's password",
    description=(
        "Used by the password form on the profile page so users can keep their own account secure. The "
        "current password is required so that someone using an unattended signed-in browser cannot take "
        "over the account. A successful change signs the account out everywhere except the browser that "
        "made the change, so anyone holding an old session loses access."
    ),
)
def change_password(
    request: Request,
    current_password: str = Form(
        description="The account's present password, proving the request comes from the account owner."
    ),
    new_password: str = Form(description="The password the account signs in with from now on."),
    confirm_password: str = Form(
        description="The new password typed a second time, so a typing mistake cannot lock the user out."
    ),
    user: User = Depends(_require_user),
    db: Session = Depends(get_db),
) -> Response:
    # The user on request.state may be detached or stale, so check against the stored row.
    account = db.get(User, user.id)
    if account is None:
        raise HTTPException(status_code=401)
    if not auth.verify_password(current_password, account.password_hash):
        return _rejected(request, account, 400, "current_password", WRONG_CURRENT_PASSWORD_MESSAGE)
    try:
        validate_password(new_password)
    except ValidationError as exc:
        return _rejected(request, account, 422, "new_password", exc.message)
    if new_password != confirm_password:
        return _rejected(request, account, 422, "confirm_password", PASSWORD_MISMATCH_MESSAGE)

    account.password_hash = auth.hash_password(new_password)
    auth.invalidate_user_sessions(db, account.id, keep_token=request.cookies.get(constants.SESSION_COOKIE_NAME))
    db.flush()

    if is_htmx(request):
        return render(
            request,
            FORM_TEMPLATE,
            {"password_url": PASSWORD_PATH, "notice": PASSWORD_CHANGED_MESSAGE, "notice_level": "success"},
        )
    return _page(request, account, notice=PASSWORD_CHANGED_MESSAGE, notice_level="success")
