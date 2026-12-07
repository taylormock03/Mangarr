"""Worker_Heartbeat writes from the Background_Worker poll loop."""
import os
from datetime import timedelta, timezone

import pytest

from models.models import WorkerHeartbeat
from services.worker import heartbeat
from services.worker.heartbeat import Heartbeat


@pytest.fixture(autouse=True)
def fresh_default_heartbeat():
    heartbeat.reset()
    yield
    heartbeat.reset()


def _row(session_factory):
    with session_factory() as session:
        rows = session.query(WorkerHeartbeat).all()
        assert len(rows) <= 1
        if not rows:
            return None
        session.expunge(rows[0])
        return rows[0]


def test_first_poll_writes_the_heartbeat_row(db_session_factory, fake_clock):
    beat = Heartbeat(db_session_factory)

    assert beat.touch_if_due(fake_clock.now(), "idle") is True

    row = _row(db_session_factory)
    assert row.id == 1
    assert row.last_seen_at == fake_clock.now()


def test_heartbeat_is_written_every_ten_seconds(db_session_factory, fake_clock):
    beat = Heartbeat(db_session_factory)
    start = fake_clock.now()
    written = []

    for _ in range(61):
        if beat.touch_if_due(fake_clock.now(), "idle"):
            written.append(fake_clock.now())
        fake_clock.advance(1)

    assert written == [start + timedelta(seconds=s) for s in range(0, 61, 10)]
    assert _row(db_session_factory).last_seen_at == start + timedelta(seconds=60)


def test_heartbeat_is_not_written_before_ten_seconds_pass(db_session_factory, fake_clock):
    beat = Heartbeat(db_session_factory)
    first = fake_clock.now()
    beat.touch_if_due(first, "idle")

    fake_clock.advance(timedelta(seconds=10) - timedelta(microseconds=1))
    assert beat.touch_if_due(fake_clock.now(), "idle") is False
    assert _row(db_session_factory).last_seen_at == first

    fake_clock.advance(timedelta(microseconds=1))
    assert beat.touch_if_due(fake_clock.now(), "idle") is True
    assert _row(db_session_factory).last_seen_at == first + timedelta(seconds=10)


def test_three_second_polls_write_on_the_last_poll_before_the_beat_turns_ten_seconds_old(
    db_session_factory, fake_clock
):
    beat = Heartbeat(db_session_factory)
    written = []

    for _ in range(40):
        if beat.touch_if_due(fake_clock.now(), "download_job", within=timedelta(seconds=3)):
            written.append(fake_clock.now())
        fake_clock.advance(3)

    gaps = {later - earlier for earlier, later in zip(written, written[1:])}
    assert gaps == {timedelta(seconds=9)}


def test_a_check_whose_next_one_lands_exactly_on_ten_seconds_leaves_the_beat_to_it(db_session_factory, fake_clock):
    beat = Heartbeat(db_session_factory)
    written = []

    for _ in range(31):
        if beat.touch_if_due(fake_clock.now(), "idle", within=timedelta(seconds=1)):
            written.append(fake_clock.now())
        fake_clock.advance(1)

    gaps = {later - earlier for earlier, later in zip(written, written[1:])}
    assert gaps == {timedelta(seconds=10)}


def test_stored_values_identify_this_worker_process(db_session_factory, fake_clock):
    started = fake_clock.now()
    beat = Heartbeat(db_session_factory, started_at=started)
    fake_clock.advance(2)

    beat.touch_if_due(fake_clock.now(), "download_job")

    row = _row(db_session_factory)
    assert row.worker_pid == os.getpid()
    assert row.worker_started_at == started
    assert row.last_seen_at == started + timedelta(seconds=2)
    assert row.current_activity == "download_job"


def test_start_time_defaults_to_the_first_beat_and_stays_fixed(db_session_factory, fake_clock):
    beat = Heartbeat(db_session_factory)
    first = fake_clock.now()
    beat.touch_if_due(first, "idle")

    fake_clock.advance(25)
    beat.touch_if_due(fake_clock.now(), "idle")

    row = _row(db_session_factory)
    assert row.worker_started_at == first
    assert row.last_seen_at == first + timedelta(seconds=25)


@pytest.mark.parametrize("activity", ["idle", "download_job", "conversion", "update_check"])
def test_activity_is_stored_as_given(db_session_factory, fake_clock, activity):
    Heartbeat(db_session_factory).touch_if_due(fake_clock.now(), activity)

    assert _row(db_session_factory).current_activity == activity


@pytest.mark.parametrize("activity", [None, ""])
def test_missing_activity_is_stored_as_idle(db_session_factory, fake_clock, activity):
    Heartbeat(db_session_factory).touch_if_due(fake_clock.now(), activity)

    assert _row(db_session_factory).current_activity == "idle"


def test_activity_follows_the_worker_on_each_due_beat(db_session_factory, fake_clock):
    beat = Heartbeat(db_session_factory)
    seen = []

    for activity in ["idle", "download_job", "conversion", "update_check", "idle"]:
        beat.touch_if_due(fake_clock.now(), activity)
        seen.append(_row(db_session_factory).current_activity)
        fake_clock.advance(10)

    assert seen == ["idle", "download_job", "conversion", "update_check", "idle"]


def test_timezone_aware_times_are_stored_as_naive_utc(db_session_factory, fake_clock):
    plus_two = timezone(timedelta(hours=2))
    aware = fake_clock.now().replace(tzinfo=timezone.utc).astimezone(plus_two)

    Heartbeat(db_session_factory, started_at=aware).touch_if_due(aware, "idle")

    row = _row(db_session_factory)
    assert row.last_seen_at == fake_clock.now()
    assert row.worker_started_at == fake_clock.now()


def test_module_function_uses_the_default_database_and_keeps_the_cadence(db_session_factory, fake_clock):
    first = fake_clock.now()

    assert heartbeat.touch_if_due(first, "update_check") is True
    fake_clock.advance(5)
    assert heartbeat.touch_if_due(fake_clock.now(), "idle") is False

    row = _row(db_session_factory)
    assert row.last_seen_at == first
    assert row.current_activity == "update_check"

    fake_clock.advance(5)
    assert heartbeat.touch_if_due(fake_clock.now(), "idle") is True
    assert _row(db_session_factory).current_activity == "idle"
