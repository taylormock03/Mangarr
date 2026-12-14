"""Deleting manga and volume files, the Custom_Title form and the Format_Override form."""
from __future__ import annotations

import logging
from dataclasses import dataclass
from pathlib import PurePosixPath
from typing import Any, Optional

from fastapi import APIRouter, Depends, Form, Path, Request
from fastapi.responses import RedirectResponse, Response
from sqlalchemy import select

from app import constants, error_response, render
from app.dependencies import current_user, get_settings, is_htmx
from app.validators import CUSTOM_TITLE_MAX, ValidationError, validate_custom_title
from config.paths import UnsafePathError
from models.models import Manga, User, Volume
from services import library_manage
from services.database_utils import session_scope
from services.errors import ConflictError, NotFoundError
from services.interfaces import SettingsSnapshot
from services.library_common import UNKNOWN_VOLUME_LABEL, display_title

logger = logging.getLogger(__name__)

router = APIRouter()

PAGE_TEMPLATE = "library_manage/page.html"
DELETE_MANGA_TEMPLATE = "library_manage/_delete_manga_dialog.html"
DELETE_VOLUME_TEMPLATE = "library_manage/_delete_volume_dialog.html"
DELETED_TEMPLATE = "library_manage/_deleted.html"
CUSTOM_TITLE_TEMPLATE = "library_manage/_custom_title_form.html"
FORMAT_OVERRIDE_TEMPLATE = "library_manage/_format_override_form.html"

LIBRARY_URL = "/"
# Sent with every HTMX change so the page showing the manga can refresh its own parts.
MANGA_CHANGED_EVENT = "manga-changed"

YES = "yes"
ACTION_SAVE = "save"
ACTION_CLEAR = "clear"
FORMAT_LABELS = {"epub": "EPUB", "cbz": "CBZ", "pdf": "PDF", "mobi": "MOBI", "azw3": "AZW3"}
FORMAT_CHOICES = tuple(value for value in FORMAT_LABELS if value in library_manage.FORMAT_OVERRIDE_VALUES)

MANGA_NOT_FOUND_MESSAGE = "That manga is not in the Library."
VOLUME_NOT_FOUND_MESSAGE = "That volume is not in the Library."
DELETE_REFUSED_MESSAGE = (
    "Mangarr refused to delete files outside the Library folder. Nothing was deleted; see the log for the path."
)
LIBRARY_ROOT_MISSING_MESSAGE = "The Library folder is not set. Set it in the settings first."
DELETE_FAILED_MESSAGE = "Mangarr could not delete the files. Nothing was removed from the Library; please try again."


@dataclass(frozen=True)
class MangaView:
    id: int
    title: str
    custom_title: Optional[str]
    format_override: Optional[str]


@dataclass(frozen=True)
class VolumeView:
    id: int
    manga_id: int
    manga_title: str
    name: str
    file_name: Optional[str]
    # Names the other volumes an imported file also holds, since deleting it takes it from them too.
    shared_message: Optional[str] = None


def _volume_name(label: str) -> str:
    return "Unknown volume" if label == UNKNOWN_VOLUME_LABEL else f"Volume {label}"


def _shared_message(labels: list[str]) -> Optional[str]:
    if not labels:
        return None
    names = ["the Unknown volume" if label == UNKNOWN_VOLUME_LABEL else label for label in labels]
    if len(names) == 1:
        subject = names[0] if labels[0] == UNKNOWN_VOLUME_LABEL else f"volume {names[0]}"
        return f"This file also holds {subject}, which loses it too."
    listed = ", ".join(names[:-1]) + " and " + names[-1]
    return f"This file also holds volumes {listed}; they lose it too."


def _load_manga(manga_id: int, settings: SettingsSnapshot) -> MangaView:
    # A short session per read, so a page rendered after a service write sees that write.
    with session_scope() as session:
        manga = session.get(Manga, manga_id)
        if manga is None:
            raise NotFoundError(MANGA_NOT_FOUND_MESSAGE)
        return MangaView(manga.id, display_title(manga, settings), manga.custom_title, manga.format_override)


def _load_volume(volume_id: int, settings: SettingsSnapshot) -> VolumeView:
    with session_scope() as session:
        volume = session.get(Volume, volume_id)
        if volume is None:
            raise NotFoundError(VOLUME_NOT_FOUND_MESSAGE)
        file_name = PurePosixPath(volume.file_path).name if volume.file_path else None
        others: list[str] = []
        if volume.file_path:
            others = list(
                session.scalars(
                    select(Volume.volume_label)
                    .where(
                        Volume.manga_id == volume.manga_id,
                        Volume.file_path == volume.file_path,
                        Volume.id != volume.id,
                    )
                    .order_by(Volume.sort_key, Volume.volume_label)
                )
            )
        return VolumeView(
            volume.id,
            volume.manga_id,
            display_title(volume.manga, settings),
            _volume_name(volume.volume_label),
            file_name,
            _shared_message(others),
        )


def _yes(raw: str, field: str) -> bool:
    value = raw.strip().lower()
    if value not in ("", YES):
        raise ValidationError(field, f"{field} must be empty or \"{YES}\".")
    return value == YES


def _detail_url(manga_id: int) -> str:
    return constants.MANGA_DETAIL.format(manga_id=manga_id)


def _show(
    request: Request,
    partial: str,
    page_title: str,
    context: dict[str, Any],
    status_code: int = 200,
    notice: Optional[str] = None,
    notice_level: str = "success",
    changed: bool = False,
) -> Response:
    """Render a partial for HTMX, or the same partial inside a full page otherwise."""
    context = {
        **context,
        "embedded": is_htmx(request),
        "notice": notice,
        "notice_level": notice_level,
    }
    if not is_htmx(request):
        return render(request, PAGE_TEMPLATE, {**context, "partial": partial, "page_title": page_title}, status_code)
    headers = {"HX-Trigger": MANGA_CHANGED_EVENT} if changed else None
    return render(request, partial, context, status_code=status_code, headers=headers)


def _failure(request: Request, status_code: int, message: str, retry: tuple[str, str, dict[str, Any]]) -> Response:
    # HTMX swaps error bodies into the notification area, so the open dialog stays as it was.
    if is_htmx(request):
        return error_response(request, status_code, message)
    partial, page_title, context = retry
    return render(
        request,
        PAGE_TEMPLATE,
        {**context, "partial": partial, "page_title": page_title, "embedded": False, "error": message},
        status_code,
    )


def _not_found(request: Request, exc: NotFoundError) -> Response:
    title = "Volume not found" if str(exc) == VOLUME_NOT_FOUND_MESSAGE else "Manga not found"
    return error_response(request, 404, str(exc), title=title)


def _delete_error(exc: Exception) -> tuple[int, str]:
    if isinstance(exc, ConflictError):
        return 409, str(exc)
    if isinstance(exc, UnsafePathError):
        return 409, DELETE_REFUSED_MESSAGE
    if isinstance(exc, ValueError):
        return 409, LIBRARY_ROOT_MISSING_MESSAGE
    logger.warning("Deleting files failed: %s", exc)
    return 500, DELETE_FAILED_MESSAGE


# --- Deleting a manga --------------------------------------------------------


def _delete_manga_context(manga: MangaView) -> dict[str, Any]:
    return {"manga": manga, "detail_url": _detail_url(manga.id)}


@router.get(
    constants.MANAGE_DELETE_MANGA,
    summary="Confirm deleting a manga",
    description=(
        "Used by the delete control on a manga's page. It asks the user to confirm which manga leaves the "
        "Library and whether its folder and files on disk go too, so nothing is deleted by a stray click."
    ),
)
def confirm_delete_manga(
    request: Request,
    manga_id: int = Path(description="Library id of the manga the user wants to delete."),
    settings: SettingsSnapshot = Depends(get_settings),
) -> Response:
    try:
        manga = _load_manga(manga_id, settings)
    except NotFoundError as exc:
        return _not_found(request, exc)
    return _show(request, DELETE_MANGA_TEMPLATE, f"Delete {manga.title}", _delete_manga_context(manga))


@router.post(
    constants.MANAGE_DELETE_MANGA,
    summary="Delete a manga",
    description=(
        "Removes a manga from the Library when the user no longer wants it, and frees its disk space when "
        "they also choose to delete its files. Its queued downloads are cancelled. Without the confirmation "
        "field the confirmation is shown instead, and while a download or conversion of the manga runs the "
        "deletion is refused so files are not removed under it."
    ),
)
def delete_manga(
    request: Request,
    manga_id: int = Path(description="Library id of the manga to delete."),
    confirm: str = Form(
        "",
        description=f"\"{YES}\" once the user has confirmed the deletion in the dialog; otherwise the dialog is shown.",
    ),
    delete_files: str = Form(
        "",
        description=(
            f"\"{YES}\" when the user also wants the manga's folder and every file in it deleted from the "
            "Library folder; empty keeps the files on disk."
        ),
    ),
    settings: SettingsSnapshot = Depends(get_settings),
) -> Response:
    confirmed = _yes(confirm, "confirm")
    with_files = _yes(delete_files, "delete_files")
    try:
        manga = _load_manga(manga_id, settings)
    except NotFoundError as exc:
        return _not_found(request, exc)
    context = {**_delete_manga_context(manga), "delete_files": with_files}
    page_title = f"Delete {manga.title}"
    if not confirmed:
        return _show(request, DELETE_MANGA_TEMPLATE, page_title, context)
    try:
        cancelled = library_manage.delete_manga(manga_id, with_files)
    except NotFoundError as exc:
        return _not_found(request, exc)
    except ValidationError:
        raise
    except (ConflictError, ValueError, OSError) as exc:
        status_code, message = _delete_error(exc)
        return _failure(request, status_code, message, (DELETE_MANGA_TEMPLATE, page_title, context))
    if not is_htmx(request):
        return RedirectResponse(LIBRARY_URL, status_code=303)
    message = f"Deleted {manga.title}" + (" and its files." if with_files else ". Its files were kept.")
    if cancelled:
        message += f" Cancelled {cancelled} queued download{'s' if cancelled != 1 else ''}."
    return _show(
        request,
        DELETED_TEMPLATE,
        page_title,
        {"heading": f"{manga.title} was deleted", "back_url": LIBRARY_URL, "back_label": "Back to the Library"},
        notice=message,
        changed=True,
    )


# --- Deleting a volume file --------------------------------------------------


def _delete_volume_context(volume: VolumeView) -> dict[str, Any]:
    return {"volume": volume, "detail_url": _detail_url(volume.manga_id)}


@router.get(
    constants.MANAGE_DELETE_VOLUME_FILE,
    summary="Confirm deleting a volume file",
    description=(
        "Used by the delete control next to a downloaded volume. It names the manga, the volume and the file "
        "so the user deletes the file they meant to."
    ),
)
def confirm_delete_volume_file(
    request: Request,
    volume_id: int = Path(description="Library id of the volume whose file the user wants to delete."),
    settings: SettingsSnapshot = Depends(get_settings),
) -> Response:
    try:
        volume = _load_volume(volume_id, settings)
    except NotFoundError as exc:
        return _not_found(request, exc)
    return _show(
        request,
        DELETE_VOLUME_TEMPLATE,
        f"Delete {volume.manga_title} {volume.name}",
        _delete_volume_context(volume),
    )


@router.post(
    constants.MANAGE_DELETE_VOLUME_FILE,
    summary="Delete a volume file",
    description=(
        "Deletes the file of one volume, for example to free space or to download it again, and marks the "
        "volume missing. Without the confirmation field the confirmation is shown instead, and while a "
        "download or conversion of the manga runs the deletion is refused so files are not removed under it."
    ),
)
def delete_volume_file(
    request: Request,
    volume_id: int = Path(description="Library id of the volume whose file is deleted."),
    confirm: str = Form(
        "",
        description=f"\"{YES}\" once the user has confirmed the deletion in the dialog; otherwise the dialog is shown.",
    ),
    settings: SettingsSnapshot = Depends(get_settings),
) -> Response:
    confirmed = _yes(confirm, "confirm")
    try:
        volume = _load_volume(volume_id, settings)
    except NotFoundError as exc:
        return _not_found(request, exc)
    context = _delete_volume_context(volume)
    page_title = f"Delete {volume.manga_title} {volume.name}"
    if not confirmed:
        return _show(request, DELETE_VOLUME_TEMPLATE, page_title, context)
    try:
        library_manage.delete_volume_file(volume_id)
    except NotFoundError as exc:
        return _not_found(request, exc)
    except ValidationError:
        raise
    except (ConflictError, ValueError, OSError) as exc:
        status_code, message = _delete_error(exc)
        return _failure(request, status_code, message, (DELETE_VOLUME_TEMPLATE, page_title, context))
    if not is_htmx(request):
        return RedirectResponse(context["detail_url"], status_code=303)
    return _show(
        request,
        DELETED_TEMPLATE,
        page_title,
        {
            "heading": f"The file of {volume.name} was deleted",
            "back_url": context["detail_url"],
            "back_label": f"Back to {volume.manga_title}",
        },
        notice=(
            f"Deleted the file of {volume.manga_title} {volume.name}. "
            + ("Every volume it held is now missing." if volume.shared_message else "The volume is now missing.")
        ),
        changed=True,
    )


# --- Custom_Title ------------------------------------------------------------


def _custom_title_context(manga: MangaView, value: Optional[str] = None) -> dict[str, Any]:
    return {
        "manga": manga,
        "detail_url": _detail_url(manga.id),
        "value": (manga.custom_title or "") if value is None else value,
        "max_length": CUSTOM_TITLE_MAX,
    }


def _rename_notice(saved: str, outcome: library_manage.RenameOutcome) -> str:
    if outcome.status == library_manage.RENAME_RENAMED:
        return f"{saved} The folder and files were renamed to \"{outcome.folder}\"."
    if outcome.status == library_manage.RENAME_POSTPONED:
        return f"{saved} The folder and files will be renamed when the running download or conversion ends."
    return saved


@router.get(
    constants.MANAGE_CUSTOM_TITLE,
    summary="Custom title form",
    description=(
        "Used on a manga's page so users can name a manga themselves when none of its MangaDex titles suits "
        "them. The Custom_Title becomes the Display_Title and the name of its folder and files."
    ),
)
def custom_title_form(
    request: Request,
    manga_id: int = Path(description="Library id of the manga whose custom title is edited."),
    settings: SettingsSnapshot = Depends(get_settings),
) -> Response:
    try:
        manga = _load_manga(manga_id, settings)
    except NotFoundError as exc:
        return _not_found(request, exc)
    return _show(request, CUSTOM_TITLE_TEMPLATE, f"Custom title for {manga.title}", _custom_title_context(manga))


@router.post(
    constants.MANAGE_CUSTOM_TITLE,
    summary="Save or clear a custom title",
    description=(
        "Stores the title a user chose for a manga, or removes it so the manga goes back to its MangaDex "
        "title from the title preference. The Library, the manga folder and its files are renamed to "
        "match; while a download or conversion of the manga runs, that rename waits until it ends."
    ),
)
def save_custom_title(
    request: Request,
    manga_id: int = Path(description="Library id of the manga whose custom title is saved."),
    custom_title: str = Form(
        "",
        description=(
            "The name the user wants shown for this manga and used for its folder and files, 1 to 200 "
            "characters. Ignored when the title is cleared."
        ),
    ),
    action: str = Form(
        ACTION_SAVE,
        description=f"\"{ACTION_SAVE}\" stores the custom title; \"{ACTION_CLEAR}\" removes it.",
    ),
    settings: SettingsSnapshot = Depends(get_settings),
    user: Optional[User] = Depends(current_user),
) -> Response:
    try:
        manga = _load_manga(manga_id, settings)
    except NotFoundError as exc:
        return _not_found(request, exc)
    page_title = f"Custom title for {manga.title}"
    # Lets the app's validation handler redisplay this form with the field error on full-page requests.
    request.state.form_template = PAGE_TEMPLATE
    request.state.form_context = {
        **_custom_title_context(manga, custom_title),
        "partial": CUSTOM_TITLE_TEMPLATE,
        "page_title": page_title,
        "embedded": False,
    }
    action = action.strip().lower()
    if action not in (ACTION_SAVE, ACTION_CLEAR):
        raise ValidationError("action", f"action must be \"{ACTION_SAVE}\" or \"{ACTION_CLEAR}\".")
    value = validate_custom_title(custom_title) if action == ACTION_SAVE else None
    saved = f"Custom title saved as \"{value}\"." if value is not None else "Custom title cleared."
    level = "success"
    try:
        outcome = library_manage.set_custom_title(manga_id, value, user_id=user.id if user else None)
        notice = _rename_notice(saved, outcome)
    except NotFoundError as exc:
        return _not_found(request, exc)
    except ValidationError:
        raise
    except (library_manage.RenameError, ConflictError, ValueError) as exc:
        # The title is stored before the rename runs; a failed rename put every name back.
        logger.warning("Rename after a custom title change of manga %s failed: %s", manga_id, exc)
        notice = f"{saved} The folder and files could not be renamed and keep their old names."
        level = "warning"
    if not is_htmx(request):
        return RedirectResponse(_detail_url(manga_id), status_code=303)
    updated = _load_manga(manga_id, settings)
    return _show(
        request,
        CUSTOM_TITLE_TEMPLATE,
        page_title,
        _custom_title_context(updated),
        notice=notice,
        notice_level=level,
        changed=True,
    )


# --- Format_Override ---------------------------------------------------------


def _format_override_context(manga: MangaView, settings: SettingsSnapshot, selected: Optional[str] = None) -> dict[str, Any]:
    return {
        "manga": manga,
        "detail_url": _detail_url(manga.id),
        "choices": [(value, FORMAT_LABELS[value]) for value in FORMAT_CHOICES],
        "selected": (manga.format_override or "") if selected is None else selected,
        "default_label": FORMAT_LABELS.get(settings.default_format, settings.default_format.upper()),
    }


@router.get(
    constants.MANAGE_FORMAT_OVERRIDE,
    summary="Format override form",
    description=(
        "Used on a manga's page so users can keep one manga in a different ebook format from the Library's "
        "default, for example a PDF for a manga read on a tablet."
    ),
)
def format_override_form(
    request: Request,
    manga_id: int = Path(description="Library id of the manga whose format override is edited."),
    settings: SettingsSnapshot = Depends(get_settings),
) -> Response:
    try:
        manga = _load_manga(manga_id, settings)
    except NotFoundError as exc:
        return _not_found(request, exc)
    return _show(
        request, FORMAT_OVERRIDE_TEMPLATE, f"Format for {manga.title}", _format_override_context(manga, settings)
    )


@router.post(
    constants.MANAGE_FORMAT_OVERRIDE,
    summary="Set or clear a format override",
    description=(
        "Stores the ebook format later downloads and conversions of this manga use instead of the default "
        "format, or clears it so the manga follows the default format again."
    ),
)
def save_format_override(
    request: Request,
    manga_id: int = Path(description="Library id of the manga whose format override is saved."),
    format_override: str = Form(
        "",
        description=(
            "The format for this manga's volume files: epub, cbz, pdf, mobi or azw3. Empty clears the override "
            "so the default format applies."
        ),
    ),
    settings: SettingsSnapshot = Depends(get_settings),
) -> Response:
    try:
        manga = _load_manga(manga_id, settings)
    except NotFoundError as exc:
        return _not_found(request, exc)
    page_title = f"Format for {manga.title}"
    request.state.form_template = PAGE_TEMPLATE
    request.state.form_context = {
        **_format_override_context(manga, settings, format_override.strip().lower()),
        "partial": FORMAT_OVERRIDE_TEMPLATE,
        "page_title": page_title,
        "embedded": False,
    }
    try:
        stored = library_manage.set_format_override(manga_id, format_override)
    except NotFoundError as exc:
        return _not_found(request, exc)
    if not is_htmx(request):
        return RedirectResponse(_detail_url(manga_id), status_code=303)
    context = _format_override_context(_load_manga(manga_id, settings), settings)
    if stored is None:
        notice = f"Format override cleared. {manga.title} uses the default format ({context['default_label']})."
    else:
        notice = f"Format override saved. {manga.title} is saved as {FORMAT_LABELS.get(stored, stored.upper())}."
    return _show(request, FORMAT_OVERRIDE_TEMPLATE, page_title, context, notice=notice, changed=True)
