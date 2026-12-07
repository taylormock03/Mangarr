"""The interactive API docs: Administrator-only with MANGARR_DEBUG on, absent otherwise."""
import pytest

from app import API_DOCS_PATHS
from app.security import API_DOCS_CONTENT_SECURITY_POLICY, CONTENT_SECURITY_POLICY
from config.settings import load_settings
from tests import stand_in_gate
from tests.fixtures.web import STANDARD

DOCS_PAGES = ("/docs", "/redoc")
DEBUG_ON = pytest.mark.parametrize("web_config", [True], indirect=True, ids=["debug-on"])


@pytest.fixture
def web_config(request, tmp_dir):
    env = {"MANGARR_DATA_DIR": str(tmp_dir)}
    if getattr(request, "param", False):
        env["MANGARR_DEBUG"] = "1"
    return load_settings(env)


@pytest.fixture(autouse=True)
def signed_in_state(web_app, db_session_factory):
    stand_in_gate.install(web_app, db_session_factory)


def test_docs_paths_are_the_three_fastapi_paths():
    assert API_DOCS_PATHS == {"/docs", "/redoc", "/openapi.json"}


@pytest.mark.parametrize("role", ["admin", STANDARD])
def test_docs_are_not_found_with_debug_off(web_client, role):
    client = web_client(role)
    for path in API_DOCS_PATHS:
        response = client.get(path, follow_redirects=False)
        assert response.status_code == 404
        assert response.headers["Content-Security-Policy"] == CONTENT_SECURITY_POLICY
def test_anonymous_visitor_is_sent_away_from_the_docs_with_debug_off(web_client):
    # The session gate redirects before routing, so an anonymous visitor never learns whether the path exists.
    client = web_client(None)
    for path in API_DOCS_PATHS:
        response = client.get(path, follow_redirects=False)
        assert response.status_code == 303
        assert response.headers["Content-Security-Policy"] == CONTENT_SECURITY_POLICY


@DEBUG_ON
def test_administrator_gets_the_docs_pages_with_debug_on(web_client):
    client = web_client()
    for path in DOCS_PAGES:
        response = client.get(path)
        assert response.status_code == 200
        assert "/openapi.json" in response.text


@DEBUG_ON
def test_administrator_gets_the_openapi_schema_with_debug_on(web_client):
    response = web_client().get("/openapi.json")
    assert response.status_code == 200
    schema = response.json()
    assert schema["info"]["title"] == "Mangarr"
    assert "/health" in schema["paths"]
    # The docs routes describe the API; they are not part of it.
    assert not API_DOCS_PATHS & set(schema["paths"])


@DEBUG_ON
def test_standard_user_is_refused_the_docs_with_debug_on(web_client):
    client = web_client(STANDARD)
    for path in API_DOCS_PATHS:
        assert client.get(path).status_code == 403


@DEBUG_ON
def test_anonymous_visitor_does_not_get_the_docs_with_debug_on(web_client):
    client = web_client(None)
    for path in API_DOCS_PATHS:
        response = client.get(path, follow_redirects=False)
        assert response.status_code != 200
        assert "swagger" not in response.text.lower()
        assert '"openapi"' not in response.text


@DEBUG_ON
def test_csp_is_relaxed_only_on_the_docs_paths_with_debug_on(web_client):
    client = web_client()
    for path in API_DOCS_PATHS:
        assert client.get(path).headers["Content-Security-Policy"] == API_DOCS_CONTENT_SECURITY_POLICY
    for path in ("/health", "/docs/", "/static/missing.css"):
        assert client.get(path, follow_redirects=False).headers["Content-Security-Policy"] == CONTENT_SECURITY_POLICY


@DEBUG_ON
def test_docs_pages_keep_the_other_security_headers_with_debug_on(web_client):
    response = web_client().get("/docs")
    assert response.headers["X-Content-Type-Options"] == "nosniff"
    assert response.headers["Referrer-Policy"] == "same-origin"
