"""Alembic environment: resolves the target database and runs the revisions online."""
from logging.config import fileConfig
from pathlib import Path

from alembic import context
from sqlalchemy import create_engine, event
from sqlalchemy.pool import NullPool

from config.paths import database_path
from config.settings import load_settings
from models.models import Base

config = context.config

if config.config_file_name is not None:
    # Keep loggers the host process configured before invoking Alembic.
    fileConfig(config.config_file_name, disable_existing_loggers=False)

target_metadata = Base.metadata


def _database_url() -> str:
    db_arg = context.get_x_argument(as_dictionary=True).get("db")
    if db_arg:
        return f"sqlite:///{Path(db_arg).expanduser().resolve()}"
    url = config.get_main_option("sqlalchemy.url")
    if url:
        return url
    return f"sqlite:///{database_path(load_settings().data_dir)}"


def _create_engine(url: str):
    engine = create_engine(url, poolclass=NullPool)

    @event.listens_for(engine, "connect")
    def _connect(dbapi_connection, _record):
        # pysqlite never opens a transaction for DDL, so take over BEGIN to make the upgrade atomic.
        dbapi_connection.isolation_level = None
        # Table rebuilds drop parent tables, which would cascade or fail with foreign keys on.
        dbapi_connection.execute("PRAGMA foreign_keys=OFF")

    @event.listens_for(engine, "begin")
    def _begin(connection):
        connection.exec_driver_sql("BEGIN")

    return engine


def _run(connection) -> None:
    context.configure(
        connection=connection,
        target_metadata=target_metadata,
        transactional_ddl=True,
        render_as_batch=True,
    )
    with context.begin_transaction():
        context.run_migrations()


def run_migrations_online() -> None:
    connection = config.attributes.get("connection")
    if connection is not None:
        _run(connection)
        return
    engine = _create_engine(_database_url())
    try:
        with engine.connect() as connection:
            _run(connection)
    finally:
        engine.dispose()


if context.is_offline_mode():
    # The upgrade from the legacy schema reads rows to transform them, which needs a live database.
    raise RuntimeError("offline (--sql) mode is not supported; run against a database")
run_migrations_online()
