"""Data_Directory layout and path containment helpers."""

from __future__ import annotations

import tempfile
from pathlib import Path
from typing import Union

PathLike = Union[str, Path]

DATABASE_FILE = "mangarr.db"
BACKUP_DIR = "backups"
COVER_CACHE_DIR = "covers"
DEVICE_COPY_DIR = "device-copies"
WORKER_LOCK_FILE = "worker.lock"
SECRET_KEY_FILE = "secret.key"
TEMP_DIR = "tmp"

LOG_DIR = "logs"

IMPORT_DIR = "import"
IMPORT_UPLOAD_DIR = "import-uploads"

RESTORE_PAUSE_FILE = "restore.pause"
RESTORE_LOCK_FILE = "restore.lock"


class DataDirectoryError(RuntimeError):
    """The Data_Directory cannot be created or written."""

    def __init__(self, path: Path, reason: str):
        self.path = path
        super().__init__(f"Data directory {path} is not usable: {reason}")


class UnsafePathError(ValueError):
    """A joined path resolves outside its root."""


def ensure_data_dir(data_dir: PathLike) -> Path:
    path = Path(data_dir).expanduser().resolve()
    if path.exists() and not path.is_dir():
        raise DataDirectoryError(path, "not a directory")
    try:
        path.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise DataDirectoryError(path, exc.strerror or str(exc)) from exc
    # os.access is unreliable for root and some mounts, so prove writability with a real file.
    try:
        with tempfile.TemporaryFile(dir=path):
            pass
    except OSError as exc:
        raise DataDirectoryError(path, exc.strerror or str(exc)) from exc
    return path


def safe_join(root: PathLike, *parts: PathLike) -> Path:
    base = Path(root).resolve()
    # resolve() follows symlinks too, so a link pointing out of the root is caught as well as "..".
    candidate = base.joinpath(*parts).resolve()
    if not candidate.is_relative_to(base):
        raise UnsafePathError(f"path {candidate} lies outside {base}")
    return candidate


def _data_path(data_dir: PathLike, name: str) -> Path:
    return Path(data_dir).expanduser().resolve() / name


def database_path(data_dir: PathLike) -> Path:
    return _data_path(data_dir, DATABASE_FILE)


def backup_dir(data_dir: PathLike) -> Path:
    return _data_path(data_dir, BACKUP_DIR)


def cover_cache_dir(data_dir: PathLike) -> Path:
    return _data_path(data_dir, COVER_CACHE_DIR)


def device_copy_dir(data_dir: PathLike) -> Path:
    return _data_path(data_dir, DEVICE_COPY_DIR)


def worker_lock_path(data_dir: PathLike) -> Path:
    return _data_path(data_dir, WORKER_LOCK_FILE)


def secret_key_path(data_dir: PathLike) -> Path:
    return _data_path(data_dir, SECRET_KEY_FILE)


def temp_dir(data_dir: PathLike) -> Path:
    return _data_path(data_dir, TEMP_DIR)


def log_dir(data_dir: PathLike) -> Path:
    return _data_path(data_dir, LOG_DIR)


def import_dir(data_dir: PathLike) -> Path:
    return _data_path(data_dir, IMPORT_DIR)


def import_upload_dir(data_dir: PathLike) -> Path:
    return _data_path(data_dir, IMPORT_UPLOAD_DIR)


def restore_pause_path(data_dir: PathLike) -> Path:
    return _data_path(data_dir, RESTORE_PAUSE_FILE)


def restore_lock_path(data_dir: PathLike) -> Path:
    return _data_path(data_dir, RESTORE_LOCK_FILE)
