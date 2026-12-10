import logging
import shutil
import sqlite3
from contextlib import closing
from datetime import datetime, timezone

import pytest
from alembic import command

from config.settings import load_settings
from migrations import EXPECTED_SCHEMA_REVISION
from services import migration_runner
from services.database_utils import create_db_engine
from services.errors import StartupError
from services.migration_runner import BACKUP_PREFIX, alembic_config, assert_schema_current, run

PREVIOUS_REVISION = "0002_mangarr_model"
NOW = datetime(2026, 1, 2, 3, 4, 5, tzinfo=timezone.utc)
BACKUP_NAME = f"{BACKUP_PREFIX}20260102T030405Z.db"
PROBE_ROWS = [(1, "kept in the main file"), (2, "only in the WAL")]


class InjectedFailure(RuntimeError):
    pass


@pytest.fixture
def data_dir(tmp_dir):
    path = tmp_dir / "data"
    path.mkdir()
    return path


@pytest.fixture
def settings(data_dir):
    return load_settings({"MANGARR_DATA_DIR": str(data_dir)})


@pytest.fixture
def db_file(data_dir):
    return data_dir / "mangarr.db"


def _migrate_to(db_file, revision):
    command.upgrade(alembic_config(db_file), revision)


def _seed_probe(db_file, rows):
    with closing(sqlite3.connect(db_file)) as conn:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("CREATE TABLE probe (id INTEGER PRIMARY KEY, note TEXT NOT NULL)")
        conn.executemany("INSERT INTO probe VALUES (?, ?)", rows)
        conn.commit()


def _probe_rows(path):
    with closing(sqlite3.connect(path)) as conn:
        return conn.execute("SELECT id, note FROM probe ORDER BY id").fetchall()


def _revision(path):
    with closing(sqlite3.connect(path)) as conn:
        return conn.execute("SELECT version_num FROM alembic_version").fetchall()


def _manga_columns(path):
    with closing(sqlite3.connect(path)) as conn:
        return {row[1] for row in conn.execute("PRAGMA table_info(manga)")}


def _backups(data_dir):
    folder = data_dir / "backups"
    return sorted(folder.iterdir()) if folder.exists() else []


def _wal_writer(db_file):
    # Disabling auto-checkpoint and holding the connection open keeps committed pages in the WAL.
    conn = sqlite3.connect(db_file)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA wal_autocheckpoint=0")
    return conn


def _no_upgrade(_db_path):
    pytest.fail("no upgrade should run")


def test_backup_includes_rows_still_in_the_wal(db_file, data_dir, settings, tmp_dir):
    _migrate_to(db_file, PREVIOUS_REVISION)
    _seed_probe(db_file, PROBE_ROWS[:1])
    writer = _wal_writer(db_file)
    try:
        writer.execute("INSERT INTO probe VALUES (?, ?)", PROBE_ROWS[1])
        writer.commit()
        assert db_file.with_name(db_file.name + "-wal").stat().st_size > 0
        # Guards the premise: copying the main file alone would lose the WAL row.
        plain_copy = tmp_dir / "plain-copy.db"
        shutil.copyfile(db_file, plain_copy)
        assert _probe_rows(plain_copy) == PROBE_ROWS[:1]

        seen_at_upgrade = []
        result = run(settings, upgrade=lambda path: seen_at_upgrade.append(_backups(data_dir)), now=lambda: NOW)
    finally:
        writer.close()

    backup = data_dir / "backups" / BACKUP_NAME
    assert result == 0
    assert seen_at_upgrade == [[backup]]
    assert _probe_rows(backup) == PROBE_ROWS
    assert _revision(backup) == [(PREVIOUS_REVISION,)]
    with closing(sqlite3.connect(backup)) as conn:
        assert conn.execute("PRAGMA integrity_check").fetchone() == ("ok",)


def test_no_backup_when_nothing_is_pending(db_file, data_dir, settings):
    _migrate_to(db_file, "head")

    assert run(settings, upgrade=_no_upgrade, now=lambda: NOW) == 0
    assert _backups(data_dir) == []


def _journal_mode(path):
    with closing(sqlite3.connect(path)) as conn:
        return conn.execute("PRAGMA journal_mode").fetchone()[0]


@pytest.mark.parametrize("start", ["new-install", "already-current"])
def test_the_migrate_step_leaves_the_database_in_wal_mode(db_file, settings, start):
    if start == "already-current":
        _migrate_to(db_file, "head")
        assert _journal_mode(db_file) == "delete"

    assert run(settings, now=lambda: NOW) == 0

    # WAL is stored in the file, so Web_Workers starting together find it set instead of racing to set it.
    assert _journal_mode(db_file) == "wal"


def test_failed_upgrade_restores_the_backup_and_exits_non_zero(db_file, data_dir, settings, caplog):
    _migrate_to(db_file, PREVIOUS_REVISION)
    _seed_probe(db_file, PROBE_ROWS)

    def upgrade_then_fail(path):
        # Fail after real schema changes and data loss so the restore has something to undo.
        migration_runner.apply_migrations(path)
        with closing(sqlite3.connect(path)) as conn:
            conn.execute("DELETE FROM probe")
            conn.commit()
        assert "folder_name" in _manga_columns(path)
        raise InjectedFailure("migration step blew up")

    with caplog.at_level(logging.INFO, logger=migration_runner.__name__):
        result = run(settings, upgrade=upgrade_then_fail, now=lambda: NOW)

    backup = data_dir / "backups" / BACKUP_NAME
    assert result == 1
    assert _revision(db_file) == [(PREVIOUS_REVISION,)]
    assert _probe_rows(db_file) == PROBE_ROWS
    assert "folder_name" not in _manga_columns(db_file)
    # The backup is kept so the operator can still recover by hand.
    assert _backups(data_dir) == [backup]
    failure = next(r for r in caplog.records if r.message.startswith("Migration failed while upgrading"))
    assert failure.levelno == logging.ERROR
    assert isinstance(failure.exc_info[1], InjectedFailure)
    assert any(r.message == f"Restored {db_file} from {backup}" for r in caplog.records)


def test_failed_restore_exits_non_zero_and_names_the_backup(db_file, data_dir, settings, monkeypatch, caplog):
    _migrate_to(db_file, PREVIOUS_REVISION)

    def broken_restore(backup_path, db_path):
        raise OSError("disk full")

    def fail(_path):
        raise InjectedFailure("migration step blew up")

    monkeypatch.setattr(migration_runner, "restore_backup", broken_restore)
    with caplog.at_level(logging.INFO, logger=migration_runner.__name__):
        result = run(settings, upgrade=fail, now=lambda: NOW)

    assert result == 1
    critical = [r for r in caplog.records if r.levelno == logging.CRITICAL]
    assert len(critical) == 1
    assert str(data_dir / "backups" / BACKUP_NAME) in critical[0].getMessage()


def test_failed_first_install_exits_non_zero_without_a_backup(db_file, data_dir, settings):
    def fail(_path):
        raise InjectedFailure("migration step blew up")

    assert run(settings, upgrade=fail, now=lambda: NOW) == 1
    assert _backups(data_dir) == []


def test_unknown_schema_revision_exits_non_zero_before_any_backup(db_file, data_dir, settings, caplog):
    with closing(sqlite3.connect(db_file)) as conn:
        conn.execute("CREATE TABLE alembic_version (version_num VARCHAR(32) NOT NULL PRIMARY KEY)")
        conn.execute("INSERT INTO alembic_version VALUES ('9999_from_newer_mangarr')")
        conn.commit()

    with caplog.at_level(logging.INFO, logger=migration_runner.__name__):
        result = run(settings, upgrade=_no_upgrade, now=lambda: NOW)

    assert result == 1
    assert _backups(data_dir) == []
    message = next(r.getMessage() for r in caplog.records if r.levelno == logging.ERROR)
    assert "9999_from_newer_mangarr" in message
    assert EXPECTED_SCHEMA_REVISION in message


@pytest.fixture
def engine_for(db_file):
    engines = []

    def make():
        engine = create_db_engine(db_file)
        engines.append(engine)
        return engine

    yield make
    for engine in engines:
        engine.dispose()


def test_schema_mismatch_states_both_versions(db_file, engine_for):
    _migrate_to(db_file, PREVIOUS_REVISION)

    with pytest.raises(StartupError) as raised:
        assert_schema_current(engine_for())

    message = str(raised.value)
    assert f"Database schema version {PREVIOUS_REVISION}" in message
    assert f"expected schema version {EXPECTED_SCHEMA_REVISION}" in message


def test_unversioned_database_reports_no_schema_version(db_file, engine_for):
    with pytest.raises(StartupError) as raised:
        assert_schema_current(engine_for())

    message = str(raised.value)
    assert "Database schema version none" in message
    assert f"expected schema version {EXPECTED_SCHEMA_REVISION}" in message


def test_current_schema_passes(db_file, engine_for):
    _migrate_to(db_file, "head")

    assert_schema_current(engine_for())
