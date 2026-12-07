"""Property tests: a state-changing request from a signed-in user proceeds only with its Session's CSRF_Token."""
import secrets
import string
from datetime import datetime, timedelta

import pytest
from fastapi import Request
from hypothesis import HealthCheck, assume, given, settings
from hypothesis import strategies as st
from sqlalchemy import text

from app.constants import CSRF_FORM_FIELD, CSRF_HEADER_NAME
from app.security import CSRF_FAILED_MESSAGE
from models.models import Base, UserSession
from tests.fixtures.web import STANDARD, hash_session_token

STATE_CHANGING_METHODS = ("POST", "PUT", "PATCH", "DELETE")
PROBE = "/probe/state-change"

# The clients and database are built once per test; nothing an example sends is meant to change them.
reuse_fixtures = settings(suppress_health_check=[HealthCheck.function_scoped_fixture], deadline=None)

# No whitespace: HTTP strips it from header values, which would turn some near-misses into the real token.
_HEADER_SAFE_CHARS = string.ascii_letters + string.digits + "-_.~+/="

MISMATCH_KINDS = (
    "missing",
    "empty",
    "random",
    "other_user_session",
    "same_user_other_session",
    "session_cookie_value",
    "truncated",
    "extended",
    "one_char_changed",
    "case_swapped",
)

methods = st.sampled_from(STATE_CHANGING_METHODS)
deliveries = st.sampled_from(("header", "form"))
mismatch_kinds = st.sampled_from(MISMATCH_KINDS)


def _add_session(session_factory, user_id):
    """Give ``user_id`` another valid Session and return its CSRF_Token."""
    csrf_token = secrets.token_urlsafe(32)
    with session_factory() as session:
        session.add(
            UserSession(
                user_id=user_id,
                token_hash=hash_session_token(secrets.token_urlsafe(32)),
                csrf_token=csrf_token,
                ip_address="testclient",
                is_valid=True,
                expires_at=datetime.utcnow() + timedelta(days=7),
            )
        )
        session.commit()
    return csrf_token


@pytest.fixture
def signed_in(web_client, db_session_factory):
    """An Administrator and a Standard_User, each with a second Session, sending no CSRF_Token by default."""
    clients = (web_client(), web_client(STANDARD))
    for client in clients:
        # Each example chooses what token, if any, the request carries.
        del client.headers[CSRF_HEADER_NAME]
        client.second_session_csrf_token = _add_session(db_session_factory, client.user.id)
    return clients


def _mismatched_token(data, kind, client, other_client, delivery):
    """Draw a value of ``kind`` that is not ``client``'s CSRF_Token; ``None`` means the request carries none."""
    token = client.csrf_token
    if kind == "missing":
        return None
    if kind == "empty":
        return ""
    if kind == "random":
        # Form fields keep whitespace and any character, so they can carry a wider range than a header.
        if delivery == "header":
            alphabet = st.sampled_from(_HEADER_SAFE_CHARS)
        else:
            alphabet = st.characters(blacklist_categories=("Cs",))
        value = data.draw(st.text(alphabet=alphabet, min_size=1, max_size=64), label="random token")
    elif kind == "other_user_session":
        value = other_client.csrf_token
    elif kind == "same_user_other_session":
        value = client.second_session_csrf_token
    elif kind == "session_cookie_value":
        value = client.session_token
    elif kind == "truncated":
        value = token[: data.draw(st.integers(min_value=1, max_value=len(token) - 1), label="kept length")]
    elif kind == "extended":
        value = token + data.draw(st.text(alphabet=_HEADER_SAFE_CHARS, min_size=1, max_size=4), label="suffix")
    elif kind == "one_char_changed":
        index = data.draw(st.integers(min_value=0, max_value=len(token) - 1), label="position")
        replacement = data.draw(st.sampled_from(_HEADER_SAFE_CHARS.replace(token[index], "")), label="replacement")
        value = token[:index] + replacement + token[index + 1 :]
    else:
        value = token.swapcase()
    assume(value != token)
    return value


def _send(client, method, path, delivery, token, htmx):
    headers = {"HX-Request": "true"} if htmx else {}
    if delivery == "header":
        if token is not None:
            headers[CSRF_HEADER_NAME] = token
        return client.request(method, path, headers=headers, follow_redirects=False)
    # Another field keeps the body a form even when the token field is left out.
    form = {"note": "unchanged"}
    if token is not None:
        form[CSRF_FORM_FIELD] = token
    return client.request(method, path, headers=headers, data=form, follow_redirects=False)


def _assert_rejected(response):
    assert response.status_code == 403
    assert CSRF_FAILED_MESSAGE in response.text


def _database_rows(session_factory):
    with session_factory() as session:
        return {
            table.name: sorted(repr(tuple(row)) for row in session.execute(text(f'SELECT * FROM "{table.name}"')))
            for table in Base.metadata.sorted_tables
        }


def _state_changing_routes(app):
    routes = []
    for path, operations in app.openapi()["paths"].items():
        for method, operation in operations.items():
            if method.upper() in STATE_CHANGING_METHODS:
                path_params = tuple(p["name"] for p in operation.get("parameters", []) if p["in"] == "path")
                routes.append((method.upper(), path, path_params))
    return sorted(routes)


@pytest.fixture
def probe_calls(web_app):
    """Register one handler for every state-changing method and record each request that reaches it."""
    calls = []

    @web_app.api_route(PROBE, methods=list(STATE_CHANGING_METHODS))
    def change(request: Request):
        calls.append(request.method)
        return {"changed": True}

    return calls


@reuse_fixtures
@given(
    data=st.data(),
    method=methods,
    delivery=deliveries,
    matching=st.booleans(),
    kind=mismatch_kinds,
    htmx=st.booleans(),
    use_reader=st.booleans(),
)
def test_state_change_proceeds_only_with_the_sessions_token(
    probe_calls, signed_in, data, method, delivery, matching, kind, htmx, use_reader
):
    client, other_client = reversed(signed_in) if use_reader else signed_in
    token = client.csrf_token if matching else _mismatched_token(data, kind, client, other_client, delivery)
    probe_calls.clear()

    response = _send(client, method, PROBE, delivery, token, htmx)

    if matching:
        assert response.status_code == 200
        assert response.json() == {"changed": True}
        assert probe_calls == [method]
    else:
        _assert_rejected(response)
        assert probe_calls == []


@pytest.fixture
def app_routes(web_app):
    routes = _state_changing_routes(web_app)
    # Guards against the property passing vacuously if route discovery stops finding the routers.
    assert routes
    return routes


@reuse_fixtures
@given(
    data=st.data(),
    delivery=deliveries,
    kind=mismatch_kinds,
    htmx=st.booleans(),
    use_reader=st.booleans(),
)
def test_every_app_route_rejects_a_missing_or_mismatched_token_without_changing_anything(
    app_routes, signed_in, db_session_factory, data, delivery, kind, htmx, use_reader
):
    client, other_client = reversed(signed_in) if use_reader else signed_in
    method, path_template, path_params = data.draw(st.sampled_from(app_routes), label="route")
    # Ids of existing users make the user routes target real records, so a skipped check would show.
    user_ids = [str(c.user.id) for c in signed_in]
    ids = st.one_of(st.sampled_from(user_ids), st.integers(min_value=1, max_value=10_000).map(str))
    path = path_template.format(**{name: data.draw(ids, label=name) for name in path_params})
    token = _mismatched_token(data, kind, client, other_client, delivery)
    before = _database_rows(db_session_factory)

    response = _send(client, method, path, delivery, token, htmx)

    _assert_rejected(response)
    assert _database_rows(db_session_factory) == before
