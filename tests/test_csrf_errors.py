"""A rejected CSRF_Token gets the app's normal error presentation, not FastAPI's JSON body."""
import pytest

from app.constants import CSRF_FORM_FIELD, CSRF_HEADER_NAME
from app.security import CONTENT_SECURITY_POLICY, CSRF_FAILED_MESSAGE
from tests import stand_in_gate

HTMX = {"HX-Request": "true"}
PROBE = "/probe/change"


@pytest.fixture
def probe_app(web_app, db_session_factory):
    @web_app.post(PROBE)
    def change():
        return {"changed": True}

    stand_in_gate.install(web_app, db_session_factory)
    return web_app


def _without_token(client):
    del client.headers[CSRF_HEADER_NAME]
    return client


def _assert_security_headers(response):
    assert response.headers["Content-Security-Policy"] == CONTENT_SECURITY_POLICY
    assert response.headers["X-Content-Type-Options"] == "nosniff"
    assert response.headers["Referrer-Policy"] == "same-origin"


def test_htmx_request_without_token_gets_the_notification_partial(probe_app, web_client):
    response = _without_token(web_client()).post(PROBE, headers=HTMX)
    assert response.status_code == 403
    assert response.headers["content-type"].startswith("text/html")
    assert CSRF_FAILED_MESSAGE in response.text
    assert 'role="alert"' in response.text
    assert "<html" not in response.text.lower()
    _assert_security_headers(response)


def test_full_page_request_with_wrong_token_gets_the_error_page(probe_app, web_client):
    client = _without_token(web_client())
    response = client.post(PROBE, data={CSRF_FORM_FIELD: "not-the-session-token"})
    assert response.status_code == 403
    assert response.headers["content-type"].startswith("text/html")
    assert "<html" in response.text.lower()
    assert "Error 403" in response.text
    assert CSRF_FAILED_MESSAGE in response.text
    _assert_security_headers(response)


def test_rejected_request_body_is_not_json(probe_app, web_client):
    response = _without_token(web_client()).post(PROBE, headers=HTMX)
    assert '"detail"' not in response.text


def test_request_with_the_session_token_is_accepted(probe_app, web_client):
    client = web_client()
    assert client.post(PROBE, headers=HTMX).json() == {"changed": True}
    token = client.csrf_token
    _without_token(client)
    assert client.post(PROBE, data={CSRF_FORM_FIELD: token}).json() == {"changed": True}
