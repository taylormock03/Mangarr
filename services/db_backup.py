"""Database backups made through SQLite, and the live restore that pauses the Background_Worker.

The web process imports this module, so it uses only the standard library, ``config.paths`` and the
Migration_Runner, never anything from ``services.worker``.
"""
from __future__ import annotations

import fcntl
import json
import logging
import os
import re
import secrets
import sqlite3
import time
from contextlib import closing, contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Iterable, Iterator

from config.paths import (
    PathLike,
    UnsafePathError,
    backup_dir,
    database_path,
    restore_lock_path,
    restore_pause_path,
    safe_join,
    worker_lock_path,
)
from services import migration_runner
from services.errors import NotFoundError

logger = logging.getLogger(__name__)

MANUAL_PREFIX = "mangarr-backup-"
PRE_RESTORE_PREFIX = "mangarr-pre-restore-"
UPLOADED_PREFIX = "mangarr-uploaded-"
BACKUP_NAME_RE = re.compile(r"mangarr-(backup|pre-restore|uploaded|pre-migration)-\d{8}T\d{6}Z(-\d+)?\.db")
KIND_LABELS = {
    "backup": "Manual backup",
    "pre-restore": "Before a restore",
    "uploaded": "Uploaded",
    "pre-migration": "Before a migration",
}

MAX_UPLOAD_BYTES = 1024**3
UPLOAD_PART_PREFIX = ".upload-"
_COPY_CHUNK_BYTES = 1024 * 1024
SQLITE_HEADER = b"SQLite format 3\x00"
REQUIRED_TABLES = ("alembic_version", "app_settings", "users", "manga")
_SQLITE_TIMEOUT_S = 5.0

STOP_TIMEOUT_SECONDS = 30.0
# A pause file this old was left behind by a web process that died mid-restore.
PAUSE_MAX_AGE_SECONDS = 600

TOO_LARGE_MESSAGE = "The file is larger than 1 GB, so it cannot be a Mangarr backup."
NOT_SQLITE_MESSAGE = "That file is not an SQLite database."
DAMAGED_MESSAGE = "The database file is damaged."
NOT_MANGARR_MESSAGE = "That database is not a Mangarr database."
UNKNOWN_SCHEMA_MESSAGE = (
    "That backup comes from a newer Mangarr or an unknown schema version, so it cannot be restored."
)
PAGE_SIZE_MESSAGE = (
    "That backup uses a different SQLite page size and cannot be restored into the running database."
)
RESTORE_BUSY_MESSAGE = "A restore is already running."
WORKER_STILL_RUNNING_MESSAGE = (
    "The background worker did not pause within {seconds:g} seconds, so nothing was restored. Try again."
)
RESTORE_FAILED_MESSAGE = "The backup could not be restored, so the previous database was put back."
MIGRATION_FAILED_MESSAGE = "The backup could not be migrated, so the previous database was put back."
PUT_BACK_FAILED_MESSAGE = (
    "The restore failed and the previous database could not be put back. "
    "Restore {name} from the Backups page before using Mangarr."
)


class BackupError(Exception):
    """Base for backup and restore failures; the message is meant for the Administrator."""

    @property
    def message(self) -> str:
        return str(self)


class BackupInvalidError(BackupError):
    """The file cannot be restored into this Mangarr."""


class RestoreBusyError(BackupError):
    """Another restore holds the restore lock."""


class WorkerStillRunningError(BackupError):
    """The Background_Worker kept the Worker_Lock past the stop timeout."""


class RestoreFailedError(BackupError):
    """Writing or migrating the backup failed after the database was touched."""


@dataclass(frozen=True)
class BackupFile:
    name: str
    kind: str
    size: int
    # Naive UTC, like the timestamps the templates format elsewhere.
    modified: datetime

    @property
    def size_label(self) -> str:
        size = float(self.size)
        for unit in ("bytes", "KB", "MB"):
            if size < 1024:
                return f"{int(size)} {unit}" if unit == "bytes" else f"{size:.1f} {unit}"
            size /= 1024
        return f"{size:.1f} GB"


@dataclass(frozen=True)
class RestoreResult:
    restored: str
    safety_backup: str
    migrated: bool
    sessions_ended: int


# Listing and saving backups


def _describe(path: Path) -> BackupFile:
    match = BACKUP_NAME_RE.fullmatch(path.name)
    info = path.stat()
    modified = datetime.fromtimestamp(info.st_mtime, timezone.utc).replace(tzinfo=None)
    return BackupFile(name=path.name, kind=KIND_LABELS[match.group(1)], size=info.st_size, modified=modified)


def create_backup(data_dir: PathLike, now: datetime) -> BackupFile:
    """Copy the live database into the backup folder through SQLite's backup API."""
    path = migration_runner.backup_database(database_path(data_dir), Path(data_dir), now, prefix=MANUAL_PREFIX)
    logger.info("Backed up the database to %s", path.name)
    return _describe(path)


def list_backups(data_dir: PathLike) -> list[BackupFile]:
    """Every backup file in the backup folder, newest first."""
    try:
        entries = list(backup_dir(data_dir).iterdir())
    except FileNotFoundError:
        return []
    backups = []
    for entry in entries:
        # A symlink could point outside the Data_Directory, so only plain files are offered.
        if not BACKUP_NAME_RE.fullmatch(entry.name) or entry.is_symlink() or not entry.is_file():
            continue
        try:
            backups.append(_describe(entry))
        except OSError:
            continue
    return sorted(backups, key=lambda backup: (backup.modified, backup.name), reverse=True)


def backup_path(data_dir: PathLike, name: str) -> Path:
    """The file of the backup called ``name``; NotFoundError for any other name."""
    if not BACKUP_NAME_RE.fullmatch(name):
        raise NotFoundError(name)
    try:
        path = safe_join(backup_dir(data_dir), name)
    except UnsafePathError as exc:
        raise NotFoundError(name) from exc
    if not path.is_file():
        raise NotFoundError(name)
    return path


# Uploads


def save_upload(data_dir: PathLike, chunks: Iterable[bytes], max_bytes: int = MAX_UPLOAD_BYTES) -> Path:
    """Write an uploaded file into a hidden part file in the backup folder and return its path."""
    folder = backup_dir(data_dir)
    folder.mkdir(parents=True, exist_ok=True)
    part = folder / f"{UPLOAD_PART_PREFIX}{secrets.token_hex(8)}.part"
    written = 0
    try:
        with open(part, "xb") as target:
            for chunk in chunks:
                written += len(chunk)
                if written > max_bytes:
                    raise BackupInvalidError(TOO_LARGE_MESSAGE)
                target.write(chunk)
    except BaseException:
        part.unlink(missing_ok=True)
        raise
    return part


def file_chunks(file, chunk_size: int = _COPY_CHUNK_BYTES) -> Iterator[bytes]:
    """Read a binary file object in chunks, for ``save_upload``."""
    while True:
        chunk = file.read(chunk_size)
        if not chunk:
            return
        yield chunk


def keep_upload(data_dir: PathLike, part: Path, now: datetime) -> Path:
    """Give a validated upload a backup name, so it shows in the list like any other backup."""
    target = migration_runner.backup_target(Path(data_dir), now, UPLOADED_PREFIX)
    os.replace(part, target)
    return target


def _page_size(connection: sqlite3.Connection) -> int:
    return connection.execute("PRAGMA page_size").fetchone()[0]


def validate_backup(path: Path, db_path: Path) -> str:
    """Return the schema revision of the backup at ``path``; BackupInvalidError if it cannot be restored."""
    try:
        with open(path, "rb") as file:
            header = file.read(len(SQLITE_HEADER))
    except OSError as exc:
        raise BackupInvalidError(NOT_SQLITE_MESSAGE) from exc
    if header != SQLITE_HEADER:
        raise BackupInvalidError(NOT_SQLITE_MESSAGE)

    # immutable: an uploaded file has no WAL of its own, and read-only WAL access would leave -shm files behind.
    uri = f"{Path(path).resolve().as_uri()}?mode=ro&immutable=1"
    try:
        with closing(sqlite3.connect(uri, uri=True)) as connection:
            if connection.execute("PRAGMA quick_check").fetchall() != [("ok",)]:
                raise BackupInvalidError(DAMAGED_MESSAGE)
            tables = {row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
            if not set(REQUIRED_TABLES) <= tables:
                raise BackupInvalidError(NOT_MANGARR_MESSAGE)
            versions = [row[0] for row in connection.execute("SELECT version_num FROM alembic_version")]
            page_size = _page_size(connection)
    except sqlite3.DatabaseError as exc:
        raise BackupInvalidError(DAMAGED_MESSAGE) from exc
    if not versions:
        raise BackupInvalidError(NOT_MANGARR_MESSAGE)

    try:
        migration_runner.pending_revisions(Path(path))
    except migration_runner.MigrationError as exc:
        raise BackupInvalidError(UNKNOWN_SCHEMA_MESSAGE) from exc
    except Exception as exc:
        raise BackupInvalidError(NOT_MANGARR_MESSAGE) from exc

    with closing(sqlite3.connect(db_path, timeout=_SQLITE_TIMEOUT_S)) as live:
        live_page_size = _page_size(live)
    # SQLite cannot back up into a WAL database with another page size.
    if page_size != live_page_size:
        raise BackupInvalidError(PAGE_SIZE_MESSAGE)
    return versions[0]


# Restore


@contextmanager
def _file_lock(
    path: Path,
    *,
    timeout: float = 0.0,
    poll_seconds: float = 0.5,
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.monotonic,
) -> Iterator[bool]:
    """Take an exclusive flock on ``path`` within ``timeout`` seconds; yield whether it was taken."""
    # The same flock as services.worker.lock, which the web process must not import.
    fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_CLOEXEC, 0o644)
    try:
        deadline = clock() + timeout
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if clock() >= deadline:
                    yield False
                    return
                sleep(poll_seconds)
        try:
            yield True
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        os.close(fd)


def _write_pause_file(data_dir: PathLike, now: datetime) -> None:
    restore_pause_path(data_dir).write_text(
        json.dumps({"pid": os.getpid(), "created_at": now.astimezone(timezone.utc).isoformat()}), encoding="utf-8"
    )


def _end_sessions(db_path: Path) -> int:
    with closing(sqlite3.connect(db_path, timeout=_SQLITE_TIMEOUT_S)) as connection:
        with connection:
            return connection.execute("DELETE FROM user_sessions").rowcount


def _put_back(safety: Path, db_path: Path) -> None:
    try:
        migration_runner.restore_backup(safety, db_path)
    except Exception as exc:
        logger.critical("Could not put %s back into %s", safety, db_path, exc_info=True)
        raise RestoreFailedError(PUT_BACK_FAILED_MESSAGE.format(name=safety.name)) from exc


def _replace_database(data_dir: Path, db_path: Path, source: Path, now: datetime) -> RestoreResult:
    safety = migration_runner.backup_database(db_path, data_dir, now, prefix=PRE_RESTORE_PREFIX)
    logger.info("Backed up the database to %s before restoring %s", safety.name, source.name)
    migrating = False
    try:
        migration_runner.restore_backup(source, db_path)
        pending = migration_runner.pending_revisions(db_path)
        if pending:
            migrating = True
            logger.info("Migrating the restored database: %s", ", ".join(pending))
            migration_runner.apply_migrations(db_path)
    except Exception as exc:
        logger.exception("Restoring %s failed; putting %s back", source.name, safety.name)
        _put_back(safety, db_path)
        raise RestoreFailedError(MIGRATION_FAILED_MESSAGE if migrating else RESTORE_FAILED_MESSAGE) from exc
    migration_runner.enable_wal(db_path)
    sessions = _end_sessions(db_path)
    logger.info("Restored the database from %s and ended %d session(s)", source.name, sessions)
    return RestoreResult(
        restored=source.name, safety_backup=safety.name, migrated=migrating, sessions_ended=sessions
    )


def restore(
    data_dir: PathLike,
    upload: Path,
    *,
    now: datetime,
    stop_timeout: float = STOP_TIMEOUT_SECONDS,
    poll_seconds: float = 0.5,
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.monotonic,
) -> RestoreResult:
    """Write the backup at ``upload`` (already checked by ``validate_backup``) into the live database.

    The Background_Worker is paused first and holds no connection while the database changes; every
    Session ends, so everyone signs in again against the restored accounts.
    """
    data_dir = Path(data_dir)
    db_path = database_path(data_dir)
    with _file_lock(restore_lock_path(data_dir)) as restoring:
        if not restoring:
            raise RestoreBusyError(RESTORE_BUSY_MESSAGE)
        _write_pause_file(data_dir, now)
        try:
            # Held until the end, so a worker the Supervisor restarts cannot start on a half-restored database.
            with _file_lock(
                worker_lock_path(data_dir),
                timeout=stop_timeout,
                poll_seconds=poll_seconds,
                sleep=sleep,
                clock=clock,
            ) as paused:
                if not paused:
                    logger.warning(
                        "The Background_Worker did not pause within %s seconds; nothing was restored", stop_timeout
                    )
                    raise WorkerStillRunningError(WORKER_STILL_RUNNING_MESSAGE.format(seconds=stop_timeout))
                return _replace_database(data_dir, db_path, upload, now)
        finally:
            restore_pause_path(data_dir).unlink(missing_ok=True)


# Worker side


def _pause_age(data_dir: PathLike, clock: Callable[[], float]) -> float | None:
    try:
        return clock() - restore_pause_path(data_dir).stat().st_mtime
    except OSError:
        return None


def restore_pending(data_dir: PathLike, now: Callable[[], float] = time.time) -> bool:
    """Whether a restore is asking the Background_Worker to pause."""
    age = _pause_age(data_dir, now)
    return age is not None and age < PAUSE_MAX_AGE_SECONDS


def wait_while_restoring(
    data_dir: PathLike,
    *,
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.time,
    interval: float = 1.0,
) -> None:
    """Block while a restore is running, so a restarted worker never reads a half-restored database."""
    waiting = False
    while True:
        age = _pause_age(data_dir, clock)
        if age is None:
            if waiting:
                logger.info("The database restore finished")
            return
        if age >= PAUSE_MAX_AGE_SECONDS:
            logger.warning(
                "Ignoring %s: it is older than %d seconds, so no restore is running",
                restore_pause_path(data_dir),
                PAUSE_MAX_AGE_SECONDS,
            )
            return
        if not waiting:
            logger.info("Waiting for the database restore to finish")
            waiting = True
        sleep(interval)
