"""SQLite engine and session helpers shared by the Web_Process and the Background_Worker."""
from __future__ import annotations
from contextlib import contextmanager
from pathlib import Path
from typing import Callable, Iterator, Optional, TypeVar, Union
from sqlalchemy import create_engine, event
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.engine import Engine
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session, sessionmaker
from config.paths import database_path
from config.settings import load_settings
from models.models import AppSettings
from services.errors import DatabaseBusyError
from services.interfaces import SettingsSnapshot
T = TypeVar("T")
BUSY_TIMEOUT_MS = 5000
WRITE_RETRIES = 3
_default_session_factory: Optional[sessionmaker] = None
def _configure_connection(dbapi_connection, _connection_record) -> None:
    # Pragmas other than journal_mode are per connection, so every pooled connection needs them.
    cursor = dbapi_connection.cursor()
    try:
        cursor.execute("PRAGMA journal_mode=WAL")
        cursor.execute(f"PRAGMA busy_timeout={BUSY_TIMEOUT_MS}")
        cursor.execute("PRAGMA foreign_keys=ON")
    finally:
        cursor.close()
def default_database_path() -> Path:
    return database_path(load_settings().data_dir)
def create_db_engine(db_path: Union[str, Path, None] = None) -> Engine:
    """Create an engine for ``db_path``, or for the database file in the Data_Directory."""
    path = Path(db_path) if db_path is not None else default_database_path()
    engine = create_engine(
        f"sqlite:///{path}",
        # Web workers hand sessions between threads in the async request lifecycle.
        connect_args={"check_same_thread": False},
    )
    event.listen(engine, "connect", _configure_connection)
    return engine
def create_session_factory(engine: Engine) -> sessionmaker:
    return sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
def init_db(db_path: Union[str, Path, None] = None) -> sessionmaker:
    """Create the process-wide session factory used when callers pass none."""
    global _default_session_factory
    if _default_session_factory is not None:
        _default_session_factory.kw["bind"].dispose()
    _default_session_factory = create_session_factory(create_db_engine(db_path))
    return _default_session_factory
def get_session_factory() -> sessionmaker:
    # No lazy default: silently opening the real Data_Directory database from a test would be worse.
    if _default_session_factory is None:
        raise RuntimeError("database not initialised; call init_db() first")
    return _default_session_factory
@contextmanager
def session_scope(session_factory: Optional[sessionmaker] = None) -> Iterator[Session]:
    """Yield a session that commits on success and rolls back on any error."""
    session = (session_factory or get_session_factory())()
    try:
        yield session
        session.commit()
    except BaseException:
        session.rollback()
        raise
    finally:
        session.close()
def _is_locked(exc: OperationalError) -> bool:
    return "is locked" in str(exc.orig).lower()
def run_write(fn: Callable[[Session], T], session_factory: Optional[sessionmaker] = None) -> T:
    """Run ``fn(session)`` in its own transaction, retrying up to 3 times while the database is locked."""
    last_error: Optional[OperationalError] = None
    for _ in range(1 + WRITE_RETRIES):
        try:
            with session_scope(session_factory) as session:
                return fn(session)
        except OperationalError as exc:
            if not _is_locked(exc):
                raise
            last_error = exc
    raise DatabaseBusyError("the database is busy; please retry") from last_error
def get_or_create_app_settings(session: Session) -> AppSettings:
    """Return the single App_Settings row, inserting the defaults if it is missing."""
    settings = session.get(AppSettings, 1)
    if settings is not None:
        return settings
    # INSERT OR IGNORE so two processes starting at once cannot both fail on the singleton key.
    session.execute(sqlite_insert(AppSettings).values(id=1).on_conflict_do_nothing(index_elements=["id"]))
    return session.get(AppSettings, 1)
def read_settings_snapshot(session: Optional[Session] = None) -> SettingsSnapshot:
    """Return a detached copy of App_Settings, opening a short session when none is given."""
    if session is None:
        with session_scope() as own_session:
            return read_settings_snapshot(own_session)
    settings = get_or_create_app_settings(session)
    return SettingsSnapshot(
        default_format=settings.default_format,
        preferred_language=settings.preferred_language,
        title_preference=settings.title_preference,
        library_root=settings.library_root or "",
        check_interval=settings.check_interval,
        auto_download=settings.auto_download,
        image_quality=settings.image_quality,
        revision=settings.revision,
        log_level=settings.log_level,
        log_max_size_mb=settings.log_max_size_mb,
        log_file_count=settings.log_file_count,
    )
