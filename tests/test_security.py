"""Secret_Key handling, CSRF_Token checks and log redaction in app.security."""
import io
import logging
import os
import stat
from types import SimpleNamespace

import pytest
from starlette.requests import Request

from app import security
from app.constants import CSRF_FORM_FIELD, CSRF_HEADER_NAME, PRE_SESSION_COOKIE_NAME
from config.paths import ensure_data_dir, secret_key_path
from services.errors import StartupError
from tests.fixtures.web import TEST_SECRET_KEY

SESSION_CSRF_TOKEN = security.create_csrf_token()


@pytest.fixture
def data_dir(tmp_dir, monkeypatch):
    monkeypatch.delenv(security.SECRET_KEY_ENV, raising=False)
    return ensure_data_dir(tmp_dir / "data")


@pytest.fixture
def no_write_wait(monkeypatch):
    # A short file is only an error once the loser's re-read window ends; skip the 2 s wait.
    monkeypatch.setattr(security, "SECRET_KEY_WRITE_WAIT_SECONDS", 0.0)


# Secret_Key


def test_secret_key_is_created_on_first_start_and_reused_on_the_next(data_dir):
    first = security.load_or_create_secret_key(data_dir)
    stored = secret_key_path(data_dir).read_bytes()
    second = security.load_or_create_secret_key(data_dir)

    assert len(first) >= security.SECRET_KEY_BYTES
    assert stored == first
    assert second == first
    assert secret_key_path(data_dir).read_bytes() == stored


def test_separate_data_directories_get_separate_keys(tmp_dir, monkeypatch):
    monkeypatch.delenv(security.SECRET_KEY_ENV, raising=False)
    one = security.load_or_create_secret_key(ensure_data_dir(tmp_dir / "one"))
    two = security.load_or_create_secret_key(ensure_data_dir(tmp_dir / "two"))
    assert one != two


def test_environment_key_is_used_and_no_file_is_written(data_dir, monkeypatch):
    monkeypatch.setenv(security.SECRET_KEY_ENV, "key-from-the-environment")
    assert security.load_or_create_secret_key(data_dir) == b"key-from-the-environment"
    assert not secret_key_path(data_dir).exists()


def test_environment_key_wins_over_a_stored_key(data_dir, monkeypatch):
    stored = security.load_or_create_secret_key(data_dir)
    monkeypatch.setenv(security.SECRET_KEY_ENV, "key-from-the-environment")
    assert security.load_or_create_secret_key(data_dir) == b"key-from-the-environment"
    assert secret_key_path(data_dir).read_bytes() == stored


def test_key_file_is_created_exclusively_with_owner_only_mode(data_dir, monkeypatch):
    # Checked at the call as well, because some filesystems (WSL drvfs) report every file as 0777.
    calls = []
    real_open = os.open

    def recording_open(path, flags, mode=0o777, *args, **kwargs):
        calls.append((str(path), flags, mode))
        return real_open(path, flags, mode, *args, **kwargs)

    monkeypatch.setattr(os, "open", recording_open)
    security.load_or_create_secret_key(data_dir)

    (path, flags, mode), = [call for call in calls if call[0] == str(secret_key_path(data_dir))]
    assert flags & os.O_CREAT and flags & os.O_EXCL
    assert mode == 0o600


def test_key_file_on_disk_is_readable_only_by_its_owner(data_dir):
    probe = data_dir / "mode-probe"
    probe.touch()
    probe.chmod(0o600)
    enforced = stat.S_IMODE(probe.stat().st_mode) == 0o600
    probe.unlink()
    if not enforced:
        pytest.skip("this filesystem does not store file permissions")

    security.load_or_create_secret_key(data_dir)
    assert stat.S_IMODE(secret_key_path(data_dir).stat().st_mode) == 0o600


@pytest.mark.parametrize("content", [b"", b"x" * (security.SECRET_KEY_BYTES - 1)], ids=["empty", "one-byte-short"])
def test_short_key_file_stops_start_with_an_error_naming_the_file(data_dir, no_write_wait, content):
    key_file = secret_key_path(data_dir)
    key_file.write_bytes(content)

    with pytest.raises(StartupError) as raised:
        security.load_or_create_secret_key(data_dir)

    assert str(key_file) in str(raised.value)
    # The short file is reported, never replaced with a new key that would sign out every user.
    assert key_file.read_bytes() == content


def test_key_file_of_exactly_the_minimum_length_is_accepted(data_dir, no_write_wait):
    content = bytes(range(security.SECRET_KEY_BYTES))
    secret_key_path(data_dir).write_bytes(content)
    assert security.load_or_create_secret_key(data_dir) == content


# CSRF_Token


def test_csrf_tokens_are_random_and_url_safe():
    tokens = {security.create_csrf_token() for _ in range(20)}
    assert len(tokens) == 20
    for token in tokens:
        assert len(token) == 43
        assert set(token) <= set("ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_")


def test_matching_csrf_token_verifies():
    assert security.verify_csrf_token(SESSION_CSRF_TOKEN, SESSION_CSRF_TOKEN)


@pytest.mark.parametrize(
    "expected, provided",
    [
        (SESSION_CSRF_TOKEN, security.create_csrf_token()),
        (SESSION_CSRF_TOKEN, SESSION_CSRF_TOKEN[:-1]),
        (SESSION_CSRF_TOKEN, SESSION_CSRF_TOKEN + "x"),
        (SESSION_CSRF_TOKEN, ""),
        (SESSION_CSRF_TOKEN, None),
        (None, SESSION_CSRF_TOKEN),
        ("", ""),
        (None, None),
    ],
    ids=["other", "truncated", "extended", "empty", "missing", "no-session-token", "both-empty", "both-missing"],
)
def test_mismatched_or_missing_csrf_token_does_not_verify(expected, provided):
    assert not security.verify_csrf_token(expected, provided)


def _request(
    method, *, user=object(), session_token=SESSION_CSRF_TOKEN, headers=None, body=b"", secret_key=TEST_SECRET_KEY
):
    state = {}
    if user is not None:
        state["user"] = user
        state["csrf_token"] = session_token

    async def receive():
        return {"type": "http.request", "body": body, "more_body": False}

    scope = {
        "type": "http",
        "method": method,
        "path": "/probe",
        "query_string": b"",
        "headers": [(name.lower().encode("latin-1"), value.encode("latin-1")) for name, value in (headers or {}).items()],
        "state": state,
        "app": SimpleNamespace(state=SimpleNamespace(secret_key=secret_key)),
    }
    return Request(scope, receive)


def _pre_session_token(secret_key=TEST_SECRET_KEY):
    return security.issue_pre_session_token(_request("GET", user=None, secret_key=secret_key))


@pytest.mark.parametrize("method", ["GET", "HEAD", "OPTIONS"])
async def test_safe_methods_need_no_csrf_token(method):
    await security.require_csrf(_request(method))


@pytest.mark.parametrize("method", ["POST", "PUT", "PATCH", "DELETE"])
async def test_state_changing_request_without_a_token_is_rejected(method):
    with pytest.raises(security.CsrfError):
        await security.require_csrf(_request(method))


@pytest.mark.parametrize("method", ["POST", "PUT", "PATCH", "DELETE"])
async def test_state_changing_request_with_the_session_token_in_the_header_is_accepted(method):
    await security.require_csrf(_request(method, headers={CSRF_HEADER_NAME: SESSION_CSRF_TOKEN}))


async def test_request_with_another_sessions_token_is_rejected():
    request = _request("POST", headers={CSRF_HEADER_NAME: security.create_csrf_token()})
    with pytest.raises(security.CsrfError):
        await security.require_csrf(request)


async def test_session_token_in_a_form_field_is_accepted():
    request = _request(
        "POST",
        headers={"content-type": "application/x-www-form-urlencoded"},
        body=f"{CSRF_FORM_FIELD}={SESSION_CSRF_TOKEN}&name=value".encode(),
    )
    await security.require_csrf(request)


async def test_wrong_token_in_a_form_field_is_rejected():
    request = _request(
        "POST",
        headers={"content-type": "application/x-www-form-urlencoded"},
        body=f"{CSRF_FORM_FIELD}=forged".encode(),
    )
    with pytest.raises(security.CsrfError):
        await security.require_csrf(request)


async def test_token_in_a_json_body_is_not_read():
    request = _request(
        "POST",
        headers={"content-type": "application/json"},
        body=f'{{"{CSRF_FORM_FIELD}": "{SESSION_CSRF_TOKEN}"}}'.encode(),
    )
    with pytest.raises(security.CsrfError):
        await security.require_csrf(request)


@pytest.mark.parametrize("session_token", [None, ""], ids=["missing", "empty"])
async def test_signed_in_session_without_a_csrf_token_rejects_every_change(session_token):
    request = _request("POST", session_token=session_token, headers={CSRF_HEADER_NAME: ""})
    with pytest.raises(security.CsrfError):
        await security.require_csrf(request)


async def test_anonymous_request_with_the_pre_session_token_is_accepted():
    token = _pre_session_token()
    request = _request(
        "POST", user=None, headers={"cookie": f"{PRE_SESSION_COOKIE_NAME}={token}", CSRF_HEADER_NAME: token}
    )
    await security.require_csrf(request)
    # A redisplayed anonymous form must carry the same token again.
    assert request.state.csrf_token == token


@pytest.mark.parametrize(
    "cookie, provided",
    [(None, None), (None, SESSION_CSRF_TOKEN), (SESSION_CSRF_TOKEN, None), (SESSION_CSRF_TOKEN, "forged")],
    ids=["neither", "no-cookie", "no-token", "mismatch"],
)
async def test_anonymous_request_without_a_matching_pre_session_token_is_rejected(cookie, provided):
    headers = {}
    if cookie:
        headers["cookie"] = f"{PRE_SESSION_COOKIE_NAME}={cookie}"
    if provided:
        headers[CSRF_HEADER_NAME] = provided
    with pytest.raises(security.CsrfError):
        await security.require_csrf(_request("POST", user=None, headers=headers))


def _anonymous_post(cookie, provided):
    headers = {"cookie": f"{PRE_SESSION_COOKIE_NAME}={cookie}", CSRF_HEADER_NAME: provided}
    return _request("POST", user=None, headers=headers)


def test_pre_session_tokens_are_random_and_signed_with_the_secret_key():
    first, second = _pre_session_token(), _pre_session_token()

    assert first != second
    assert security.pre_session_token_is_signed(TEST_SECRET_KEY, first)
    assert not security.pre_session_token_is_signed(b"another-secret-key-of-32-bytes!!", first)


@pytest.mark.parametrize(
    "pair",
    ["unsigned", "other-key", "changed-nonce", "changed-signature"],
)
async def test_a_matching_pre_session_pair_mangarr_did_not_sign_is_rejected(pair):
    # A cookie planted from a sibling subdomain matches the form it was planted with, but carries no valid signature.
    signed = _pre_session_token()
    nonce, _, signature = signed.rpartition(".")
    token = {
        "unsigned": security.create_csrf_token(),
        "other-key": _pre_session_token(secret_key=b"another-secret-key-of-32-bytes!!"),
        "changed-nonce": f"{security.create_csrf_token()}.{signature}",
        "changed-signature": f"{nonce}.{security.create_csrf_token()}",
    }[pair]

    with pytest.raises(security.CsrfError):
        await security.require_csrf(_anonymous_post(token, token))


def test_app_checks_csrf_on_every_route(web_app):
    assert any(dependency.dependency is security.require_csrf for dependency in web_app.router.dependencies)


# Log redaction


@pytest.fixture
def fresh_redaction(monkeypatch):
    # Values registered by other tests would otherwise make these assertions pass for the wrong reason.
    monkeypatch.setattr(security, "_redacted_values", set())


@pytest.fixture
def log_output(fresh_redaction):
    stream = io.StringIO()
    handler = logging.StreamHandler(stream)
    handler.setFormatter(logging.Formatter("%(message)s"))
    handler.addFilter(security.RedactingFilter())
    logger = logging.getLogger("mangarr.tests.redaction")
    logger.addHandler(handler)
    logger.setLevel(logging.DEBUG)
    logger.propagate = False
    yield logger, stream
    logger.removeHandler(handler)


def test_stored_secret_key_is_hidden_in_every_printed_form(data_dir, log_output):
    logger, stream = log_output
    key = security.load_or_create_secret_key(data_dir)

    logger.info("key %r", key)
    logger.info("key hex %s", key.hex())

    output = stream.getvalue()
    assert key.hex() not in output
    assert repr(key)[2:-1] not in output
    assert output.count(security.REDACTED) == 2


def test_environment_secret_key_is_hidden(data_dir, log_output, monkeypatch):
    logger, stream = log_output
    monkeypatch.setenv(security.SECRET_KEY_ENV, "an environment signing key")
    security.load_or_create_secret_key(data_dir)

    logger.warning("starting with an environment signing key in use")

    assert "an environment signing key" not in stream.getvalue()


@pytest.mark.parametrize(
    "message, secret",
    [
        ("login failed: password=hunter2-hunter2", "hunter2-hunter2"),
        ('form {"password": "correct horse"}', "correct horse"),
        ("new_password: s3cret!value", "s3cret!value"),
        ("Authorization: Bearer abc.def.ghi", "abc.def.ghi"),
        ("Cookie: mangarr_session=sess-value-123", "sess-value-123"),
        ("POST /reset?token=reset-value-1&next=/", "reset-value-1"),
    ],
    ids=["key-equals", "json", "key-colon", "bearer", "cookie", "query-string"],
)
def test_values_of_sensitive_keys_are_hidden(log_output, message, secret):
    logger, stream = log_output
    logger.info(message)
    output = stream.getvalue()
    assert secret not in output
    assert security.REDACTED in output


def test_session_and_csrf_tokens_are_hidden_without_a_key_name(log_output):
    logger, stream = log_output
    session_token = security.create_csrf_token()
    csrf_token = security.create_csrf_token()

    logger.info("resolved %s for %s", session_token, csrf_token)

    output = stream.getvalue()
    assert session_token not in output
    assert csrf_token not in output


def test_secret_in_an_exception_traceback_is_hidden(log_output):
    logger, stream = log_output
    token = security.create_csrf_token()
    try:
        raise ValueError(f"bad session {token}")
    except ValueError:
        logger.exception("request failed")

    output = stream.getvalue()
    assert "ValueError" in output
    assert token not in output


def test_ordinary_messages_are_unchanged(log_output):
    logger, stream = log_output
    logger.info("Downloaded %s Vol. %s as %s", "Blue Sky", 3, "EPUB")
    assert stream.getvalue() == "Downloaded Blue Sky Vol. 3 as EPUB\n"


def test_access_log_arguments_stay_a_tuple(fresh_redaction):
    # uvicorn's access formatter unpacks record.args, so the filter must not flatten them.
    token = security.create_csrf_token()
    record = logging.LogRecord(
        "uvicorn.access", logging.INFO, __file__, 1, '%s - "%s %s HTTP/%s" %d',
        ("127.0.0.1:5000", "GET", f"/reset?token={token}", "1.1", 200), None,
    )

    assert security.RedactingFilter().filter(record)

    assert isinstance(record.args, tuple)
    assert record.args[0] == "127.0.0.1:5000"
    assert record.args[4] == 200
    assert token not in record.getMessage()


def test_install_log_redaction_filters_root_handlers_once(fresh_redaction):
    handler = logging.StreamHandler(io.StringIO())
    root = logging.getLogger()
    root.addHandler(handler)
    try:
        security.install_log_redaction()
        security.install_log_redaction()
        assert sum(isinstance(item, security.RedactingFilter) for item in handler.filters) == 1
        assert any(isinstance(item, security.RedactingFilter) for item in logging.lastResort.filters)
    finally:
        root.removeHandler(handler)
