"""Property tests: the worker is offline exactly when its heartbeat is missing or older than 60 seconds."""
from datetime import datetime, timedelta, timezone

from hypothesis import HealthCheck, example, given, settings
from hypothesis import strategies as st

from models.models import WorkerHeartbeat
from services.worker_status import get_worker_status

THRESHOLD = timedelta(seconds=60)

# The fixture database is reused across examples; each example rewrites the single heartbeat row.
reuse_db = settings(suppress_health_check=[HealthCheck.function_scoped_fixture])

heartbeat_times = st.datetimes(min_value=datetime(2000, 1, 1), max_value=datetime(2100, 1, 1))
activities = st.sampled_from(["idle", "download_job", "conversion", "update_check"])
# Broad ages rarely land next to the threshold, so half the draws cluster within 5 s of it.
ages = st.one_of(
    st.timedeltas(min_value=timedelta(minutes=-10), max_value=timedelta(days=30)),
    st.integers(min_value=-5_000_000, max_value=5_000_000).map(lambda us: THRESHOLD + timedelta(microseconds=us)),
)
utc_offsets = st.integers(min_value=-14 * 60, max_value=14 * 60).map(lambda m: timezone(timedelta(minutes=m)))


def _store_heartbeat(session, last_seen_at, activity="idle"):
    session.merge(WorkerHeartbeat(id=1, last_seen_at=last_seen_at, worker_pid=1234, current_activity=activity))
    session.commit()
    # Drop the cached object so the status is read back from the database.
    session.expunge_all()


def _remove_heartbeat(session):
    session.query(WorkerHeartbeat).delete()
    session.commit()
    session.expunge_all()


@reuse_db
@given(last_seen_at=heartbeat_times, age=ages, activity=activities)
@example(last_seen_at=datetime(2024, 1, 1), age=THRESHOLD, activity="idle")
@example(last_seen_at=datetime(2024, 1, 1), age=THRESHOLD + timedelta(microseconds=1), activity="idle")
@example(last_seen_at=datetime(2024, 1, 1), age=timedelta(0), activity="idle")
def test_worker_is_online_only_while_heartbeat_is_at_most_sixty_seconds_old(db_session, last_seen_at, age, activity):
    _store_heartbeat(db_session, last_seen_at, activity)

    status = get_worker_status(db_session, last_seen_at + age)

    assert status.online == (age <= THRESHOLD)
    # The offline banner shows when the worker was last seen.
    assert status.last_seen_at == last_seen_at
    if status.online:
        assert status.current_activity == activity


@reuse_db
@given(last_seen_at=heartbeat_times, age=ages, tz=utc_offsets)
def test_timezone_aware_now_gives_the_same_status_as_naive_utc(db_session, last_seen_at, age, tz):
    _store_heartbeat(db_session, last_seen_at)
    naive_now = last_seen_at + age
    aware_now = naive_now.replace(tzinfo=timezone.utc).astimezone(tz)

    assert get_worker_status(db_session, aware_now).online == (age <= THRESHOLD)


@reuse_db
@given(now=heartbeat_times)
def test_missing_heartbeat_row_means_offline(db_session, now):
    _remove_heartbeat(db_session)

    status = get_worker_status(db_session, now)

    assert status.online is False
    assert status.last_seen_at is None


@reuse_db
@given(now=heartbeat_times)
def test_heartbeat_row_without_a_time_means_offline(db_session, now):
    _store_heartbeat(db_session, None)

    status = get_worker_status(db_session, now)

    assert status.online is False
    assert status.last_seen_at is None
