"""Helpers shared by the Library_Service modules, the Download_Manager and the Update_Checker."""
from __future__ import annotations

import logging
import os
import re
import sys
import tempfile
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Iterable
from urllib.parse import urlsplit

from app.validators import safe_name
from config.paths import PathLike, safe_join
from services.errors import MangaDexError
from services.interfaces import ChapterMeta, MangaDexClientProtocol

logger = logging.getLogger(__name__)

UNKNOWN_VOLUME_LABEL = "Unknown"
UNKNOWN_VOLUME_SORT_KEY = float("inf")
# Volume part of the file the Downloader writes, with --create-no-volume, for chapters without a volume.
NO_VOLUME_FILE_LABEL = "None"
# Labels such as "Special" are not numbered, but must still sort before the Unknown_Volume.
NON_NUMERIC_SORT_KEY = sys.float_info.max

NATIVE_FORMATS = frozenset({"epub", "cbz", "pdf"})
CONVERTED_FORMATS = frozenset({"mobi", "azw3"})

# Title_Preference value -> titles key; romanized depends on the original language.
_PREFERENCE_LANGUAGE = {"english": "en"}
# float() alone would also accept "inf", "nan" and "1_0".
_NUMERIC_LABEL_RE = re.compile(r"[+-]?(?:\d+(?:\.\d*)?|\.\d+)")
_COVER_EXTENSIONS = frozenset({".jpg", ".jpeg", ".png", ".gif", ".webp"})


@dataclass(frozen=True)
class VolumeData:
    volume_label: str
    sort_key: float
    chapter_count: int
    earliest_chapter_at: datetime | None
    latest_chapter_at: datetime | None
    # Kept so callers can create the Chapter_Records with the same label.
    chapters: tuple[Any, ...]


def _text(value: Any) -> str | None:
    if isinstance(value, str) and value.strip():
        return value
    return None


def _romanized_title(titles: dict[str, str], original_language: str | None) -> str | None:
    if original_language:
        # MangaDex keys romanizations by base language, e.g. "zh-hk" originals use "zh-ro".
        base = original_language.split("-")[0]
        found = _text(titles.get(f"{base}-ro"))
        if found:
            return found
    for code, title in titles.items():
        if code.endswith("-ro") and _text(title):
            return title
    return None


def display_title(manga: Any, settings: Any) -> str:
    """Custom_Title, then the Title_Preference title, then romanized, then the main title.

    The main title is the first entry of ``manga.titles``; ``manga.title`` is used
    only when no titles are stored, because on a Manga_Record it caches this result.
    """
    custom = _text(getattr(manga, "custom_title", None))
    if custom:
        return custom

    titles = getattr(manga, "titles", None) or {}
    original_language = getattr(manga, "original_language", None)
    preference = getattr(settings, "title_preference", None)

    if preference == "original":
        preferred = _text(titles.get(original_language)) if original_language else None
    elif preference == "romanized":
        preferred = _romanized_title(titles, original_language)
    else:
        preferred = _text(titles.get(_PREFERENCE_LANGUAGE.get(preference, "")))
    if preferred:
        return preferred

    romanized = _romanized_title(titles, original_language)
    if romanized:
        return romanized

    for title in titles.values():
        if _text(title):
            return title
    return getattr(manga, "title", None) or ""


def volume_sort_key(volume_label: str) -> float:
    if volume_label == UNKNOWN_VOLUME_LABEL:
        return UNKNOWN_VOLUME_SORT_KEY
    if _NUMERIC_LABEL_RE.fullmatch(volume_label.strip()):
        return float(volume_label)
    return NON_NUMERIC_SORT_KEY


def group_chapters(chapters: Iterable[Any]) -> list[VolumeData]:
    """Group chapters by verbatim Volume_Label, ordered by sort key with the Unknown_Volume last."""
    grouped: dict[str, list[Any]] = {}
    for chapter in chapters:
        label = _text(chapter.volume_label) or UNKNOWN_VOLUME_LABEL
        grouped.setdefault(label, []).append(chapter)

    volumes = []
    for label, members in grouped.items():
        dates = [c.publish_date for c in members if c.publish_date is not None]
        volumes.append(
            VolumeData(
                volume_label=label,
                sort_key=volume_sort_key(label),
                chapter_count=len(members),
                earliest_chapter_at=min(dates) if dates else None,
                latest_chapter_at=max(dates) if dates else None,
                chapters=tuple(members),
            )
        )
    # Label as tie-breaker keeps "1" and "01" in a stable order.
    volumes.sort(key=lambda v: (v.sort_key, v.volume_label))
    return volumes


def is_web_link(url: Any) -> bool:
    # Only http(s) links with a host are shown, so a bad stored value cannot become a javascript: link.
    if not isinstance(url, str):
        return False
    parts = urlsplit(url.strip())
    return parts.scheme in ("http", "https") and bool(parts.netloc)


def external_chapters_url(chapters: Iterable[ChapterMeta]) -> str | None:
    """Link of the earliest external chapter, where a reader would start on the publisher's site."""
    linked = [chapter for chapter in chapters if is_web_link(chapter.external_url)]
    if not linked:
        return None
    first = min(
        linked,
        key=lambda c: (
            volume_sort_key(_text(c.volume_label) or UNKNOWN_VOLUME_LABEL),
            volume_sort_key(_text(c.chapter_number) or UNKNOWN_VOLUME_LABEL),
            c.publish_date or datetime.max,
        ),
    )
    return first.external_url.strip()


def target_format(manga: Any, settings: Any) -> str:
    fmt = _text(getattr(manga, "format_override", None)) or settings.default_format
    return fmt.lower()


def is_converted_format(fmt: str) -> bool:
    return fmt.lower().lstrip(".") in CONVERTED_FORMATS


def default_folder_name(manga: Any, settings: Any) -> str:
    """Safe_Name of the Display_Title; empty when neither the title nor the MangaDex_ID gives one."""
    # A title made only of reserved characters gives an empty name, which would be the root itself.
    return safe_name(display_title(manga, settings)) or safe_name(getattr(manga, "mangadex_id", None) or "")


def manga_folder(library_root: PathLike, manga: Any, settings: Any) -> Path:
    """Resolve the folder of a manga inside the Library_Root, preferring its stored folder name."""
    # An unset Library_Root would otherwise resolve to the current directory.
    if not str(library_root).strip():
        raise ValueError("library root is not set")
    # The stored name keeps a collision suffix that the Display_Title alone cannot reproduce.
    name = _text(getattr(manga, "folder_name", None)) or default_folder_name(manga, settings)
    if not name:
        raise ValueError("manga has no usable folder name")
    return safe_join(library_root, name)


async def save_main_cover(
    client: MangaDexClientProtocol,
    manga: Any,
    folder: PathLike,
    cover_file_name: str | None = None,
) -> Path | None:
    """Write the main MangaDex cover into ``folder``; return its path, or None on failure.

    ``cover_file_name`` saves a metadata fetch when the caller already holds it.
    """
    try:
        if cover_file_name is None:
            meta = await client.get_manga(manga.mangadex_id)
            cover_file_name = meta.cover_file_name
        if not cover_file_name:
            logger.warning("No main cover listed for manga %s", manga.mangadex_id)
            return None

        data = await client.fetch_cover_bytes(manga.mangadex_id, cover_file_name)
        suffix = Path(cover_file_name).suffix.lower()
        target = safe_join(folder, "cover" + (suffix if suffix in _COVER_EXTENSIONS else ".jpg"))
        target.parent.mkdir(parents=True, exist_ok=True)

        # Write then rename so readers and the Converter never see a partial image.
        fd, tmp_name = tempfile.mkstemp(dir=target.parent, prefix=".cover-", suffix=".part")
        try:
            with os.fdopen(fd, "wb") as handle:
                handle.write(data)
            os.replace(tmp_name, target)
        except BaseException:
            Path(tmp_name).unlink(missing_ok=True)
            raise
        return target
    except (MangaDexError, OSError, ValueError) as exc:
        logger.warning("Main cover download failed for manga %s: %s", manga.mangadex_id, exc)
        return None
