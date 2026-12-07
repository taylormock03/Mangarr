"""Unknown usernames, wrong passwords and deactivated accounts are rejected identically."""
import pytest
from hypothesis import HealthCheck, assume, given, settings
from hypothesis import strategies as st

from app import auth
from models.models import User

_USERNAMES = st.text(max_size=30)
# At most 18 characters keeps every stored password within bcrypt's 72-byte limit.
_STORED_PASSWORDS = st.text(max_size=18)
_GUESSED_PASSWORDS = st.text(max_size=80)


@st.composite
def scenarios(draw):
    active_name, inactive_name, unknown_name = draw(st.lists(_USERNAMES, min_size=3, max_size=3, unique=True))
    active_password = draw(_STORED_PASSWORDS)
    inactive_password = draw(_STORED_PASSWORDS)
    wrong_password = draw(_GUESSED_PASSWORDS)
    assume(wrong_password != active_password)
    # The unknown name sometimes reuses a real password, so only the name differs.
    unknown_password = draw(st.one_of(_GUESSED_PASSWORDS, st.just(active_password)))
    return {
        "active": (active_name, active_password),
        "inactive": (inactive_name, inactive_password),
        "unknown name": (unknown_name, unknown_password),
        "wrong password": (active_name, wrong_password),
        "deactivated": (inactive_name, inactive_password),
    }


@pytest.fixture
def fast_bcrypt(monkeypatch):
    # The lowest cost keeps 100 examples quick; the rejection does not depend on the cost.
    monkeypatch.setattr(auth, "BCRYPT_ROUNDS", 4)
    monkeypatch.setattr(auth, "_dummy_hash", None)


@settings(suppress_health_check=[HealthCheck.function_scoped_fixture], deadline=None)
@given(scenario=scenarios())
def test_failure_causes_share_one_rejection(db_session_factory, fast_bcrypt, scenario):
    session = db_session_factory()
    try:
        for index, key in enumerate(("active", "inactive")):
            name, password = scenario[key]
            session.add(
                User(
                    username=name,
                    email=f"user{index}@example.com",
                    password_hash=auth.hash_password(password),
                    is_active=key == "active",
                )
            )
        session.flush()

        results = {
            cause: auth.authenticate(session, *scenario[cause])
            for cause in ("unknown name", "wrong password", "deactivated")
        }

        for result in results.values():
            assert result.success is False
            assert result.message
        # The whole result is compared, so no field can hint at which value was wrong.
        assert len(set(results.values())) == 1, results
    finally:
        # Nothing is committed, so failures never add up to a lockout across examples.
        session.rollback()
        session.close()
