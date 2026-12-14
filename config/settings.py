"""Process configuration read from ``MANGARR_*`` environment variables."""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Mapping, Optional

DEFAULT_DATA_DIR = "./user-files"
DEFAULT_PORT = 8000
DEFAULT_WEB_WORKERS = 2
DEFAULT_WORKER_NICE = 10
DEFAULT_WORKER_IO_CLASS = "best-effort"
DEFAULT_IMPORT_MAX_UPLOAD_MB = 2048
IMPORT_MAX_UPLOAD_MB_MIN = 1
IMPORT_MAX_UPLOAD_MB_MAX = 102400

_TRUE_VALUES = {"1", "true", "yes", "on"}
_DEBUG_TRUE_VALUES = {"1", "true", "yes"}


@dataclass(frozen=True)
class Settings:
    data_dir: Path
    port: int
    web_workers: int
    worker_nice: int
    worker_io_class: str
    # Kept out of repr so the key never ends up in logs or tracebacks.
    secret_key: Optional[str] = field(default=None, repr=False)
    secure_cookies: bool = False
    # Serves the interactive API docs to Administrators; off in normal use.
    debug: bool = False
    # Caps one manual-import upload, so a browser cannot fill the Data_Directory's disk.
    import_max_upload_mb: int = DEFAULT_IMPORT_MAX_UPLOAD_MB


def _get(environ: Mapping[str, str], name: str) -> Optional[str]:
    # An empty value counts as unset so `VAR=` in a compose file falls back to the default.
    value = environ.get(name, "").strip()
    return value or None


def _get_int(environ: Mapping[str, str], name: str, default: int) -> int:
    raw = _get(environ, name)
    if raw is None:
        return default
    try:
        return int(raw)
    except ValueError:
        raise ValueError(f"{name} must be a whole number, got {raw!r}") from None


def _get_bounded_int(environ: Mapping[str, str], name: str, default: int, low: int, high: int) -> int:
    value = _get_int(environ, name, default)
    if not low <= value <= high:
        raise ValueError(f"{name} must be a whole number from {low} to {high}, got {value}")
    return value


def load_settings(environ: Optional[Mapping[str, str]] = None) -> Settings:
    env = os.environ if environ is None else environ
    secure = _get(env, "MANGARR_SECURE_COOKIES")
    debug = _get(env, "MANGARR_DEBUG")
    return Settings(
        data_dir=Path(_get(env, "MANGARR_DATA_DIR") or DEFAULT_DATA_DIR),
        port=_get_int(env, "MANGARR_PORT", DEFAULT_PORT),
        web_workers=_get_int(env, "MANGARR_WEB_WORKERS", DEFAULT_WEB_WORKERS),
        worker_nice=_get_int(env, "MANGARR_WORKER_NICE", DEFAULT_WORKER_NICE),
        worker_io_class=(_get(env, "MANGARR_WORKER_IO_CLASS") or DEFAULT_WORKER_IO_CLASS).lower(),
        secret_key=_get(env, "MANGARR_SECRET_KEY"),
        secure_cookies=secure is not None and secure.lower() in _TRUE_VALUES,
        debug=debug is not None and debug.lower() in _DEBUG_TRUE_VALUES,
        import_max_upload_mb=_get_bounded_int(
            env,
            "MANGARR_IMPORT_MAX_UPLOAD_MB",
            DEFAULT_IMPORT_MAX_UPLOAD_MB,
            IMPORT_MAX_UPLOAD_MB_MIN,
            IMPORT_MAX_UPLOAD_MB_MAX,
        ),
    )
