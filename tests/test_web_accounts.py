"""Account pages end to end: first-run setup, sign-in and sign-out, User_Admin access, the profile
password change and the security headers, through the real app factory and session gate."""
from __future__ import annotations

import hmac
import re
import secrets
import threading
from typing import Optional

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select

from app import FORBIDDEN_MESSAGE, auth, create_app
from app.constants import (
    CSRF_FORM_FIELD,
    CSRF_HEADER_NAME,
    PRE_SESSION_COOKIE_NAME,
    PROFILE,
    SESSION_COOKIE_NAME,
    SETTINGS,
    USERS,
)
from app.routers import setup as setup_router
from app.routers.auth_routes import SIGN_OUT_PATH
from app.routers.profile import (
    FORMAT_CLEARED_MESSAGE,
    FORMAT_PATH,
    PASSWORD_CHANGED_MESSAGE,
    PASSWORD_MISMATCH_MESSAGE,
    PASSWORD_PATH,
    UNKNOWN_FORMAT_MESSAGE,
    WRONG_CURRENT_PASSWORD_MESSAGE,
)
from app.routers.setup import PASSWORDS_DIFFER_MESSAGE, SETUP_DONE_MESSAGE
from app.routers.users import LAST_ADMIN_MESSAGE
from app.security import CONTENT_SECURITY_POLICY, CSRF_FAILED_MESSAGE, PRE_SESSION_MAX_AGE_SECONDS
from app.session_gate import SETUP_PATH, SIGN_IN_PATH
from config.settings import load_settings
from models.models import User, UserSession
from services.database_utils import read_settings_snapshot, session_scope
from tests.fixtures.web import (
    ADMIN,
    STANDARD,
    TEST_PASSWORD,
    TEST_SECRET_KEY,
    create_signed_in_user,
    hash_session_token,
)

HTMX = {"HX-Request": "true"}
SESSION_MAX_AGE = str(7 * 24 * 60 * 60)
NEW_PASSWORD = "a-brand-new-password"


@pytest.fixture(autouse=True)
def fast_bcrypt(monkeypatch):
    # Cost 12 would make every setup, sign-in and password change take a noticeable fraction of a second.
    monkeypatch.setattr(auth, "BCRYPT_ROUNDS", 4)
    monkeypatch.setattr(auth, "_dummy_hash", None)


def _get(client: TestClient, path: str, **kwargs):
    return client.get(path, follow_redirects=False, **kwargs)


def _pre_session_token(client: TestClient) -> str:
    """Open the anonymous form a browser would show first, which issues the pre-session token."""
    for path in (SETUP_PATH, SIGN_IN_PATH):
        _get(client, path)
        token = client.cookies.get(PRE_SESSION_COOKIE_NAME)
        if token:
            return token
    raise AssertionError("neither anonymous form issued a pre-session token")


def _form_token(response) -> str:
    match = re.search(rf'name="{CSRF_FORM_FIELD}" value="([^"]+)"', response.text)
    assert match, "the form carries no CSRF token"
    return match.group(1)


def _post(client: TestClient, path: str, data: Optional[dict] = None, **kwargs):
    data = dict(data or {})
    # Anonymous submissions carry the token their form was served with, as a browser's would.
    if path in (SIGN_IN_PATH, SETUP_PATH) and SESSION_COOKIE_NAME not in client.cookies and CSRF_FORM_FIELD not in data:
        data[CSRF_FORM_FIELD] = _pre_session_token(client)
    return client.post(path, data=data, follow_redirects=False, **kwargs)


def _session_cookie(response, name: str = SESSION_COOKIE_NAME) -> dict[str, str]:
    """Parse the Set-Cookie header for the ``name`` cookie into lower-cased attribute names."""
    headers = [value for value in response.headers.get_list("set-cookie") if value.startswith(name + "=")]
    assert len(headers) == 1, response.headers.get_list("set-cookie")
    first, *attributes = [part.strip() for part in headers[0].split(";")]
    parsed = {"value": first.split("=", 1)[1].strip('"')}
    for attribute in attributes:
        name, _, value = attribute.partition("=")
        parsed[name.lower()] = value
    return parsed


def _assert_session_cookie_attributes(cookie: dict[str, str], secure: bool) -> None:
    assert "httponly" in cookie
    assert cookie["samesite"].lower() == "lax"
    assert cookie["path"] == "/"
    assert ("secure" in cookie) is secure


def _user_count(session_factory) -> int:
    with session_factory() as session:
        return session.scalar(select(func.count()).select_from(User))


def _load_user(session_factory, user_id: int) -> Optional[User]:
    with session_factory() as session:
        user = session.get(User, user_id)
        if user is not None:
            session.expunge(user)
        return user


def _session_row(session_factory, token: str) -> Optional[UserSession]:
    with session_factory() as session:
        row = session.scalars(select(UserSession).where(UserSession.token_hash == hash_session_token(token))).first()
        if row is not None:
            session.expunge(row)
        return row


def _extra_session(session_factory, user_id: int) -> str:
    """Start a second Session for ``user_id``, as signing in on another browser would."""
    with session_factory() as session:
        token, _ = auth.create_session(session, user_id)
        session.commit()
    return token


def _client_with_token(app, token: str, base_url: str = "http://testserver") -> TestClient:
    client = TestClient(app, base_url=base_url)
    client.cookies.set(SESSION_COOKIE_NAME, token)
    return client


def _setup_form(username: str = "first-admin", password: str = "setup-password-1", confirm: Optional[str] = None):
    return {"username": username, "password": password, "password_confirm": password if confirm is None else confirm}


# First-run setup


@pytest.mark.parametrize("path", ["/", SIGN_IN_PATH, USERS, PROFILE, SETTINGS, "/no-such-page"])
def test_every_page_redirects_to_setup_while_no_user_exists(web_client, path):
    response = _get(web_client(None), path)

    assert response.status_code == 303
    assert response.headers["location"] == SETUP_PATH


def test_htmx_request_while_no_user_exists_is_sent_to_setup(web_client):
    response = _get(web_client(None), "/", headers=HTMX)

    assert response.status_code == 401
    assert response.headers["HX-Redirect"] == SETUP_PATH


def test_setup_form_is_shown_while_no_user_exists(web_client):
    response = _get(web_client(None), SETUP_PATH)

    assert response.status_code == 200
    assert 'name="password_confirm"' in response.text


def test_setup_creates_an_active_administrator_and_signs_them_in(web_client, db_session_factory):
    client = web_client(None)

    response = _post(client, SETUP_PATH, _setup_form())

    assert response.status_code == 303
    assert response.headers["location"] == "/"
    cookie = _session_cookie(response)
    _assert_session_cookie_attributes(cookie, secure=False)
    with db_session_factory() as session:
        (user,) = session.scalars(select(User)).all()
        assert (user.username, user.is_active, user.is_superuser, user.email) == ("first-admin", True, True, None)
        assert auth.verify_password("setup-password-1", user.password_hash)
    assert _session_row(db_session_factory, cookie["value"]).user_id == user.id
    assert _get(client, "/").status_code == 200


def test_setup_rejects_passwords_that_do_not_match(web_client, db_session_factory):
    response = _post(web_client(None), SETUP_PATH, _setup_form(confirm="something-else-1"))

    assert response.status_code == 200
    assert PASSWORDS_DIFFER_MESSAGE in response.text
    assert "set-cookie" not in response.headers
    assert _user_count(db_session_factory) == 0


def test_setup_page_is_not_found_once_a_user_exists(web_client):
    web_client(STANDARD)

    response = _get(web_client(None), SETUP_PATH)

    assert response.status_code == 404
    assert SETUP_DONE_MESSAGE in response.text


def test_setup_submission_is_refused_once_a_user_exists(web_client, db_session_factory):
    web_client(STANDARD)

    response = _post(web_client(None), SETUP_PATH, _setup_form(username="intruder"))

    assert response.status_code == 404
    assert "set-cookie" not in response.headers
    assert _user_count(db_session_factory) == 1
    with db_session_factory() as session:
        assert session.scalar(select(User).where(User.username == "intruder")) is None


def test_setup_page_is_not_found_for_a_signed_in_administrator(web_client):
    assert _get(web_client(ADMIN), SETUP_PATH).status_code == 404


def test_second_setup_submission_after_the_first_succeeds_is_refused(web_client, db_session_factory):
    _post(web_client(None), SETUP_PATH, _setup_form())

    response = _post(web_client(None), SETUP_PATH, _setup_form(username="second-admin"))

    assert response.status_code == 404
    assert _user_count(db_session_factory) == 1


def test_concurrent_setup_submissions_create_only_one_administrator(web_client, db_session_factory, monkeypatch):
    first, second = web_client(None), web_client(None)
    forms = {
        "first": (first, {**_setup_form(username="first-admin"), CSRF_FORM_FIELD: _pre_session_token(first)}),
        "second": (second, {**_setup_form(username="second-admin"), CSRF_FORM_FIELD: _pre_session_token(second)}),
    }
    first_inside_write = threading.Event()
    second_done = threading.Event()
    create_session = setup_router.create_session

    def held_create_session(session, user_id, **kwargs):
        # The first submission stops after its check and insert, while its transaction is still open.
        if not first_inside_write.is_set():
            first_inside_write.set()
            # Bounded, because a correct lock keeps the second submission from finishing until this one commits.
            second_done.wait(timeout=1)
        return create_session(session, user_id, **kwargs)

    monkeypatch.setattr(setup_router, "create_session", held_create_session)
    statuses: dict[str, int] = {}

    def submit(name: str) -> None:
        client, data = forms[name]
        try:
            statuses[name] = _post(client, SETUP_PATH, data).status_code
        finally:
            if name == "second":
                second_done.set()

    threads = {name: threading.Thread(target=submit, args=(name,)) for name in forms}
    threads["first"].start()
    assert first_inside_write.wait(timeout=10)
    threads["second"].start()
    for thread in threads.values():
        thread.join(timeout=30)

    assert statuses == {"first": 303, "second": 404}
    with db_session_factory() as session:
        assert session.scalars(select(User.username)).all() == ["first-admin"]


# Sign-in and sign-out


@pytest.fixture
def account(db_session_factory):
    user, _, _ = create_signed_in_user(db_session_factory, STANDARD, "reader")
    return user


@pytest.fixture
def secure_app(tmp_dir, db_session_factory, web_services):
    return create_app(
        load_settings({"MANGARR_DATA_DIR": str(tmp_dir), "MANGARR_SECURE_COOKIES": "true"}),
        web_services,
        secret_key=TEST_SECRET_KEY,
    )


def test_sign_in_sets_an_http_only_lax_session_cookie_for_seven_days(web_client, account, db_session_factory):
    client = web_client(None)

    response = _post(client, SIGN_IN_PATH, {"username": "reader", "password": TEST_PASSWORD})

    assert response.status_code == 303
    assert response.headers["location"] == "/"
    cookie = _session_cookie(response)
    _assert_session_cookie_attributes(cookie, secure=False)
    assert cookie["max-age"] == SESSION_MAX_AGE
    row = _session_row(db_session_factory, cookie["value"])
    assert row is not None and row.is_valid and row.user_id == account.id
    assert _get(client, PROFILE).status_code == 200


def test_sign_in_cookie_is_secure_when_secure_cookies_are_on(secure_app, account):
    with TestClient(secure_app, base_url="https://testserver") as client:
        response = _post(client, SIGN_IN_PATH, {"username": "reader", "password": TEST_PASSWORD})

    assert response.status_code == 303
    _assert_session_cookie_attributes(_session_cookie(response), secure=True)


@pytest.mark.parametrize(
    "username, password",
    [("reader", "wrong-password-1"), ("nobody-here", TEST_PASSWORD), ("default_username", "default_password")],
)
def test_failed_sign_in_sets_no_cookie_and_shows_the_generic_message(
    web_client, account, db_session_factory, username, password
):
    response = _post(web_client(None), SIGN_IN_PATH, {"username": username, "password": password})

    assert response.status_code == 200
    assert auth.GENERIC_FAILURE_MESSAGE in response.text
    assert "set-cookie" not in response.headers
    with db_session_factory() as session:
        assert session.scalar(select(func.count()).select_from(UserSession)) == 1


def test_deactivated_account_cannot_sign_in(web_client, db_session_factory):
    create_signed_in_user(db_session_factory, STANDARD, "retired", is_active=False)

    response = _post(web_client(None), SIGN_IN_PATH, {"username": "retired", "password": TEST_PASSWORD})

    assert response.status_code == 200
    assert auth.GENERIC_FAILURE_MESSAGE in response.text
    assert "set-cookie" not in response.headers


# Pre-session CSRF protection of the anonymous forms


def _anonymous_form_page(web_client, path: str):
    if path == SIGN_IN_PATH:
        web_client(STANDARD)
    return _get(web_client(None), path)


@pytest.mark.parametrize("path", [SIGN_IN_PATH, SETUP_PATH])
def test_anonymous_forms_carry_a_token_bound_to_a_short_lived_pre_session_cookie(web_client, path):
    response = _anonymous_form_page(web_client, path)

    assert response.status_code == 200
    cookie = _session_cookie(response, PRE_SESSION_COOKIE_NAME)
    assert cookie["max-age"] == str(PRE_SESSION_MAX_AGE_SECONDS)
    assert PRE_SESSION_MAX_AGE_SECONDS <= 60 * 60
    assert "httponly" in cookie
    assert cookie["samesite"].lower() == "strict"
    assert cookie["path"] == "/"
    assert _form_token(response) == cookie["value"]


def _forged_submission(web_client, path: str, data: dict, forgery: str):
    client = web_client(None)
    if forgery == "missing":
        _pre_session_token(client)
    elif forgery == "wrong":
        _pre_session_token(client)
        data[CSRF_FORM_FIELD] = secrets.token_urlsafe(32)
    elif forgery == "other-browser":
        # A token the attacker obtained in their own browser, sent from the victim's.
        data[CSRF_FORM_FIELD] = _pre_session_token(web_client(None))
    elif forgery == "planted":
        # A matching cookie and form token made up by a page that can set cookies for this host.
        planted = secrets.token_urlsafe(32)
        client.cookies.set(PRE_SESSION_COOKIE_NAME, planted)
        data[CSRF_FORM_FIELD] = planted
    return client.post(path, data=data, follow_redirects=False)


FORGERIES = ["missing", "wrong", "other-browser", "planted"]


@pytest.mark.parametrize("forgery", FORGERIES)
def test_sign_in_without_the_pre_session_token_is_rejected(web_client, account, db_session_factory, forgery):
    response = _forged_submission(
        web_client, SIGN_IN_PATH, {"username": "reader", "password": TEST_PASSWORD}, forgery
    )

    assert response.status_code == 403
    assert CSRF_FAILED_MESSAGE in response.text
    assert SESSION_COOKIE_NAME not in response.headers.get("set-cookie", "")
    with db_session_factory() as session:
        assert session.scalar(select(func.count()).select_from(UserSession)) == 1


@pytest.mark.parametrize("forgery", FORGERIES)
def test_setup_without_the_pre_session_token_is_rejected(web_client, db_session_factory, forgery):
    response = _forged_submission(web_client, SETUP_PATH, _setup_form(), forgery)

    assert response.status_code == 403
    assert CSRF_FAILED_MESSAGE in response.text
    assert _user_count(db_session_factory) == 0


def test_a_failed_sign_in_can_be_retried_from_the_redisplayed_form(web_client, account):
    client = web_client(None)
    token = _pre_session_token(client)

    failed = _post(client, SIGN_IN_PATH, {"username": "reader", "password": "wrong-password-1", CSRF_FORM_FIELD: token})
    retried = _post(
        client, SIGN_IN_PATH, {"username": "reader", "password": TEST_PASSWORD, CSRF_FORM_FIELD: _form_token(failed)}
    )

    assert failed.status_code == 200
    assert retried.status_code == 303
    _session_cookie(retried)


def test_a_rejected_setup_can_be_corrected_from_the_redisplayed_form(web_client, db_session_factory):
    client = web_client(None)
    token = _pre_session_token(client)

    rejected = _post(client, SETUP_PATH, {**_setup_form(confirm="something-else-1"), CSRF_FORM_FIELD: token})
    corrected = _post(client, SETUP_PATH, {**_setup_form(), CSRF_FORM_FIELD: _form_token(rejected)})

    assert rejected.status_code == 200
    assert corrected.status_code == 303
    assert _user_count(db_session_factory) == 1


@pytest.mark.parametrize("path", [SIGN_IN_PATH, SETUP_PATH])
def test_a_successful_sign_in_or_setup_clears_the_pre_session_cookie(web_client, db_session_factory, path):
    if path == SIGN_IN_PATH:
        create_signed_in_user(db_session_factory, STANDARD, "reader")
        data = {"username": "reader", "password": TEST_PASSWORD}
    else:
        data = _setup_form()
    client = web_client(None)

    response = _post(client, path, data)

    assert response.status_code == 303
    _session_cookie(response)
    cookie = _session_cookie(response, PRE_SESSION_COOKIE_NAME)
    assert (cookie["value"], cookie["max-age"]) == ("", "0")
    # The attributes match the ones it was set with, or a browser may keep the cookie.
    assert cookie["path"] == "/"
    assert cookie["samesite"].lower() == "strict"
    assert "httponly" in cookie
    assert PRE_SESSION_COOKIE_NAME not in client.cookies


def test_the_pre_session_token_is_compared_in_constant_time(web_client, account, monkeypatch):
    client = web_client(None)
    token = _pre_session_token(client)
    compared = []
    compare_digest = hmac.compare_digest

    def recording_compare(a, b):
        compared.append((a, b))
        return compare_digest(a, b)

    monkeypatch.setattr(hmac, "compare_digest", recording_compare)

    response = _post(client, SIGN_IN_PATH, {"username": "reader", "password": TEST_PASSWORD, CSRF_FORM_FIELD: token})

    assert response.status_code == 303
    assert (token.encode("utf-8"), token.encode("utf-8")) in compared


def test_sign_out_clears_the_cookie_and_ends_the_session(web_app, web_client, db_session_factory):
    client = web_client(STANDARD)
    token = client.session_token

    response = _post(client, SIGN_OUT_PATH)

    assert response.status_code == 303
    assert response.headers["location"] == SIGN_IN_PATH
    cookie = _session_cookie(response)
    _assert_session_cookie_attributes(cookie, secure=False)
    assert cookie["value"] == ""
    assert cookie["max-age"] == "0"
    assert _session_row(db_session_factory, token).is_valid is False
    # A copy of the old cookie no longer signs anyone in.
    with _client_with_token(web_app, token) as replay:
        response = _get(replay, PROFILE)
    assert response.status_code == 303
    assert response.headers["location"] == SIGN_IN_PATH


def test_sign_out_keeps_the_accounts_other_sessions(web_client, db_session_factory):
    client = web_client(STANDARD)
    other = _extra_session(db_session_factory, client.user.id)

    _post(client, SIGN_OUT_PATH)

    assert _session_row(db_session_factory, other).is_valid is True


def _sign_out_forms(html: str) -> list[str]:
    nav = re.search(r'<nav[^>]*aria-label="Main".*?</nav>', html, re.S)
    assert nav, "the page has no main navigation"
    return re.findall(rf'<form method="post" action="{SIGN_OUT_PATH}">.*?</form>', nav.group(0), re.S)


@pytest.mark.parametrize("role", [ADMIN, STANDARD])
@pytest.mark.parametrize("path", ["/", PROFILE])
def test_the_navigation_has_a_sign_out_button_that_signs_the_user_out(web_client, db_session_factory, role, path):
    client = web_client(role)

    (form,) = _sign_out_forms(_get(client, path).text)

    assert re.search(r'<button type="submit"[^>]*>\s*Sign out\s*</button>', form)
    token = re.search(rf'name="{CSRF_FORM_FIELD}" value="([^"]+)"', form).group(1)
    assert token == client.csrf_token
    # A plain form post carries only the form fields, not the header htmx adds.
    del client.headers[CSRF_HEADER_NAME]
    response = _post(client, SIGN_OUT_PATH, {CSRF_FORM_FIELD: token})
    assert response.status_code == 303
    assert response.headers["location"] == SIGN_IN_PATH
    assert _session_row(db_session_factory, client.session_token).is_valid is False


def test_the_sign_in_page_has_no_sign_out_button(web_client, account):
    response = _get(web_client(None), SIGN_IN_PATH)

    assert response.status_code == 200
    assert f'action="{SIGN_OUT_PATH}"' not in response.text


def _csrf_token_for(client: TestClient) -> str:
    token = client.cookies.get(SESSION_COOKIE_NAME)
    with session_scope() as session:
        return auth.resolve_session(session, token).csrf_token


def test_sign_out_clears_a_secure_cookie_with_the_secure_attribute(secure_app, account):
    with TestClient(secure_app, base_url="https://testserver") as client:
        _post(client, SIGN_IN_PATH, {"username": "reader", "password": TEST_PASSWORD})
        csrf = _csrf_token_for(client)
        response = _post(client, SIGN_OUT_PATH, headers={CSRF_HEADER_NAME: csrf})

    assert response.status_code == 303
    cookie = _session_cookie(response)
    _assert_session_cookie_attributes(cookie, secure=True)
    assert cookie["max-age"] == "0"


def test_sign_out_without_a_csrf_token_is_rejected(web_client, db_session_factory):
    client = web_client(STANDARD)
    del client.headers[CSRF_HEADER_NAME]

    response = _post(client, SIGN_OUT_PATH)

    assert response.status_code == 403
    assert "set-cookie" not in response.headers
    assert _session_row(db_session_factory, client.session_token).is_valid is True


# Administrator-only pages


def _admin_only_requests(target_id: int) -> list[tuple[str, str, dict]]:
    user = f"{USERS}/{target_id}"
    return [
        ("GET", USERS, {}),
        ("POST", USERS, {"username": "newcomer", "email": "", "role": "admin", "password": NEW_PASSWORD}),
        ("GET", user, {}),
        ("POST", user, {"username": "renamed", "email": "", "role": "standard"}),
        ("POST", f"{user}/password", {"password": NEW_PASSWORD}),
        ("POST", f"{user}/deactivate", {}),
        ("POST", f"{user}/activate", {}),
        ("POST", f"{user}/delete", {}),
        ("GET", SETTINGS, {}),
        ("POST", SETTINGS, {"check_interval": "48", "default_format": "cbz"}),
    ]


ADMIN_ONLY_CASES = [f"{method} {path}" for method, path, _ in _admin_only_requests(0)]


@pytest.mark.parametrize("htmx", [False, True], ids=["full-page", "htmx"])
@pytest.mark.parametrize("case", range(len(ADMIN_ONLY_CASES)), ids=ADMIN_ONLY_CASES)
def test_standard_user_is_forbidden_from_admin_pages(web_client, db_session_factory, case, htmx):
    admin = web_client(ADMIN, username="the-admin")
    reader = web_client(STANDARD)
    method, path, data = _admin_only_requests(admin.user.id)[case]
    settings_before = read_settings_snapshot()

    headers = HTMX if htmx else {}
    if method == "GET":
        response = _get(reader, path, headers=headers)
    else:
        response = _post(reader, path, data, headers=headers)

    assert response.status_code == 403
    assert _user_count(db_session_factory) == 2
    stored = _load_user(db_session_factory, admin.user.id)
    assert (stored.username, stored.is_active, stored.is_superuser) == ("the-admin", True, True)
    assert auth.verify_password(TEST_PASSWORD, stored.password_hash)
    assert _session_row(db_session_factory, admin.session_token).is_valid is True
    assert read_settings_snapshot() == settings_before


def _assert_security_headers(response) -> None:
    assert response.headers["Content-Security-Policy"] == CONTENT_SECURITY_POLICY
    assert response.headers["X-Content-Type-Options"] == "nosniff"
    assert response.headers["Referrer-Policy"] == "same-origin"


ROLE_FAILURE_CASES = ["GET /users", "POST /settings"]


@pytest.mark.parametrize("case", ROLE_FAILURE_CASES)
def test_standard_user_gets_the_error_page_for_an_admin_page(web_client, case):
    method, path = case.split()
    data = {"check_interval": "48"} if method == "POST" else None

    response = web_client(STANDARD).request(method, path, data=data, follow_redirects=False)

    assert response.status_code == 403
    assert response.headers["content-type"].startswith("text/html")
    assert "<html" in response.text.lower()
    assert "Error 403" in response.text
    assert FORBIDDEN_MESSAGE in response.text
    assert '"detail"' not in response.text
    _assert_security_headers(response)


@pytest.mark.parametrize("case", ROLE_FAILURE_CASES)
def test_standard_user_gets_the_notification_partial_for_an_htmx_admin_request(web_client, case):
    method, path = case.split()
    data = {"check_interval": "48"} if method == "POST" else None

    response = web_client(STANDARD).request(method, path, data=data, headers=HTMX, follow_redirects=False)

    assert response.status_code == 403
    assert response.headers["content-type"].startswith("text/html")
    assert 'role="alert"' in response.text
    assert "<html" not in response.text.lower()
    assert FORBIDDEN_MESSAGE in response.text
    _assert_security_headers(response)


@pytest.mark.parametrize("path", [USERS, SETTINGS])
def test_administrator_can_open_admin_pages(web_client, path):
    assert _get(web_client(ADMIN), path).status_code == 200


def test_standard_user_can_open_their_profile(web_client):
    assert _get(web_client(STANDARD), PROFILE).status_code == 200


# Last-active-Administrator guard


def _demote_form(user: User) -> dict:
    return {"username": user.username, "email": user.email or "", "role": "standard"}


@pytest.mark.parametrize("action", ["deactivate", "delete", "demote"])
def test_the_only_administrator_cannot_remove_their_own_access(web_client, db_session_factory, action):
    admin = web_client(ADMIN)
    web_client(STANDARD)
    path = f"{USERS}/{admin.user.id}"

    if action == "demote":
        response = _post(admin, path, _demote_form(admin.user))
    else:
        response = _post(admin, f"{path}/{action}")

    assert response.status_code == 409
    assert LAST_ADMIN_MESSAGE in response.text
    stored = _load_user(db_session_factory, admin.user.id)
    assert stored is not None
    assert (stored.is_active, stored.is_superuser) == (True, True)
    assert _session_row(db_session_factory, admin.session_token).is_valid is True
    assert _get(admin, USERS).status_code == 200


@pytest.mark.parametrize("action", ["deactivate", "delete", "demote"])
def test_guard_answers_htmx_with_an_error_notification(web_client, db_session_factory, action):
    admin = web_client(ADMIN)
    path = f"{USERS}/{admin.user.id}"

    if action == "demote":
        response = _post(admin, path, _demote_form(admin.user), headers=HTMX)
    else:
        response = _post(admin, f"{path}/{action}", headers=HTMX)

    assert response.status_code == 409
    assert LAST_ADMIN_MESSAGE in response.text
    assert 'role="alert"' in response.text
    assert "<html" not in response.text.lower()
    stored = _load_user(db_session_factory, admin.user.id)
    assert (stored.is_active, stored.is_superuser) == (True, True)


def test_a_deactivated_administrator_does_not_count_towards_the_guard(web_client, db_session_factory):
    admin = web_client(ADMIN)
    create_signed_in_user(db_session_factory, ADMIN, "dormant-admin", is_active=False)

    response = _post(admin, f"{USERS}/{admin.user.id}/deactivate")

    assert response.status_code == 409
    assert _load_user(db_session_factory, admin.user.id).is_active is True


def test_guard_allows_removing_an_administrator_while_another_stays_active(web_client, db_session_factory):
    admin = web_client(ADMIN)
    other = web_client(ADMIN)

    assert _post(admin, f"{USERS}/{other.user.id}/deactivate").status_code == 200
    assert _load_user(db_session_factory, other.user.id).is_active is False
    assert _session_row(db_session_factory, other.session_token).is_valid is False

    response = _post(admin, f"{USERS}/{admin.user.id}/deactivate")
    assert response.status_code == 409
    assert _load_user(db_session_factory, admin.user.id).is_active is True


def test_administrator_can_step_down_once_another_is_active(web_client, db_session_factory):
    admin = web_client(ADMIN)
    web_client(ADMIN)

    response = _post(admin, f"{USERS}/{admin.user.id}", _demote_form(admin.user))

    assert response.status_code == 200
    assert _load_user(db_session_factory, admin.user.id).is_superuser is False


# Profile


@pytest.mark.parametrize("role, label", [(ADMIN, "Administrator"), (STANDARD, "Standard user")])
def test_profile_shows_username_email_and_role(web_client, role, label):
    client = web_client(role)

    response = _get(client, PROFILE)

    assert response.status_code == 200
    assert client.user.username in response.text
    assert client.user.email in response.text
    assert label in response.text


def test_profile_shows_a_missing_email_as_not_set(web_client):
    response = _get(web_client(STANDARD, email=None), PROFILE)

    assert "Not set" in response.text


def _password_form(current: str = TEST_PASSWORD, new: str = NEW_PASSWORD, confirm: Optional[str] = None) -> dict:
    return {"current_password": current, "new_password": new, "confirm_password": new if confirm is None else confirm}


@pytest.mark.parametrize("htmx", [False, True], ids=["full-page", "htmx"])
def test_password_change_keeps_this_session_and_ends_the_others(web_app, web_client, db_session_factory, htmx):
    client = web_client(STANDARD)
    other = _extra_session(db_session_factory, client.user.id)

    response = _post(client, PASSWORD_PATH, _password_form(), headers=HTMX if htmx else {})

    assert response.status_code == 200
    assert PASSWORD_CHANGED_MESSAGE in response.text
    assert ("<html" in response.text.lower()) is not htmx
    assert NEW_PASSWORD not in response.text
    stored = _load_user(db_session_factory, client.user.id)
    assert auth.verify_password(NEW_PASSWORD, stored.password_hash)
    assert not auth.verify_password(TEST_PASSWORD, stored.password_hash)
    assert _session_row(db_session_factory, client.session_token).is_valid is True
    assert _session_row(db_session_factory, other).is_valid is False
    assert _get(client, PROFILE).status_code == 200
    with _client_with_token(web_app, other) as elsewhere:
        assert _get(elsewhere, PROFILE).headers["location"] == SIGN_IN_PATH


def test_only_the_new_password_signs_in_after_a_change(web_client):
    client = web_client(STANDARD)
    _post(client, PASSWORD_PATH, _password_form())
    username = client.user.username

    old = _post(web_client(None), SIGN_IN_PATH, {"username": username, "password": TEST_PASSWORD})
    new = _post(web_client(None), SIGN_IN_PATH, {"username": username, "password": NEW_PASSWORD})

    assert "set-cookie" not in old.headers
    assert new.status_code == 303
    _session_cookie(new)


@pytest.mark.parametrize(
    "form, status, message",
    [
        (_password_form(current="not-my-password"), 400, WRONG_CURRENT_PASSWORD_MESSAGE),
        (_password_form(confirm="something-different"), 422, PASSWORD_MISMATCH_MESSAGE),
        (_password_form(new="short"), 422, "at least 8 characters"),
    ],
    ids=["wrong-current", "mismatch", "too-short"],
)
@pytest.mark.parametrize("htmx", [False, True], ids=["full-page", "htmx"])
def test_rejected_password_change_changes_nothing(web_client, db_session_factory, form, status, message, htmx):
    client = web_client(STANDARD)
    other = _extra_session(db_session_factory, client.user.id)

    response = _post(client, PASSWORD_PATH, form, headers=HTMX if htmx else {})

    assert response.status_code == status
    assert message in response.text
    stored = _load_user(db_session_factory, client.user.id)
    assert auth.verify_password(TEST_PASSWORD, stored.password_hash)
    assert _session_row(db_session_factory, other).is_valid is True


def test_password_change_without_a_csrf_token_is_rejected(web_client, db_session_factory):
    client = web_client(STANDARD)
    del client.headers[CSRF_HEADER_NAME]

    response = _post(client, PASSWORD_PATH, _password_form())

    assert response.status_code == 403
    assert auth.verify_password(TEST_PASSWORD, _load_user(db_session_factory, client.user.id).password_hash)


def _format_options(html: str) -> list[tuple[str, str, bool]]:
    """The (value, label, selected) options of the preferred format select."""
    select_html = re.search(r'<select[^>]*name="preferred_format".*?</select>', html, re.S)
    assert select_html, "the page has no preferred format select"
    return [
        (value, label.strip(), bool(selected))
        for value, selected, label in re.findall(
            r'<option value="([^"]*)"( selected)?>([^<]*)</option>', select_html.group(0)
        )
    ]


def test_the_profile_offers_the_formats_with_the_library_file_as_the_default(web_client):
    response = _get(web_client(STANDARD), PROFILE)

    assert _format_options(response.text) == [
        ("", "Same as the library file", True),
        ("epub", "EPUB", False),
        ("cbz", "CBZ", False),
        ("pdf", "PDF", False),
        ("mobi", "MOBI", False),
        ("azw3", "AZW3", False),
    ]
    assert f'action="{FORMAT_PATH}"' in response.text


@pytest.mark.parametrize("htmx", [False, True], ids=["full-page", "htmx"])
def test_saving_a_preferred_format_stores_it_for_this_user_only(web_client, db_session_factory, htmx):
    client = web_client(STANDARD)
    other = web_client(STANDARD)

    response = _post(client, FORMAT_PATH, {"preferred_format": "mobi"}, headers=HTMX if htmx else {})

    assert response.status_code == 200
    assert "Save to device now gives you MOBI files." in response.text
    assert ("<html" in response.text.lower()) is not htmx
    assert ("mobi", "MOBI", True) in _format_options(response.text)
    assert _load_user(db_session_factory, client.user.id).preferred_format == "mobi"
    assert _load_user(db_session_factory, other.user.id).preferred_format is None
    assert ("mobi", "MOBI", True) in _format_options(_get(client, PROFILE).text)


def test_choosing_the_library_file_clears_the_preference(web_client, db_session_factory):
    client = web_client(STANDARD, preferred_format="pdf")

    response = _post(client, FORMAT_PATH, {"preferred_format": ""}, headers=HTMX)

    assert response.status_code == 200
    assert FORMAT_CLEARED_MESSAGE in response.text
    assert _load_user(db_session_factory, client.user.id).preferred_format is None


@pytest.mark.parametrize("htmx", [False, True], ids=["full-page", "htmx"])
def test_an_unknown_format_is_rejected_and_not_stored(web_client, db_session_factory, htmx):
    client = web_client(STANDARD, preferred_format="pdf")

    response = _post(client, FORMAT_PATH, {"preferred_format": "docx"}, headers=HTMX if htmx else {})

    assert response.status_code == 422
    assert UNKNOWN_FORMAT_MESSAGE in response.text
    assert _load_user(db_session_factory, client.user.id).preferred_format == "pdf"


def test_saving_a_format_without_a_csrf_token_is_rejected(web_client, db_session_factory):
    client = web_client(STANDARD)
    del client.headers[CSRF_HEADER_NAME]

    response = _post(client, FORMAT_PATH, {"preferred_format": "mobi"})

    assert response.status_code == 403
    assert _load_user(db_session_factory, client.user.id).preferred_format is None


# Security headers


def _first_run_page(web_client):
    return _get(web_client(None), "/")


def _setup_page(web_client):
    return _get(web_client(None), SETUP_PATH)


def _setup_submit(web_client):
    return _post(web_client(None), SETUP_PATH, _setup_form())


def _setup_not_found(web_client):
    web_client(STANDARD)
    return _get(web_client(None), SETUP_PATH)


def _sign_in_page(web_client):
    web_client(STANDARD)
    return _get(web_client(None), SIGN_IN_PATH)


def _sign_in_failure(web_client):
    web_client(STANDARD)
    return _post(web_client(None), SIGN_IN_PATH, {"username": "nobody-here", "password": "wrong-password-1"})


def _sign_in_success(web_client):
    client = web_client(STANDARD)
    return _post(web_client(None), SIGN_IN_PATH, {"username": client.user.username, "password": TEST_PASSWORD})


def _anonymous_redirect(web_client):
    web_client(STANDARD)
    return _get(web_client(None), USERS)


def _anonymous_htmx(web_client):
    web_client(STANDARD)
    return _get(web_client(None), PROFILE, headers=HTMX)


def _sign_out(web_client):
    return _post(web_client(STANDARD), SIGN_OUT_PATH)


def _forbidden_admin_page(web_client):
    return _get(web_client(STANDARD), USERS)


def _users_page(web_client):
    return _get(web_client(ADMIN), USERS)


def _last_admin_refusal(web_client):
    admin = web_client(ADMIN)
    return _post(admin, f"{USERS}/{admin.user.id}/deactivate")


def _profile_page(web_client):
    return _get(web_client(STANDARD), PROFILE)


def _password_change(web_client):
    return _post(web_client(STANDARD), PASSWORD_PATH, _password_form(), headers=HTMX)


def _csrf_rejection(web_client):
    client = web_client(STANDARD)
    del client.headers[CSRF_HEADER_NAME]
    return _post(client, PASSWORD_PATH, _password_form())


def _static_file(web_client):
    return _get(web_client(None), "/static/css/tailwind.css")


SECURITY_HEADER_CASES = [
    _first_run_page,
    _setup_page,
    _setup_submit,
    _setup_not_found,
    _sign_in_page,
    _sign_in_failure,
    _sign_in_success,
    _anonymous_redirect,
    _anonymous_htmx,
    _sign_out,
    _forbidden_admin_page,
    _users_page,
    _last_admin_refusal,
    _profile_page,
    _password_change,
    _csrf_rejection,
    _static_file,
]


@pytest.mark.parametrize("make_request", SECURITY_HEADER_CASES, ids=lambda case: case.__name__.lstrip("_"))
def test_account_responses_carry_the_security_headers(web_client, make_request):
    response = make_request(web_client)

    assert response.headers["Content-Security-Policy"] == CONTENT_SECURITY_POLICY
    assert response.headers["X-Content-Type-Options"] == "nosniff"
    assert response.headers["Referrer-Policy"] == "same-origin"


def test_content_security_policy_allows_only_the_mangarr_origin():
    directives = dict(
        (name, sources)
        for name, *sources in (directive.split() for directive in CONTENT_SECURITY_POLICY.split(";"))
    )

    assert directives["default-src"] == ["'self'"]
    assert directives["frame-ancestors"] == ["'none'"]
    # Only keywords such as 'self' are allowed: a scheme, host or wildcard would let another origin in.
    for name, sources in directives.items():
        assert all(source.startswith("'") and source.endswith("'") for source in sources), name
