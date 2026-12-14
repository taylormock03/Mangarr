"""Builder for ``SettingsSnapshot`` with the App_Settings defaults."""
from __future__ import annotations

from typing import Any

from services.interfaces import SettingsSnapshot

_DEFAULTS: dict[str, Any] = {
    "default_format": "epub",
    "preferred_language": "en",
    "title_preference": "english",
    # Same as an unset Library_Root in the database; tests that touch files pass a tmp_dir path.
    "library_root": "",
    "check_interval": 6,
    "auto_download": True,
    "image_quality": "original",
    "revision": 0,
    "log_level": "info",
    "log_max_size_mb": 4,
    "log_file_count": 5,
}


def make_settings(**overrides: Any) -> SettingsSnapshot:
    unknown = set(overrides) - set(_DEFAULTS)
    if unknown:
        raise TypeError(f"unknown settings field(s): {', '.join(sorted(unknown))}")
    return SettingsSnapshot(**{**_DEFAULTS, **overrides})
