"""Per-process rotating log files, their live settings and the recent-lines reader."""
import logging
import re
import sqlite3
import subprocess
import sys
import time
from contextlib import closing
from pathlib import Path
from uuid import uuid4

import pytest

import main
from app.security import RedactingFilter
from config.paths import database_path
from models.models import AppSettings, Manga
from services import log_files
from services.database_utils import session_scope
from services.downloader_runner import DownloaderRunner
from services.log_files import (
    MEGABYTE,
    PROCESS_SUPERVISOR,
    PROCESS_WEB,
    PROCESS_WORKER,
    LogSettings,
    SharedRotatingFileHandler,
    read_log_settings,
    read_recent,
)
from tests.fakes import make_settings

REPO_ROOT = Path(__file__).resolve().parents[1]
MANGADEX_ID = "0aea9f43-d4a9-4bf7-bebc-550a512f9b95"
LINE_RE = re.compile(r"^\d{4}-\d\d-\d\d \d\d:\d\d:\d\d,\d{3} WARNING \[\d+\] (\S+): (.*)$")


@pytest.fixture
def test_logger():
    log = logging.getLogger(f"mangarr-test-{uuid4().hex}")
    log.propagate = False
    yield log
    for handler in list(log.handlers):
        log.removeHandler(handler)
        handler.close()


@pytest.fixture
def install(tmp_dir, test_logger):
    created = []

    def make(process=PROCESS_WORKER, **kwargs):
        kwargs.setdefault("start_watcher", False)
        item = log_files.install(process, tmp_dir, logger=test_logger, **kwargs)
        created.append(item)
        return item

    yield make
    for item in created:
        item.close()


def _file_handlers(logger):
    # pytest attaches its capture handlers to non-propagating loggers too.
    return [h for h in logger.handlers if isinstance(h, logging.FileHandler)]


@pytest.fixture
def root_log_files():
    yield
    item = log_files.installed()
    if item is not None:
        item.close()


def _settings_db(path, *, revision=1, level="info", size=4, count=5, log_columns=True):
    with closing(sqlite3.connect(path)) as connection, connection:
        if log_columns:
            connection.execute(
                "CREATE TABLE app_settings (id INTEGER PRIMARY KEY, revision INTEGER NOT NULL,"
                " log_level TEXT, log_max_size_mb INTEGER, log_file_count INTEGER)"
            )
            connection.execute("INSERT INTO app_settings VALUES (1, ?, ?, ?, ?)", (revision, level, size, count))
        else:
            connection.execute("CREATE TABLE app_settings (id INTEGER PRIMARY KEY, revision INTEGER NOT NULL)")
            connection.execute("INSERT INTO app_settings VALUES (1, ?)", (revision,))


def _update_settings_db(path, *, revision, level, size, count):
    with closing(sqlite3.connect(path)) as connection, connection:
        connection.execute(
            "UPDATE app_settings SET revision = ?, log_level = ?, log_max_size_mb = ?, log_file_count = ?"
            " WHERE id = 1",
            (revision, level, size, count),
        )


def _handler_logger(path, max_bytes, backup_count):
    handler = SharedRotatingFileHandler(path, max_bytes, backup_count)
    handler.setFormatter(logging.Formatter("%(message)s"))
    log = logging.getLogger(f"mangarr-test-{uuid4().hex}")
    log.propagate = False
    log.setLevel(logging.INFO)
    log.addHandler(handler)
    return log, handler


def _close(*loggers):
    for log in loggers:
        for handler in list(log.handlers):
            log.removeHandler(handler)
            handler.close()


def _lines_oldest_first(path, count):
    lines = []
    for index in range(count - 1, 0, -1):
        rotated = Path(f"{path}.{index}")
        if rotated.exists():
            lines += rotated.read_text(encoding="utf-8").splitlines()
    if path.exists():
        lines += path.read_text(encoding="utf-8").splitlines()
    return lines


def _rotated_files(path):
    return sorted(item.name for item in path.parent.iterdir() if item.name.startswith(path.name + "."))


# --- Writing the files ---


def test_the_log_file_gets_the_process_name_and_the_line_format(install, test_logger, tmp_dir):
    logging_setup = install(PROCESS_WEB)

    test_logger.warning("signed in as %s", "reader")

    assert logging_setup.path == tmp_dir.resolve() / "logs" / "web.log"
    [line] = logging_setup.path.read_text(encoding="utf-8").splitlines()
    match = LINE_RE.match(line)
    assert match and match.groups() == (test_logger.name, "signed in as reader")


def test_install_uses_the_defaults_without_a_database(install, test_logger):
    logging_setup = install()

    assert test_logger.level == logging.INFO
    assert logging_setup.handler.maxBytes == 4 * MEGABYTE
    assert logging_setup.handler.backupCount == 4
    assert (logging_setup.level, logging_setup.max_size_mb, logging_setup.file_count) == ("info", 4, 5)


def test_install_applies_the_stored_settings(install, test_logger, tmp_dir):
    _settings_db(database_path(tmp_dir), level="verbose", size=2, count=3)

    logging_setup = install()

    assert test_logger.level == logging.DEBUG
    assert logging_setup.handler.maxBytes == 2 * MEGABYTE
    assert logging_setup.handler.backupCount == 2


def test_a_second_install_for_the_same_logger_reuses_the_first(install, test_logger):
    first = install()
    second = install()

    assert second is first
    assert test_logger.handlers.count(first.handler) == 1


def test_close_removes_the_handler_and_restores_the_level(tmp_dir, test_logger):
    test_logger.setLevel(logging.CRITICAL)
    logging_setup = log_files.install(PROCESS_WORKER, tmp_dir, logger=test_logger, start_watcher=False)

    logging_setup.close()

    assert logging_setup.handler not in test_logger.handlers
    assert test_logger.level == logging.CRITICAL
    assert log_files.installed(test_logger) is None


def test_an_unknown_process_is_refused(tmp_dir):
    with pytest.raises(ValueError):
        log_files.log_file_path(tmp_dir, "scheduler")


# --- Rotation ---


def test_rollover_keeps_the_configured_number_of_files(tmp_dir):
    path = tmp_dir / "worker.log"
    log, _ = _handler_logger(path, max_bytes=200, backup_count=2)
    written = [f"record {index:03d} " + "x" * 20 for index in range(60)]
    try:
        for line in written:
            log.info(line)
    finally:
        _close(log)

    assert _rotated_files(path) == ["worker.log.1", "worker.log.2", "worker.log.lock"]
    assert all(Path(f"{path}{suffix}").stat().st_size <= 200 for suffix in ("", ".1", ".2"))
    kept = _lines_oldest_first(path, 3)
    assert kept == written[-len(kept):]


def test_lowering_the_count_removes_the_extra_files_at_once(tmp_dir):
    path = tmp_dir / "worker.log"
    log, handler = _handler_logger(path, max_bytes=200, backup_count=3)
    try:
        for index in range(60):
            log.info(f"record {index:03d} " + "x" * 20)
        assert Path(f"{path}.3").exists()

        handler.set_limits(200, 1)
        assert _rotated_files(path) == ["worker.log.1", "worker.log.lock"]

        for index in range(20):
            log.info(f"later {index:03d} " + "x" * 20)
    finally:
        _close(log)

    assert _rotated_files(path) == ["worker.log.1", "worker.log.lock"]


def test_a_single_kept_file_starts_over_instead_of_rotating(tmp_dir):
    path = tmp_dir / "worker.log"
    log, _ = _handler_logger(path, max_bytes=200, backup_count=0)
    try:
        for index in range(60):
            log.info(f"record {index:03d} " + "x" * 20)
    finally:
        _close(log)

    assert _rotated_files(path) == ["worker.log.lock"]
    assert path.stat().st_size <= 200
    assert path.read_text(encoding="utf-8").splitlines()[-1].startswith("record 059 ")


def test_two_writers_of_one_file_rotate_without_losing_or_reordering_lines(tmp_dir):
    path = tmp_dir / "web.log"
    first, _ = _handler_logger(path, max_bytes=300, backup_count=30)
    second, _ = _handler_logger(path, max_bytes=300, backup_count=30)
    written = [f"line {index:03d} " + "y" * 20 for index in range(80)]
    try:
        for index, line in enumerate(written):
            (first if index % 2 == 0 else second).info(line)
    finally:
        _close(first, second)

    assert Path(f"{path}.2").exists()
    assert _lines_oldest_first(path, 31) == written


def test_a_writer_reopens_the_file_another_process_rotated(tmp_dir):
    path = tmp_dir / "web.log"
    log, _ = _handler_logger(path, max_bytes=10 * MEGABYTE, backup_count=2)
    try:
        log.info("before")
        path.rename(f"{path}.1")
        log.info("after")
    finally:
        _close(log)

    assert path.read_text(encoding="utf-8") == "after\n"
    assert Path(f"{path}.1").read_text(encoding="utf-8") == "before\n"


# --- Applying settings ---


def test_apply_changes_level_size_and_count_in_place_and_logs_once(install, test_logger):
    logging_setup = install()
    handler = logging_setup.handler

    assert logging_setup.apply("verbose", 2, 3) is True
    assert logging_setup.apply("verbose", 2, 3) is False

    assert _file_handlers(test_logger) == [handler]
    assert test_logger.level == logging.DEBUG
    assert handler.maxBytes == 2 * MEGABYTE
    assert handler.backupCount == 2
    text = logging_setup.path.read_text(encoding="utf-8")
    assert text.count("Log settings changed: level verbose, 2 MB per file, 3 files") == 1


def test_a_stricter_level_still_logs_the_change_and_then_filters_info(install, test_logger):
    logging_setup = install()

    logging_setup.apply("error", 4, 5)
    test_logger.info("hidden")
    test_logger.warning("hidden too")
    test_logger.error("shown")

    text = logging_setup.path.read_text(encoding="utf-8")
    assert "Log settings changed: level error, 4 MB per file, 5 files" in text
    assert "hidden" not in text
    assert "shown" in text
    assert test_logger.level == logging.ERROR


def test_apply_refuses_an_unknown_level(install):
    logging_setup = install()

    with pytest.raises(ValueError):
        logging_setup.apply("loud", 4, 5)


def test_the_redaction_filter_stays_on_the_handler_after_apply(install, test_logger):
    logging_setup = install()
    redaction = RedactingFilter()
    logging_setup.handler.addFilter(redaction)

    logging_setup.apply("warning", 8, 2)

    assert _file_handlers(test_logger) == [logging_setup.handler]
    assert redaction in logging_setup.handler.filters


# --- Reading the stored settings ---


def test_read_log_settings_reads_the_settings_row(db_session_factory, db_path):
    with session_scope(db_session_factory) as session:
        session.add(AppSettings(id=1, log_level="warning", log_max_size_mb=8, log_file_count=3))

    settings = read_log_settings(db_path)

    assert settings is not None
    assert (settings.level, settings.max_size_mb, settings.file_count) == ("warning", 8, 3)
    assert isinstance(settings.revision, int)


def test_read_log_settings_returns_none_before_the_log_columns_exist(tmp_dir):
    path = tmp_dir / "mangarr.db"
    _settings_db(path, log_columns=False)

    assert read_log_settings(path) is None


def test_read_log_settings_returns_none_for_a_missing_database(tmp_dir):
    path = tmp_dir / "mangarr.db"

    assert read_log_settings(path) is None
    assert not path.exists()


def test_read_log_settings_returns_none_without_a_settings_row(tmp_dir):
    path = tmp_dir / "mangarr.db"
    _settings_db(path)
    with closing(sqlite3.connect(path)) as connection, connection:
        connection.execute("DELETE FROM app_settings")

    assert read_log_settings(path) is None


@pytest.mark.parametrize(
    "level, size, count",
    [("loud", 4, 5), ("info", 0, 5), ("info", 1025, 5), ("info", 4, 0), ("info", 4, 51), ("info", "big", 5)],
)
def test_read_log_settings_returns_none_for_unusable_values(tmp_dir, level, size, count):
    path = tmp_dir / "mangarr.db"
    _settings_db(path, level=level, size=size, count=count)

    assert read_log_settings(path) is None


def test_read_log_settings_reads_the_edge_values(tmp_dir):
    path = tmp_dir / "mangarr.db"
    _settings_db(path, revision=7, level="error", size=1024, count=1)

    assert read_log_settings(path) == LogSettings(revision=7, level="error", max_size_mb=1024, file_count=1)


def test_the_watcher_applies_changed_settings_within_a_poll(install, test_logger, tmp_dir):
    path = database_path(tmp_dir)
    _settings_db(path, revision=1)
    logging_setup = install(poll_seconds=0.05, start_watcher=True)

    _update_settings_db(path, revision=2, level="verbose", size=16, count=10)
    deadline = time.monotonic() + 5
    while logging_setup.level != "verbose" and time.monotonic() < deadline:
        time.sleep(0.02)

    assert logging_setup.level == "verbose"
    assert test_logger.level == logging.DEBUG
    assert logging_setup.handler.maxBytes == 16 * MEGABYTE
    assert logging_setup.handler.backupCount == 9


def test_refresh_ignores_an_unchanged_or_unreadable_row(install, tmp_dir):
    path = database_path(tmp_dir)
    _settings_db(path, revision=1, level="warning")
    logging_setup = install()

    assert logging_setup.refresh() is False
    path.unlink()
    assert logging_setup.refresh() is False
    assert logging_setup.level == "warning"


# --- Reading recent lines ---


def _record(second, level, name, message, pid=42):
    return f"2024-05-01 10:00:{second:02d},000 {level} [{pid}] {name}: {message}\n"


TRACEBACK = "Traceback (most recent call last):\n  File \"x.py\", line 1, in <module>\nValueError: bad\n"


@pytest.fixture
def worker_logs(tmp_dir):
    folder = tmp_dir / "logs"
    folder.mkdir()
    (folder / "worker.log.1").write_text(
        _record(1, "INFO", "services.scheduler", "first") + _record(2, "INFO", "services.scheduler", "second"),
        encoding="utf-8",
    )
    (folder / "worker.log").write_text(
        _record(3, "ERROR", "services.scheduler", "failed") + TRACEBACK
        + _record(4, "INFO", "services.download_manager", "downloading")
        + _record(5, "WARNING", "services.scheduler.jobs", "slow")
        + _record(6, "INFO", "services.schedulerx", "unrelated"),
        encoding="utf-8",
    )
    return folder


def test_read_recent_returns_records_across_files_oldest_first(tmp_dir, worker_logs):
    lines = read_recent(tmp_dir, PROCESS_WORKER)

    assert [line.message.splitlines()[0] for line in lines] == [
        "first", "second", "failed", "downloading", "slow", "unrelated"
    ]
    failed = lines[2]
    assert (failed.time, failed.level, failed.pid, failed.logger) == (
        "2024-05-01 10:00:03,000", "ERROR", 42, "services.scheduler"
    )
    assert failed.message == "failed\n" + TRACEBACK.rstrip("\n")


def test_read_recent_keeps_the_named_loggers_and_their_children(tmp_dir, worker_logs):
    lines = read_recent(tmp_dir, PROCESS_WORKER, loggers=("services.scheduler",))

    assert [line.logger for line in lines] == [
        "services.scheduler", "services.scheduler", "services.scheduler", "services.scheduler.jobs"
    ]


def test_read_recent_honours_the_limit(tmp_dir, worker_logs):
    lines = read_recent(tmp_dir, PROCESS_WORKER, limit=2)

    assert [line.message for line in lines] == ["slow", "unrelated"]
    assert read_recent(tmp_dir, PROCESS_WORKER, limit=0) == []


def test_read_recent_reads_no_more_than_max_bytes(tmp_dir, worker_logs):
    last_two = _record(5, "WARNING", "services.scheduler.jobs", "slow") + _record(
        6, "INFO", "services.schedulerx", "unrelated"
    )

    exact = read_recent(tmp_dir, PROCESS_WORKER, max_bytes=len(last_two.encode()))
    cut = read_recent(tmp_dir, PROCESS_WORKER, max_bytes=len(last_two.encode()) - 3)
    current_file = read_recent(tmp_dir, PROCESS_WORKER, max_bytes=(worker_logs / "worker.log").stat().st_size)

    assert [line.message for line in exact] == ["slow", "unrelated"]
    assert [line.message for line in cut] == ["unrelated"]
    assert [line.message.splitlines()[0] for line in current_file] == ["failed", "downloading", "slow", "unrelated"]


def test_read_recent_drops_continuation_lines_whose_record_was_cut_off(tmp_dir, worker_logs):
    tail = "ValueError: bad\n" + "".join(
        _record(second, level, name, message)
        for second, level, name, message in [
            (4, "INFO", "services.download_manager", "downloading"),
            (5, "WARNING", "services.scheduler.jobs", "slow"),
            (6, "INFO", "services.schedulerx", "unrelated"),
        ]
    )

    lines = read_recent(tmp_dir, PROCESS_WORKER, max_bytes=len(tail.encode()))

    assert [line.message for line in lines] == ["downloading", "slow", "unrelated"]


def test_read_recent_reads_the_rotated_file_while_no_current_file_exists(tmp_dir, worker_logs):
    (worker_logs / "worker.log").unlink()

    assert [line.message for line in read_recent(tmp_dir, PROCESS_WORKER)] == ["first", "second"]


def test_read_recent_returns_nothing_without_log_files(tmp_dir):
    assert read_recent(tmp_dir, PROCESS_WORKER) == []


def test_read_recent_reads_what_the_handler_wrote(install, test_logger, tmp_dir):
    install()
    try:
        raise ValueError("bad value")
    except ValueError:
        test_logger.exception("The check failed")
    test_logger.info("after <b>")

    lines = read_recent(tmp_dir, PROCESS_WORKER, loggers=(test_logger.name,))

    assert [line.level for line in lines] == ["ERROR", "INFO"]
    assert lines[0].message.startswith("The check failed\nTraceback (most recent call last):")
    assert lines[0].message.endswith("ValueError: bad value")
    assert lines[1].message == "after <b>"


# --- Process start-up ---


def test_configure_logging_writes_the_web_log_in_the_data_directory(tmp_dir, monkeypatch, root_log_files):
    monkeypatch.setenv("MANGARR_DATA_DIR", str(tmp_dir))

    main.configure_logging(PROCESS_WEB)
    logging.getLogger("mangarr-test.web").warning("served the page")

    text = (tmp_dir / "logs" / "web.log").read_text(encoding="utf-8")
    assert re.search(r"WARNING \[\d+\] mangarr-test\.web: served the page", text)


def test_configure_logging_without_a_process_writes_no_file(tmp_dir, monkeypatch, root_log_files):
    monkeypatch.setenv("MANGARR_DATA_DIR", str(tmp_dir))

    main.configure_logging()

    assert log_files.installed() is None
    assert not (tmp_dir / "logs").exists()


def test_an_unusable_log_folder_only_prints_a_warning(tmp_dir, monkeypatch, capsys, root_log_files):
    not_a_folder = tmp_dir / "data"
    not_a_folder.write_text("x", encoding="utf-8")
    monkeypatch.setenv("MANGARR_DATA_DIR", str(not_a_folder))

    main.configure_logging(PROCESS_WORKER)

    assert "Mangarr cannot write its log files" in capsys.readouterr().err
    assert log_files.installed() is None


@pytest.mark.parametrize(
    "command, expected",
    [
        ("supervise", PROCESS_SUPERVISOR),
        ("migrate", PROCESS_SUPERVISOR),
        ("web", PROCESS_WEB),
        ("worker", PROCESS_WORKER),
    ],
)
def test_each_command_writes_its_own_log_file(command, expected, tmp_dir, monkeypatch, root_log_files):
    from services import migration_runner, supervisor
    from services.worker import bootstrap

    monkeypatch.setenv("MANGARR_DATA_DIR", str(tmp_dir))
    monkeypatch.setattr(supervisor, "run", lambda: 0)
    monkeypatch.setattr(migration_runner, "run", lambda: 0)
    monkeypatch.setattr(bootstrap, "run", lambda: 0)
    monkeypatch.setattr(main, "run_gunicorn", lambda: 0)

    assert main.main(["main.py", command]) == 0

    assert log_files.installed().path == tmp_dir.resolve() / "logs" / f"{expected}.log"


def test_importing_log_files_loads_no_database_library():
    result = subprocess.run(
        [sys.executable, "-c", "import sys, services.log_files; print('sqlalchemy' in sys.modules)"],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        timeout=60,
        check=True,
    )

    assert result.stdout.strip() == "False"


# --- Downloader output ---


def _manga():
    return Manga(mangadex_id=MANGADEX_ID, title="Blue Sky", titles={"en": "Blue Sky"}, folder_name="Blue Sky")


@pytest.fixture
def library(tmp_dir):
    root = tmp_dir / "library"
    root.mkdir()
    return root


@pytest.mark.parametrize(
    "level, expected", [("verbose", "DEBUG"), ("info", "INFO"), ("warning", "INFO"), ("error", "INFO")]
)
def test_the_downloader_log_level_follows_the_verbose_setting(library, level, expected):
    argv = DownloaderRunner().build_downloader_argv(
        _manga(), make_settings(library_root=str(library), log_level=level)
    )

    assert argv[argv.index("--log-level") + 1] == expected


async def test_downloader_output_reaches_the_worker_log_only_at_verbose(subprocess_recorder, library, tmp_dir):
    runner_logger = logging.getLogger("services.downloader_runner")
    logging_setup = log_files.install(PROCESS_WORKER, tmp_dir, logger=runner_logger, start_watcher=False)
    try:
        subprocess_recorder.queue(stderr=b"[INFO] quiet run\n")
        await DownloaderRunner().run(_manga(), make_settings(library_root=str(library)))

        logging_setup.apply("verbose", 4, 5)
        subprocess_recorder.queue(stderr=b"[DEBUG] loud run\n")
        await DownloaderRunner().run(_manga(), make_settings(library_root=str(library), log_level="verbose"))
    finally:
        logging_setup.close()

    lines = read_recent(tmp_dir, PROCESS_WORKER, loggers=("services.downloader_runner",))
    downloader_lines = [line for line in lines if line.message.startswith("mangadex-downloader")]
    assert [(line.level, line.message) for line in downloader_lines] == [
        ("DEBUG", f"mangadex-downloader {MANGADEX_ID}: [DEBUG] loud run")
    ]
