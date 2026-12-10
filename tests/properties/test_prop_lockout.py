"""Five failed sign-ins within 15 minutes lock the username out on every worker for the next 15 minutes."""
from datetime import datetime, timedelta

import bcrypt
import pytest
from hypothesis import HealthCheck, example, given, settings
from hypothesis import strategies as st
from sqlalchemy import delete

from app import auth
from models.models import LoginAttempt, User
from services.database_utils import create_db_engine, create_session_factory, session_scope

WORKERS = 5
BASE_TIME = datetime(2030, 1, 1, 12, 0, 0)
# Fixed rather than read from the module, so a wrong constant there fails this test.
FAILURES = 5
WINDOW_US = 15 * 60 * 1_000_000
PASSWORD = "correct horse battery"

failures = st.lists(
    st.tuples(st.integers(min_value=0, max_value=WINDOW_US), st.integers(min_value=0, max_value=WORKERS - 1)),
    min_size=FAILURES,
    max_size=FAILURES,
)
# Strictly inside the 15 minutes after the 5th failure.
probes = st.lists(
    st.tuples(st.integers(min_value=0, max_value=WINDOW_US - 1), st.booleans()),
    min_size=1,
    max_size=4,
)
wrong_passwords = st.text(max_size=30).filter(lambda value: value != PASSWORD)


@pytest.fixture
def worker_factories(db_session_factory, db_path):
    # One engine per Web_Worker, so each records and reads attempts over its own SQLite connection.
    engines = [create_db_engine(db_path) for _ in range(WORKERS)]
    yield [create_session_factory(engine) for engine in engines]
    for engine in engines:
        engine.dispose()


def _seed_user(session_factory, username):
    with session_scope(session_factory) as session:
        session.execute(delete(LoginAttempt))
        session.execute(delete(User))
        # A low cost keeps each wrong-password check fast; the lockout does not depend on the cost.
        password_hash = bcrypt.hashpw(PASSWORD.encode("utf-8"), bcrypt.gensalt(rounds=4)).decode("ascii")
        session.add(User(username=username, email="user@example.test", password_hash=password_hash))


def _authenticate(session_factory, username, password, now):
    with session_scope(session_factory) as session:
        result = auth.authenticate(session, username, password, now=now)
        return result.success, result.locked_out, result.message


# The fixtures' database is reused across examples; each example reseeds it.
@settings(suppress_health_check=[HealthCheck.function_scoped_fixture], deadline=None)
@given(
    username=st.text(min_size=1, max_size=100),
    failures=failures,
    wrong_password=wrong_passwords,
    probes=probes,
)
@example(
    username="admin",
    failures=[(0, 0), (1, 1), (2, 2), (3, 3), (WINDOW_US, 4)],
    wrong_password="",
    probes=[(0, True), (WINDOW_US - 1, True)],
)
def test_five_failures_on_any_workers_lock_out_every_worker(
    db_session_factory, worker_factories, username, failures, wrong_password, probes
):
    _seed_user(db_session_factory, username)

    for offset_us, worker in sorted(failures):
        success, _, _ = _authenticate(
            worker_factories[worker], username, wrong_password, BASE_TIME + timedelta(microseconds=offset_us)
        )
        assert not success

    fifth_failure = BASE_TIME + timedelta(microseconds=max(offset for offset, _ in failures))
    for offset_us, correct in sorted(probes):
        now = fifth_failure + timedelta(microseconds=offset_us)
        password = PASSWORD if correct else wrong_password
        for factory in worker_factories:
            assert _authenticate(factory, username, password, now) == (False, True, auth.LOCKED_OUT_MESSAGE)
