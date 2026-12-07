"""User_Admin pages (Administrators only)."""
from __future__ import annotations

from typing import Optional

from fastapi import APIRouter, Depends, Form, Path, Request
from fastapi.responses import Response
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app import auth, constants, error_response, render
from app.dependencies import get_db, is_htmx, require_admin
from app.validators import ValidationError, validate_email, validate_password, validate_username
from models.models import User

# Router-level, so no User_Admin route can be added without the Administrator check.
router = APIRouter(dependencies=[Depends(require_admin)])

USER_PATH = constants.USERS + "/{user_id}"
USER_PASSWORD_PATH = USER_PATH + "/password"
USER_DEACTIVATE_PATH = USER_PATH + "/deactivate"
USER_ACTIVATE_PATH = USER_PATH + "/activate"
USER_DELETE_PATH = USER_PATH + "/delete"
URLS = {
    "users": constants.USERS,
    "user": USER_PATH,
    "password": USER_PASSWORD_PATH,
    "deactivate": USER_DEACTIVATE_PATH,
    "activate": USER_ACTIVATE_PATH,
    "delete": USER_DELETE_PATH,
}

LIST_TEMPLATE = "admin/users.html"
TABLE_TEMPLATE = "admin/_user_list.html"
EDIT_TEMPLATE = "admin/user_edit.html"
DETAILS_FORM_TEMPLATE = "admin/_details_form.html"
PASSWORD_FORM_TEMPLATE = "admin/_password_form.html"
NOTIFICATION_TEMPLATE = "partials/notification.html"

ROLE_ADMIN = "admin"
ROLE_STANDARD = "standard"
ROLES = {ROLE_ADMIN: "Administrator", ROLE_STANDARD: "Standard user"}

USER_CREATED_MESSAGE = "Created {username}."
USER_UPDATED_MESSAGE = "Saved the changes to {username}."
PASSWORD_RESET_MESSAGE = "Reset the password of {username} and signed them out everywhere."
USER_DEACTIVATED_MESSAGE = "Deactivated {username} and signed them out everywhere."
USER_ACTIVATED_MESSAGE = "Reactivated {username}."
USER_DELETED_MESSAGE = "Deleted {username}. The manga they added stay in the Library."
LAST_ADMIN_MESSAGE = "At least one active Administrator is required."
USERNAME_IN_USE_MESSAGE = "That username is already in use."
EMAIL_IN_USE_MESSAGE = "That email address is already in use."
ROLE_INVALID_MESSAGE = "Choose Administrator or Standard user."
USER_NOT_FOUND_MESSAGE = "That user does not exist."

USER_ID_DESCRIPTION = "Id of the user account, as shown in the address of its edit page."
USERNAME_DESCRIPTION = "The name the user signs in with; it must not belong to another account."
EMAIL_DESCRIPTION = (
    "Optional contact address shown on the user's profile; it must not belong to another account."
)
ROLE_DESCRIPTION = (
    "\"admin\" gives the account the Administrator role, which can manage users and settings; "
    "\"standard\" gives the Standard_User role."
)
PASSWORD_DESCRIPTION = "The password the user signs in with from now on."


def _role(user: User) -> str:
    return ROLE_ADMIN if user.is_superuser else ROLE_STANDARD


def _list_context(db: Session) -> dict:
    users = db.scalars(select(User).order_by(func.lower(User.username), User.id)).all()
    return {"users": users, "roles": ROLES, "urls": URLS}


def _list_page(request: Request, db: Session, status_code: int = 200, **context) -> Response:
    return render(request, LIST_TEMPLATE, {**_list_context(db), **context}, status_code=status_code)


def _edit_page(request: Request, account: User, status_code: int = 200, **context) -> Response:
    values = {"username": account.username, "email": account.email or "", "role": _role(account)}
    full_context = {"account": account, "roles": ROLES, "urls": URLS, "values": values}
    full_context.update(context)
    return render(request, EDIT_TEMPLATE, full_context, status_code=status_code)


def _notification(request: Request, message: str, status_code: int) -> Response:
    return render(request, NOTIFICATION_TEMPLATE, {"message": message, "level": "error"}, status_code=status_code)


def _not_found(request: Request) -> Response:
    return error_response(request, 404, USER_NOT_FOUND_MESSAGE, title="User not found")


def _list_result(request: Request, db: Session, message: str, status_code: int = 200) -> Response:
    """Answer a list-page action: the refreshed list for HTMX, the whole page otherwise."""
    level = "success" if status_code < 400 else "error"
    if is_htmx(request):
        if level == "error":
            return _notification(request, message, status_code)
        return render(request, TABLE_TEMPLATE, {**_list_context(db), "notice": message, "notice_level": level})
    return _list_page(request, db, status_code, notice=message, notice_level=level)


def _check_details(username: str, email: str, role: str) -> tuple[Optional[str], dict[str, str]]:
    """Return the normalised email and every field error, so the form can show them all at once."""
    errors: dict[str, str] = {}
    try:
        validate_username(username)
    except ValidationError as exc:
        errors[exc.field] = exc.message
    email_value = None
    try:
        email_value = validate_email(email)
    except ValidationError as exc:
        errors[exc.field] = exc.message
    if role not in ROLES:
        errors["role"] = ROLE_INVALID_MESSAGE
    return email_value, errors


def _duplicates(db: Session, username: str, email: Optional[str], exclude_id: Optional[int] = None) -> dict[str, str]:
    errors: dict[str, str] = {}
    others = select(User.id).limit(1)
    if exclude_id is not None:
        others = others.where(User.id != exclude_id)
    if db.scalar(others.where(User.username == username)) is not None:
        errors["username"] = USERNAME_IN_USE_MESSAGE
    # Mail servers treat the domain, and in practice the local part, without regard to case.
    if email is not None and db.scalar(others.where(func.lower(User.email) == email.lower())) is not None:
        errors["email"] = EMAIL_IN_USE_MESSAGE
    return errors


def _flush_unique(db: Session, username: str, email: Optional[str], exclude_id: Optional[int] = None) -> dict:
    """Flush pending changes; a unique clash from a concurrent request becomes the same field errors."""
    try:
        db.flush()
    except IntegrityError:
        db.rollback()
        errors = _duplicates(db, username, email, exclude_id)
        if not errors:
            raise
        return errors
    return {}


def _active_admin_remains(db: Session) -> bool:
    # Counted after the change is flushed: SQLite serialises writers, so two Administrators
    # demoting each other at once cannot both see the other still active.
    count = db.scalar(
        select(func.count()).select_from(User).where(User.is_active.is_(True), User.is_superuser.is_(True))
    )
    return bool(count)


@router.get(
    constants.USERS,
    summary="List user accounts",
    description=(
        "The user management page, where an Administrator sees every account with its email address, role "
        "and whether it can sign in, and creates new accounts. Mangarr has no self-registration, so this is "
        "how new people get access."
    ),
)
def users_page(request: Request, db: Session = Depends(get_db)) -> Response:
    return _list_page(request, db)


@router.post(
    constants.USERS,
    summary="Create a user account",
    description=(
        "Used by the new-user form on the user management page. The account can sign in straight away with "
        "the initial password, which the Administrator passes on to its owner. A username or email address "
        "that already belongs to another account is rejected, naming the field in use."
    ),
)
def create_user(
    request: Request,
    username: str = Form(description=USERNAME_DESCRIPTION),
    email: str = Form("", description=EMAIL_DESCRIPTION),
    role: str = Form(description=ROLE_DESCRIPTION),
    password: str = Form(description="The initial password the new user signs in with."),
    db: Session = Depends(get_db),
) -> Response:
    values = {"username": username, "email": email, "role": role}
    email_value, errors = _check_details(username, email, role)
    try:
        validate_password(password)
    except ValidationError as exc:
        errors[exc.field] = exc.message
    status_code = 422
    if not errors:
        errors = _duplicates(db, username, email_value)
        status_code = 409
    if not errors:
        db.add(
            User(
                username=username,
                email=email_value,
                password_hash=auth.hash_password(password),
                is_active=True,
                is_superuser=role == ROLE_ADMIN,
            )
        )
        errors = _flush_unique(db, username, email_value)
    if errors:
        if is_htmx(request):
            return _notification(request, " ".join(errors.values()), status_code)
        return _list_page(request, db, status_code, errors=errors, values=values)
    return _list_result(request, db, USER_CREATED_MESSAGE.format(username=username))


@router.get(
    USER_PATH,
    summary="Show one user account for editing",
    description=(
        "The edit page an Administrator opens from the user list to change an account's username, email "
        "address or role, or to set a new password for a user who has forgotten theirs."
    ),
)
def edit_user_page(
    request: Request,
    user_id: int = Path(description=USER_ID_DESCRIPTION),
    db: Session = Depends(get_db),
) -> Response:
    account = db.get(User, user_id)
    if account is None:
        return _not_found(request)
    return _edit_page(request, account)


@router.post(
    USER_PATH,
    summary="Change a user account's username, email address or role",
    description=(
        "Used by the details form on a user's edit page. A username or email address that belongs to another "
        "account is rejected, naming the field in use, and demoting the last active Administrator is "
        "rejected so someone can always manage Mangarr."
    ),
)
def update_user(
    request: Request,
    user_id: int = Path(description=USER_ID_DESCRIPTION),
    username: str = Form(description=USERNAME_DESCRIPTION),
    email: str = Form("", description=EMAIL_DESCRIPTION),
    role: str = Form(description=ROLE_DESCRIPTION),
    db: Session = Depends(get_db),
) -> Response:
    account = db.get(User, user_id)
    if account is None:
        return _not_found(request)
    values = {"username": username, "email": email, "role": role}
    email_value, errors = _check_details(username, email, role)
    status_code = 422
    if not errors:
        errors = _duplicates(db, username, email_value, exclude_id=account.id)
        status_code = 409
    if not errors:
        account.username = username
        account.email = email_value
        account.is_superuser = role == ROLE_ADMIN
        errors = _flush_unique(db, username, email_value, exclude_id=user_id)
    if not errors and not _active_admin_remains(db):
        db.rollback()
        errors = {"role": LAST_ADMIN_MESSAGE}
    if errors:
        if is_htmx(request):
            return _notification(request, " ".join(errors.values()), status_code)
        # A rollback expired the row, so it is read again for the page.
        account = db.get(User, user_id)
        if account is None:
            return _not_found(request)
        return _edit_page(request, account, status_code, errors=errors, values=values)
    notice = USER_UPDATED_MESSAGE.format(username=username)
    if is_htmx(request):
        return render(
            request,
            DETAILS_FORM_TEMPLATE,
            {"account": account, "roles": ROLES, "urls": URLS, "values": values, "notice": notice,
             "notice_level": "success"},
        )
    return _edit_page(request, account, notice=notice, notice_level="success")


@router.post(
    USER_PASSWORD_PATH,
    summary="Reset a user account's password",
    description=(
        "Used by the reset-password form on a user's edit page, so an Administrator can let back in a user "
        "who has forgotten their password. The account is signed out everywhere, so anyone still using the "
        "old password's sessions loses access."
    ),
)
def reset_password(
    request: Request,
    user_id: int = Path(description=USER_ID_DESCRIPTION),
    password: str = Form(description=PASSWORD_DESCRIPTION),
    db: Session = Depends(get_db),
) -> Response:
    account = db.get(User, user_id)
    if account is None:
        return _not_found(request)
    try:
        validate_password(password)
    except ValidationError as exc:
        if is_htmx(request):
            return _notification(request, exc.message, 422)
        return _edit_page(request, account, 422, password_errors={exc.field: exc.message})
    account.password_hash = auth.hash_password(password)
    auth.invalidate_user_sessions(db, account.id)
    db.flush()
    notice = PASSWORD_RESET_MESSAGE.format(username=account.username)
    if is_htmx(request):
        return render(
            request,
            PASSWORD_FORM_TEMPLATE,
            {"account": account, "urls": URLS, "notice": notice, "notice_level": "success"},
        )
    return _edit_page(request, account, notice=notice, notice_level="success")


@router.post(
    USER_DEACTIVATE_PATH,
    summary="Deactivate a user account",
    description=(
        "Used by the Deactivate button on the user list to stop an account signing in while keeping it for "
        "later. The account is signed out everywhere straight away. Deactivating the last active "
        "Administrator is rejected so someone can always manage Mangarr."
    ),
)
def deactivate_user(
    request: Request,
    user_id: int = Path(description=USER_ID_DESCRIPTION),
    db: Session = Depends(get_db),
) -> Response:
    account = db.get(User, user_id)
    if account is None:
        return _not_found(request)
    username = account.username
    account.is_active = False
    db.flush()
    if not _active_admin_remains(db):
        db.rollback()
        return _list_result(request, db, LAST_ADMIN_MESSAGE, 409)
    auth.invalidate_user_sessions(db, account.id)
    return _list_result(request, db, USER_DEACTIVATED_MESSAGE.format(username=username))


@router.post(
    USER_ACTIVATE_PATH,
    summary="Reactivate a user account",
    description=(
        "Used by the Reactivate button on the user list to let a deactivated account sign in again with its "
        "existing password."
    ),
)
def activate_user(
    request: Request,
    user_id: int = Path(description=USER_ID_DESCRIPTION),
    db: Session = Depends(get_db),
) -> Response:
    account = db.get(User, user_id)
    if account is None:
        return _not_found(request)
    account.is_active = True
    db.flush()
    return _list_result(request, db, USER_ACTIVATED_MESSAGE.format(username=account.username))


@router.post(
    USER_DELETE_PATH,
    summary="Delete a user account",
    description=(
        "Used by the Delete button on the user list to remove an account for good, together with its "
        "sessions and its search and view history. Manga the user added stay in the shared Library. "
        "Deleting the last active Administrator is rejected so someone can always manage Mangarr."
    ),
)
def delete_user(
    request: Request,
    user_id: int = Path(description=USER_ID_DESCRIPTION),
    db: Session = Depends(get_db),
) -> Response:
    account = db.get(User, user_id)
    if account is None:
        return _not_found(request)
    username = account.username
    # The ORM cascade removes sessions and history; manga are not cascaded, so they lose only the link.
    db.delete(account)
    db.flush()
    if not _active_admin_remains(db):
        db.rollback()
        return _list_result(request, db, LAST_ADMIN_MESSAGE, 409)
    return _list_result(request, db, USER_DELETED_MESSAGE.format(username=username))
