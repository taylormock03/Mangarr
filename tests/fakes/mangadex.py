"""In-memory MangaDex_Client and cover cache."""
from __future__ import annotations

from pathlib import Path

from services.errors import MangaDexNotFoundError, MangaDexUnavailableError
from services.interfaces import ChapterMeta, CoverMeta, MangaMeta, SearchPage, Tag
from tests.fakes._recorder import Recorder


def _page(items: list[MangaMeta], offset: int, limit: int) -> SearchPage:
    return SearchPage(items=items[offset:offset + limit], total=len(items), offset=offset, limit=limit)


class FakeMangaDexClient(Recorder):
    """Serves manga, chapters, covers and tags that the test registers up front."""

    def __init__(self) -> None:
        super().__init__()
        self.manga: dict[str, MangaMeta] = {}
        self.chapters: dict[str, list[ChapterMeta]] = {}
        self.covers: dict[str, list[CoverMeta]] = {}
        self.cover_bytes: dict[tuple[str, str], bytes] = {}
        self.tags: list[Tag] = []
        # Handed out in turn by get_random_manga, starting again after the last one.
        self.random_manga: list[MangaMeta] = []
        self._random_next = 0

    def add_manga(
        self,
        meta: MangaMeta,
        chapters: list[ChapterMeta] | None = None,
        covers: list[CoverMeta] | None = None,
    ) -> MangaMeta:
        self.manga[meta.id] = meta
        self.chapters[meta.id] = list(chapters or [])
        self.covers[meta.id] = list(covers or [])
        return meta

    def add_cover_bytes(self, manga_id: str, file_name: str, data: bytes) -> None:
        self.cover_bytes[(manga_id, file_name)] = data

    async def search_title(
        self,
        query: str,
        offset: int,
        limit: int,
        tags: list[str] | None = None,
        statuses: list[str] | None = None,
    ) -> SearchPage:
        self._record("search_title", query=query, offset=offset, limit=limit, tags=tags, statuses=statuses)
        needle = query.casefold()
        matches = [
            meta for meta in self.manga.values()
            if any(needle in title.casefold() for title in [meta.title, *meta.titles.values()])
            and (not tags or set(tags) <= {tag.id for tag in meta.tags})
            and (not statuses or meta.status in statuses)
        ]
        return _page(matches, offset, limit)

    async def search_author(self, query: str, offset: int, limit: int) -> SearchPage:
        self._record("search_author", query=query, offset=offset, limit=limit)
        needle = query.casefold()
        matches = [
            meta for meta in self.manga.values()
            if any(needle in name.casefold() for name in [*meta.authors, *meta.artists])
        ]
        return _page(matches, offset, limit)

    async def get_manga(self, manga_id: str) -> MangaMeta:
        self._record("get_manga", manga_id=manga_id)
        try:
            return self.manga[manga_id]
        except KeyError:
            raise MangaDexNotFoundError(f"manga {manga_id} not found") from None

    async def get_random_manga(self) -> MangaMeta:
        self._record("get_random_manga")
        if not self.random_manga:
            raise MangaDexUnavailableError("no random manga registered")
        meta = self.random_manga[self._random_next % len(self.random_manga)]
        self._random_next += 1
        return meta

    def _feed(self, manga_id: str, language: str, external: bool) -> list[ChapterMeta]:
        if manga_id not in self.manga:
            raise MangaDexNotFoundError(f"manga {manga_id} not found")
        return [
            chapter for chapter in self.chapters[manga_id]
            if chapter.language == language and (chapter.external_url is not None) == external
        ]

    async def get_chapters(self, manga_id: str, language: str) -> list[ChapterMeta]:
        self._record("get_chapters", manga_id=manga_id, language=language)
        return self._feed(manga_id, language, external=False)

    async def get_external_chapters(self, manga_id: str, language: str) -> list[ChapterMeta]:
        self._record("get_external_chapters", manga_id=manga_id, language=language)
        return self._feed(manga_id, language, external=True)

    async def count_hosted_chapters(self, manga_id: str, language: str) -> int:
        self._record("count_hosted_chapters", manga_id=manga_id, language=language)
        return len(self._feed(manga_id, language, external=False))

    async def get_covers(self, manga_id: str) -> list[CoverMeta]:
        self._record("get_covers", manga_id=manga_id)
        if manga_id not in self.manga:
            raise MangaDexNotFoundError(f"manga {manga_id} not found")
        return list(self.covers[manga_id])

    async def fetch_cover_bytes(self, manga_id: str, file_name: str, size: int | None = None) -> bytes:
        self._record("fetch_cover_bytes", manga_id=manga_id, file_name=file_name, size=size)
        try:
            return self.cover_bytes[(manga_id, file_name)]
        except KeyError:
            raise MangaDexNotFoundError(f"cover {manga_id}/{file_name} not found") from None

    async def list_tags(self) -> list[Tag]:
        self._record("list_tags")
        return list(self.tags)


class FakeCoverCache(Recorder):
    """Returns the thumbnails a test registers and None (placeholder) for anything else."""

    def __init__(self) -> None:
        super().__init__()
        self.thumbnails: dict[tuple[str, str], Path] = {}

    def add_thumbnail(self, manga_id: str, file_name: str, path: Path) -> None:
        self.thumbnails[(manga_id, file_name)] = path

    async def get_thumbnail(self, manga_id: str, file_name: str) -> Path | None:
        self._record("get_thumbnail", manga_id=manga_id, file_name=file_name)
        return self.thumbnails.get((manga_id, file_name))
