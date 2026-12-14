"""Backups page: Administrator-only access, Back up now, Save to device and the live restore."""
import fcntl
import html
import os
import sqlite3
from contextlib import closing

import pytest
from alembic import command

from app import constants
from app.constants import CSRF_HEADER_NAME
from app.routers import backups as backups_router
from app.routers.backups import BACKUP_RESTORE, NO_FILE_MESSAGE, RESTORE_RESULT_TARGET
from app.security import CSRF_FAILED_MESSAGE
from config.paths import restore_lock_path
from services import db_backup
from services.migration_runner import alembic_config
from tests.fixtures.web import STANDARD

HTMX = {"HX-Request": "true"}
SQLITE_MEDIA_TYPE = "application/vnd.sqlite3"


@pytest.fixture
def admin(web_client):
    return web_client()


@pytest.fixture
def backup_folder(tmp_dir):
    return tmp_dir / "backups"


@pytest.fixture
def upload_bytes(tmp_dir):
    """A Mangarr database at the current schema holding one account, as bytes ready to upload."""
    folder = tmp_dir / "source"
    folder.mkdir()
    path = folder / "upload.db"
    command.upgrade(alembic_config(path), "head")
    with closing(sqlite3.connect(path)) as conn:
        conn.execute(
            "INSERT INTO users (username, password_hash, is_active, is_superuser) VALUES ('restored', 'x', 1, 1)"
        )
        conn.commit()
    return path.read_bytes()


def _usernames(db_path):
    with closing(sqlite3.connect(db_path)) as conn:
        return [row[0] for row in conn.execute("SELECT username FROM users ORDER BY id")]


def _names(folder):
    return sorted(entry.name for entry in folder.iterdir()) if folder.exists() else []


def _restore(client, content, *, name="upload.db", htmx=True, **kwargs):
    return client.post(
        BACKUP_RESTORE,
        files={"backup": (name, content, "application/octet-stream")},
        headers=HTMX if htmx else None,
        **kwargs,
    )


# Access


@pytest.mark.parametrize(
    "method, path",
    [
        ("get", constants.BACKUPS),
        ("post", constants.BACKUPS),
        ("get", "/backups/files/mangarr-backup-20260102T030405Z.db"),
        ("post", BACKUP_RESTORE),
    ],
)
def test_a_standard_user_is_refused_every_backup_route(web_client, backup_folder, method, path):
    reader = web_client(STANDARD)

    response = getattr(reader, method)(path)

    assert response.status_code == 403
    assert _names(backup_folder) == []


def test_the_page_shows_the_backup_and_restore_forms(admin):
    response = admin.get(constants.BACKUPS)

    assert response.status_code == 200
    assert "Back up now" in response.text
    assert "No backups yet." in response.text
    assert f'hx-post="{BACKUP_RESTORE}"' in response.text
    assert 'name="backup"' in response.text
    assert 'id="restore-result"' in response.text


def test_the_restore_route_documents_its_upload(web_app):
    body = web_app.openapi()["paths"][BACKUP_RESTORE]["post"]["requestBody"]
    schema = body["content"]["multipart/form-data"]["schema"]

    assert schema["required"] == ["backup"]
    assert schema["properties"]["backup"]["description"]


# Back up now and Save to device


def test_back_up_now_creates_a_file_and_lists_it(admin, backup_folder):
    response = admin.post(constants.BACKUPS, headers=HTMX)

    assert response.status_code == 200
    names = _names(backup_folder)
    assert len(names) == 1 and names[0].startswith(db_backup.MANUAL_PREFIX)
    assert 'id="backup-list"' in response.text
    assert names[0] in response.text
    assert "Manual backup" in response.text
    assert f"Backup {names[0]} created." in response.text
    assert "<html" not in response.text


def test_back_up_now_without_htmx_returns_to_the_page(admin, backup_folder):
    response = admin.post(constants.BACKUPS, follow_redirects=False)

    assert response.status_code == 303
    assert response.headers["location"] == constants.BACKUPS
    page = admin.get(constants.BACKUPS)
    assert _names(backup_folder)[0] in page.text


def test_save_to_device_returns_the_backup_file(admin, backup_folder):
    admin.post(constants.BACKUPS, headers=HTMX)
    name = _names(backup_folder)[0]

    response = admin.get(f"/backups/files/{name}")

    assert response.status_code == 200
    assert response.content == (backup_folder / name).read_bytes()
    assert response.headers["content-type"] == SQLITE_MEDIA_TYPE
    assert name in response.headers["content-disposition"]
    assert "attachment" in response.headers["content-disposition"]


@pytest.mark.parametrize(
    "path",
    [
        "/backups/files/mangarr.db",
        "/backups/files/..%2Fmangarr.db",
        "/backups/files/secret.key",
        "/backups/files/mangarr-backup-20260102T030405Z.db",
    ],
)
def test_save_to_device_refuses_other_and_unknown_names(admin, path):
    admin.post(constants.BACKUPS, headers=HTMX)

    response = admin.get(path)

    assert response.status_code == 404
    assert response.headers["content-type"] != SQLITE_MEDIA_TYPE


def test_back_up_now_requires_the_csrf_token(admin, backup_folder):
    del admin.headers[CSRF_HEADER_NAME]

    response = admin.post(constants.BACKUPS, headers=HTMX)

    assert response.status_code == 403
    assert CSRF_FAILED_MESSAGE in response.text
    assert _names(backup_folder) == []


# Restore


def test_a_valid_upload_is_restored_and_everyone_signs_in_again(admin, db_path, backup_folder, upload_bytes):
    response = _restore(admin, upload_bytes)

    assert response.status_code == 200
    names = _names(backup_folder)
    uploaded = [name for name in names if name.startswith(db_backup.UPLOADED_PREFIX)]
    assert len(uploaded) == 1
    assert any(name.startswith(db_backup.PRE_RESTORE_PREFIX) for name in names)
    assert html.escape(backups_router.RESTORED_MESSAGE.format(name=uploaded[0])) in response.text
    assert 'href="/sign-in"' in response.text
    assert "<html" not in response.text
    # The list rides along, so the uploaded file and the automatic backup show without a reload.
    assert 'hx-swap-oob="true"' in response.text and uploaded[0] in response.text
    assert _usernames(db_path) == ["restored"]

    after = admin.get(constants.BACKUPS, follow_redirects=False)
    assert after.status_code == 303
    assert after.headers["location"] == "/sign-in"


def test_a_restore_without_htmx_shows_the_result_on_the_page(admin, db_path, upload_bytes):
    response = _restore(admin, upload_bytes, htmx=False)

    assert response.status_code == 200
    assert "<html" in response.text
    assert "must sign in again" in response.text
    assert _usernames(db_path) == ["restored"]


@pytest.mark.parametrize(
    "content, message",
    [
        (b"not a database at all", db_backup.NOT_SQLITE_MESSAGE),
        (b"SQLite format 3\x00" + b"\x00" * 200, db_backup.DAMAGED_MESSAGE),
    ],
    ids=["not-sqlite", "damaged"],
)
def test_an_invalid_upload_is_refused_and_keeps_the_database(admin, db_path, backup_folder, content, message):
    before = _usernames(db_path)

    response = _restore(admin, content)

    assert response.status_code == 422
    assert html.escape(message) in response.text
    assert response.headers["HX-Retarget"] == RESTORE_RESULT_TARGET
    assert response.headers["HX-Reswap"] == "innerHTML"
    assert _usernames(db_path) == before
    assert _names(backup_folder) == []
    assert admin.get(constants.BACKUPS).status_code == 200


def test_an_invalid_upload_without_htmx_shows_the_message_on_the_page(admin, db_path):
    response = _restore(admin, b"not a database at all", htmx=False)

    assert response.status_code == 422
    assert "<html" in response.text
    assert html.escape(db_backup.NOT_SQLITE_MESSAGE) in response.text


def test_a_restore_without_a_file_asks_for_one(admin, db_path):
    before = _usernames(db_path)

    response = _restore(admin, b"", name="")

    assert response.status_code == 422
    assert NO_FILE_MESSAGE in response.text
    assert _usernames(db_path) == before


def test_an_oversized_upload_is_refused_before_it_is_read(admin, db_path, backup_folder, monkeypatch):
    monkeypatch.setattr(db_backup, "MAX_UPLOAD_BYTES", 10)
    before = _usernames(db_path)

    response = _restore(admin, b"x" * (200 * 1024))

    assert response.status_code == 413
    assert html.escape(db_backup.TOO_LARGE_MESSAGE) in response.text
    assert _usernames(db_path) == before
    assert _names(backup_folder) == []


def test_a_restore_is_refused_while_another_runs(admin, tmp_dir, db_path, backup_folder, upload_bytes):
    before = _usernames(db_path)
    fd = os.open(restore_lock_path(tmp_dir), os.O_RDWR | os.O_CREAT, 0o644)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        response = _restore(admin, upload_bytes)
    finally:
        os.close(fd)

    assert response.status_code == 409
    assert db_backup.RESTORE_BUSY_MESSAGE in response.text
    assert _usernames(db_path) == before
    # Nothing was restored, so the upload is not kept either.
    assert not any(name.startswith(db_backup.UPLOADED_PREFIX) for name in _names(backup_folder))


@pytest.mark.parametrize(
    "error, status_code, upload_kept",
    [
        (db_backup.WorkerStillRunningError("The background worker did not pause."), 503, False),
        (db_backup.RestoreFailedError(db_backup.MIGRATION_FAILED_MESSAGE), 500, True),
    ],
    ids=["worker-still-running", "restore-failed"],
)
def test_restore_failures_show_their_message(
    admin, backup_folder, upload_bytes, monkeypatch, error, status_code, upload_kept
):
    def fail(*args, **kwargs):
        raise error

    monkeypatch.setattr(db_backup, "restore", fail)

    response = _restore(admin, upload_bytes)

    assert response.status_code == status_code
    assert html.escape(str(error)) in response.text
    assert response.headers["HX-Retarget"] == RESTORE_RESULT_TARGET
    uploaded = [name for name in _names(backup_folder) if name.startswith(db_backup.UPLOADED_PREFIX)]
    assert bool(uploaded) is upload_kept


def test_a_restore_requires_the_csrf_token(admin, db_path, upload_bytes):
    del admin.headers[CSRF_HEADER_NAME]
    before = _usernames(db_path)

    response = _restore(admin, upload_bytes)

    assert response.status_code == 403
    assert _usernames(db_path) == before
