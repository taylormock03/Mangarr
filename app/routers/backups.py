"""Database backups and restore (Administrators only)."""
from __future__ import annotations

import logging
from datetime import datetime, timezone
from pathlib import Path as FilePath
from typing import BinaryIO, Optional

from fastapi import APIRouter, Depends, Path, Request
from fastapi.responses import FileResponse, RedirectResponse, Response
from starlette.concurrency import run_in_threadpool
from starlette.datastructures import UploadFile

from app import constants, error_response, render
from app.dependencies import is_htmx, require_admin
from app.session_gate import SIGN_IN_PATH
from config.paths import database_path
from services import db_backup
from services.errors import NotFoundError

logger = logging.getLogger(__name__)

# Router-level, so no backup route can be added without the Administrator check.
router = APIRouter(dependencies=[Depends(require_admin)])

BACKUP_FILE = constants.BACKUPS + "/files/{name}"
BACKUP_RESTORE = constants.BACKUPS + "/restore"
URLS = {"backups": constants.BACKUPS, "file": BACKUP_FILE, "restore": BACKUP_RESTORE}

PAGE_TEMPLATE = "backups/index.html"
LIST_TEMPLATE = "backups/_list.html"
RESULT_TEMPLATE = "backups/_restore_result.html"

UPLOAD_FIELD = "backup"
SQLITE_MEDIA_TYPE = "application/vnd.sqlite3"
RESTORE_RESULT_TARGET = "#restore-result"
# Room for the multipart boundaries and the CSRF field on top of the file itself.
_FORM_OVERHEAD_BYTES = 64 * 1024

BACKUP_CREATED_MESSAGE = "Backup {name} created."
RESTORED_MESSAGE = "The database was restored from {name}. Everyone, including you, must sign in again."
NO_FILE_MESSAGE = "Choose a backup file to restore."
BACKUP_NOT_FOUND_MESSAGE = "That backup does not exist."

_ERROR_STATUS = (
    (db_backup.BackupInvalidError, 422),
    (db_backup.RestoreBusyError, 409),
    (db_backup.WorkerStillRunningError, 503),
    (db_backup.RestoreFailedError, 500),
)

_RESTORE_BODY = {
    "requestBody": {
        "required": True,
        "content": {
            "multipart/form-data": {
                "schema": {
                    "type": "object",
                    "required": [UPLOAD_FIELD],
                    "properties": {
                        UPLOAD_FIELD: {
                            "type": "string",
                            "format": "binary",
                            "description": (
                                "A Mangarr database backup, such as one saved to the device from this page, that "
                                "replaces the current database. Up to 1 GB."
                            ),
                        },
                        constants.CSRF_FORM_FIELD: {
                            "type": "string",
                            "description": (
                                "The Session's CSRF_Token, needed when the form is sent without the "
                                "X-CSRF-Token header."
                            ),
                        },
                    },
                }
            }
        },
    }
}


def _data_dir(request: Request) -> FilePath:
    return FilePath(request.app.state.config.data_dir)


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _context(request: Request, **extra) -> dict:
    return {"backups": db_backup.list_backups(_data_dir(request)), "urls": URLS, **extra}


@router.get(
    constants.BACKUPS,
    summary="Database backups",
    description=(
        "The backups page, where an Administrator keeps copies of the Mangarr database and gets one back after "
        "a mistake or a move to another server. It lists the manual backups, the uploaded files and the copies "
        "Mangarr took before a migration or a restore."
    ),
)
def backups_page(request: Request) -> Response:
    return render(request, PAGE_TEMPLATE, _context(request))


@router.post(
    constants.BACKUPS,
    summary="Back up the database now",
    description=(
        "Used by the Back up now button, so an Administrator can keep a copy of the database as it is now, "
        "for example before a risky change, and save it to their device."
    ),
)
def create_backup(request: Request) -> Response:
    backup = db_backup.create_backup(_data_dir(request), _now())
    if not is_htmx(request):
        return RedirectResponse(constants.BACKUPS, status_code=303)
    notice = BACKUP_CREATED_MESSAGE.format(name=backup.name)
    return render(request, LIST_TEMPLATE, _context(request, notice=notice, notice_level="success"))


@router.get(
    BACKUP_FILE,
    summary="Save a backup to the device",
    description=(
        "Used by the Save to device link of a backup, so an Administrator can keep a copy of the database "
        "outside the server and upload it again later to restore it."
    ),
)
def backup_file(
    request: Request,
    name: str = Path(description="File name of the backup, as shown in the list on the backups page."),
) -> Response:
    try:
        path = db_backup.backup_path(_data_dir(request), name)
    except NotFoundError:
        return error_response(request, 404, BACKUP_NOT_FOUND_MESSAGE, title="Backup not found")
    return FileResponse(path, media_type=SQLITE_MEDIA_TYPE, filename=path.name)


def _restore_upload(data_dir: FilePath, file: BinaryIO, now: datetime) -> db_backup.RestoreResult:
    part = db_backup.save_upload(data_dir, db_backup.file_chunks(file))
    try:
        db_backup.validate_backup(part, database_path(data_dir))
    except BaseException:
        part.unlink(missing_ok=True)
        raise
    kept = db_backup.keep_upload(data_dir, part, now)
    try:
        return db_backup.restore(data_dir, kept, now=now)
    except (db_backup.RestoreBusyError, db_backup.WorkerStillRunningError):
        # Nothing was restored, so the upload would only clutter the list.
        kept.unlink(missing_ok=True)
        raise


def _status_of(exc: db_backup.BackupError) -> int:
    for error_type, status_code in _ERROR_STATUS:
        if isinstance(exc, error_type):
            return status_code
    return 500


def _restore_response(
    request: Request, message: str, status_code: int, sign_in_url: Optional[str] = None
) -> Response:
    level = "success" if status_code < 400 else "error"
    if not is_htmx(request):
        context = _context(request, restore_message=message, restore_level=level, sign_in_url=sign_in_url)
        return render(request, PAGE_TEMPLATE, context, status_code=status_code)
    headers = None
    if status_code >= 400:
        # Error responses are swapped into #notifications by default; the message belongs under the form.
        headers = {"HX-Retarget": RESTORE_RESULT_TARGET, "HX-Reswap": "innerHTML"}
    context = _context(request, message=message, level=level, sign_in_url=sign_in_url)
    return render(request, RESULT_TEMPLATE, context, status_code=status_code, headers=headers)


@router.post(
    BACKUP_RESTORE,
    summary="Restore the database from an uploaded backup",
    description=(
        "Used by the restore form on the backups page, so an Administrator can put an earlier database back "
        "without restarting Mangarr, for example after a mistake or when moving to another server. Mangarr "
        "keeps a backup of the current database first. Everyone, including the Administrator, signs in again "
        "afterwards, with the accounts the restored database holds."
    ),
    openapi_extra=_RESTORE_BODY,
)
async def restore_backup(request: Request) -> Response:
    length = request.headers.get("content-length", "")
    if length.isdigit() and int(length) > db_backup.MAX_UPLOAD_BYTES + _FORM_OVERHEAD_BYTES:
        return _restore_response(request, db_backup.TOO_LARGE_MESSAGE, 413)
    form = await request.form(max_files=1, max_fields=5)
    try:
        upload = form.get(UPLOAD_FIELD)
        if not isinstance(upload, UploadFile) or not upload.filename:
            return _restore_response(request, NO_FILE_MESSAGE, 422)
        # In the threadpool, so other pages keep loading while the database is copied and migrated.
        try:
            result = await run_in_threadpool(_restore_upload, _data_dir(request), upload.file, _now())
        except db_backup.BackupError as exc:
            return _restore_response(request, exc.message, _status_of(exc))
    finally:
        await form.close()
    return _restore_response(request, RESTORED_MESSAGE.format(name=result.restored), 200, sign_in_url=SIGN_IN_PATH)
