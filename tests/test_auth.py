import hashlib
import sys
import types
from datetime import timedelta

import pytest
from sqlalchemy import func, select

from app import auth
from models.models import LoginAttempt, User, UserSession
from services.errors import StartupError

PASSWORD = "correct horse battery"


@pytest.fixture
def fast_bcrypt(monkeypatch):
    # Cost 12 takes a quarter of a second per hash; only the cost test needs the real value.
    monkeypatch.setattr(auth, "BCRYPT_ROUNDS", 4)
    monkeypatch.setattr(auth, "_dummy_hash", None)


@pytest.fixture
def make_user(db_session, fast_bcrypt):
    def make(username="alice", password=PASSWORD, active=True, admin=False):
        user = User(
            username=username,
            email=f"{username}@example.test",
            password_hash=auth.hash_password(password),
            is_active=active,
            is_superuser=admin,
        )
        db_session.add(user)
        db_session.flush()
        return user

    return make


def _attempt_count(session, username=None):
    stmt = select(func.count()).select_from(LoginAttempt)
    if username is not None:
        stmt = stmt.where(LoginAttempt.username == username)
    return session.scalar(stmt)


def _fail(session, clock, username="alice", password="wrong password"):
    return auth.authenticate(session, username, password, now=clock.now())


# Hashing


def test_hash_uses_bcrypt_with_cost_of_at_least_12():
    hashed = auth.hash_password(PASSWORD)

    assert hashed.startswith("$2b$")
    assert int(hashed.split("$")[2]) >= 12
    assert auth.verify_password(PASSWORD, hashed)


def test_hashing_twice_gives_different_hashes_that_both_verify(fast_bcrypt):
    first = auth.hash_password(PASSWORD)
    second = auth.hash_password(PASSWORD)

    assert first != second
    assert auth.verify_password(PASSWORD, first)
    assert auth.verify_password(PASSWORD, second)


def test_hash_does_not_contain_the_password(fast_bcrypt):
    assert PASSWORD not in auth.hash_password(PASSWORD)


@pytest.mark.parametrize(
    "attempt",
    ["", "correct horse batter", "Correct horse battery", "correct horse battery ", PASSWORD.upper()],
)
def test_verify_rejects_a_different_password(fast_bcrypt, attempt):
    assert not auth.verify_password(attempt, auth.hash_password(PASSWORD))


@pytest.mark.parametrize("password", ["pässwörd-ünïcode", "密码密码密码密码", "a" * 72, "é" * 36])
def test_verify_accepts_unicode_and_72_byte_passwords(fast_bcrypt, password):
    assert auth.verify_password(password, auth.hash_password(password))


@pytest.mark.parametrize("stored", ["", "not-a-hash", hashlib.sha256(PASSWORD.encode()).hexdigest(), PASSWORD])
def test_verify_treats_non_bcrypt_stored_values_as_a_mismatch(stored):
    # Covers the removed SHA256 fallback and plain-text comparison.
    assert auth.verify_password(PASSWORD, stored) is False


def test_verify_rejects_an_over_long_password_without_raising(fast_bcrypt):
    hashed = auth.hash_password("a" * 72)

    assert auth.verify_password("a" * 73, hashed) is False


# Missing bcrypt


def test_check_bcrypt_available_passes_with_bcrypt_installed():
    auth.check_bcrypt_available()


def test_missing_bcrypt_raises_startup_error_naming_bcrypt(monkeypatch):
    # A None entry makes the import fail as if the package were not installed.
    monkeypatch.setitem(sys.modules, "bcrypt", None)

    with pytest.raises(StartupError, match="bcrypt"):
        auth.check_bcrypt_available()


def test_hashing_without_bcrypt_raises_startup_error(monkeypatch):
    monkeypatch.setitem(sys.modules, "bcrypt", None)

    with pytest.raises(StartupError, match="bcrypt"):
        auth.hash_password(PASSWORD)
    with pytest.raises(StartupError, match="bcrypt"):
        auth.verify_password(PASSWORD, "$2b$12$" + "a" * 53)


def test_broken_bcrypt_raises_startup_error_naming_bcrypt(monkeypatch):
    broken = types.ModuleType("bcrypt")
    broken.gensalt = lambda rounds=12: b"$2b$04$" + b"a" * 22
    broken.hashpw = lambda password, salt: salt + b"b" * 31
    broken.checkpw = lambda password, hashed: False
    monkeypatch.setitem(sys.modules, "bcrypt", broken)

    with pytest.raises(StartupError, match="bcrypt"):
        auth.check_bcrypt_available()


def test_bcrypt_that_raises_gives_startup_error_naming_bcrypt(monkeypatch):
    def explode(*args, **kwargs):
        raise AttributeError("module 'bcrypt' has no attribute '__about__'")

    broken = types.ModuleType("bcrypt")
    broken.gensalt = explode
    broken.hashpw = explode
    broken.checkpw = explode
    monkeypatch.setitem(sys.modules, "bcrypt", broken)

    with pytest.raises(StartupError, match="bcrypt"):
        auth.check_bcrypt_available()


# Authentication


def test_correct_password_authenticates_and_records_success(db_session, make_user, fake_clock):
    user = make_user()

    result = auth.authenticate(db_session, "alice", PASSWORD, ip="10.0.0.5", now=fake_clock.now())

    assert result.success
    assert result.user is user
    assert result.message is None
    attempt = db_session.scalars(select(LoginAttempt)).one()
    assert (attempt.username, attempt.succeeded, attempt.ip_address) == ("alice", True, "10.0.0.5")
    assert attempt.created_at == fake_clock.now()


def test_authenticate_does_not_create_a_session(db_session, make_user, fake_clock):
    make_user()

    auth.authenticate(db_session, "alice", PASSWORD, now=fake_clock.now())

    assert db_session.scalar(select(func.count()).select_from(UserSession)) == 0


@pytest.mark.parametrize(
    "username",
    ["default_username", "admin", "administrator", "root", "user", "alice2", "ALICE", "Alice", " alice", "alice ", ""],
)
@pytest.mark.parametrize("password", ["", "password", "default_password", "admin", PASSWORD])
def test_unknown_usernames_are_rejected_for_any_password(db_session, make_user, fake_clock, username, password):
    make_user("alice")

    result = auth.authenticate(db_session, username, password, now=fake_clock.now())

    assert not result.success
    assert result.user is None
    assert result.message == auth.GENERIC_FAILURE_MESSAGE


@pytest.mark.parametrize("username", ["alice", "bob", "default_username", "admin"])
@pytest.mark.parametrize("password", ["", "wrong password", "default_password", PASSWORD + "x", PASSWORD.upper()])
def test_wrong_password_is_rejected_for_every_stored_username(db_session, make_user, fake_clock, username, password):
    for name in ("alice", "bob", "default_username", "admin"):
        make_user(name)

    result = auth.authenticate(db_session, username, password, now=fake_clock.now())

    assert not result.success
    assert result.user is None
    assert result.message == auth.GENERIC_FAILURE_MESSAGE
    attempt = db_session.scalars(select(LoginAttempt)).one()
    assert (attempt.username, attempt.succeeded) == (username, False)


@pytest.mark.parametrize("password", ["", "password", "default_password", "anything at all"])
def test_empty_user_store_has_no_default_account(db_session, fast_bcrypt, fake_clock, password):
    result = auth.authenticate(db_session, "default_username", password, now=fake_clock.now())

    assert not result.success
    assert db_session.scalar(select(func.count()).select_from(User)) == 0


def test_deactivated_account_gets_the_generic_message(db_session, make_user, fake_clock):
    make_user("alice", active=False)

    deactivated = auth.authenticate(db_session, "alice", PASSWORD, now=fake_clock.now())
    wrong_password = auth.authenticate(db_session, "alice", "wrong password", now=fake_clock.now())
    unknown = auth.authenticate(db_session, "nobody", PASSWORD, now=fake_clock.now())

    assert not deactivated.success
    assert deactivated.user is None
    assert deactivated.message == wrong_password.message == unknown.message == auth.GENERIC_FAILURE_MESSAGE


def test_stored_non_bcrypt_hash_never_authenticates(db_session, fast_bcrypt, fake_clock):
    db_session.add(
        User(
            username="legacy",
            email="legacy@example.test",
            password_hash=hashlib.sha256(PASSWORD.encode()).hexdigest(),
            is_active=True,
        )
    )
    db_session.flush()

    assert not auth.authenticate(db_session, "legacy", PASSWORD, now=fake_clock.now()).success


# Sessions


def test_create_session_stores_only_the_token_hash(db_session, make_user, fake_clock):
    user = make_user()

    token, record = auth.create_session(db_session, user.id, ip="10.0.0.5", now=fake_clock.now())

    # 32 random bytes encode to at least 43 URL-safe characters.
    assert len(token) >= 43
    assert record.token_hash == hashlib.sha256(token.encode("utf-8")).hexdigest()
    stored = db_session.scalars(select(UserSession)).one()
    assert token not in (stored.token_hash, stored.csrf_token, stored.ip_address)
    assert stored.user_id == user.id
    assert stored.ip_address == "10.0.0.5"
    assert stored.is_valid


def test_create_session_expires_after_seven_days(db_session, make_user, fake_clock):
    user = make_user()

    _, record = auth.create_session(db_session, user.id, now=fake_clock.now())

    assert record.expires_at == fake_clock.now() + timedelta(days=7)


def test_create_session_fills_a_csrf_token(db_session, make_user, fake_clock):
    user = make_user()

    _, first = auth.create_session(db_session, user.id, now=fake_clock.now())
    _, second = auth.create_session(db_session, user.id, now=fake_clock.now())

    assert first.csrf_token
    assert len(first.csrf_token) >= 43
    assert first.csrf_token != second.csrf_token


def test_each_session_gets_a_new_token(db_session, make_user, fake_clock):
    user = make_user()

    tokens = {auth.create_session(db_session, user.id, now=fake_clock.now())[0] for _ in range(20)}

    assert len(tokens) == 20


def test_resolve_session_returns_the_session_for_its_token(db_session, make_user, fake_clock):
    user = make_user()
    token, record = auth.create_session(db_session, user.id, now=fake_clock.now())

    resolved = auth.resolve_session(db_session, token, now=fake_clock.now())

    assert resolved is record
    assert resolved.user is user


@pytest.mark.parametrize("token", [None, "", "unknown-token"])
def test_resolve_session_rejects_missing_or_unknown_tokens(db_session, make_user, fake_clock, token):
    user = make_user()
    auth.create_session(db_session, user.id, now=fake_clock.now())

    assert auth.resolve_session(db_session, token, now=fake_clock.now()) is None


def test_resolve_session_rejects_the_stored_hash_as_a_token(db_session, make_user, fake_clock):
    user = make_user()
    _, record = auth.create_session(db_session, user.id, now=fake_clock.now())

    assert auth.resolve_session(db_session, record.token_hash, now=fake_clock.now()) is None


def test_session_is_valid_until_seven_days_have_passed(db_session, make_user, fake_clock):
    user = make_user()
    token, _ = auth.create_session(db_session, user.id, now=fake_clock.now())

    fake_clock.advance(timedelta(days=7) - timedelta(seconds=1))
    assert auth.resolve_session(db_session, token, now=fake_clock.now()) is not None

    fake_clock.advance(timedelta(seconds=1))
    assert auth.resolve_session(db_session, token, now=fake_clock.now()) is None


def test_invalidate_session_ends_only_that_session(db_session, make_user, fake_clock):
    user = make_user()
    signed_out, _ = auth.create_session(db_session, user.id, now=fake_clock.now())
    other, _ = auth.create_session(db_session, user.id, now=fake_clock.now())

    auth.invalidate_session(db_session, signed_out)

    assert auth.resolve_session(db_session, signed_out, now=fake_clock.now()) is None
    assert auth.resolve_session(db_session, other, now=fake_clock.now()) is not None
    rows = db_session.scalars(select(UserSession).order_by(UserSession.id)).all()
    assert [row.is_valid for row in rows] == [False, True]


@pytest.mark.parametrize("token", [None, "", "unknown-token"])
def test_invalidate_session_ignores_missing_or_unknown_tokens(db_session, make_user, fake_clock, token):
    user = make_user()
    kept, _ = auth.create_session(db_session, user.id, now=fake_clock.now())

    auth.invalidate_session(db_session, token)

    assert auth.resolve_session(db_session, kept, now=fake_clock.now()) is not None


def test_invalidate_user_sessions_ends_every_session_of_that_user(db_session, make_user, fake_clock):
    alice = make_user("alice")
    bob = make_user("bob")
    alice_tokens = [auth.create_session(db_session, alice.id, now=fake_clock.now())[0] for _ in range(3)]
    bob_token, _ = auth.create_session(db_session, bob.id, now=fake_clock.now())

    count = auth.invalidate_user_sessions(db_session, alice.id)

    assert count == 3
    assert all(auth.resolve_session(db_session, token, now=fake_clock.now()) is None for token in alice_tokens)
    assert auth.resolve_session(db_session, bob_token, now=fake_clock.now()) is not None


def test_invalidate_user_sessions_can_keep_the_current_session(db_session, make_user, fake_clock):
    user = make_user()
    current, _ = auth.create_session(db_session, user.id, now=fake_clock.now())
    others = [auth.create_session(db_session, user.id, now=fake_clock.now())[0] for _ in range(2)]

    count = auth.invalidate_user_sessions(db_session, user.id, keep_token=current)

    assert count == 2
    assert auth.resolve_session(db_session, current, now=fake_clock.now()) is not None
    assert all(auth.resolve_session(db_session, token, now=fake_clock.now()) is None for token in others)


def test_sessions_of_a_deactivated_user_do_not_resolve(db_session, make_user, fake_clock):
    user = make_user()
    token, _ = auth.create_session(db_session, user.id, now=fake_clock.now())

    user.is_active = False
    db_session.flush()

    assert auth.resolve_session(db_session, token, now=fake_clock.now()) is None


# Lockout


def test_four_failures_do_not_lock_out(db_session, make_user, fake_clock):
    make_user()
    for _ in range(4):
        _fail(db_session, fake_clock)
        fake_clock.advance(timedelta(minutes=1))

    assert not auth.is_locked_out(db_session, "alice", now=fake_clock.now())
    assert auth.authenticate(db_session, "alice", PASSWORD, now=fake_clock.now()).success


def test_fifth_failure_within_fifteen_minutes_locks_out_even_the_right_password(db_session, make_user, fake_clock):
    make_user()
    for _ in range(4):
        _fail(db_session, fake_clock)
        fake_clock.advance(timedelta(minutes=3))
    # The fifth failure lands 12 minutes after the first.
    _fail(db_session, fake_clock)

    assert auth.is_locked_out(db_session, "alice", now=fake_clock.now())
    result = auth.authenticate(db_session, "alice", PASSWORD, now=fake_clock.now())
    assert not result.success
    assert result.locked_out
    assert result.user is None
    assert result.message == auth.LOCKED_OUT_MESSAGE


def test_five_failures_spanning_exactly_fifteen_minutes_lock_out(db_session, make_user, fake_clock):
    make_user()
    for i in range(5):
        _fail(db_session, fake_clock)
        if i < 4:
            fake_clock.advance(timedelta(seconds=225))

    assert auth.is_locked_out(db_session, "alice", now=fake_clock.now())


def test_five_failures_spread_over_more_than_fifteen_minutes_do_not_lock_out(db_session, make_user, fake_clock):
    make_user()
    for i in range(5):
        _fail(db_session, fake_clock)
        if i < 4:
            fake_clock.advance(timedelta(minutes=4))

    assert not auth.is_locked_out(db_session, "alice", now=fake_clock.now())
    assert auth.authenticate(db_session, "alice", PASSWORD, now=fake_clock.now()).success


def test_lockout_lasts_fifteen_minutes_after_the_fifth_failure(db_session, make_user, fake_clock):
    make_user()
    for _ in range(5):
        _fail(db_session, fake_clock)
    fifth_failure = fake_clock.now()

    fake_clock.advance(timedelta(minutes=15) - timedelta(seconds=1))
    assert auth.is_locked_out(db_session, "alice", now=fake_clock.now())
    assert auth.authenticate(db_session, "alice", PASSWORD, now=fake_clock.now()).locked_out

    fake_clock.advance(timedelta(seconds=1))
    assert fake_clock.now() == fifth_failure + timedelta(minutes=15)
    assert not auth.is_locked_out(db_session, "alice", now=fake_clock.now())
    assert auth.authenticate(db_session, "alice", PASSWORD, now=fake_clock.now()).success


def test_attempts_during_a_lockout_are_not_recorded_and_do_not_extend_it(db_session, make_user, fake_clock):
    make_user()
    for _ in range(5):
        _fail(db_session, fake_clock)

    for _ in range(10):
        fake_clock.advance(timedelta(minutes=1))
        assert _fail(db_session, fake_clock).locked_out

    assert _attempt_count(db_session, "alice") == 5
    fake_clock.advance(timedelta(minutes=5))
    assert auth.authenticate(db_session, "alice", PASSWORD, now=fake_clock.now()).success


def test_lockout_applies_per_username(db_session, make_user, fake_clock):
    make_user("alice")
    make_user("bob")
    for _ in range(5):
        _fail(db_session, fake_clock, "alice")

    assert auth.authenticate(db_session, "alice", PASSWORD, now=fake_clock.now()).locked_out
    assert auth.authenticate(db_session, "bob", PASSWORD, now=fake_clock.now()).success


def test_unknown_usernames_lock_out_with_the_same_message(db_session, fast_bcrypt, fake_clock):
    for _ in range(5):
        _fail(db_session, fake_clock, "default_username")

    result = _fail(db_session, fake_clock, "default_username")

    assert result.locked_out
    assert result.message == auth.LOCKED_OUT_MESSAGE


def test_successful_sign_ins_do_not_count_towards_a_lockout(db_session, make_user, fake_clock):
    make_user()
    for _ in range(4):
        _fail(db_session, fake_clock)
    for _ in range(3):
        assert auth.authenticate(db_session, "alice", PASSWORD, now=fake_clock.now()).success

    assert not auth.is_locked_out(db_session, "alice", now=fake_clock.now())


def test_failures_recorded_by_other_workers_count(db_session_factory, fake_clock, fast_bcrypt):
    # Separate sessions stand in for separate Web_Workers sharing one database.
    with db_session_factory() as setup:
        setup.add(User(username="alice", email="alice@example.test", password_hash=auth.hash_password(PASSWORD)))
        setup.commit()
    for _ in range(5):
        with db_session_factory() as worker:
            assert not _fail(worker, fake_clock).success
            worker.commit()

    with db_session_factory() as other_worker:
        assert auth.is_locked_out(other_worker, "alice", now=fake_clock.now())
        assert auth.authenticate(other_worker, "alice", PASSWORD, now=fake_clock.now()).locked_out


def test_record_attempt_and_is_locked_out_use_the_given_time(db_session, fake_clock):
    for _ in range(5):
        auth.record_attempt(db_session, "alice", False, ip="10.0.0.5", now=fake_clock.now())

    assert auth.is_locked_out(db_session, "alice", now=fake_clock.now())
    # A failure recorded in the future of the checked time does not count yet.
    assert not auth.is_locked_out(db_session, "alice", now=fake_clock.now() - timedelta(seconds=1))
    assert not auth.is_locked_out(db_session, "alice", now=fake_clock.now() + timedelta(minutes=15))
    assert _attempt_count(db_session) == 5
