"""Auth_Service: password hashing, database-backed sessions and sign-in lockout.

Functions that write only add and flush; the caller owns the transaction
(``run_write`` or ``session_scope``), so a sign-in and its attempt row commit together.
Times are naive UTC to match the model column defaults.
"""
from __future__ import annotations

import hashlib
import importlib
import secrets
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Optional

from sqlalchemy import select, update
from sqlalchemy.orm import Session

from models.models import LoginAttempt, User, UserSession
from services.errors import StartupError

BCRYPT_ROUNDS = 12
SESSION_LIFETIME = timedelta(days=7)
SESSION_TOKEN_BYTES = 32
LOCKOUT_THRESHOLD = 5
LOCKOUT_WINDOW = timedelta(minutes=15)
LOCKOUT_DURATION = timedelta(minutes=15)

GENERIC_FAILURE_MESSAGE = "Invalid username or password."
LOCKED_OUT_MESSAGE = "Too many failed sign-in attempts. Try again in 15 minutes."

# Verified against for unknown usernames so they take as long as known ones.
_dummy_hash: Optional[bytes] = None


@dataclass(frozen=True)
class AuthResult:
    success: bool
    user: Optional[User] = None
    message: Optional[str] = None
    locked_out: bool = False


def _bcrypt():
    # Imported on use so a missing bcrypt surfaces as a StartupError, not an import failure of this module.
    try:
        return importlib.import_module("bcrypt")
    except ImportError as exc:
        raise StartupError(f"bcrypt is required for password hashing but could not be imported: {exc}") from exc


def check_bcrypt_available() -> None:
    """Raise ``StartupError`` naming bcrypt unless it imports and can hash and verify."""
    bcrypt = _bcrypt()
    try:
        probe = bcrypt.hashpw(b"mangarr-startup-check", bcrypt.gensalt(rounds=4))
        ok = bcrypt.checkpw(b"mangarr-startup-check", probe)
    except Exception as exc:
        raise StartupError(f"bcrypt is installed but not working: {exc}") from exc
    if not ok:
        raise StartupError("bcrypt is installed but failed to verify a password it just hashed")


def hash_password(password: str) -> str:
    bcrypt = _bcrypt()
    return bcrypt.hashpw(password.encode("utf-8"), bcrypt.gensalt(rounds=BCRYPT_ROUNDS)).decode("ascii")


def verify_password(password: str, stored: str) -> bool:
    bcrypt = _bcrypt()
    try:
        return bcrypt.checkpw(password.encode("utf-8"), stored.encode("ascii"))
    except (ValueError, TypeError, UnicodeEncodeError):
        # Malformed stored hashes and over-long passwords are a mismatch, never an error page.
        return False


def _burn_verify(password: str) -> None:
    global _dummy_hash
    if _dummy_hash is None:
        _dummy_hash = hash_password(secrets.token_urlsafe(16)).encode("ascii")
    verify_password(password, _dummy_hash.decode("ascii"))


def hash_session_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def record_attempt(
    session: Session,
    username: str,
    succeeded: bool,
    ip: Optional[str] = None,
    now: Optional[datetime] = None,
) -> LoginAttempt:
    attempt = LoginAttempt(
        username=username,
        ip_address=ip,
        succeeded=succeeded,
        created_at=now or datetime.utcnow(),
    )
    session.add(attempt)
    session.flush()
    return attempt


def is_locked_out(session: Session, username: str, now: Optional[datetime] = None) -> bool:
    """True while ``username`` is inside the 15 minutes after its 5th failure within 15 minutes.

    Counted from the database, so failures recorded by any Web_Worker count.
    """
    now = now or datetime.utcnow()
    # The earliest failure that can still matter starts a window ending inside the lockout.
    horizon = now - LOCKOUT_DURATION - LOCKOUT_WINDOW
    failures = session.scalars(
        select(LoginAttempt.created_at)
        .where(
            LoginAttempt.username == username,
            LoginAttempt.succeeded.is_(False),
            LoginAttempt.created_at >= horizon,
            LoginAttempt.created_at <= now,
        )
        .order_by(LoginAttempt.created_at)
    ).all()
    for i in range(LOCKOUT_THRESHOLD - 1, len(failures)):
        last = failures[i]
        first = failures[i - LOCKOUT_THRESHOLD + 1]
        if last - first <= LOCKOUT_WINDOW and now - last < LOCKOUT_DURATION:
            return True
    return False


def authenticate(
    session: Session,
    username: str,
    password: str,
    ip: Optional[str] = None,
    now: Optional[datetime] = None,
) -> AuthResult:
    """Check credentials against stored users only and record the attempt."""
    now = now or datetime.utcnow()
    if is_locked_out(session, username, now):
        # Not recorded, so repeated tries during a lockout do not extend it.
        return AuthResult(success=False, message=LOCKED_OUT_MESSAGE, locked_out=True)
    user = session.scalars(select(User).where(User.username == username)).first()
    if user is None:
        _burn_verify(password)
        ok = False
    else:
        ok = verify_password(password, user.password_hash) and bool(user.is_active)
    record_attempt(session, username, ok, ip, now)
    if not ok:
        return AuthResult(success=False, message=GENERIC_FAILURE_MESSAGE)
    return AuthResult(success=True, user=user)


def create_session(
    session: Session,
    user_id: int,
    ip: Optional[str] = None,
    now: Optional[datetime] = None,
) -> tuple[str, UserSession]:
    """Return the raw Session_Token for the cookie and the stored row, which holds only its hash."""
    now = now or datetime.utcnow()
    token = secrets.token_urlsafe(SESSION_TOKEN_BYTES)
    record = UserSession(
        user_id=user_id,
        token_hash=hash_session_token(token),
        # Every session gets a CSRF token so state-changing requests can be checked from the first page.
        csrf_token=secrets.token_urlsafe(32),
        ip_address=ip,
        is_valid=True,
        expires_at=now + SESSION_LIFETIME,
    )
    session.add(record)
    session.flush()
    return token, record


def resolve_session(session: Session, token: Optional[str], now: Optional[datetime] = None) -> Optional[UserSession]:
    """Return the valid, unexpired session of an active user for ``token``, else None."""
    if not token:
        return None
    now = now or datetime.utcnow()
    record = session.scalars(select(UserSession).where(UserSession.token_hash == hash_session_token(token))).first()
    if record is None or not record.is_valid or record.expires_at <= now:
        return None
    if record.user is None or not record.user.is_active:
        return None
    return record


def invalidate_session(session: Session, token: Optional[str]) -> None:
    if not token:
        return
    session.execute(
        update(UserSession).where(UserSession.token_hash == hash_session_token(token)).values(is_valid=False)
    )


def invalidate_user_sessions(session: Session, user_id: int, keep_token: Optional[str] = None) -> int:
    """Invalidate every session of ``user_id`` except the one for ``keep_token``; return the count."""
    stmt = update(UserSession).where(UserSession.user_id == user_id, UserSession.is_valid.is_(True))
    if keep_token:
        stmt = stmt.where(UserSession.token_hash != hash_session_token(keep_token))
    return session.execute(stmt.values(is_valid=False)).rowcount
