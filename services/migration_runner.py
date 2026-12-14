"""Migration_Runner: the one-shot step that backs up the database and applies pending Alembic revisions."""
from __future__ import annotations

import logging
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Optional

from alembic import command
from alembic.config import Config
from alembic.runtime.migration import MigrationContext
from alembic.script import ScriptDirectory
from sqlalchemy import create_engine
from sqlalchemy.engine import Engine
from sqlalchemy.pool import NullPool

from config.paths import DataDirectoryError, backup_dir, database_path, ensure_data_dir
from config.settings import Settings, load_settings
from migrations import EXPECTED_SCHEMA_REVISION
from services.errors import StartupError

logger = logging.getLogger(__name__)

MIGRATIONS_DIR = Path(__file__).resolve().parent.parent / "migrations"
BACKUP_PREFIX = "mangarr-pre-migration-"
# Same wait as the application engine, in case something else still holds the file briefly.
_SQLITE_TIMEOUT_S = 5.0


class MigrationError(RuntimeError):
    """The database cannot be migrated as it stands."""


def alembic_config(db_path: Path) -> Config:
    # No ini file on purpose: env.py would run fileConfig and replace the host process's logging.
    cfg = Config()
    cfg.set_main_option("script_location", str(MIGRATIONS_DIR))
    # ConfigParser interpolates "%", which a directory name may contain.
    cfg.set_main_option("sqlalchemy.url", f"sqlite:///{db_path}".replace("%", "%%"))
    return cfg


def _current_heads(engine: Engine) -> tuple[str, ...]:
    with engine.connect() as connection:
        return tuple(MigrationContext.configure(connection).get_current_heads())


def _read_heads(db_path: Path) -> tuple[str, ...]:
    # Connecting would create a missing file, so a new install reads as unversioned without touching disk.
    if not db_path.exists():
        return ()
    engine = create_engine(f"sqlite:///{db_path}", poolclass=NullPool)
    try:
        return _current_heads(engine)
    finally:
        engine.dispose()


def pending_revisions(db_path: Path) -> list[str]:
    """Return the revisions an upgrade to head would apply, oldest first."""
    script = ScriptDirectory.from_config(alembic_config(db_path))
    current = _read_heads(db_path)
    if set(current) == set(script.get_heads()):
        return []
    try:
        revisions = list(script.iterate_revisions("heads", current or "base"))
    except Exception as exc:
        # An unknown revision usually means the database was migrated by a newer Mangarr.
        raise MigrationError(
            f"database schema version {_describe(current)} is not known to this version of Mangarr "
            f"(expected {EXPECTED_SCHEMA_REVISION}): {exc}"
        ) from exc
    return [revision.revision for revision in reversed(revisions)]


def _copy_online(source: Path, target: Path) -> None:
    # The online backup API reads through SQLite, so pages still in the WAL are included.
    src = sqlite3.connect(source, timeout=_SQLITE_TIMEOUT_S)
    try:
        dst = sqlite3.connect(target, timeout=_SQLITE_TIMEOUT_S)
        try:
            src.backup(dst)
        finally:
            dst.close()
    finally:
        src.close()


def backup_target(data_dir: Path, now: datetime, prefix: str = BACKUP_PREFIX) -> Path:
    """Return a free timestamped file name in the backup folder, creating the folder if needed."""
    folder = backup_dir(data_dir)
    folder.mkdir(parents=True, exist_ok=True)
    stamp = now.astimezone(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    target = folder / f"{prefix}{stamp}.db"
    counter = 1
    # Never overwrite an earlier backup taken within the same second.
    while target.exists():
        target = folder / f"{prefix}{stamp}-{counter}.db"
        counter += 1
    return target


def backup_database(db_path: Path, data_dir: Path, now: datetime, prefix: str = BACKUP_PREFIX) -> Path:
    """Copy the database to a timestamped file in the Data_Directory and return its path."""
    target = backup_target(data_dir, now, prefix)
    try:
        _copy_online(db_path, target)
    except BaseException:
        # A half-written file must not be mistaken for a usable backup later.
        target.unlink(missing_ok=True)
        raise
    return target


def restore_backup(backup_path: Path, db_path: Path) -> None:
    """Write the backup over the database through SQLite, so a stale WAL cannot resurrect old pages."""
    _copy_online(backup_path, db_path)


def apply_migrations(db_path: Path) -> None:
    command.upgrade(alembic_config(db_path), "head")


def enable_wal(db_path: Path) -> None:
    """Switch the database to WAL; the mode is stored in the file, so later connections find it set."""
    # Done here, before any Web_Worker starts, because several processes switching at once can fail
    # with "database is locked" on some filesystems.
    try:
        connection = sqlite3.connect(db_path, timeout=_SQLITE_TIMEOUT_S)
        try:
            mode = connection.execute("PRAGMA journal_mode=WAL").fetchone()[0]
        finally:
            connection.close()
    except sqlite3.Error as exc:
        # Not fatal: every connection still asks for WAL, as it did before this step switched it.
        logger.warning("Could not switch %s to WAL journal mode: %s", db_path, exc)
        return
    if mode != "wal":
        logger.warning("SQLite kept %s in journal mode %s instead of WAL", db_path, mode)


def _describe(heads: tuple[str, ...]) -> str:
    return ", ".join(heads) if heads else "none"


def run(
    settings: Optional[Settings] = None,
    *,
    upgrade: Callable[[Path], None] = apply_migrations,
    now: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
) -> int:
    """Apply every pending migration; return 0 on success and 1 on failure."""
    settings = settings or load_settings()
    try:
        data_dir = ensure_data_dir(settings.data_dir)
    except DataDirectoryError as exc:
        logger.error("Migration failed: %s", exc)
        return 1
    db_path = database_path(data_dir)

    try:
        pending = pending_revisions(db_path)
    except MigrationError as exc:
        logger.error("Migration failed: %s", exc)
        return 1
    except Exception:
        logger.exception("Migration failed: could not read the schema version of %s", db_path)
        return 1
    if not pending:
        logger.info("Database schema is current at %s; no migrations to apply", EXPECTED_SCHEMA_REVISION)
        enable_wal(db_path)
        return 0
    logger.info("Pending migrations for %s: %s", db_path, ", ".join(pending))

    backup_path: Optional[Path] = None
    if db_path.exists():
        try:
            backup_path = backup_database(db_path, data_dir, now())
        except Exception:
            logger.exception("Migration aborted: could not back up %s; no migrations were applied", db_path)
            return 1
        logger.info("Backed up %s to %s", db_path, backup_path)
    else:
        logger.info("No database at %s yet; creating it without a backup", db_path)

    try:
        upgrade(db_path)
    except Exception:
        logger.exception("Migration failed while upgrading %s", db_path)
        if backup_path is None:
            return 1
        try:
            restore_backup(backup_path, db_path)
        except Exception:
            logger.critical(
                "Could not restore %s from %s; restore it manually before starting Mangarr",
                db_path,
                backup_path,
                exc_info=True,
            )
            return 1
        logger.error("Restored %s from %s", db_path, backup_path)
        return 1

    logger.info("Database migrated to %s", EXPECTED_SCHEMA_REVISION)
    enable_wal(db_path)
    return 0


def assert_schema_current(engine: Engine) -> None:
    """Raise StartupError unless the database is at the revision this code expects."""
    current = _current_heads(engine)
    if current != (EXPECTED_SCHEMA_REVISION,):
        raise StartupError(
            f"Database schema version {_describe(current)} does not match the expected schema version "
            f"{EXPECTED_SCHEMA_REVISION}; run `python main.py migrate`"
        )
