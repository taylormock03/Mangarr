"""Property test: requests without a valid session are sent to sign-in (full page) or refused with 401 (HTMX)."""
import re
import string
from datetime import datetime, timedelta
from urllib.parse import urlsplit

import pytest
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from app import API_DOCS_PATHS
from app.constants import SESSION_COOKIE_NAME
from app.worker_banner import WORKER_BANNER_PATH
from config.settings import load_settings
from models.models import UserSession
from tests.fixtures.web import ADMIN, STANDARD, create_signed_in_user, hash_session_token

SIGN_IN = "/sign-in"
# Written out here rather than imported, so the test checks the gate against the documented allowlist.
ALLOWLISTED_SEGMENTS = frozenset({"sign-in", "setup", "static", "health"})
METHODS = ("GET", "HEAD", "POST", "PUT", "PATCH", "DELETE")
REDIRECT_STATUSES = frozenset({301, 302, 303, 307, 308})
PLACEHOLDER = re.compile(r"\{[^}]+\}")

# The client, app and stored sessions are built once per test; no example changes the database.
reuse_fixtures = settings(suppress_health_check=[HealthCheck.function_scoped_fixture])

segment_chars = string.ascii_letters + string.digits + "-_~"
segments = st.text(alphabet=segment_chars, min_size=1, max_size=12)
path_values = st.one_of(st.integers(min_value=0, max_value=10**9).map(str), st.uuids().map(str), segments)
# Paths that look like allowlisted ones but are not, such as "/healthz" or "/SIGN-IN".
near_misses = st.one_of(
    st.tuples(st.sampled_from(sorted(ALLOWLISTED_SEGMENTS)), segments).map(lambda pair: "/" + pair[0] + pair[1]),
    st.sampled_from(sorted(ALLOWLISTED_SEGMENTS)).map(lambda name: "/" + name.upper()),
)
random_paths = st.lists(segments, max_size=4).map(lambda parts: "/" + "/".join(parts))
query_strings = st.one_of(
    st.just(""),
    st.tuples(segments, segments).map(lambda pair: f"?{pair[0]}={pair[1]}"),
)
# HX-Request only marks an HTMX request when it is exactly "true".
full_page_headers = st.sampled_from([{}, {"HX-Request": "false"}, {"HX-Request": ""}])
htmx_headers = st.sampled_from([{"HX-Request": "true"}, {"HX-Request": "true", "HX-Target": "main"}])


def _outside_allowlist(path: str) -> bool:
    return path.split("/")[1] not in ALLOWLISTED_SEGMENTS


@pytest.fixture(params=[False, True], ids=["debug-off", "debug-on"])
def web_config(request, tmp_dir):
    # Debug mode adds the docs routes, which must stay closed to anonymous visitors as well.
    env = {"MANGARR_DATA_DIR": str(tmp_dir)}
    if request.param:
        env["MANGARR_DEBUG"] = "true"
    return load_settings(env)


@pytest.fixture
def anonymous_client(web_client):
    return web_client(None)


@pytest.fixture
def route_paths(web_app):
    """Every registered route template outside the allowlist, including the ones hidden from the schema."""
    paths = set(web_app.openapi()["paths"]) | set(API_DOCS_PATHS) | {WORKER_BANNER_PATH}
    return sorted(path for path in paths if _outside_allowlist(path))


@pytest.fixture
def stale_tokens(db_session_factory):
    """Session_Tokens the gate must not accept; creating them also means user accounts exist."""
    _, invalidated, _ = create_signed_in_user(db_session_factory, ADMIN)
    _, expired, _ = create_signed_in_user(db_session_factory, STANDARD)
    _, deactivated, _ = create_signed_in_user(db_session_factory, STANDARD, is_active=False)
    with db_session_factory() as session:
        session.query(UserSession).filter_by(token_hash=hash_session_token(invalidated)).update({"is_valid": False})
        session.query(UserSession).filter_by(token_hash=hash_session_token(expired)).update(
            {"expires_at": datetime.utcnow() - timedelta(seconds=1)}
        )
        session.commit()
    return {"invalidated": invalidated, "expired": expired, "deactivated_user": deactivated}


def _draw_path(data, route_paths):
    template = data.draw(st.one_of(st.sampled_from(route_paths), random_paths, near_misses))
    path = PLACEHOLDER.sub(lambda _: data.draw(path_values), template)
    if not _outside_allowlist(path):
        # Random paths can land on an allowlisted prefix; those belong to the other test.
        path = "/not-allowlisted" + path
    return path + data.draw(query_strings)


def _draw_cookie_header(data, stale_tokens):
    kind = data.draw(st.sampled_from(["absent", "empty", "unknown", *stale_tokens]))
    if kind == "absent":
        return {}
    if kind == "empty":
        token = ""
    elif kind == "unknown":
        token = data.draw(st.text(alphabet=string.ascii_letters + string.digits + "-_", min_size=1, max_size=64))
    else:
        token = stale_tokens[kind]
    # Set per request so the client's cookie jar never carries a token between examples.
    return {"Cookie": f"{SESSION_COOKIE_NAME}={token}"}


@reuse_fixtures
@given(data=st.data(), htmx=st.booleans())
def test_requests_without_a_valid_session_are_redirected_or_refused(
    anonymous_client, route_paths, stale_tokens, data, htmx
):
    path = _draw_path(data, route_paths)
    method = data.draw(st.sampled_from(METHODS))
    headers = {**data.draw(htmx_headers if htmx else full_page_headers), **_draw_cookie_header(data, stale_tokens)}

    response = anonymous_client.request(method, path, headers=headers, follow_redirects=False)

    if htmx:
        assert response.status_code == 401, (method, path, headers)
    else:
        assert response.status_code in REDIRECT_STATUSES, (method, path, headers, response.status_code)
        assert urlsplit(response.headers["location"]).path == SIGN_IN, (method, path, response.headers["location"])


allowlisted_paths = st.one_of(
    st.sampled_from([SIGN_IN, "/setup", "/health", "/static/css/mangarr.css"]),
    st.lists(segments, min_size=1, max_size=3).map(lambda parts: "/static/" + "/".join(parts)),
)


@reuse_fixtures
@given(path=allowlisted_paths, htmx=st.booleans(), data=st.data())
def test_allowlisted_paths_are_not_stopped_by_the_gate(anonymous_client, stale_tokens, path, htmx, data):
    headers = {"HX-Request": "true"} if htmx else {}
    headers.update(_draw_cookie_header(data, stale_tokens))

    response = anonymous_client.get(path, headers=headers, follow_redirects=False)

    assert response.status_code != 401, (path, headers)
    if response.status_code in REDIRECT_STATUSES:
        assert urlsplit(response.headers["location"]).path != SIGN_IN, (path, response.headers["location"])
