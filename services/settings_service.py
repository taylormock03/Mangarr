"""Settings_Service: read, validate and store the single App_Settings row."""
from __future__ import annotations

import json
import re
import tempfile
from pathlib import Path
from typing import Any, Mapping, Optional

from sqlalchemy import func, or_, update
from sqlalchemy.orm import Session, sessionmaker

from config.log_settings import (
    LOG_FILE_COUNT_MAX,
    LOG_FILE_COUNT_MIN,
    LOG_LEVELS,
    LOG_MAX_SIZE_MB_MAX,
    LOG_MAX_SIZE_MB_MIN,
)
from config.paths import PathLike
from config.settings import load_settings
from models.models import AppSettings
from services.database_utils import get_or_create_app_settings, read_settings_snapshot, run_write
from services.interfaces import SettingsSnapshot

DEFAULT_FORMATS = ("epub", "cbz", "pdf", "mobi", "azw3")
TITLE_PREFERENCES = ("original", "english", "romanized")
IMAGE_QUALITIES = ("original", "data-saver")
CHECK_INTERVAL_MIN, CHECK_INTERVAL_MAX = 1, 168
DEFAULT_LIBRARY_DIR = "library"
FIELDS = (
    "default_format",
    "preferred_language",
    "title_preference",
    "library_root",
    "check_interval",
    "auto_download",
    "image_quality",
)
# Optional in a submission: a form that leaves them out keeps the stored log settings.
LOG_FIELDS = ("log_level", "log_max_size_mb", "log_file_count")

_LANGUAGES_FILE = Path(__file__).resolve().parent.parent / "config" / "mangadex_languages.json"
# Language code -> display name, in the order the file lists them.
LANGUAGES: dict[str, str] = json.loads(_LANGUAGES_FILE.read_text(encoding="utf-8"))

_WHOLE_NUMBER_RE = re.compile(r"[0-9]+")
_TRUE_VALUES = {"1", "true", "yes", "on"}
_FALSE_VALUES = {"0", "false", "no", "off", ""}


class SettingsValidationError(ValueError):
    """One or more submitted settings broke their rule; `errors` maps each field to its reason."""

    def __init__(self, errors: dict[str, str]) -> None:
        super().__init__("; ".join(f"{name}: {reason}" for name, reason in errors.items()))
        self.errors = errors


def default_library_root(data_dir: Optional[PathLike] = None) -> Path:
    base = Path(data_dir) if data_dir is not None else load_settings().data_dir
    return base.expanduser().resolve() / DEFAULT_LIBRARY_DIR


def resolve_library_root(value: PathLike) -> Path:
    # A relative root, such as the legacy "./user-files", resolves against the current working
    # directory: that is where the legacy files live and how a relative Data_Directory resolves.
    return Path(value).expanduser().resolve()


def _choice(raw: Any, allowed: tuple[str, ...] | dict[str, str], label: str) -> str:
    value = raw.strip().lower() if isinstance(raw, str) else ""
    if value not in allowed:
        raise ValueError(f"Choose a valid {label}.")
    return value


def _check_interval(raw: Any) -> int:
    if isinstance(raw, int) and not isinstance(raw, bool):
        value: Optional[int] = raw
    elif isinstance(raw, str) and _WHOLE_NUMBER_RE.fullmatch(raw.strip()):
        value = int(raw.strip())
    else:
        value = None
    if value is None or not CHECK_INTERVAL_MIN <= value <= CHECK_INTERVAL_MAX:
        raise ValueError(
            f"Check interval must be a whole number of hours from {CHECK_INTERVAL_MIN} "
            f"to {CHECK_INTERVAL_MAX}."
        )
    return value


def _whole_number(raw: Any) -> Optional[int]:
    if isinstance(raw, int) and not isinstance(raw, bool):
        return raw
    if isinstance(raw, str) and _WHOLE_NUMBER_RE.fullmatch(raw.strip()):
        return int(raw.strip())
    return None


def _log_max_size_mb(raw: Any) -> int:
    value = _whole_number(raw)
    if value is None or not LOG_MAX_SIZE_MB_MIN <= value <= LOG_MAX_SIZE_MB_MAX:
        raise ValueError(
            f"Log file size must be a whole number of MB from {LOG_MAX_SIZE_MB_MIN} to {LOG_MAX_SIZE_MB_MAX}."
        )
    return value


def _log_file_count(raw: Any) -> int:
    value = _whole_number(raw)
    if value is None or not LOG_FILE_COUNT_MIN <= value <= LOG_FILE_COUNT_MAX:
        raise ValueError(
            f"Number of log files must be a whole number from {LOG_FILE_COUNT_MIN} to {LOG_FILE_COUNT_MAX}."
        )
    return value


def _flag(raw: Any) -> bool:
    if isinstance(raw, bool):
        return raw
    # An unchecked HTML checkbox is left out of the form, so a missing value means off.
    if raw is None:
        return False
    if isinstance(raw, str):
        value = raw.strip().lower()
        if value in _TRUE_VALUES:
            return True
        if value in _FALSE_VALUES:
            return False
    raise ValueError("Automatic download must be on or off.")


def _library_root(raw: Any) -> str:
    value = raw.strip() if isinstance(raw, str) else ""
    if not value:
        raise ValueError("Enter the library folder path.")
    if any(ord(ch) < 32 for ch in value):
        raise ValueError("The library folder path contains control characters.")
    path = resolve_library_root(value)
    if not path.exists():
        raise ValueError(f"The folder {path} does not exist.")
    if not path.is_dir():
        raise ValueError(f"{path} is not a folder.")
    # os.access is unreliable for root and some mounts, so prove writability with a real file.
    try:
        with tempfile.TemporaryFile(dir=path):
            pass
    except OSError as exc:
        raise ValueError(f"Mangarr cannot write to {path}: {exc.strerror or exc}.") from None
    # Stored absolute so later reads do not depend on the directory a process starts in.
    return str(path)


def validate_settings(values: Mapping[str, Any]) -> dict[str, Any]:
    """Return every field cleaned, or raise SettingsValidationError naming each invalid field.

    Log fields that are absent are left out of the result, so saving it keeps their stored values.
    """
    validators = {
        "default_format": lambda raw: _choice(raw, DEFAULT_FORMATS, "default format"),
        "preferred_language": lambda raw: _choice(raw, LANGUAGES, "preferred language"),
        "title_preference": lambda raw: _choice(raw, TITLE_PREFERENCES, "title preference"),
        "library_root": _library_root,
        "check_interval": _check_interval,
        "auto_download": _flag,
        "image_quality": lambda raw: _choice(raw, IMAGE_QUALITIES, "image quality"),
        "log_level": lambda raw: _choice(raw, LOG_LEVELS, "log level"),
        "log_max_size_mb": _log_max_size_mb,
        "log_file_count": _log_file_count,
    }
    cleaned: dict[str, Any] = {}
    errors: dict[str, str] = {}
    for name in FIELDS:
        try:
            cleaned[name] = validators[name](values.get(name))
        except ValueError as exc:
            errors[name] = str(exc)
    for name in LOG_FIELDS:
        raw = values.get(name)
        if raw is None:
            continue
        try:
            cleaned[name] = validators[name](raw)
        except ValueError as exc:
            errors[name] = str(exc)
    if errors:
        raise SettingsValidationError(errors)
    return cleaned


def save_settings(
    values: Mapping[str, Any], session_factory: Optional[sessionmaker] = None
) -> SettingsSnapshot:
    """Validate and store every field and add 1 to the revision, all in one transaction."""
    # Validation runs before any write, so a rejected field leaves the row and revision untouched.
    cleaned = validate_settings(values)

    def write(session: Session) -> SettingsSnapshot:
        get_or_create_app_settings(session)
        # The increment happens in SQL so two concurrent saves cannot both write the same revision.
        session.execute(
            update(AppSettings)
            .where(AppSettings.id == 1)
            .values(**cleaned, revision=AppSettings.revision + 1)
            .execution_options(synchronize_session=False)
        )
        session.expire_all()
        return read_settings_snapshot(session)

    return run_write(write, session_factory)


def ensure_library_root(
    session_factory: Optional[sessionmaker] = None, data_dir: Optional[PathLike] = None
) -> SettingsSnapshot:
    """Store and create the default Library_Root when none is set, then return the settings."""
    default = default_library_root(data_dir)

    def write(session: Session) -> SettingsSnapshot:
        settings = get_or_create_app_settings(session)
        if not (settings.library_root or "").strip():
            default.mkdir(parents=True, exist_ok=True)
            # Conditional so concurrent starts store the default and bump the revision only once.
            session.execute(
                update(AppSettings)
                .where(
                    AppSettings.id == 1,
                    or_(AppSettings.library_root.is_(None), func.trim(AppSettings.library_root) == ""),
                )
                .values(library_root=str(default), revision=AppSettings.revision + 1)
                .execution_options(synchronize_session=False)
            )
            session.expire_all()
        return read_settings_snapshot(session)

    return run_write(write, session_factory)
