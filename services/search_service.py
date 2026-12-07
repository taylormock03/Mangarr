"""Search_Service: title and author search against MangaDex, marked against the Library."""
from __future__ import annotations

import json
import logging
from dataclasses import dataclass, field
from datetime import datetime
from typing import Literal, Optional

from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from app.validators import ValidationError, validate_search_query, validate_status, validate_tags
from models.models import Manga, UserMangaSearch
from services.database_utils import run_write, session_scope
from services.errors import DatabaseBusyError
from services.interfaces import MangaDexClientProtocol, MangaMeta, SearchPage

logger = logging.getLogger(__name__)

PAGE_SIZE = 20
# MangaDex refuses any request whose offset plus limit goes past this window.
RESULT_WINDOW = 10_000

NARROW_SEARCH_MESSAGE = "No more results can be shown. Please narrow your search."
NO_MATCHING_AUTHOR_MESSAGE = "No matching author or artist was found."

SearchMode = Literal["title", "author"]


@dataclass(frozen=True)
class SearchResult:
    meta: MangaMeta
    # Local Manga_Record id, so the result can link to the manga detail page.
    library_id: Optional[int] = None

    @property
    def in_library(self) -> bool:
        return self.library_id is not None


@dataclass(frozen=True)
class SearchResults:
    mode: SearchMode
    query: str
    page: int
    items: list[SearchResult]
    total: int
    offset: int
    limit: int
    tags: list[str] = field(default_factory=list)
    statuses: list[str] = field(default_factory=list)
    # Set when the page is empty for a reason the user should be told about.
    message: Optional[str] = None

    @property
    def has_previous(self) -> bool:
        return self.page > 1

    @property
    def has_next(self) -> bool:
        next_offset = self.offset + self.limit
        return next_offset < self.total and next_offset + self.limit <= RESULT_WINDOW


def page_offset(page: int) -> int:
    if page < 1:
        raise ValidationError("page", "Page must be 1 or higher.")
    return (page - 1) * PAGE_SIZE


def within_window(offset: int, limit: int) -> bool:
    return offset + limit <= RESULT_WINDOW


class SearchService:
    def __init__(
        self, client: MangaDexClientProtocol, session_factory: Optional[sessionmaker] = None
    ) -> None:
        self.client = client
        # None uses the process-wide factory from init_db().
        self.session_factory = session_factory

    async def search_title(
        self,
        query: str,
        page: int = 1,
        tags: Optional[list[str]] = None,
        statuses: Optional[list[str]] = None,
        user_id: Optional[int] = None,
    ) -> SearchResults:
        """Search titles and alternative titles; every selected tag must match, any selected status may."""
        query = validate_search_query(query)
        tags = list(tags or [])
        statuses = validate_status(list(statuses or []))
        if tags:
            offered = {tag.id for tag in await self.client.list_tags()}
            tags = validate_tags(tags, offered)
        offset = page_offset(page)
        if not within_window(offset, PAGE_SIZE):
            return self._beyond_window("title", query, page, offset, tags, statuses)
        result = await self.client.search_title(
            query, offset, PAGE_SIZE, tags=tags or None, statuses=statuses or None
        )
        return self._finish("title", query, page, result, tags, statuses, user_id)

    async def search_author(
        self, query: str, page: int = 1, user_id: Optional[int] = None
    ) -> SearchResults:
        """Search manga that list a matching author or artist."""
        query = validate_search_query(query)
        offset = page_offset(page)
        if not within_window(offset, PAGE_SIZE):
            return self._beyond_window("author", query, page, offset, [], [])
        result = await self.client.search_author(query, offset, PAGE_SIZE)
        return self._finish("author", query, page, result, [], [], user_id)

    def _beyond_window(
        self,
        mode: SearchMode,
        query: str,
        page: int,
        offset: int,
        tags: list[str],
        statuses: list[str],
    ) -> SearchResults:
        return SearchResults(
            mode=mode,
            query=query,
            page=page,
            items=[],
            # Zero keeps has_next false; the real total is unknown without a MangaDex call.
            total=0,
            offset=offset,
            limit=PAGE_SIZE,
            tags=tags,
            statuses=statuses,
            message=NARROW_SEARCH_MESSAGE,
        )

    def _finish(
        self,
        mode: SearchMode,
        query: str,
        page: int,
        result: SearchPage,
        tags: list[str],
        statuses: list[str],
        user_id: Optional[int],
    ) -> SearchResults:
        library_ids = self._library_ids([meta.id for meta in result.items])
        message = None
        if mode == "author" and result.total == 0 and not result.items:
            message = NO_MATCHING_AUTHOR_MESSAGE
        if user_id is not None:
            self._record_history(user_id, mode, query, tags, statuses, result.total)
        return SearchResults(
            mode=mode,
            query=query,
            page=page,
            items=[SearchResult(meta, library_ids.get(meta.id)) for meta in result.items],
            total=result.total,
            offset=result.offset,
            limit=result.limit,
            tags=tags,
            statuses=statuses,
            message=message,
        )

    def _library_ids(self, mangadex_ids: list[str]) -> dict[str, int]:
        if not mangadex_ids:
            return {}
        with session_scope(self.session_factory) as session:
            rows = session.execute(
                select(Manga.mangadex_id, Manga.id).where(Manga.mangadex_id.in_(mangadex_ids))
            ).all()
        return {mangadex_id: manga_id for mangadex_id, manga_id in rows}

    def _record_history(
        self,
        user_id: int,
        mode: SearchMode,
        query: str,
        tags: list[str],
        statuses: list[str],
        results_count: int,
    ) -> None:
        filters = json.dumps({"mode": mode, "tags": tags, "statuses": statuses})

        def write(session: Session) -> None:
            session.add(
                UserMangaSearch(
                    user_id=user_id,
                    search_query=query,
                    filters_applied=filters,
                    results_count=results_count,
                    created_at=datetime.utcnow(),
                )
            )

        try:
            run_write(write, self.session_factory)
        except DatabaseBusyError:
            # Losing one history row is better than failing a search that already succeeded.
            logger.warning("Search history not recorded for user %s: database busy", user_id)
