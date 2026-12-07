"""Property test: /health answers 200 exactly when the database is reachable, whatever the worker state."""
from datetime import datetime, timedelta, timezone

import pytest
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from app.constants import HEALTH
from models.models import WorkerHeartbeat
from services import database_utils

THRESHOLD = timedelta(seconds=60)

# The client and databases are built once per test; each example rewrites the heartbeat row.
reuse_fixtures = settings(suppress_health_check=[HealthCheck.function_scoped_fixture])

# Ways the database can fail to answer, from a factory that was never set up to a file SQLite cannot use.
UNREACHABLE_MODES = ("uninitialised", "directory", "not_a_database", "missing_parent")

ages = st.one_of(
    st.timedeltas(min_value=timedelta(minutes=-10), max_value=timedelta(days=30)),
    # Broad ages rarely land next to the offline threshold, so some draws cluster around it.
    st.integers(min_value=-5_000_000, max_value=5_000_000).map(lambda us: THRESHOLD + timedelta(microseconds=us)),
)
worker_states = st.one_of(
    st.just(("missing", None, None)),
    st.tuples(st.just("no_time"), st.none(), st.sampled_from(["idle", "download_job"])),
    st.tuples(st.just("heartbeat"), ages, st.sampled_from(["idle", "download_job", "conversion", "update_check"])),
)
database_states = st.one_of(st.just("reachable"), st.sampled_from(UNREACHABLE_MODES))


@pytest.fixture
def anonymous_client(web_client):
    return web_client(None)


@pytest.fixture
def unreachable_factories(tmp_dir):
    directory = tmp_dir / "is-a-directory"
    directory.mkdir()
    garbage = tmp_dir / "garbage.db"
    garbage.write_bytes(b"this is not an SQLite database file " * 64)
    paths = {
        "directory": directory,
        "not_a_database": garbage,
        "missing_parent": tmp_dir / "no-such-folder" / "mangarr.db",
    }
    factories = {
        mode: database_utils.create_session_factory(database_utils.create_db_engine(path))
        for mode, path in paths.items()
    }
    factories["uninitialised"] = None
    yield factories
    for factory in factories.values():
        if factory is not None:
            factory.kw["bind"].dispose()


def _store_worker_state(session_factory, state):
    kind, age, activity = state
    with session_factory() as session:
        session.query(WorkerHeartbeat).delete()
        if kind != "missing":
            # Naive UTC, as the worker stores it, measured back from the real clock the route reads.
            last_seen_at = None if age is None else datetime.now(timezone.utc).replace(tzinfo=None) - age
            session.add(WorkerHeartbeat(id=1, last_seen_at=last_seen_at, worker_pid=4321, current_activity=activity))
        session.commit()


@reuse_fixtures
@given(worker_state=worker_states, database_state=database_states)
def test_health_status_follows_database_reachability_only(
    anonymous_client, db_session_factory, unreachable_factories, monkeypatch, worker_state, database_state
):
    _store_worker_state(db_session_factory, worker_state)
    reachable = database_state == "reachable"
    with monkeypatch.context() as patch:
        if not reachable:
            patch.setattr(database_utils, "_default_session_factory", unreachable_factories[database_state])
        response = anonymous_client.get(HEALTH)

    assert response.status_code == (200 if reachable else 503)
    assert response.json()["database"] == ("reachable" if reachable else "unreachable")
