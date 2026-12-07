"""The worker's poll hook reloads App_Settings exactly when the stored revision exceeds the loaded one."""
from types import SimpleNamespace

from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st
from sqlalchemy import update

from models.models import AppSettings
from services.database_utils import read_settings_snapshot, session_scope
from services.settings_service import save_settings
from services.worker import registry
from services.worker.settings_reload import SettingsReloader
from tests.fakes import FakeScheduler

intervals = st.integers(min_value=1, max_value=168)

# Direct writes reach revisions a save never produces (equal or lower), and interval
# changes without a revision bump, which must both be ignored.
steps = st.lists(
    st.one_of(
        st.tuples(st.just("poll")),
        st.tuples(st.just("save"), intervals, st.booleans()),
        st.tuples(
            st.just("write"),
            st.integers(min_value=-3, max_value=3),
            st.none() | intervals,
            st.none() | st.booleans(),
        ),
    ),
    max_size=20,
)


def _stored(factory):
    with session_scope(factory) as session:
        return read_settings_snapshot(session)


def _write(factory, **values):
    with session_scope(factory) as session:
        session.execute(update(AppSettings).where(AppSettings.id == 1).values(**values))


def _save(factory, library, interval, auto_download):
    save_settings(
        {
            "default_format": "epub",
            "preferred_language": "en",
            "title_preference": "english",
            "library_root": str(library),
            "check_interval": interval,
            "auto_download": auto_download,
            "image_quality": "original",
        },
        factory,
    )


# One database per test, reset per example: creating a file per example is slow on this mount.
@settings(deadline=None, suppress_health_check=[HealthCheck.function_scoped_fixture])
@given(
    start_revision=st.integers(min_value=0, max_value=5),
    start_interval=intervals,
    load_first=st.booleans(),
    ops=steps,
)
def test_poll_hook_reloads_exactly_when_stored_revision_is_higher(
    db_session_factory, tmp_dir, monkeypatch, start_revision, start_interval, load_first, ops
):
    _stored(db_session_factory)  # inserts the singleton row on the first example
    _write(db_session_factory, revision=start_revision, check_interval=start_interval, auto_download=True)

    notified = []
    monkeypatch.setattr(registry, "notify_settings_changed", lambda old, new: notified.append((old, new)))
    scheduler = FakeScheduler()
    ctx = SimpleNamespace(scheduler=scheduler)
    reloader = SettingsReloader(db_session_factory)

    loaded = None
    if load_first:
        reloader.load(ctx)
        loaded = _stored(db_session_factory)
        assert reloader.loaded == loaded

    reschedules = 0
    for op in ops:
        if op[0] == "save":
            _save(db_session_factory, tmp_dir, op[1], op[2])
        elif op[0] == "write":
            _, delta, interval, auto_download = op
            values = {"revision": AppSettings.revision + delta}
            if interval is not None:
                values["check_interval"] = interval
            if auto_download is not None:
                values["auto_download"] = auto_download
            _write(db_session_factory, **values)
        else:
            stored = _stored(db_session_factory)
            before = len(notified)
            reloaded = reloader.reload_if_revision_changed(ctx)

            if loaded is None:
                # With nothing loaded yet, the first poll only records the baseline.
                assert reloaded is False
                loaded = stored
            elif stored.revision > loaded.revision:
                assert reloaded is True
                assert notified[before:] == [(loaded, stored)]
                if stored.check_interval != loaded.check_interval:
                    reschedules += 1
                    assert scheduler.calls[-1] == ("reschedule", {"hours": stored.check_interval})
                loaded = stored
            else:
                assert reloaded is False
                assert len(notified) == before

            assert reloader.loaded == loaded
            assert len(scheduler.calls_to("reschedule")) == reschedules
            if reschedules:
                assert scheduler.interval_hours == loaded.check_interval
