"""App_Settings pages (Administrators only)."""
from __future__ import annotations

from typing import Any, Mapping, Optional

from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import Response

from app import constants, render
from app.dependencies import get_settings, is_htmx, require_admin
from services.interfaces import SettingsSnapshot
from services.settings_service import (
    CHECK_INTERVAL_MAX,
    CHECK_INTERVAL_MIN,
    DEFAULT_FORMATS,
    FIELDS,
    IMAGE_QUALITIES,
    LANGUAGES,
    TITLE_PREFERENCES,
    SettingsValidationError,
    resolve_library_root,
    save_settings,
)

# Every route here is for Administrators; Standard_Users get 403 for both viewing and saving.
router = APIRouter(dependencies=[Depends(require_admin)])

PAGE_TEMPLATE = "settings/index.html"
FORM_TEMPLATE = "settings/_form.html"
FORM_ID = "settings-form"

SAVED_MESSAGE = "Settings saved."
INVALID_MESSAGE = "Settings were not saved. Fix the highlighted fields and try again."

FORMAT_LABELS = {value: value.upper() for value in DEFAULT_FORMATS}
TITLE_PREFERENCE_LABELS = {"original": "Original", "english": "English", "romanized": "Romanized"}
IMAGE_QUALITY_LABELS = {"original": "Original", "data-saver": "Data saver (smaller files)"}


def _snapshot_values(settings: SettingsSnapshot) -> dict[str, Any]:
    return {name: getattr(settings, name) for name in FIELDS}


def _render(
    request: Request,
    values: Mapping[str, Any],
    errors: Optional[Mapping[str, str]] = None,
    notices: tuple[tuple[str, str], ...] = (),
    root_change: Optional[tuple[str, str]] = None,
    status_code: int = 200,
) -> Response:
    context = {
        "values": values,
        "errors": errors or {},
        "notices": notices,
        "root_change": root_change,
        "form_id": FORM_ID,
        "formats": {value: FORMAT_LABELS.get(value, value) for value in DEFAULT_FORMATS},
        "languages": LANGUAGES,
        "title_preferences": {value: TITLE_PREFERENCE_LABELS.get(value, value) for value in TITLE_PREFERENCES},
        "image_qualities": {value: IMAGE_QUALITY_LABELS.get(value, value) for value in IMAGE_QUALITIES},
        "check_interval_min": CHECK_INTERVAL_MIN,
        "check_interval_max": CHECK_INTERVAL_MAX,
    }
    if not is_htmx(request):
        return render(request, PAGE_TEMPLATE, context, status_code=status_code)
    headers = None
    if status_code >= 400:
        # Error responses are swapped into #notifications by default; the form must replace itself instead.
        headers = {"HX-Retarget": f"#{FORM_ID}", "HX-Reswap": "outerHTML"}
    return render(request, FORM_TEMPLATE, {**context, "oob_notices": True}, status_code=status_code, headers=headers)


def _root_changed(old: str, new: str) -> bool:
    # A blank old root means none was ever set, so no files can be left behind.
    if not old.strip():
        return False
    return resolve_library_root(old) != resolve_library_root(new)


@router.get(
    constants.SETTINGS,
    summary="Show the application settings",
    description=(
        "The settings page where an Administrator reviews the global settings every user shares: the "
        "default ebook format, the MangaDex language, which title is shown and used for file names, the "
        "library folder, how often the Library is checked for new chapters, whether new volumes download "
        "automatically and the image quality requested from MangaDex."
    ),
)
def settings_page(request: Request, settings: SettingsSnapshot = Depends(get_settings)) -> Response:
    return _render(request, _snapshot_values(settings))


@router.post(
    constants.SETTINGS,
    summary="Save the application settings",
    description=(
        "Used by the settings form to change the global settings. Every field is saved together or not at "
        "all, so a mistake in one field never leaves the settings half changed. The background worker and "
        "every web worker pick the new values up without a restart. Changing the library folder does not "
        "move existing files, so the page warns the Administrator about the files left in the old folder."
    ),
)
def save_settings_form(
    request: Request,
    settings: SettingsSnapshot = Depends(get_settings),
    default_format: Optional[str] = Form(
        None, description="Ebook format new downloads are converted to, unless a manga overrides it."
    ),
    preferred_language: Optional[str] = Form(
        None, description="MangaDex language code used to choose chapters for downloads and update checks."
    ),
    title_preference: Optional[str] = Form(
        None, description="Which title the Library displays and uses for folder and file names."
    ),
    library_root: Optional[str] = Form(
        None, description="Folder that holds one folder per manga; it must exist and be writable by Mangarr."
    ),
    check_interval: Optional[str] = Form(
        None, description="Hours between automatic checks of the Library for new chapters and volumes."
    ),
    auto_download: Optional[str] = Form(
        None, description="Whether new volumes are queued for download as soon as they are found; absent means off."
    ),
    image_quality: Optional[str] = Form(
        None, description="Image quality requested from MangaDex; data saver gives smaller files."
    ),
) -> Response:
    submitted = {
        "default_format": default_format,
        "preferred_language": preferred_language,
        "title_preference": title_preference,
        "library_root": library_root,
        "check_interval": check_interval,
        "auto_download": auto_download,
        "image_quality": image_quality,
    }
    try:
        saved = save_settings(submitted)
    except SettingsValidationError as exc:
        # Redisplay what was typed, so the Administrator corrects the fields instead of retyping them.
        return _render(request, submitted, exc.errors, (("error", INVALID_MESSAGE),), status_code=422)
    root_change = None
    if _root_changed(settings.library_root, saved.library_root):
        root_change = (settings.library_root, saved.library_root)
    return _render(request, _snapshot_values(saved), notices=(("success", SAVED_MESSAGE),), root_change=root_change)
