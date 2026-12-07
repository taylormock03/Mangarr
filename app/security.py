"""Secret_Key handling, CSRF tokens, security headers and log redaction."""
from __future__ import annotations
import base64
import hashlib
import hmac
import logging
import os
import re
import secrets
import time
from pathlib import Path
from typing import Collection, Iterable, Optional, Union
from fastapi import Depends, FastAPI, Request
from fastapi.responses import Response
from starlette.datastructures import MutableHeaders
from starlette.types import ASGIApp, Message, Receive, Scope, Send
from app.constants import CSRF_FORM_FIELD, CSRF_HEADER_NAME, PRE_SESSION_COOKIE_NAME
from config.paths import secret_key_path
from services.errors import StartupError
SECRET_KEY_ENV = "MANGARR_SECRET_KEY"
SECRET_KEY_BYTES = 32
# How long a process that lost the create race waits for the winner to finish writing.
SECRET_KEY_WRITE_WAIT_SECONDS = 2.0
_SECRET_KEY_POLL_SECONDS = 0.05
CONTENT_SECURITY_POLICY = "; ".join(
    (
        "default-src 'self'",
        # The vendored standard Alpine.js build evaluates its expressions; the CSP build would not need this.
        "script-src 'self' 'unsafe-eval'",
        "style-src 'self'",
        "img-src 'self'",
        "font-src 'self'",
        "connect-src 'self'",
        "object-src 'none'",
        "base-uri 'self'",
        "form-action 'self'",
        "frame-ancestors 'none'",
    )
)
# Only for the debug-only API docs: FastAPI's Swagger UI and ReDoc pages load their scripts, styles,
# fonts and favicon from CDNs, run an inline start-up script and start a blob: web worker.
API_DOCS_CONTENT_SECURITY_POLICY = "; ".join(
    (
        "default-src 'self'",
        "script-src 'self' 'unsafe-inline' https://cdn.jsdelivr.net",
        "style-src 'self' 'unsafe-inline' https://cdn.jsdelivr.net https://fonts.googleapis.com",
        "img-src 'self' data: https://fastapi.tiangolo.com https://cdn.jsdelivr.net",
        "font-src 'self' https://fonts.gstatic.com",
        "connect-src 'self'",
        "worker-src 'self' blob:",
        "object-src 'none'",
        "base-uri 'self'",
        "form-action 'self'",
        "frame-ancestors 'none'",
    )
)
SECURITY_HEADERS = (
    ("Content-Security-Policy", CONTENT_SECURITY_POLICY),
    ("X-Content-Type-Options", "nosniff"),
    ("Referrer-Policy", "same-origin"),
)
# Long enough to fill in the sign-in or setup form, short enough that a leaked token soon stops working.
PRE_SESSION_MAX_AGE_SECONDS = 60 * 60
CSRF_FAILED_MESSAGE = "This form has expired or did not come from Mangarr. Reload the page and try again."
# Keeps a pre-session signature from matching an HMAC the Secret_Key makes for any other purpose.
_PRE_SESSION_SIGNING_CONTEXT = b"mangarr-pre-session-csrf:"
class CsrfError(Exception):
    """A state-changing request carried no CSRF_Token, or one that does not match the Session or pre-session."""
_SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS", "TRACE"})
_FORM_CONTENT_TYPES = ("application/x-www-form-urlencoded", "multipart/form-data")
def load_or_create_secret_key(data_dir: Union[str, Path]) -> bytes:
    """Return the Secret_Key, creating and persisting one if neither the environment nor the file has it."""
    env_value = os.environ.get(SECRET_KEY_ENV)
    if env_value:
        key = env_value.encode("utf-8")
        register_redacted_value(key)
        return key
    key_file = secret_key_path(data_dir)
    try:
        # O_EXCL makes exactly one of several starting processes the writer.
        fd = os.open(key_file, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    except FileExistsError:
        key = _read_stored_key(key_file, wait=True)
    else:
        with os.fdopen(fd, "wb") as handle:
            handle.write(secrets.token_bytes(SECRET_KEY_BYTES))
            handle.flush()
            os.fsync(handle.fileno())
        key = _read_stored_key(key_file, wait=False)
    register_redacted_value(key)
    return key
def _read_stored_key(key_file: Path, wait: bool) -> bytes:
    # The winner may have created the file but not yet written it, so a loser re-reads for a moment.
    deadline = time.monotonic() + (SECRET_KEY_WRITE_WAIT_SECONDS if wait else 0.0)
    while True:
        try:
            data = key_file.read_bytes()
        except OSError as exc:
            raise StartupError(f"Cannot read the secret key file {key_file}: {exc.strerror or exc}") from exc
        if len(data) >= SECRET_KEY_BYTES:
            return data
        if time.monotonic() >= deadline:
            raise StartupError(
                f"The secret key file {key_file} holds {len(data)} bytes; at least {SECRET_KEY_BYTES} are required"
            )
        time.sleep(_SECRET_KEY_POLL_SECONDS)
def create_csrf_token() -> str:
    """Return a new random CSRF_Token to store with one Session."""
    return secrets.token_urlsafe(32)
def verify_csrf_token(expected: Optional[str], provided: Optional[str]) -> bool:
    """Compare the expected CSRF_Token with a submitted one in constant time."""
    if not expected or not provided:
        return False
    return hmac.compare_digest(expected.encode("utf-8"), provided.encode("utf-8"))
def _pre_session_signature(secret_key: bytes, nonce: str) -> str:
    digest = hmac.new(secret_key, _PRE_SESSION_SIGNING_CONTEXT + nonce.encode("utf-8"), hashlib.sha256).digest()
    return base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")
def pre_session_token_is_signed(secret_key: bytes, token: Optional[str]) -> bool:
    """Whether ``token`` is a pre-session CSRF_Token signed with this Secret_Key."""
    nonce, _, signature = (token or "").rpartition(".")
    if not nonce or not signature:
        return False
    return hmac.compare_digest(signature.encode("utf-8"), _pre_session_signature(secret_key, nonce).encode("utf-8"))
def issue_pre_session_token(request: Request) -> str:
    """Return a new signed CSRF_Token for an anonymous form; pass it to ``set_pre_session_cookie`` as well."""
    nonce = create_csrf_token()
    # Signed so that a matching cookie and form token planted by a page that can set cookies for this host fail.
    token = f"{nonce}.{_pre_session_signature(request.app.state.secret_key, nonce)}"
    # render() reads it from here, so the form carries the token the cookie will hold.
    request.state.csrf_token = token
    return token
def _pre_session_cookie_attributes(request: Request) -> dict:
    # Clearing must repeat the attributes used to set the cookie, or some browsers keep it.
    return {
        "path": "/",
        "httponly": True,
        # Strict keeps the cookie off every cross-site request, which is where a login CSRF comes from.
        "samesite": "strict",
        "secure": request.app.state.config.secure_cookies,
    }
def set_pre_session_cookie(request: Request, response: Response, token: str) -> None:
    response.set_cookie(
        PRE_SESSION_COOKIE_NAME, token, max_age=PRE_SESSION_MAX_AGE_SECONDS, **_pre_session_cookie_attributes(request)
    )
def clear_pre_session_cookie(request: Request, response: Response) -> None:
    """Remove the pre-session cookie once a Session, with its own CSRF_Token, has started."""
    response.delete_cookie(PRE_SESSION_COOKIE_NAME, **_pre_session_cookie_attributes(request))
async def require_csrf(request: Request) -> None:
    """Reject a state-changing request whose CSRF_Token does not match the Session, or, before
    sign-in, the pre-session cookie."""
    if request.method in _SAFE_METHODS:
        return
    signed_in = getattr(request.state, "user", None) is not None
    if signed_in:
        expected = getattr(request.state, "csrf_token", None)
    else:
        # The session gate lets anonymous requests through only to the sign-in and setup forms.
        cookie = request.cookies.get(PRE_SESSION_COOKIE_NAME)
        expected = cookie if pre_session_token_is_signed(request.app.state.secret_key, cookie) else None
    provided = request.headers.get(CSRF_HEADER_NAME)
    if not provided and request.headers.get("content-type", "").startswith(_FORM_CONTENT_TYPES):
        value = (await request.form()).get(CSRF_FORM_FIELD)
        provided = value if isinstance(value, str) else None
    if not verify_csrf_token(expected, provided):
        raise CsrfError()
    if not signed_in:
        # A form redisplayed after a rejected attempt keeps the token the cookie still holds.
        request.state.csrf_token = expected
async def _csrf_error_handler(request: Request, exc: CsrfError) -> Response:
    # Deferred: the app package imports this module while it is still initialising.
    from app import error_response
    return error_response(request, 403, CSRF_FAILED_MESSAGE, title="Request rejected")
class SecurityHeadersMiddleware:
    """Pure ASGI middleware so streamed, static and error responses all get the headers."""
    def __init__(self, app: ASGIApp, relaxed_csp_paths: Collection[str] = ()) -> None:
        self.app = app
        self._relaxed_csp_paths = frozenset(relaxed_csp_paths)
    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        relaxed = scope.get("path") in self._relaxed_csp_paths
        async def send_with_headers(message: Message) -> None:
            if message["type"] == "http.response.start":
                headers = MutableHeaders(scope=message)
                for name, value in SECURITY_HEADERS:
                    headers[name] = value
                if relaxed:
                    headers["Content-Security-Policy"] = API_DOCS_CONTENT_SECURITY_POLICY
            await send(message)
        await self.app(scope, receive, send_with_headers)
REDACTED = "[REDACTED]"
# A key whose name marks a secret, followed by its value in key=value, key: value or JSON form.
_KEYED_SECRET = re.compile(
    r"""(?ix)
    (?P<key>[\w-]*(?:password|passwd|secret|token|csrf|session|cookie|authorization)[\w-]*)
    (?P<sep>["']?\s*[:=]\s*)
    (?:
        (?P<quote>["'])(?P<quoted>.*?)(?P=quote)
      | (?!\[REDACTED\])(?:bearer\s+|basic\s+)?(?P<bare>[^\s&,;)}\]"']+)
    )
    """
)
# secrets.token_urlsafe(32) output, the form of every Session_Token and CSRF_Token, even without a key name.
_RAW_TOKEN = re.compile(r"(?<![A-Za-z0-9_-])[A-Za-z0-9_-]{43}(?![A-Za-z0-9_-])")
_redacted_values: set[str] = set()
def register_redacted_value(value: Union[str, bytes]) -> None:
    """Make the log filter hide ``value`` wherever it appears, in the forms it is likely to be printed."""
    if isinstance(value, bytes):
        forms = {value.hex(), repr(value)[2:-1]}
        try:
            forms.add(value.decode("utf-8"))
        except UnicodeDecodeError:
            pass
    else:
        forms = {value}
    # Very short values would blank out ordinary text.
    _redacted_values.update(form for form in forms if len(form) >= 8)
def _redact_keyed(match: re.Match) -> str:
    if match.group("quote"):
        return f"{match.group('key')}{match.group('sep')}{match.group('quote')}{REDACTED}{match.group('quote')}"
    return f"{match.group('key')}{match.group('sep')}{REDACTED}"
def redact(text: str) -> str:
    """Return ``text`` with passwords, Session_Tokens, CSRF_Tokens and the Secret_Key replaced."""
    for value in sorted(_redacted_values, key=len, reverse=True):
        if value in text:
            text = text.replace(value, REDACTED)
    text = _KEYED_SECRET.sub(_redact_keyed, text)
    return _RAW_TOKEN.sub(REDACTED, text)
def _redact_arg(arg: object) -> object:
    return redact(arg) if isinstance(arg, str) else arg
class RedactingFilter(logging.Filter):
    """Rewrite each record so secrets never reach a handler's output."""
    def filter(self, record: logging.LogRecord) -> bool:
        # Redact string arguments in place first so formatters that read record.args (uvicorn's access
        # log) keep working; fall back to a pre-formatted message only when that is not enough.
        if isinstance(record.args, tuple):
            record.args = tuple(_redact_arg(arg) for arg in record.args)
        elif isinstance(record.args, dict):
            record.args = {key: _redact_arg(value) for key, value in record.args.items()}
        try:
            message = record.getMessage()
        except Exception:
            # Leave a broken format string for logging's own error reporting.
            message = None
        if message is not None:
            cleaned = redact(message)
            if cleaned != message:
                record.msg = cleaned
                record.args = None
        if record.exc_info and not record.exc_text:
            record.exc_text = logging.Formatter().formatException(record.exc_info)
        if record.exc_text:
            record.exc_text = redact(record.exc_text)
        if record.stack_info:
            record.stack_info = redact(record.stack_info)
        return True
_SERVER_LOGGERS = ("uvicorn", "uvicorn.error", "uvicorn.access", "gunicorn.error", "gunicorn.access")
def install_log_redaction(logger_names: Iterable[str] = _SERVER_LOGGERS) -> None:
    """Attach the redacting filter to every handler that can emit this process's records.

    Logger filters do not see records propagated from child loggers, so the filter goes on handlers.
    Call again after any later logging configuration adds handlers.
    """
    handlers = list(logging.getLogger().handlers)
    for name in logger_names:
        handlers.extend(logging.getLogger(name).handlers)
    if logging.lastResort is not None:
        handlers.append(logging.lastResort)
    for handler in handlers:
        if not any(isinstance(existing, RedactingFilter) for existing in handler.filters):
            handler.addFilter(RedactingFilter())
def install(app: FastAPI) -> None:
    """Add the security headers, the CSRF check and log redaction to ``app``."""
    # Wrapping the whole stack, rather than add_middleware, also covers the generic 500 page, which
    # Starlette renders in ServerErrorMiddleware outside every user middleware.
    from app import API_DOCS_PATHS
    build_stack = app.build_middleware_stack
    # The docs paths exist only in debug mode; elsewhere the strict policy applies to every path.
    relaxed_paths = API_DOCS_PATHS if getattr(getattr(app.state, "config", None), "debug", False) else ()
    def build_stack_with_security_headers() -> ASGIApp:
        return SecurityHeadersMiddleware(build_stack(), relaxed_paths)
    app.build_middleware_stack = build_stack_with_security_headers  # type: ignore[method-assign]
    # A router-level dependency runs after the session gate has resolved the Session, which no
    # middleware installed outside the gate could see.
    app.router.dependencies.append(Depends(require_csrf))
    app.add_exception_handler(CsrfError, _csrf_error_handler)
    install_log_redaction()
