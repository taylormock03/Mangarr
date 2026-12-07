"""Unit tests for the SQLite data layer: connection pragmas, concurrency and schema constraints."""
import sqlite3
import time

import pytest
from sqlalchemy import func, select, text
from sqlalchemy.exc import IntegrityError

from models.models import (
    AppSettings, Chapter, DownloadJob, Manga, User, UserMangaHistory, Volume,
)
from services import database_utils
from services.database_utils import (
    BUSY_TIMEOUT_MS, create_db_engine, get_or_create_app_settings, read_settings_snapshot, session_scope,
)


def _pragmas(connection):
    return (
        connection.exec_driver_sql("PRAGMA journal_mode").scalar(),
        connection.exec_driver_sql("PRAGMA busy_timeout").scalar(),
        connection.exec_driver_sql("PRAGMA foreign_keys").scalar(),
    )


EXPECTED_PRAGMAS = ("wal", 5000, 1)


def _manga(mangadex_id="11111111-1111-1111-1111-111111111111", **fields):
    return Manga(mangadex_id=mangadex_id, title=fields.pop("title", "Test Manga"), **fields)


def _count(session, model):
    return session.scalar(select(func.count()).select_from(model))


# --- connection pragmas ---------------------------------------------------------------


def test_busy_timeout_is_five_seconds():
    assert BUSY_TIMEOUT_MS == 5000


def test_connection_uses_wal_busy_timeout_and_foreign_keys(db_engine):
    with db_engine.connect() as connection:
        assert _pragmas(connection) == EXPECTED_PRAGMAS


def test_every_pooled_connection_gets_the_pragmas(db_engine):
    # Holding several at once forces the pool to open distinct DBAPI connections.
    connections = [db_engine.connect() for _ in range(3)]
    try:
        raw_ids = {id(c.connection.dbapi_connection) for c in connections}
        assert len(raw_ids) == 3
        for connection in connections:
            assert _pragmas(connection) == EXPECTED_PRAGMAS
    finally:
        for connection in connections:
            connection.close()


def test_connections_opened_after_pool_dispose_get_the_pragmas(db_engine):
    with db_engine.connect() as connection:
        # Keep a reference so the old object cannot be freed and its id reused.
        first = connection.connection.dbapi_connection
    db_engine.dispose()
    with db_engine.connect() as connection:
        assert connection.connection.dbapi_connection is not first
        assert _pragmas(connection) == EXPECTED_PRAGMAS


def test_separate_engine_on_same_file_gets_the_pragmas(db_engine, db_path):
    # A second engine stands in for another Mangarr process opening the same database.
    other = create_db_engine(db_path)
    try:
        with other.connect() as connection:
            assert _pragmas(connection) == EXPECTED_PRAGMAS
    finally:
        other.dispose()


def test_session_connections_get_the_pragmas(db_session_factory):
    with session_scope(db_session_factory) as session:
        assert session.execute(text("PRAGMA foreign_keys")).scalar() == 1
        assert session.execute(text("PRAGMA busy_timeout")).scalar() == 5000
        assert session.execute(text("PRAGMA journal_mode")).scalar() == "wal"


def test_database_file_stays_in_wal_mode_for_plain_sqlite_clients(db_engine, db_path):
    with db_engine.connect() as connection:
        connection.exec_driver_sql("SELECT 1")
    plain = sqlite3.connect(db_path)
    try:
        assert plain.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
    finally:
        plain.close()


# --- concurrent read during a write ---------------------------------------------------


def test_read_returns_while_another_connection_holds_a_write_transaction(db_session_factory, db_path):
    with session_scope(db_session_factory) as session:
        session.add(_manga("committed-manga", title="Committed"))

    writer = db_session_factory()
    reader = db_session_factory()
    try:
        writer.add(_manga("pending-manga", title="Pending"))
        writer.flush()

        # Prove the writer really holds the write lock before timing the read.
        probe = sqlite3.connect(db_path, timeout=0, isolation_level=None)
        try:
            with pytest.raises(sqlite3.OperationalError, match="locked"):
                probe.execute("BEGIN IMMEDIATE")
        finally:
            probe.close()

        started = time.monotonic()
        titles = reader.scalars(select(Manga.title)).all()
        elapsed = time.monotonic() - started

        # Far below the busy timeout, so the read did not wait for the writer.
        assert elapsed < 1.0
        assert titles == ["Committed"]
        reader.rollback()

        writer.commit()
        assert sorted(reader.scalars(select(Manga.title)).all()) == ["Committed", "Pending"]
    finally:
        writer.close()
        reader.close()


# --- unique mangadex_id ---------------------------------------------------------------


def test_duplicate_mangadex_id_is_rejected(db_session_factory):
    with session_scope(db_session_factory) as session:
        session.add(_manga("dup-id", title="First"))

    with pytest.raises(IntegrityError):
        with session_scope(db_session_factory) as session:
            session.add(_manga("dup-id", title="Second"))

    with session_scope(db_session_factory) as session:
        assert session.scalars(select(Manga.title)).all() == ["First"]


def test_distinct_mangadex_ids_are_accepted(db_session):
    db_session.add_all([_manga("id-a"), _manga("id-b")])
    db_session.flush()
    assert _count(db_session, Manga) == 2


# --- foreign keys and cascade deletes -------------------------------------------------


def _seed_manga_with_children(session):
    user = User(username="reader", email="reader@example.com", password_hash="x")
    manga = _manga("cascade-id", user=user)
    manga.volumes.append(Volume(volume_label="1", sort_key=1.0))
    manga.chapters.append(Chapter(mangadex_chapter_id="ch-1", chapter_number="1", volume_label="1"))
    manga.download_jobs.append(DownloadJob(scope="all"))
    session.add_all([user, manga])
    session.flush()
    session.add(UserMangaHistory(user_id=user.id, manga_id=manga.id))
    session.flush()
    return user, manga


CHILD_MODELS = (Volume, Chapter, DownloadJob, UserMangaHistory)
# --- user email ------------------------------------------------------------------------
def test_several_users_may_have_no_email(db_session):
    db_session.add_all([
        User(username="first", email=None, password_hash="x"),
        User(username="second", email=None, password_hash="x"),
    ])
    db_session.flush()
    assert _count(db_session, User) == 2
def test_duplicate_email_is_rejected(db_session_factory):
    with session_scope(db_session_factory) as session:
        session.add(User(username="first", email="same@example.com", password_hash="x"))
    with pytest.raises(IntegrityError):
        with session_scope(db_session_factory) as session:
            session.add(User(username="second", email="same@example.com", password_hash="x"))


def test_child_row_with_unknown_manga_is_rejected(db_session):
    db_session.add(Volume(manga_id=9999, volume_label="1", sort_key=1.0))
    with pytest.raises(IntegrityError):
        db_session.flush()


def test_orm_manga_delete_removes_volumes_chapters_jobs_and_view_history(db_session_factory):
    with session_scope(db_session_factory) as session:
        _seed_manga_with_children(session)

    with session_scope(db_session_factory) as session:
        session.delete(session.scalars(select(Manga)).one())

    with session_scope(db_session_factory) as session:
        assert _count(session, Manga) == 0
        for model in CHILD_MODELS:
            assert _count(session, model) == 0, model.__name__
        assert _count(session, User) == 1


def test_sql_manga_delete_cascades_in_the_database(db_session_factory):
    # Raw SQL bypasses the ORM cascade, so this checks the ON DELETE CASCADE clauses.
    with session_scope(db_session_factory) as session:
        _, manga = _seed_manga_with_children(session)
        manga_id = manga.id

    with session_scope(db_session_factory) as session:
        session.execute(text("DELETE FROM manga WHERE id = :id"), {"id": manga_id})

    with session_scope(db_session_factory) as session:
        for model in CHILD_MODELS:
            assert _count(session, model) == 0, model.__name__


def test_manga_delete_leaves_other_manga_children_alone(db_session_factory):
    with session_scope(db_session_factory) as session:
        _, doomed = _seed_manga_with_children(session)
        survivor = _manga("survivor-id")
        survivor.volumes.append(Volume(volume_label="1", sort_key=1.0))
        survivor.chapters.append(Chapter(mangadex_chapter_id="ch-1"))
        session.add(survivor)
        doomed_id = doomed.id

    with session_scope(db_session_factory) as session:
        session.execute(text("DELETE FROM manga WHERE id = :id"), {"id": doomed_id})

    with session_scope(db_session_factory) as session:
        assert session.scalars(select(Manga.mangadex_id)).all() == ["survivor-id"]
        assert _count(session, Volume) == 1
        assert _count(session, Chapter) == 1


# --- single App_Settings row ----------------------------------------------------------


def test_app_settings_row_is_created_with_defaults(db_session):
    assert _count(db_session, AppSettings) == 0
    settings = get_or_create_app_settings(db_session)

    assert settings.id == 1
    assert settings.default_format == "epub"
    assert settings.preferred_language == "en"
    assert settings.title_preference == "english"
    assert settings.check_interval == 6
    assert settings.auto_download is True
    assert settings.image_quality == "original"
    assert settings.revision == 0
    assert _count(db_session, AppSettings) == 1


def test_repeated_get_or_create_keeps_one_row(db_session_factory):
    with session_scope(db_session_factory) as session:
        get_or_create_app_settings(session).default_format = "cbz"

    with session_scope(db_session_factory) as session:
        settings = get_or_create_app_settings(session)
        assert settings.default_format == "cbz"

    with session_scope(db_session_factory) as session:
        assert _count(session, AppSettings) == 1


def test_get_or_create_tolerates_row_inserted_by_another_connection(db_session_factory):
    # The other process wins the race after this session started but before it inserts.
    session = db_session_factory()
    try:
        assert session.get(AppSettings, 1) is None
        with session_scope(db_session_factory) as other:
            other.add(AppSettings(id=1, default_format="pdf"))
        session.expunge_all()
        settings = get_or_create_app_settings(session)
        session.commit()
        assert settings.default_format == "pdf"
        assert _count(session, AppSettings) == 1
    finally:
        session.close()


def test_second_app_settings_row_is_rejected(db_session_factory):
    with session_scope(db_session_factory) as session:
        get_or_create_app_settings(session)

    with pytest.raises(IntegrityError):
        with session_scope(db_session_factory) as session:
            session.add(AppSettings(id=2))

    with pytest.raises(IntegrityError):
        with session_scope(db_session_factory) as session:
            session.execute(text("INSERT INTO app_settings (id, default_format, preferred_language, "
                                 "title_preference, check_interval, auto_download, image_quality, revision) "
                                 "VALUES (1, 'epub', 'en', 'english', 6, 1, 'original', 0)"))

    with session_scope(db_session_factory) as session:
        assert _count(session, AppSettings) == 1


def test_settings_snapshot_reads_the_single_row_through_the_default_factory(db_session_factory):
    # The fixture's init_db made this the process-wide factory, so no factory is passed.
    assert database_utils.get_session_factory() is db_session_factory
    snapshot = read_settings_snapshot()

    assert snapshot.default_format == "epub"
    assert snapshot.check_interval == 6
    assert snapshot.library_root == ""
    with session_scope(db_session_factory) as session:
        assert _count(session, AppSettings) == 1
