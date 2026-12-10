"""Sign-in succeeds only for a stored, active account with its own password."""
import pytest
from hypothesis import HealthCheck, assume, example, given, settings
from hypothesis import strategies as st
from sqlalchemy import func, select

from app import auth
from models.models import User, UserSession

# Credentials an install with a built-in account would most likely accept.
DEFAULT_GUESSES = ["", "admin", "password", "default_password", "default_username", "changeme", "mangarr"]

_USERNAMES = st.one_of(st.just("default_username"), st.just("admin"), st.text(max_size=30))
# At most 18 characters keeps every stored password within bcrypt's 72-byte limit.
_STORED_PASSWORDS = st.text(max_size=18)
_GUESSED_PASSWORDS = st.one_of(st.sampled_from(DEFAULT_GUESSES), st.text(max_size=80))


@st.composite
def scenarios(draw):
    users = draw(
        st.lists(
            st.tuples(_USERNAMES, _STORED_PASSWORDS, st.booleans()),
            max_size=4,
            unique_by=lambda user: user[0],
        )
    )
    names = [name for name, _, _ in users]
    passwords = [password for _, password, _ in users]
    # Drawing from the store as well makes near misses common: a real name, a real password, an inactive owner.
    username = draw(st.one_of([_USERNAMES] + ([st.sampled_from(names)] if names else [])))
    password = draw(st.one_of([_GUESSED_PASSWORDS] + ([st.sampled_from(passwords)] if passwords else [])))
    assume(not any(name == username and stored == password and active for name, stored, active in users))
    return users, username, password


@pytest.fixture
def fast_bcrypt(monkeypatch):
    # The lowest cost keeps 100 examples quick; matching does not depend on the cost.
    monkeypatch.setattr(auth, "BCRYPT_ROUNDS", 4)
    monkeypatch.setattr(auth, "_dummy_hash", None)


@settings(suppress_health_check=[HealthCheck.function_scoped_fixture], deadline=None)
@given(scenario=scenarios())
@example(scenario=([], "default_username", "default_password"))
@example(scenario=([], "default_username", ""))
@example(scenario=([], "admin", "admin"))
@example(scenario=([("default_username", "secret-pass", False)], "default_username", "secret-pass"))
@example(scenario=([("someone", "secret-pass", True)], "default_username", "secret-pass"))
def test_no_account_without_matching_active_user(db_session_factory, fast_bcrypt, scenario):
    users, username, password = scenario
    session = db_session_factory()
    try:
        for index, (name, stored, active) in enumerate(users):
            session.add(
                User(
                    username=name,
                    email=f"user{index}@example.com",
                    password_hash=auth.hash_password(stored),
                    is_active=active,
                )
            )
        session.flush()

        result = auth.authenticate(session, username, password)

        assert result.success is False
        assert result.user is None
        # Failing must not have created an account or a session on the way.
        assert session.scalar(select(func.count()).select_from(User)) == len(users)
        assert session.scalar(select(func.count()).select_from(UserSession)) == 0
    finally:
        # Nothing is committed, so every example starts from an empty store.
        session.rollback()
        session.close()
