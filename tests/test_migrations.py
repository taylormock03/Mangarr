import shutil
import sqlite3
from contextlib import closing

import pytest
from alembic import command
from alembic.autogenerate import compare_metadata
from alembic.config import Config
from alembic.migration import MigrationContext
from alembic.script import ScriptDirectory
from sqlalchemy import create_engine
from sqlalchemy.pool import NullPool

from migrations import EXPECTED_SCHEMA_REVISION
from models.models import Base
from tests.conftest import REPO_ROOT, USER_FILES

# Schema written by the code base before Alembic existed, copied from a real legacy database.
LEGACY_DDL = """
CREATE TABLE users (
    id INTEGER NOT NULL, username VARCHAR(100) NOT NULL, email VARCHAR(255) NOT NULL,
    password_hash VARCHAR(255) NOT NULL, is_active BOOLEAN, is_superuser BOOLEAN,
    created_at DATETIME, updated_at DATETIME,
    PRIMARY KEY (id), UNIQUE (username), UNIQUE (email)
);
CREATE TABLE app_settings (
    id INTEGER NOT NULL, default_format VARCHAR(20) NOT NULL, preferred_language VARCHAR(50) NOT NULL,
    download_directory VARCHAR(500) NOT NULL, check_frequency_hours INTEGER NOT NULL,
    auto_download BOOLEAN NOT NULL, quality_preference VARCHAR(20) NOT NULL, updated_at DATETIME,
    PRIMARY KEY (id), CONSTRAINT ck_app_settings_singleton CHECK (id = 1)
);
CREATE TABLE scheduled_tasks (
    id INTEGER NOT NULL, task_type VARCHAR(20), schedule_interval_hours INTEGER, enabled BOOLEAN,
    last_run_at DATETIME, next_run_at DATETIME, failure_count INTEGER,
    created_at DATETIME, updated_at DATETIME,
    PRIMARY KEY (id)
);
CREATE TABLE user_sessions (
    id INTEGER NOT NULL, user_id INTEGER NOT NULL, token_hash VARCHAR(255) NOT NULL,
    ip_address VARCHAR(45), is_valid BOOLEAN, expires_at DATETIME NOT NULL,
    PRIMARY KEY (id), FOREIGN KEY(user_id) REFERENCES users (id), UNIQUE (token_hash)
);
CREATE TABLE manga (
    id INTEGER NOT NULL, user_id INTEGER NOT NULL, title VARCHAR(500) NOT NULL,
    artists JSON, authors JSON, tags JSON, status VARCHAR(20), monitored BOOLEAN,
    description TEXT, website_url VARCHAR(500), created_at DATETIME, updated_at DATETIME,
    PRIMARY KEY (id), FOREIGN KEY(user_id) REFERENCES users (id)
);
CREATE TABLE user_manga_searches (
    id INTEGER NOT NULL, user_id INTEGER NOT NULL, search_query VARCHAR(500) NOT NULL,
    filters_applied TEXT, results_count INTEGER, created_at DATETIME,
    PRIMARY KEY (id), FOREIGN KEY(user_id) REFERENCES users (id)
);
CREATE TABLE volumes (
    id INTEGER NOT NULL, manga_id INTEGER NOT NULL, volume_number INTEGER NOT NULL,
    file_path VARCHAR(1000), created_at DATETIME, updated_at DATETIME,
    PRIMARY KEY (id), FOREIGN KEY(manga_id) REFERENCES manga (id)
);
CREATE TABLE user_manga_history (
    id INTEGER NOT NULL, user_id INTEGER NOT NULL, manga_id INTEGER NOT NULL,
    viewed_at DATETIME, spent_seconds INTEGER, is_favorite BOOLEAN,
    PRIMARY KEY (id), FOREIGN KEY(user_id) REFERENCES users (id), FOREIGN KEY(manga_id) REFERENCES manga (id)
);
"""

USERS = [
    (1, "admin", "admin@example.com", "$2b$12$adminhash", 1, 1,
     "2026-10-01 10:00:00.000001", "2026-10-02 11:00:00.000002"),
    (2, "reader", "reader@example.com", "$2b$12$readerhash", 0, 0,
     "2026-10-03 12:00:00.000003", None),
]

# The legacy columns, so the rows compare unchanged after revisions that add user columns.
USER_COLUMNS = "id, username, email, password_hash, is_active, is_superuser, created_at, updated_at"

LEGACY_SETTINGS = (1, "epub-volume", "english", "./user-files", 12, 0, "high", "2026-11-01 04:04:10.891797")

MANGA = [
    (1, 1, "The Restaurant Where Wish Come True", '["Fujita Sanshi"]', '["Fujita Sanshi"]',
     '["Oneshot", "Drama"]', "ongoing", 1, 'An "abnormal" assassin.',
     "https://mangadex.org/title/7a5e0831-b020-48e5-a8da-261d0b0f6aed/the-restaurant-of-fulfilled-orders",
     "2026-11-01 04:04:15.201741", "2026-11-01 04:04:15.201757"),
    (2, 2, "Ame to Kimi to", '["Nikaido Kou"]', '["Nikaido Kou"]', '["Comedy"]', "completed", 0, None,
     "https://www.mangadex.org/title/0E8C24A4-3C2A-4F51-9B4C-7D1E2F3A4B5C",
     "2026-11-02 08:00:00.000000", "2026-11-02 09:00:00.000000"),
]

MANGA_COLUMNS = (
    "id", "user_id", "title", "artists", "authors", "tags", "status", "monitored",
    "description", "website_url", "created_at", "updated_at",
)

SCHEDULED_TASK = (1, "check", 6, 1, "2026-11-01 05:00:00.000000", "2026-11-01 11:00:00.000000", 2,
                  "2026-10-01 00:00:00.000000", "2026-11-01 05:00:00.000000")


def _alembic_config(db_path):
    # No config file name, so env.py leaves the test run's logging configuration alone.
    cfg = Config()
    cfg.set_main_option("script_location", str(REPO_ROOT / "migrations"))
    cfg.set_main_option("sqlalchemy.url", f"sqlite:///{db_path}")
    return cfg


def _connect(db_path):
    connection = sqlite3.connect(db_path)
    connection.row_factory = sqlite3.Row
    return closing(connection)


def _rows(db_path, sql):
    with _connect(db_path) as connection:
        return [tuple(row) for row in connection.execute(sql)]


def _columns(db_path, table):
    with _connect(db_path) as connection:
        return [row["name"] for row in connection.execute(f"PRAGMA table_info({table})")]


@pytest.fixture
def legacy_db(tmp_dir):
    path = tmp_dir / "legacy.db"
    with closing(sqlite3.connect(path)) as connection, connection:
        connection.executescript(LEGACY_DDL)
        connection.executemany("INSERT INTO users VALUES (?, ?, ?, ?, ?, ?, ?, ?)", USERS)
        connection.execute("INSERT INTO app_settings VALUES (?, ?, ?, ?, ?, ?, ?, ?)", LEGACY_SETTINGS)
        connection.executemany("INSERT INTO manga VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)", MANGA)
        connection.execute("INSERT INTO scheduled_tasks VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)", SCHEDULED_TASK)
    return path


@pytest.fixture
def upgraded_db(legacy_db):
    command.upgrade(_alembic_config(legacy_db), "head")
    return legacy_db


def test_head_revision_equals_expected_schema_revision(db_path):
    script = ScriptDirectory.from_config(_alembic_config(db_path))
    assert script.get_heads() == [EXPECTED_SCHEMA_REVISION]


def test_upgrade_records_expected_schema_revision(upgraded_db):
    engine = create_engine(f"sqlite:///{upgraded_db}", poolclass=NullPool)
    try:
        with engine.connect() as connection:
            assert MigrationContext.configure(connection).get_current_revision() == EXPECTED_SCHEMA_REVISION
    finally:
        engine.dispose()


def test_upgrade_keeps_every_user_unchanged(upgraded_db):
    assert _rows(upgraded_db, f"SELECT {USER_COLUMNS} FROM users ORDER BY id") == USERS


def test_upgrade_keeps_settings_values_in_their_new_columns(upgraded_db):
    with _connect(upgraded_db) as connection:
        rows = [dict(row) for row in connection.execute("SELECT * FROM app_settings")]
    assert rows == [{
        "id": 1,
        "default_format": "epub",
        "preferred_language": "en",
        "title_preference": "english",
        "library_root": "./user-files",
        "check_interval": 12,
        "auto_download": 0,
        "image_quality": "original",
        "revision": 0,
        "updated_at": "2026-11-01 04:04:10.891797",
        "log_level": "info",
        "log_max_size_mb": 4,
        "log_file_count": 5,
    }]


def test_upgrade_keeps_every_manga_row_and_its_legacy_fields(upgraded_db):
    names = ", ".join(MANGA_COLUMNS)
    assert _rows(upgraded_db, f"SELECT {names} FROM manga ORDER BY id") == MANGA


def test_upgrade_takes_mangadex_id_from_the_legacy_link(upgraded_db):
    assert _rows(upgraded_db, "SELECT id, mangadex_id, mangadex_url FROM manga ORDER BY id") == [
        (1, "7a5e0831-b020-48e5-a8da-261d0b0f6aed", MANGA[0][9]),
        (2, "0e8c24a4-3c2a-4f51-9b4c-7d1e2f3a4b5c", MANGA[1][9]),
    ]


def test_upgrade_drops_the_scheduled_task_interval_and_keeps_run_tracking(upgraded_db):
    assert "schedule_interval_hours" not in _columns(upgraded_db, "scheduled_tasks")
    kept = SCHEDULED_TASK[:2] + SCHEDULED_TASK[3:]
    assert _rows(
        upgraded_db,
        "SELECT id, task_type, enabled, last_run_at, next_run_at, failure_count, created_at, updated_at"
        " FROM scheduled_tasks",
    ) == [kept]


def test_upgraded_schema_matches_the_models(upgraded_db):
    engine = create_engine(f"sqlite:///{upgraded_db}", poolclass=NullPool)
    try:
        with engine.connect() as connection:
            context = MigrationContext.configure(connection, opts={"compare_type": True})
            assert compare_metadata(context, Base.metadata) == []
            assert connection.exec_driver_sql("PRAGMA foreign_key_check").fetchall() == []
    finally:
        engine.dispose()


def test_upgrade_of_a_copy_of_the_real_legacy_database_keeps_its_rows(tmp_dir):
    source = USER_FILES / "mangarr.db"
    if not source.exists():
        pytest.skip("no legacy database in user-files/ to copy")
    path = tmp_dir / "copy.db"
    # Only the copy is opened, so the original stays byte-for-byte unchanged.
    shutil.copyfile(source, path)
    # user_id is left out: the real file's manga may point at a deleted user, which the upgrade clears.
    manga_columns = ", ".join(column for column in MANGA_COLUMNS if column != "user_id")
    users_before = _rows(path, f"SELECT {USER_COLUMNS} FROM users ORDER BY id")
    manga_before = _rows(path, f"SELECT {manga_columns} FROM manga ORDER BY id")
    settings_before = _rows(path, "SELECT download_directory, check_frequency_hours, auto_download, updated_at"
                                  " FROM app_settings")

    command.upgrade(_alembic_config(path), "head")

    assert _rows(path, "SELECT version_num FROM alembic_version") == [(EXPECTED_SCHEMA_REVISION,)]
    assert _rows(path, f"SELECT {USER_COLUMNS} FROM users ORDER BY id") == users_before
    assert _rows(path, f"SELECT {manga_columns} FROM manga ORDER BY id") == manga_before
    assert _rows(path, "SELECT library_root, check_interval, auto_download, updated_at"
                       " FROM app_settings") == settings_before


# --- folder name and running-check columns ---------------------------------

PREVIOUS_REVISION = "0002_mangarr_model"

# The legacy downloader wrote files into a folder named after the title it had at the time.
LEGACY_VOLUMES = [
    (1, 2, 1, "Ame to Kimi to Vol. 1.epub", "2026-11-02 08:00:00.000000", None),
    (2, 2, 2, "Ame to Kimi to Vol. 2.epub", "2026-11-02 08:00:00.000000", None),
    (3, 1, 1, None, "2026-11-01 04:04:15.201741", None),
]


def test_upgrade_adds_folder_name_and_running_since_as_empty_columns(upgraded_db):
    assert "folder_name" in _columns(upgraded_db, "manga")
    assert "running_since" in _columns(upgraded_db, "scheduled_tasks")
    assert _rows(upgraded_db, "SELECT running_since FROM scheduled_tasks") == [(None,)]


def test_upgrade_stores_the_folder_that_holds_a_manga_s_files(legacy_db):
    with closing(sqlite3.connect(legacy_db)) as connection, connection:
        connection.executemany("INSERT INTO volumes VALUES (?, ?, ?, ?, ?, ?)", LEGACY_VOLUMES)
    command.upgrade(_alembic_config(legacy_db), "head")
    assert _rows(legacy_db, "SELECT id, folder_name FROM manga ORDER BY id") == [
        (1, None),
        (2, "Ame to Kimi to"),
    ]


def test_upgrade_from_the_previous_revision_keeps_manga_rows(legacy_db):
    cfg = _alembic_config(legacy_db)
    command.upgrade(cfg, PREVIOUS_REVISION)
    with closing(sqlite3.connect(legacy_db)) as connection, connection:
        connection.execute(
            "INSERT INTO volumes (manga_id, volume_label, sort_key, chapter_count, file_path, file_state)"
            " VALUES (1, '1', 1.0, 3, 'Renamed Folder/Renamed Folder Vol. 1.epub', 'downloaded')"
        )
    command.upgrade(cfg, "head")
    names = ", ".join(MANGA_COLUMNS)
    assert _rows(legacy_db, f"SELECT {names} FROM manga ORDER BY id") == MANGA
    assert _rows(legacy_db, "SELECT id, folder_name FROM manga ORDER BY id") == [
        (1, "Renamed Folder"),
        (2, None),
    ]


def test_downgrade_to_the_previous_revision_drops_the_new_columns(upgraded_db):
    command.downgrade(_alembic_config(upgraded_db), PREVIOUS_REVISION)
    assert "folder_name" not in _columns(upgraded_db, "manga")
    assert "running_since" not in _columns(upgraded_db, "scheduled_tasks")
    names = ", ".join(MANGA_COLUMNS)
    assert _rows(upgraded_db, f"SELECT {names} FROM manga ORDER BY id") == MANGA
# --- optional user email ----------------------------------------------------------
EMAIL_PREVIOUS_REVISION = "0003_folder_and_check_state"
def _insert_users_without_email(db_path, *rows):
    with closing(sqlite3.connect(db_path)) as connection, connection:
        connection.executemany(
            "INSERT INTO users (id, username, email, password_hash, is_active, is_superuser)"
            " VALUES (?, ?, ?, 'x', 1, 0)",
            rows,
        )
def test_upgrade_allows_several_users_without_an_email(upgraded_db):
    _insert_users_without_email(upgraded_db, (3, "first", None), (4, "second", None))
    assert _rows(upgraded_db, "SELECT id, email FROM users WHERE id > 2 ORDER BY id") == [(3, None), (4, None)]
def test_upgrade_keeps_email_addresses_unique(upgraded_db):
    with pytest.raises(sqlite3.IntegrityError):
        _insert_users_without_email(upgraded_db, (3, "copycat", "admin@example.com"))
def test_upgrade_turns_a_blank_email_into_no_email(legacy_db):
    cfg = _alembic_config(legacy_db)
    command.upgrade(cfg, EMAIL_PREVIOUS_REVISION)
    _insert_users_without_email(legacy_db, (3, "setup-admin", ""))
    command.upgrade(cfg, "head")
    assert _rows(legacy_db, "SELECT id, email FROM users ORDER BY id") == [
        (1, "admin@example.com"),
        (2, "reader@example.com"),
        (3, None),
    ]
def test_upgrade_keeps_sessions_and_history_of_users(legacy_db):
    cfg = _alembic_config(legacy_db)
    command.upgrade(cfg, EMAIL_PREVIOUS_REVISION)
    with closing(sqlite3.connect(legacy_db)) as connection, connection:
        connection.execute(
            "INSERT INTO user_sessions (user_id, token_hash, is_valid, expires_at)"
            " VALUES (1, 'hash', 1, '2027-01-01 00:00:00.000000')"
        )
        connection.execute("INSERT INTO user_manga_searches (user_id, search_query) VALUES (1, 'q')")
    command.upgrade(cfg, "head")
    assert _rows(legacy_db, "SELECT user_id, token_hash FROM user_sessions") == [(1, "hash")]
    assert _rows(legacy_db, "SELECT user_id, search_query FROM user_manga_searches") == [(1, "q")]
def test_downgrade_restores_a_required_unique_email(upgraded_db):
    _insert_users_without_email(upgraded_db, (3, "first", None), (4, "second", None))
    command.downgrade(_alembic_config(upgraded_db), EMAIL_PREVIOUS_REVISION)
    assert _rows(upgraded_db, "SELECT id, email FROM users ORDER BY id") == [
        (1, "admin@example.com"),
        (2, "reader@example.com"),
        (3, "user-3@mangarr.invalid"),
        (4, "user-4@mangarr.invalid"),
    ]
    with pytest.raises(sqlite3.IntegrityError):
        _insert_users_without_email(upgraded_db, (5, "third", None))
    with pytest.raises(sqlite3.IntegrityError):
        _insert_users_without_email(upgraded_db, (5, "third", "admin@example.com"))


# --- publisher link for external chapters -----------------------------------------

EXTERNAL_PREVIOUS_REVISION = "0004_optional_user_email"


def test_upgrade_adds_an_empty_external_chapters_url(upgraded_db):
    assert "external_chapters_url" in _columns(upgraded_db, "manga")
    assert _rows(upgraded_db, "SELECT id, external_chapters_url FROM manga ORDER BY id") == [(1, None), (2, None)]


def test_downgrade_to_the_previous_revision_drops_the_external_chapters_url(upgraded_db):
    with closing(sqlite3.connect(upgraded_db)) as connection, connection:
        connection.execute("UPDATE manga SET external_chapters_url = 'https://publisher.example/1' WHERE id = 1")

    command.downgrade(_alembic_config(upgraded_db), EXTERNAL_PREVIOUS_REVISION)

    assert "external_chapters_url" not in _columns(upgraded_db, "manga")
    names = ", ".join(MANGA_COLUMNS)
    assert _rows(upgraded_db, f"SELECT {names} FROM manga ORDER BY id") == MANGA


# --- chapter page counts and download progress ------------------------------------

PROGRESS_PREVIOUS_REVISION = "0005_external_chapters"


def _insert_chapter_and_job(db_path):
    with closing(sqlite3.connect(db_path)) as connection, connection:
        connection.execute(
            "INSERT INTO chapters (id, manga_id, mangadex_chapter_id, chapter_number, volume_label)"
            " VALUES (1, 1, '391c1555-36ee-423f-a65d-cb5f8abd5286', '1', '1')"
        )
        connection.execute(
            "INSERT INTO download_jobs (id, manga_id, scope, state, cancel_requested, created_at)"
            " VALUES (1, 1, 'one', 'queued', 0, '2026-12-01 00:00:00.000000')"
        )


def test_upgrade_adds_empty_page_and_progress_columns(upgraded_db):
    assert "pages" in _columns(upgraded_db, "chapters")
    assert "progress" in _columns(upgraded_db, "download_jobs")
    _insert_chapter_and_job(upgraded_db)
    assert _rows(upgraded_db, "SELECT id, pages FROM chapters") == [(1, None)]
    assert _rows(upgraded_db, "SELECT id, progress FROM download_jobs") == [(1, None)]


def test_downgrade_to_the_previous_revision_drops_the_page_and_progress_columns(upgraded_db):
    _insert_chapter_and_job(upgraded_db)
    with closing(sqlite3.connect(upgraded_db)) as connection, connection:
        connection.execute("UPDATE chapters SET pages = 14")
        connection.execute("""UPDATE download_jobs SET progress = '{"phase": "downloading", "done": 3}'""")

    command.downgrade(_alembic_config(upgraded_db), PROGRESS_PREVIOUS_REVISION)

    assert "pages" not in _columns(upgraded_db, "chapters")
    assert "progress" not in _columns(upgraded_db, "download_jobs")
    assert _rows(upgraded_db, "SELECT id, chapter_number FROM chapters") == [(1, "1")]
    assert _rows(upgraded_db, "SELECT id, state FROM download_jobs") == [(1, "queued")]


# --- preferred format for saving to the device ------------------------------------

FORMAT_PREVIOUS_REVISION = "0006_download_progress"


def test_upgrade_adds_an_empty_preferred_format_for_every_user(upgraded_db):
    assert "preferred_format" in _columns(upgraded_db, "users")
    assert _rows(upgraded_db, "SELECT id, preferred_format FROM users ORDER BY id") == [(1, None), (2, None)]


def test_downgrade_to_the_previous_revision_drops_the_preferred_format_and_keeps_the_users(upgraded_db):
    with closing(sqlite3.connect(upgraded_db)) as connection, connection:
        connection.execute("UPDATE users SET preferred_format = 'mobi' WHERE id = 1")
        connection.execute(
            "INSERT INTO user_sessions (user_id, token_hash, is_valid, expires_at)"
            " VALUES (1, 'hash', 1, '2027-01-01 00:00:00.000000')"
        )

    command.downgrade(_alembic_config(upgraded_db), FORMAT_PREVIOUS_REVISION)

    assert "preferred_format" not in _columns(upgraded_db, "users")
    assert _rows(upgraded_db, f"SELECT {USER_COLUMNS} FROM users ORDER BY id") == USERS
    assert _rows(upgraded_db, "SELECT user_id, token_hash FROM user_sessions") == [(1, "hash")]


# --- log level, log file size and number of log files -----------------------------

LOG_SETTINGS_PREVIOUS_REVISION = "0007_user_preferred_format"

# Every app_settings column the previous revision has, so the row compares unchanged.
SETTINGS_COLUMNS = (
    "id, default_format, preferred_language, title_preference, library_root, check_interval,"
    " auto_download, image_quality, revision, updated_at"
)


def test_upgrade_gives_the_settings_row_the_default_log_settings(upgraded_db):
    assert _rows(upgraded_db, "SELECT log_level, log_max_size_mb, log_file_count FROM app_settings") == [
        ("info", 4, 5)
    ]


def test_downgrade_to_the_previous_revision_drops_the_log_settings_and_keeps_the_settings(upgraded_db):
    with closing(sqlite3.connect(upgraded_db)) as connection, connection:
        connection.execute("UPDATE app_settings SET log_level = 'verbose', log_file_count = 9 WHERE id = 1")
    settings_before = _rows(upgraded_db, f"SELECT {SETTINGS_COLUMNS} FROM app_settings")

    command.downgrade(_alembic_config(upgraded_db), LOG_SETTINGS_PREVIOUS_REVISION)

    columns = _columns(upgraded_db, "app_settings")
    assert {"log_level", "log_max_size_mb", "log_file_count"}.isdisjoint(columns)
    assert _rows(upgraded_db, f"SELECT {SETTINGS_COLUMNS} FROM app_settings") == settings_before


# --- run history of scheduled tasks -----------------------------------------------

TASK_RUNS_PREVIOUS_REVISION = "0008_log_settings"


def _tables(db_path):
    return {row[0] for row in _rows(db_path, "SELECT name FROM sqlite_master WHERE type = 'table'")}


def test_upgrade_adds_an_empty_task_runs_table(upgraded_db):
    assert "task_runs" in _tables(upgraded_db)
    assert _columns(upgraded_db, "task_runs") == [
        "id", "task_key", "trigger", "started_at", "finished_at", "duration_seconds", "outcome", "message",
    ]
    assert _rows(upgraded_db, "SELECT COUNT(*) FROM task_runs") == [(0,)]


def test_downgrade_to_the_previous_revision_drops_the_task_runs_table(upgraded_db):
    with closing(sqlite3.connect(upgraded_db)) as connection, connection:
        connection.execute(
            "INSERT INTO task_runs (task_key, trigger, started_at, outcome)"
            " VALUES ('update_check', 'manual', '2027-01-12 10:00:00.000000', 'succeeded')"
        )

    command.downgrade(_alembic_config(upgraded_db), TASK_RUNS_PREVIOUS_REVISION)

    assert "task_runs" not in _tables(upgraded_db)
    indexes = _rows(upgraded_db, "SELECT name FROM sqlite_master WHERE type = 'index'")
    assert ("ix_task_runs_task_started_at",) not in indexes
    assert _rows(upgraded_db, "SELECT log_level, log_max_size_mb, log_file_count FROM app_settings") == [
        ("info", 4, 5)
    ]
