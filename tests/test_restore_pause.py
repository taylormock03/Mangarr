"""The Background_Worker pausing for a database restore: the stop hook, the stop requester and the startup wait."""
import importlib
import logging
import os
import time
from types import SimpleNamespace

import pytest

from config.paths import restore_pause_path
from config.settings import Settings
from services import db_backup
from services.errors import StartupError
from services.interfaces import WorkerContext
from services.worker import bootstrap, registry
from services.worker import runner as runner_mod
from services.worker.handlers import restore_pause
from services.worker.runner import EXIT_OK, EXIT_STARTUP_FAILED, WorkerRunner
from tests.fakes import FakeConverterRunner, FakeDownloaderRunner, FakeFileRegistrar, FakeMangaDexClient, FakeScheduler


@pytest.fixture(autouse=True)
def isolated_registry(monkeypatch):
    # Fresh containers instead of registry.clear(), so import-time registrations other tests rely on survive.
    for name, empty in (
        ("_request_handlers", {}),
        ("_before_next_job", []),
        ("_poll_hooks", []),
        ("_startup_recovery", []),
        ("_shutdown_hooks", []),
        ("_settings_listeners", []),
    ):
        monkeypatch.setattr(registry, name, empty)
    monkeypatch.setattr(registry, "_job_handler", None)
    monkeypatch.setattr(registry, "_stop_requester", None)
    monkeypatch.setattr(restore_pause, "_announced", False)


@pytest.fixture(autouse=True)
def priority_calls(monkeypatch):
    # A real nice value cannot be lowered again, so the test process must never be reniced.
    calls = []
    monkeypatch.setattr(runner_mod, "apply_priority", lambda **kwargs: calls.append(kwargs))
    return calls


def _config(data_dir):
    return Settings(data_dir=data_dir, port=8000, web_workers=2, worker_nice=10, worker_io_class="best-effort")


def _ctx(data_dir, clock):
    return WorkerContext(
        config=_config(data_dir),
        mangadex_client=FakeMangaDexClient(),
        download_manager=None,
        downloader=FakeDownloaderRunner(),
        converter=FakeConverterRunner(),
        file_registrar=FakeFileRegistrar(),
        update_checker=None,
        scheduler=FakeScheduler(),
        clock=clock,
    )


def _pause(data_dir, age_seconds=0.0):
    path = restore_pause_path(data_dir)
    path.write_text("{}", encoding="utf-8")
    stamp = time.time() - age_seconds
    os.utime(path, (stamp, stamp))
    return path


def _hook_ctx(data_dir):
    return SimpleNamespace(config=SimpleNamespace(data_dir=data_dir))


def test_the_hook_asks_for_a_stop_only_while_a_fresh_pause_file_exists(tmp_dir):
    stops = []
    registry.set_stop_requester(lambda: stops.append("stop"))
    ctx = _hook_ctx(tmp_dir)

    assert restore_pause.stop_for_restore(ctx, None) is False
    assert stops == []

    _pause(tmp_dir, age_seconds=db_backup.PAUSE_MAX_AGE_SECONDS + 1)
    assert restore_pause.stop_for_restore(ctx, None) is False
    assert stops == []

    _pause(tmp_dir)
    assert restore_pause.stop_for_restore(ctx, None) is True
    assert stops == ["stop"]


def test_the_hook_announces_the_stop_once_per_restore(tmp_dir, caplog):
    registry.set_stop_requester(lambda: None)
    ctx = _hook_ctx(tmp_dir)
    path = _pause(tmp_dir)

    with caplog.at_level(logging.INFO, logger=restore_pause.__name__):
        restore_pause.stop_for_restore(ctx, None)
        restore_pause.stop_for_restore(ctx, None)
        path.unlink()
        restore_pause.stop_for_restore(ctx, None)
        _pause(tmp_dir)
        restore_pause.stop_for_restore(ctx, None)

    announced = [r for r in caplog.records if r.getMessage() == "Stopping for a database restore"]
    assert len(announced) == 2


def test_the_hook_reports_no_stop_without_a_running_worker(tmp_dir):
    _pause(tmp_dir)

    assert restore_pause.stop_for_restore(_hook_ctx(tmp_dir), None) is False


def test_a_stop_request_without_a_requester_returns_false():
    assert registry.request_worker_stop() is False


def test_a_stop_request_calls_the_requester():
    stops = []
    registry.set_stop_requester(lambda: stops.append("stop"))

    assert registry.request_worker_stop() is True
    assert stops == ["stop"]


def test_clear_drops_the_stop_requester():
    registry.set_stop_requester(lambda: None)

    registry.clear()

    assert registry.request_worker_stop() is False


def test_the_hook_registers_itself_as_a_poll_hook():
    module = importlib.reload(restore_pause)

    assert registry.poll_hooks() == [module.stop_for_restore]


def test_a_running_worker_stops_once_a_restore_asks_it_to(db_session_factory, fake_clock, tmp_dir):
    runner = WorkerRunner(_ctx(tmp_dir, fake_clock), session_factory=db_session_factory)
    steps = []

    def count(ctx, now):
        steps.append(now)
        if len(steps) == 2:
            _pause(tmp_dir)
        if len(steps) > 5:
            # Keeps a broken stop from polling forever.
            runner.request_stop()

    registry.register_poll_hook(count)
    registry.register_poll_hook(restore_pause.stop_for_restore)

    assert runner.run() == EXIT_OK

    assert len(steps) == 2
    assert runner.stop_requested is True
    # The requester belongs to the run; a later hook must not reach a runner that already stopped.
    assert registry.request_worker_stop() is False


def test_the_runner_offers_its_stop_while_it_runs(db_session_factory, fake_clock, tmp_dir):
    runner = WorkerRunner(_ctx(tmp_dir, fake_clock), session_factory=db_session_factory)
    asked = []

    def stop_through_registry(ctx, now):
        asked.append(registry.request_worker_stop())

    registry.register_poll_hook(stop_through_registry)

    assert runner.run() == EXIT_OK
    assert asked == [True]


def test_a_starting_worker_waits_for_the_restore_before_opening_the_database(tmp_dir, monkeypatch):
    calls = []
    monkeypatch.setattr(bootstrap.db_backup, "wait_while_restoring", lambda data_dir: calls.append(("wait", data_dir)))

    def init_db(path):
        calls.append(("init_db", path))
        raise StartupError("stop here")

    monkeypatch.setattr(bootstrap, "init_db", init_db)

    assert bootstrap.run(_config(tmp_dir)) == EXIT_STARTUP_FAILED

    data_dir = tmp_dir.resolve()
    assert calls == [("wait", data_dir), ("init_db", data_dir / "mangarr.db")]
