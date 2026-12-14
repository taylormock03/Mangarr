"""The Library dashboard."""
from __future__ import annotations

import math
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Optional
from urllib.parse import urlencode

from fastapi import APIRouter, Depends, Query, Request
from fastapi import Path as PathParam
from fastapi.responses import FileResponse, Response
from sqlalchemy import case, func, select, true
from sqlalchemy.orm import Session

from app import STATIC_DIR, render
from app.dependencies import get_db, get_settings
from app.validators import SEARCH_QUERY_MAX, STATUSES, ValidationError
from config.paths import UnsafePathError, safe_join
from models.models import Manga, Volume
from services.interfaces import SettingsSnapshot

router = APIRouter()

LIBRARY = "/"
LIBRARY_COVER = "/library/covers/{manga_id}"
PAGE_SIZE = 50
TAG_MAX = 100

SORTS = {
    "title_asc": "Title (A to Z)",
    "title_desc": "Title (Z to A)",
    "added_newest": "Date added (newest first)",
    "added_oldest": "Date added (oldest first)",
    "latest_volume": "Latest new volume",
}
DEFAULT_SORT = "title_asc"
MONITORED_CHOICES = {"yes": True, "no": False}

PLACEHOLDER_COVER = STATIC_DIR / "images" / "cover-placeholder.svg"
_COVER_MEDIA_TYPES = {
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".png": "image/png",
    ".gif": "image/gif",
    ".webp": "image/webp",
}


@dataclass(frozen=True)
class DashboardQuery:
    sort: str = DEFAULT_SORT
    status: str = ""
    monitored: str = ""
    tag: str = ""
    q: str = ""

    def params(self, **overrides: Any) -> dict[str, Any]:
        # Defaults stay out of the URL so the plain "/" link and an unfiltered view are the same page.
        values = {"sort": self.sort, "status": self.status, "monitored": self.monitored, "tag": self.tag, "q": self.q}
        values.update(overrides)
        if values["sort"] == DEFAULT_SORT:
            values["sort"] = ""
        if values.get("page") == 1:
            values["page"] = ""
        return {key: value for key, value in values.items() if value not in ("", None)}

    def url(self, **overrides: Any) -> str:
        params = self.params(**overrides)
        return LIBRARY + ("?" + urlencode(params) if params else "")

    @property
    def filtered(self) -> bool:
        return bool(self.status or self.monitored or self.tag or self.q)


def _parse_query(sort: str, status: str, monitored: str, tag: str, q: str) -> DashboardQuery:
    sort = sort.strip() or DEFAULT_SORT
    if sort not in SORTS:
        raise ValidationError("sort", f"Unknown sort order: {sort}")
    status = status.strip()
    if status and status not in STATUSES:
        raise ValidationError("status", f"Unknown status filter: {status}")
    monitored = monitored.strip()
    if monitored and monitored not in MONITORED_CHOICES:
        raise ValidationError("monitored", f"Unknown Monitored filter: {monitored}")
    tag = tag.strip()
    if len(tag) > TAG_MAX:
        raise ValidationError("tag", f"Tag filter must be at most {TAG_MAX} characters.")
    q = q.strip()
    if len(q) > SEARCH_QUERY_MAX:
        raise ValidationError("q", f"Title filter must be at most {SEARCH_QUERY_MAX} characters.")
    return DashboardQuery(sort=sort, status=status, monitored=monitored, tag=tag, q=q)


def _parse_page(raw: str) -> int:
    raw = raw.strip()
    if not raw:
        return 1
    if not raw.isascii() or not raw.isdigit() or int(raw) < 1:
        raise ValidationError("page", "Page must be a whole number of 1 or more.")
    return int(raw)


def _tag_names():
    # Tags may be stored as plain names or as MangaDex tag objects with a name.
    tags = func.json_each(Manga.tags).table_valued("value", "type").alias("tag")
    name = case((tags.c.type == "object", func.json_extract(tags.c.value, "$.name")), else_=tags.c.value)
    return tags, name


def _filters(query: DashboardQuery) -> list[Any]:
    conditions: list[Any] = []
    if query.status:
        conditions.append(Manga.status == query.status)
    if query.monitored:
        wanted = MONITORED_CHOICES[query.monitored]
        conditions.append(Manga.monitored.is_(True) if wanted else Manga.monitored.is_not(True))
    if query.tag:
        tags, name = _tag_names()
        conditions.append(select(1).select_from(tags).where(name == query.tag).exists())
    if query.q:
        conditions.append(Manga.title.icontains(query.q, autoescape=True))
    return conditions


def _order_by(sort: str) -> list[Any]:
    title = func.lower(Manga.title)
    if sort == "title_desc":
        return [title.desc(), Manga.id.desc()]
    if sort == "added_newest":
        return [Manga.created_at.desc(), Manga.id.desc()]
    if sort == "added_oldest":
        return [Manga.created_at.asc(), Manga.id.asc()]
    if sort == "latest_volume":
        # Manga that never gained a new volume go last instead of first.
        return [Manga.latest_new_volume_at.is_(None), Manga.latest_new_volume_at.desc(), Manga.id.desc()]
    return [title.asc(), Manga.id.asc()]


def _library_tags(db: Session) -> list[str]:
    tags, name = _tag_names()
    rows = db.execute(select(name).select_from(Manga).join(tags, true()).where(name.is_not(None)).distinct())
    return sorted({value for (value,) in rows if isinstance(value, str) and value.strip()}, key=str.casefold)


def _load_page(db: Session, query: DashboardQuery, page: int) -> tuple[list[dict[str, Any]], int, int, int]:
    conditions = _filters(query)
    total = db.execute(select(func.count(Manga.id)).where(*conditions)).scalar_one()
    page_count = max(1, math.ceil(total / PAGE_SIZE))
    # A page past the end, e.g. after deletions, shows the last page instead of an empty one.
    page = min(page, page_count)

    # Counted per returned row in SQL, so the volumes of the other manga are never read.
    total_volumes = select(func.count(Volume.id)).where(Volume.manga_id == Manga.id).correlate(Manga).scalar_subquery()
    downloaded_volumes = (
        select(func.count(Volume.id))
        .where(Volume.manga_id == Manga.id, Volume.file_state == "downloaded")
        .correlate(Manga)
        .scalar_subquery()
    )
    rows = db.execute(
        select(
            Manga.id,
            Manga.title,
            Manga.status,
            Manga.monitored,
            downloaded_volumes.label("downloaded_volumes"),
            total_volumes.label("total_volumes"),
        )
        .where(*conditions)
        .order_by(*_order_by(query.sort))
        .limit(PAGE_SIZE)
        .offset((page - 1) * PAGE_SIZE)
    ).mappings()
    return [dict(row) for row in rows], total, page, page_count


@router.get(
    LIBRARY,
    summary="Library dashboard",
    description=(
        "The home page. It shows every manga in the Library as a cover tile so users can browse what they "
        "follow, and the sort and filter options help them find one manga in a large Library."
    ),
)
def library_dashboard(
    request: Request,
    sort: str = Query(
        "",
        description=(
            "Order of the tiles, so users can find manga by title, by when they were added or by which got a "
            "new volume most recently. One of title_asc, title_desc, added_newest, added_oldest or "
            "latest_volume; empty means title_asc."
        ),
    ),
    status: str = Query(
        "",
        description="Show only manga with this MangaDex publication status, such as ongoing or completed.",
    ),
    monitored: str = Query(
        "",
        description=(
            "\"yes\" shows only manga that are checked for new chapters and \"no\" only manga that are "
            "not, so users can review what Mangarr keeps up to date."
        ),
    ),
    tag: str = Query("", description="Show only manga with this MangaDex tag, so users can browse by genre or theme."),
    q: str = Query("", description="Text to look for in titles, so users can find a manga by name."),
    page: str = Query("", description="Page of tiles to show, starting at 1, for Libraries too large for one page."),
    db: Session = Depends(get_db),
) -> Response:
    query = _parse_query(sort, status, monitored, tag, q)
    tiles, total, current_page, page_count = _load_page(db, query, _parse_page(page))
    library_size = total if not query.filtered else db.execute(select(func.count(Manga.id))).scalar_one()
    return render(
        request,
        "dashboard/index.html",
        {
            "query": query,
            "tiles": tiles,
            "total": total,
            "library_size": library_size,
            "page": current_page,
            "page_count": page_count,
            "page_size": PAGE_SIZE,
            "sorts": SORTS,
            "statuses": STATUSES,
            "tags": _library_tags(db),
            "library_url": LIBRARY,
            "cover_url": LIBRARY_COVER,
        },
    )


def _cover_file(cover_path: Optional[str], library_root: str) -> Optional[Path]:
    if not cover_path or not library_root:
        return None
    try:
        # Containment check so a bad stored path can never serve a file outside the Library_Root.
        path = safe_join(library_root, cover_path)
    except (UnsafePathError, OSError, ValueError):
        return None
    if path.suffix.lower() not in _COVER_MEDIA_TYPES or not path.is_file():
        return None
    return path


@router.get(
    LIBRARY_COVER,
    summary="Manga cover image",
    description=(
        "Used by the dashboard tiles to show each manga's main cover from its Library folder, so the "
        "browser never loads images from MangaDex. Manga without a saved cover get a placeholder image."
    ),
)
def library_cover(
    manga_id: int = PathParam(description="Library id of the manga whose cover a tile shows."),
    db: Session = Depends(get_db),
    settings: SettingsSnapshot = Depends(get_settings),
) -> Response:
    cover_path = db.execute(select(Manga.cover_path).where(Manga.id == manga_id)).scalar_one_or_none()
    path = _cover_file(cover_path, settings.library_root)
    # Revalidated on every load, so a tile shows a cover that a resync replaced or newly saved.
    headers = {"Cache-Control": "no-cache"}
    if path is None:
        return FileResponse(PLACEHOLDER_COVER, media_type="image/svg+xml", headers=headers)
    return FileResponse(path, media_type=_COVER_MEDIA_TYPES[path.suffix.lower()], headers=headers)
