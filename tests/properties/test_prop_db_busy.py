"""A write that keeps hitting a locked database is retried a bounded number of times."""
import sqlite3

import pytest
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st
from sqlalchemy import text
from sqlalchemy.exc import OperationalError

from services import database_utils
from services.errors import DatabaseBusyError

# Fixed rather than read from the module, so raising the retry limit there fails this test.
MAX_ATTEMPTS = 1 + 3


@pytest.fixture
def busy_db(tmp_dir, monkeypatch):
    # A zero busy timeout makes each locked attempt fail at once instead of waiting 5 s.
    monkeypatch.setattr(database_utils, "BUSY_TIMEOUT_MS", 0)
    path = tmp_dir / "busy.db"
    engine = database_utils.create_db_engine(path)
    with engine.begin() as connection:
        connection.execute(text("CREATE TABLE probe (id INTEGER PRIMARY KEY, value INTEGER NOT NULL)"))
    yield path, database_utils.create_session_factory(engine)
    engine.dispose()


class Blocker:
    """A second connection holding the write lock, as another process would."""

    def __init__(self, path):
        self.connection = sqlite3.connect(path, isolation_level=None, timeout=0)
        self.connection.execute("BEGIN IMMEDIATE")
        self.held = True

    def release(self):
        if self.held:
            self.connection.execute("COMMIT")
            self.held = False

    def close(self):
        self.release()
        self.connection.close()


def _row_count(factory):
    with database_utils.session_scope(factory) as session:
        return session.execute(text("SELECT COUNT(*) FROM probe")).scalar_one()


# The fixture's database is reused across examples; each example empties the table first.
@settings(suppress_health_check=[HealthCheck.function_scoped_fixture])
@given(
    locked_attempts=st.integers(min_value=0, max_value=MAX_ATTEMPTS + 4),
    values=st.lists(st.integers(min_value=-(2**63), max_value=2**63 - 1), min_size=1, max_size=4),
)
def test_locked_write_is_retried_at_most_three_times_then_reports_busy(busy_db, locked_attempts, values):
    path, factory = busy_db
    with database_utils.session_scope(factory) as session:
        session.execute(text("DELETE FROM probe"))

    attempts = 0
    blocker = Blocker(path)

    def write(session):
        nonlocal attempts
        attempts += 1
        if attempts > locked_attempts:
            blocker.release()
        for value in values:
            session.execute(text("INSERT INTO probe (value) VALUES (:value)"), {"value": value})
        return attempts

    try:
        if locked_attempts < MAX_ATTEMPTS:
            assert database_utils.run_write(write, factory) == locked_attempts + 1
        else:
            with pytest.raises(DatabaseBusyError) as raised:
                database_utils.run_write(write, factory)
            assert isinstance(raised.value.__cause__, OperationalError)
    finally:
        blocker.close()

    assert attempts == min(locked_attempts, MAX_ATTEMPTS - 1) + 1
    # A failed attempt must leave nothing behind, and the successful one commits exactly once.
    assert _row_count(factory) == (len(values) if locked_attempts < MAX_ATTEMPTS else 0)
