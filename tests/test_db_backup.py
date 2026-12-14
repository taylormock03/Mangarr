"""Database backups and the live restore, driven against real SQLite files under tmp/."""
import fcntl
import json
import logging
import os
import sqlite3
import time
from contextlib import closing, contextmanager
from datetime import datetime, timezone

import pytest
from alembic import command

from config.paths import restore_lock_path, restore_pause_path, worker_lock_path
from migrations import EXPECTED_SCHEMA_REVISION
from services import db_backup, migration_runner
from services.db_backup import (
    MANUAL_PREFIX,
    PRE_RESTORE_PREFIX,
    BackupInvalidError,
    RestoreBusyError,
    RestoreFailedError,
    WorkerStillRunningError,
)
from services.errors import NotFoundError
from services.migration_runner import BACKUP_PREFIX, alembic_config

NOW = datetime(2026, 1, 2, 3, 4, 5, tzinfo=timezone.utc)
STAMP = "20260102T030405Z"
OLDER_REVISION = "0007_user_preferred_format"


class InjectedFailure(RuntimeError):
    pass


@pytest.fixture
def data_dir(tmp_dir):
    path = tmp_dir / "data"
    path.mkdir()
    return path


@pytest.fixture
def live_db(data_dir):
    path = data_dir / "mangarr.db"
    _migrate(path)
    with closing(sqlite3.connect(path)) as conn:
        conn.execute("PRAGMA journal_mode=WAL")
    _add_user(path, "current", with_session=True)
    return path


@pytest.fixture
def source_dir(tmp_dir):
    path = tmp_dir / "elsewhere"
    path.mkdir()
    return path


def _migrate(path, revision="head"):
    command.upgrade(alembic_config(path), revision)


def _add_user(path, username, with_session=False):
    with closing(sqlite3.connect(path)) as conn:
        cursor = conn.execute(
            "INSERT INTO users (username, password_hash, is_active, is_superuser) VALUES (?, 'x', 1, 1)", (username,)
        )
        if with_session:
            conn.execute(
                "INSERT INTO user_sessions (user_id, token_hash, is_valid, expires_at) "
                "VALUES (?, ?, 1, '2030-01-01 00:00:00')",
                (cursor.lastrowid, f"hash-{username}"),
            )
        conn.commit()


def _usernames(path):
    with closing(sqlite3.connect(path)) as conn:
        return [row[0] for row in conn.execute("SELECT username FROM users ORDER BY id")]


def _session_count(path):
    with closing(sqlite3.connect(path)) as conn:
        return conn.execute("SELECT COUNT(*) FROM user_sessions").fetchone()[0]


def _revision(path):
    with closing(sqlite3.connect(path)) as conn:
        return [row[0] for row in conn.execute("SELECT version_num FROM alembic_version")]


def _settings_columns(path):
    with closing(sqlite3.connect(path)) as conn:
        return {row[1] for row in conn.execute("PRAGMA table_info(app_settings)")}


def _backup_source(folder, username="restored", revision="head", name="upload.db"):
    path = folder / name
    _migrate(path, revision)
    _add_user(path, username, with_session=True)
    return path


def _names(folder):
    return sorted(entry.name for entry in folder.iterdir()) if folder.exists() else []


def _symlink(link, target):
    try:
        link.symlink_to(target)
    except OSError as exc:
        pytest.skip(f"symlinks are not available here: {exc}")


@contextmanager
def _held_lock(path):
    fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o644)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield fd
    finally:
        os.close(fd)


# Backups


def test_a_backup_holds_rows_still_in_the_wal(data_dir, live_db):
    writer = sqlite3.connect(live_db)
    try:
        # No auto-checkpoint and an open connection keep the committed row in the WAL only.
        writer.execute("PRAGMA wal_autocheckpoint=0")
        writer.execute("INSERT INTO users (username, password_hash, is_active, is_superuser) VALUES ('wal', 'x', 1, 0)")
        writer.commit()
        assert live_db.with_name(live_db.name + "-wal").stat().st_size > 0

        backup = db_backup.create_backup(data_dir, NOW)
    finally:
        writer.close()

    assert backup.name == f"{MANUAL_PREFIX}{STAMP}.db"
    assert backup.kind == "Manual backup"
    assert _usernames(data_dir / "backups" / backup.name) == ["current", "wal"]


def test_backups_in_the_same_second_never_overwrite_each_other(data_dir, live_db):
    first = db_backup.create_backup(data_dir, NOW)
    second = db_backup.create_backup(data_dir, NOW)

    assert first.name == f"{MANUAL_PREFIX}{STAMP}.db"
    assert second.name == f"{MANUAL_PREFIX}{STAMP}-1.db"
    assert _names(data_dir / "backups") == sorted([first.name, second.name])


def test_the_migration_backup_keeps_its_default_name(data_dir, live_db):
    path = migration_runner.backup_database(live_db, data_dir, NOW)

    assert BACKUP_PREFIX == "mangarr-pre-migration-"
    assert path.name == f"{BACKUP_PREFIX}{STAMP}.db"
    assert [(b.name, b.kind) for b in db_backup.list_backups(data_dir)] == [(path.name, "Before a migration")]


def test_the_list_is_newest_first_with_kinds_and_only_backup_names(data_dir):
    folder = data_dir / "backups"
    folder.mkdir()
    named = [
        (f"mangarr-backup-{STAMP}.db", "Manual backup"),
        (f"mangarr-pre-restore-{STAMP}.db", "Before a restore"),
        (f"mangarr-uploaded-{STAMP}-2.db", "Uploaded"),
        (f"mangarr-pre-migration-{STAMP}.db", "Before a migration"),
    ]
    base = time.time() - 1000
    for offset, (name, _kind) in enumerate(named):
        (folder / name).write_bytes(b"x" * (offset + 1))
        os.utime(folder / name, (base + offset, base + offset))
    for other in ("notes.txt", ".upload-0123456789abcdef.part", "mangarr-backup-today.db", "mangarr.db"):
        (folder / other).write_bytes(b"x")

    listed = db_backup.list_backups(data_dir)

    assert [(b.name, b.kind) for b in listed] == list(reversed(named))
    assert [b.size for b in listed] == [4, 3, 2, 1]


def test_the_list_leaves_out_a_link_in_the_backup_folder(data_dir, tmp_dir):
    folder = data_dir / "backups"
    folder.mkdir()
    outside = tmp_dir / f"mangarr-backup-{STAMP}.db"
    outside.write_bytes(b"x")
    _symlink(folder / outside.name, outside)

    assert db_backup.list_backups(data_dir) == []


def test_the_list_is_empty_without_a_backup_folder(data_dir):
    assert db_backup.list_backups(data_dir) == []


def test_backup_path_finds_a_listed_backup(data_dir, live_db):
    backup = db_backup.create_backup(data_dir, NOW)

    assert db_backup.backup_path(data_dir, backup.name) == (data_dir / "backups" / backup.name).resolve()


@pytest.mark.parametrize(
    "name",
    [
        "../mangarr.db",
        "mangarr.db",
        f"mangarr-backup-{STAMP}.db/../../mangarr.db",
        f"mangarr-backup-{STAMP}-7.db",
        "secret.key",
    ],
)
def test_backup_path_refuses_other_and_unknown_names(data_dir, live_db, name):
    db_backup.create_backup(data_dir, NOW)

    with pytest.raises(NotFoundError):
        db_backup.backup_path(data_dir, name)


def test_backup_path_refuses_a_link_out_of_the_backup_folder(data_dir, tmp_dir):
    folder = data_dir / "backups"
    folder.mkdir()
    outside = tmp_dir / "outside.db"
    outside.write_bytes(b"x")
    _symlink(folder / f"mangarr-backup-{STAMP}.db", outside)

    with pytest.raises(NotFoundError):
        db_backup.backup_path(data_dir, f"mangarr-backup-{STAMP}.db")


# Uploads


def test_an_upload_is_written_to_a_hidden_part_file(data_dir):
    part = db_backup.save_upload(data_dir, [b"abc", b"def"], max_bytes=6)

    assert part.parent == data_dir.resolve() / "backups"
    assert part.name.startswith(".upload-") and part.name.endswith(".part")
    assert part.read_bytes() == b"abcdef"
    assert db_backup.list_backups(data_dir) == []


def test_an_upload_over_the_limit_is_deleted(data_dir):
    with pytest.raises(BackupInvalidError) as raised:
        db_backup.save_upload(data_dir, [b"abc", b"defg"], max_bytes=6)

    assert raised.value.message == db_backup.TOO_LARGE_MESSAGE
    assert _names(data_dir / "backups") == []


def test_a_kept_upload_gets_an_uploaded_backup_name(data_dir):
    part = db_backup.save_upload(data_dir, [b"abc"])

    kept = db_backup.keep_upload(data_dir, part, NOW)

    assert kept.name == f"mangarr-uploaded-{STAMP}.db"
    assert not part.exists()
    assert [(b.name, b.kind) for b in db_backup.list_backups(data_dir)] == [(kept.name, "Uploaded")]


# Validation


def test_a_valid_backup_reports_its_revision_and_leaves_no_side_files(data_dir, live_db):
    backup = db_backup.create_backup(data_dir, NOW)
    before = _names(data_dir / "backups")

    revision = db_backup.validate_backup(data_dir / "backups" / backup.name, live_db)

    assert revision == EXPECTED_SCHEMA_REVISION
    assert _names(data_dir / "backups") == before


def test_an_older_backup_is_valid(live_db, source_dir):
    source = _backup_source(source_dir, revision=OLDER_REVISION)

    assert db_backup.validate_backup(source, live_db) == OLDER_REVISION


def _damage(path):
    with closing(sqlite3.connect(path)) as conn:
        conn.execute("CREATE TABLE junk (id INTEGER PRIMARY KEY, note TEXT NOT NULL)")
        conn.executemany("INSERT INTO junk (note) VALUES (?)", [("x" * 200,) for _ in range(2000)])
        conn.commit()
        root = conn.execute("SELECT rootpage FROM sqlite_master WHERE name = 'junk'").fetchone()[0]
        page_size = conn.execute("PRAGMA page_size").fetchone()[0]
    with open(path, "r+b") as file:
        file.seek((root - 1) * page_size)
        file.write(b"\xff" * page_size)


def _plain_database(path):
    with closing(sqlite3.connect(path)) as conn:
        conn.execute("CREATE TABLE probe (id INTEGER PRIMARY KEY)")
        conn.commit()


def _future_revision(path):
    _migrate(path)
    with closing(sqlite3.connect(path)) as conn:
        conn.execute("UPDATE alembic_version SET version_num = '9999_future'")
        conn.commit()


def _other_page_size(path):
    with closing(sqlite3.connect(path)) as conn:
        # The page size sticks once the first table is written.
        conn.execute("PRAGMA page_size=8192")
        conn.execute("CREATE TABLE probe (id INTEGER PRIMARY KEY)")
        conn.commit()
    _migrate(path)


def _unversioned(path):
    _migrate(path)
    with closing(sqlite3.connect(path)) as conn:
        conn.execute("DELETE FROM alembic_version")
        conn.commit()


@pytest.mark.parametrize(
    "prepare, message",
    [
        (lambda path: path.write_bytes(b"not a database at all"), db_backup.NOT_SQLITE_MESSAGE),
        (lambda path: path.write_bytes(b""), db_backup.NOT_SQLITE_MESSAGE),
        (lambda path: (_migrate(path), _damage(path)), db_backup.DAMAGED_MESSAGE),
        (_plain_database, db_backup.NOT_MANGARR_MESSAGE),
        (_unversioned, db_backup.NOT_MANGARR_MESSAGE),
        (_future_revision, db_backup.UNKNOWN_SCHEMA_MESSAGE),
        (_other_page_size, db_backup.PAGE_SIZE_MESSAGE),
    ],
    ids=["not-sqlite", "empty", "damaged", "not-mangarr", "unversioned", "newer-revision", "page-size"],
)
def test_validation_rejects_files_that_cannot_be_restored(live_db, source_dir, prepare, message):
    path = source_dir / "upload.db"
    prepare(path)

    with pytest.raises(BackupInvalidError) as raised:
        db_backup.validate_backup(path, live_db)

    assert raised.value.message == message


# Restore


def test_restore_replaces_the_rows_and_ends_every_session(data_dir, live_db, source_dir):
    source = _backup_source(source_dir)

    result = db_backup.restore(data_dir, source, now=NOW)

    assert _usernames(live_db) == ["restored"]
    assert _session_count(live_db) == 0
    assert result.restored == source.name
    assert result.sessions_ended == 1
    assert result.migrated is False
    assert not restore_pause_path(data_dir).exists()


def test_restore_keeps_a_backup_of_the_database_it_replaced(data_dir, live_db, source_dir):
    result = db_backup.restore(data_dir, _backup_source(source_dir), now=NOW)

    assert result.safety_backup == f"{PRE_RESTORE_PREFIX}{STAMP}.db"
    safety = data_dir / "backups" / result.safety_backup
    assert _usernames(safety) == ["current"]
    assert _session_count(safety) == 1
    assert [b.kind for b in db_backup.list_backups(data_dir)] == ["Before a restore"]


def test_a_connection_opened_before_the_restore_reads_the_restored_rows(data_dir, live_db, source_dir):
    reader = sqlite3.connect(live_db)
    try:
        assert [row[0] for row in reader.execute("SELECT username FROM users")] == ["current"]

        db_backup.restore(data_dir, _backup_source(source_dir), now=NOW)

        assert [row[0] for row in reader.execute("SELECT username FROM users")] == ["restored"]
    finally:
        reader.close()


def test_an_older_backup_is_migrated_after_the_restore(data_dir, live_db, source_dir):
    source = _backup_source(source_dir, revision=OLDER_REVISION)

    result = db_backup.restore(data_dir, source, now=NOW)

    assert result.migrated is True
    assert _revision(live_db) == [EXPECTED_SCHEMA_REVISION]
    assert {"log_level", "log_max_size_mb", "log_file_count"} <= _settings_columns(live_db)
    assert _usernames(live_db) == ["restored"]


def test_a_failed_migration_puts_the_previous_database_back(data_dir, live_db, source_dir, monkeypatch):
    def fail(path):
        raise InjectedFailure("migration blew up")

    monkeypatch.setattr(migration_runner, "apply_migrations", fail)

    with pytest.raises(RestoreFailedError) as raised:
        db_backup.restore(data_dir, _backup_source(source_dir, revision=OLDER_REVISION), now=NOW)

    assert raised.value.message == db_backup.MIGRATION_FAILED_MESSAGE
    assert _usernames(live_db) == ["current"]
    assert _session_count(live_db) == 1
    assert _revision(live_db) == [EXPECTED_SCHEMA_REVISION]
    assert not restore_pause_path(data_dir).exists()


def test_restore_waits_for_the_worker_to_pause(data_dir, live_db, source_dir):
    source = _backup_source(source_dir)
    seen = []
    with _held_lock(worker_lock_path(data_dir)) as fd:

        def worker_stops(seconds):
            # What the worker sees while the restore waits for it, then it stops and frees the lock.
            seen.append((db_backup.restore_pending(data_dir), _usernames(live_db)))
            fcntl.flock(fd, fcntl.LOCK_UN)

        db_backup.restore(data_dir, source, now=NOW, sleep=worker_stops)

    assert seen == [(True, ["current"])]
    assert _usernames(live_db) == ["restored"]


def test_a_worker_that_does_not_pause_leaves_everything_unchanged(data_dir, live_db, source_dir):
    source = _backup_source(source_dir)
    with _held_lock(worker_lock_path(data_dir)):
        with pytest.raises(WorkerStillRunningError) as raised:
            db_backup.restore(data_dir, source, now=NOW, stop_timeout=0.2, poll_seconds=0.05)

    assert "did not pause within 0.2 seconds" in raised.value.message
    assert _usernames(live_db) == ["current"]
    assert _session_count(live_db) == 1
    assert db_backup.list_backups(data_dir) == []
    assert not restore_pause_path(data_dir).exists()


def test_a_second_restore_is_refused_while_one_runs(data_dir, live_db, source_dir):
    source = _backup_source(source_dir)
    with _held_lock(restore_lock_path(data_dir)):
        with pytest.raises(RestoreBusyError) as raised:
            db_backup.restore(data_dir, source, now=NOW)

    assert raised.value.message == db_backup.RESTORE_BUSY_MESSAGE
    assert _usernames(live_db) == ["current"]
    assert not restore_pause_path(data_dir).exists()


def test_the_pause_file_names_the_restoring_process(data_dir, live_db, source_dir):
    contents = []
    with _held_lock(worker_lock_path(data_dir)) as fd:

        def worker_stops(seconds):
            contents.append(json.loads(restore_pause_path(data_dir).read_text(encoding="utf-8")))
            fcntl.flock(fd, fcntl.LOCK_UN)

        db_backup.restore(data_dir, _backup_source(source_dir), now=NOW, sleep=worker_stops)

    assert contents == [{"pid": os.getpid(), "created_at": NOW.isoformat()}]


# Worker side


def _pause(data_dir, age_seconds=0.0):
    path = restore_pause_path(data_dir)
    path.write_text("{}", encoding="utf-8")
    stamp = time.time() - age_seconds
    os.utime(path, (stamp, stamp))
    return path


def test_restore_pending_only_for_a_fresh_pause_file(data_dir):
    assert db_backup.restore_pending(data_dir) is False

    _pause(data_dir)
    assert db_backup.restore_pending(data_dir) is True

    _pause(data_dir, age_seconds=db_backup.PAUSE_MAX_AGE_SECONDS + 1)
    assert db_backup.restore_pending(data_dir) is False


def test_waiting_returns_at_once_without_a_pause_file(data_dir):
    sleeps = []

    db_backup.wait_while_restoring(data_dir, sleep=sleeps.append)

    assert sleeps == []


def test_waiting_lasts_until_the_pause_file_is_removed(data_dir, caplog):
    path = _pause(data_dir)
    sleeps = []

    def sleep(seconds):
        sleeps.append(seconds)
        if len(sleeps) == 3:
            path.unlink()

    with caplog.at_level(logging.INFO, logger=db_backup.__name__):
        db_backup.wait_while_restoring(data_dir, sleep=sleep, interval=0.5)

    assert sleeps == [0.5, 0.5, 0.5]
    waiting = [r for r in caplog.records if r.getMessage() == "Waiting for the database restore to finish"]
    assert len(waiting) == 1


def test_waiting_ignores_a_stale_pause_file(data_dir, caplog):
    path = _pause(data_dir)
    mtime = path.stat().st_mtime
    sleeps = []

    with caplog.at_level(logging.WARNING, logger=db_backup.__name__):
        db_backup.wait_while_restoring(
            data_dir, sleep=sleeps.append, clock=lambda: mtime + db_backup.PAUSE_MAX_AGE_SECONDS + 1
        )

    assert sleeps == []
    assert any(r.levelno == logging.WARNING and "Ignoring" in r.getMessage() for r in caplog.records)
