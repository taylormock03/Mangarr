"""MangaDex_Client: the one place that talks to the MangaDex REST API."""

from __future__ import annotations

import asyncio
import logging
import math
import time
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from typing import Any, Callable, Literal, TypeVar
from urllib.parse import quote

import httpx

from services.errors import (
    MangaDexDataError,
    MangaDexNotFoundError,
    MangaDexTimeoutError,
    MangaDexUnavailableError,
)
from services.interfaces import ChapterMeta, CoverMeta, MangaMeta, SearchPage, Tag

logger = logging.getLogger(__name__)

MANGARR_VERSION = "0.1.0"
USER_AGENT = f"Mangarr/{MANGARR_VERSION}"

API_BASE_URL = "https://api.mangadex.org"
UPLOADS_BASE_URL = "https://uploads.mangadex.org"

REQUEST_TIMEOUT_SECONDS = 10.0
WORKER_RATE_PER_SECOND = 2.0
WEB_PROCESS_RATE_PER_SECOND = 3.0

MAX_RATE_LIMIT_RETRIES = 3
MAX_SERVER_ERROR_RETRIES = 2
SERVER_ERROR_RETRY_DELAY_SECONDS = 2.0
# Used when a 429 names no delay.
DEFAULT_RATE_LIMIT_DELAY_SECONDS = 1.0
# A longer wait would hold a page request open for minutes, so give up instead of retrying early.
MAX_RATE_LIMIT_DELAY_SECONDS = 60.0

TAG_CACHE_SECONDS = 24 * 60 * 60
CHAPTER_PAGE_SIZE = 500
COVER_PAGE_SIZE = 100
AUTHOR_LOOKUP_LIMIT = 10
COVER_SIZES = (256, 512)

# The user picked this manga explicitly, so its chapters must not be hidden by the default rating filter.
ALL_CONTENT_RATINGS = ("safe", "suggestive", "erotica", "pornographic")
MANGA_INCLUDES = ("author", "artist", "cover_art")

Role = Literal["worker", "web"]
T = TypeVar("T")


class _SystemClock:
    def now(self) -> datetime:
        return datetime.now(timezone.utc).replace(tzinfo=None)

    def time(self) -> float:
        return time.time()

    def monotonic(self) -> float:
        return time.monotonic()

    async def asleep(self, seconds: float) -> None:
        await asyncio.sleep(seconds)


class _TokenBucket:
    """Bucket of one token so requests are never closer together than 1/rate seconds."""

    def __init__(self, rate: float, clock: Any) -> None:
        self._rate = rate
        self._clock = clock
        self._tokens = 1.0
        self._updated = clock.monotonic()
        self._lock = asyncio.Lock()

    async def acquire(self) -> None:
        async with self._lock:
            while True:
                now = self._clock.monotonic()
                self._tokens = min(1.0, self._tokens + (now - self._updated) * self._rate)
                self._updated = now
                # Tolerance absorbs float drift after sleeping exactly the computed wait.
                if self._tokens >= 1.0 - 1e-9:
                    self._tokens = max(0.0, self._tokens - 1.0)
                    return
                await self._clock.asleep((1.0 - self._tokens) / self._rate)


class _Malformed(Exception):
    """Raised by the parsers; turned into MangaDexDataError with the request path and status."""


def _expect(value: Any, kind: type | tuple[type, ...], what: str) -> Any:
    # bool is an int subclass, so a bare True must not pass as a number.
    if not isinstance(value, kind) or (kind is int and isinstance(value, bool)):
        raise _Malformed(f"{what} has the wrong type")
    return value


def _field(obj: Any, key: str, kind: type | tuple[type, ...], what: str) -> Any:
    _expect(obj, dict, what)
    if key not in obj:
        raise _Malformed(f"{what} has no {key!r}")
    return _expect(obj[key], kind, f"{what}.{key}")


def _optional_text(obj: dict, key: str, what: str) -> str | None:
    value = obj.get(key)
    if value is None:
        return None
    _expect(value, str, f"{what}.{key}")
    return value.strip() or None


def _localized(value: Any, what: str) -> dict[str, str]:
    # MangaDex sends an empty list instead of an empty object for some localized fields.
    if value is None or value == []:
        return {}
    _expect(value, dict, what)
    return {str(code): text for code, text in value.items() if isinstance(text, str)}


def _pick_text(texts: dict[str, str], *languages: str | None) -> str:
    for language in languages:
        if language and texts.get(language, "").strip():
            return texts[language]
    for text in texts.values():
        if text.strip():
            return text
    return ""


def _collection(payload: Any, what: str) -> list:
    _expect(payload, dict, what)
    if payload.get("result") != "ok":
        raise _Malformed(f"{what} result is not 'ok'")
    return _field(payload, "data", list, what)


def _entity(payload: Any, what: str) -> dict:
    _expect(payload, dict, what)
    if payload.get("result") != "ok":
        raise _Malformed(f"{what} result is not 'ok'")
    return _field(payload, "data", dict, what)


def _total(payload: dict, what: str) -> int:
    return _field(payload, "total", int, what)


def _parse_tag(raw: Any) -> Tag:
    tag_id = _field(raw, "id", str, "tag")
    attributes = _field(raw, "attributes", dict, "tag")
    names = _localized(attributes.get("name"), "tag.name")
    group = attributes.get("group")
    return Tag(
        id=tag_id,
        name=_pick_text(names, "en") or tag_id,
        group=_expect(group, str, "tag.group") if group is not None else "",
    )


def _parse_manga(raw: Any) -> MangaMeta:
    manga_id = _field(raw, "id", str, "manga")
    attributes = _field(raw, "attributes", dict, "manga")
    original_language = _optional_text(attributes, "originalLanguage", "manga")

    main_titles = _localized(attributes.get("title"), "manga.title")
    # The main title goes first because the first entry is treated as the main title downstream.
    titles: dict[str, str] = {code: text for code, text in main_titles.items() if text.strip()}
    alt_titles = attributes.get("altTitles") or []
    _expect(alt_titles, list, "manga.altTitles")
    for entry in alt_titles:
        for code, text in _localized(entry, "manga.altTitles[]").items():
            if text.strip():
                titles.setdefault(code, text)

    year = attributes.get("year")
    if year is not None:
        _expect(year, int, "manga.year")

    tags_raw = attributes.get("tags") or []
    _expect(tags_raw, list, "manga.tags")
    languages = attributes.get("availableTranslatedLanguages")
    if languages is not None:
        _expect(languages, list, "manga.availableTranslatedLanguages")
        languages = tuple(code for code in languages if isinstance(code, str))

    authors: list[str] = []
    artists: list[str] = []
    cover_file_name: str | None = None
    relationships = raw.get("relationships") or []
    _expect(relationships, list, "manga.relationships")
    for relation in relationships:
        _expect(relation, dict, "manga.relationships[]")
        related = relation.get("attributes")
        # Relationships only carry attributes when requested through includes[].
        if not isinstance(related, dict):
            continue
        kind = relation.get("type")
        if kind in ("author", "artist"):
            name = related.get("name")
            if isinstance(name, str) and name.strip():
                target = authors if kind == "author" else artists
                if name not in target:
                    target.append(name)
        elif kind == "cover_art" and cover_file_name is None:
            file_name = related.get("fileName")
            if isinstance(file_name, str) and file_name:
                cover_file_name = file_name

    return MangaMeta(
        id=manga_id,
        title=next(iter(titles.values()), ""),
        titles=titles,
        original_language=original_language,
        description=_pick_text(
            _localized(attributes.get("description"), "manga.description"), "en", original_language
        ),
        status=_optional_text(attributes, "status", "manga"),
        year=year,
        authors=authors,
        artists=artists,
        tags=[_parse_tag(tag) for tag in tags_raw],
        cover_file_name=cover_file_name,
        available_languages=languages,
    )


def _parse_datetime(value: str | None) -> datetime | None:
    if value is None:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        raise _Malformed(f"invalid timestamp {value!r}") from None
    # Naive UTC, matching what the models store.
    if parsed.tzinfo is not None:
        parsed = parsed.astimezone(timezone.utc).replace(tzinfo=None)
    return parsed


def _group_ids(raw: dict) -> tuple[str, ...]:
    relationships = raw.get("relationships")
    if not isinstance(relationships, list):
        return ()
    ids = []
    for relation in relationships:
        _expect(relation, dict, "chapter.relationships[]")
        relation_id = relation.get("id")
        if relation.get("type") == "scanlation_group" and isinstance(relation_id, str):
            ids.append(relation_id)
    return tuple(ids)


def _page_count(attributes: dict) -> int | None:
    value = attributes.get("pages")
    if value is None:
        return None
    if _expect(value, int, "chapter.pages") < 0:
        raise _Malformed("chapter.pages is negative")
    return value


def _parse_chapter(raw: Any) -> ChapterMeta:
    chapter_id = _field(raw, "id", str, "chapter")
    attributes = _field(raw, "attributes", dict, "chapter")
    return ChapterMeta(
        id=chapter_id,
        chapter_number=_optional_text(attributes, "chapter", "chapter"),
        volume_label=_optional_text(attributes, "volume", "chapter"),
        title=_optional_text(attributes, "title", "chapter"),
        language=_field(attributes, "translatedLanguage", str, "chapter"),
        publish_date=_parse_datetime(_optional_text(attributes, "publishAt", "chapter")),
        external_url=_optional_text(attributes, "externalUrl", "chapter"),
        group_ids=_group_ids(raw),
        pages=_page_count(attributes),
    )


def _parse_cover(raw: Any, manga_id: str) -> CoverMeta:
    cover_id = _field(raw, "id", str, "cover")
    attributes = _field(raw, "attributes", dict, "cover")
    return CoverMeta(
        id=cover_id,
        manga_id=manga_id,
        file_name=_field(attributes, "fileName", str, "cover"),
        volume_label=_optional_text(attributes, "volume", "cover"),
        locale=_optional_text(attributes, "locale", "cover"),
    )


def _segment(value: str) -> str:
    # Ids come from user input, so keep them from adding path segments to the request URL.
    return quote(value, safe="")


class MangaDexClient:
    """Rate-limited MangaDex API client; every failure surfaces as a MangaDexError subclass."""

    def __init__(
        self,
        role: Role,
        web_worker_count: int = 1,
        transport: httpx.AsyncBaseTransport | None = None,
        clock: Any = None,
    ) -> None:
        if role == "worker":
            rate = WORKER_RATE_PER_SECOND
        elif role == "web":
            if isinstance(web_worker_count, bool) or not isinstance(web_worker_count, int) or web_worker_count < 1:
                raise ValueError(f"web_worker_count must be a whole number of at least 1, got {web_worker_count!r}")
            # Each Web_Worker gets an equal share so the whole Web_Process stays within its budget.
            rate = WEB_PROCESS_RATE_PER_SECOND / web_worker_count
        else:
            raise ValueError(f"role must be 'worker' or 'web', got {role!r}")

        self.role = role
        self.rate = rate
        self._clock = clock if clock is not None else _SystemClock()
        self._limiter = _TokenBucket(rate, self._clock)
        self._http = httpx.AsyncClient(
            transport=transport,
            timeout=httpx.Timeout(REQUEST_TIMEOUT_SECONDS),
            headers={"User-Agent": USER_AGENT},
        )
        self._tag_cache: list[Tag] | None = None
        self._tag_cache_at = 0.0

    async def aclose(self) -> None:
        await self._http.aclose()

    # --- transport ------------------------------------------------------------

    def _rate_limit_delay(self, response: httpx.Response) -> float:
        retry_after = response.headers.get("Retry-After")
        if retry_after:
            try:
                return max(0.0, float(retry_after))
            except ValueError:
                try:
                    return max(0.0, parsedate_to_datetime(retry_after).timestamp() - self._clock.time())
                except (TypeError, ValueError):
                    pass
        # MangaDex sends the Unix time at which the limit resets.
        reset_at = response.headers.get("X-RateLimit-Retry-After")
        if reset_at:
            try:
                return max(0.0, float(reset_at) - self._clock.time())
            except ValueError:
                pass
        return DEFAULT_RATE_LIMIT_DELAY_SECONDS

    async def _send(self, url: str, path: str, params: Any = None) -> httpx.Response:
        rate_limit_retries = 0
        server_error_retries = 0
        while True:
            await self._limiter.acquire()
            try:
                # httpx times each phase separately; this bounds the whole exchange including the body.
                response = await asyncio.wait_for(
                    self._http.get(url, params=params), timeout=REQUEST_TIMEOUT_SECONDS
                )
            except (httpx.TimeoutException, asyncio.TimeoutError) as exc:
                logger.warning("MangaDex request %s timed out", path)
                raise MangaDexTimeoutError(f"MangaDex did not answer {path} within {REQUEST_TIMEOUT_SECONDS:g} s") from exc
            except httpx.HTTPError as exc:
                logger.warning("MangaDex request %s failed: %s", path, exc)
                raise MangaDexUnavailableError(f"MangaDex request {path} failed: {exc}") from exc

            status = response.status_code
            if status == 429:
                delay = self._rate_limit_delay(response)
                # Rate-limit headers count whole seconds, so a reset time read against a fractional clock
                # can come out up to a second over a delay MangaDex meant to be within the cap.
                if rate_limit_retries >= MAX_RATE_LIMIT_RETRIES or math.floor(delay) > MAX_RATE_LIMIT_DELAY_SECONDS:
                    logger.warning("MangaDex rate limit on %s persisted (retry delay %.1f s)", path, delay)
                    raise MangaDexUnavailableError(f"MangaDex rate limit on {path}")
                rate_limit_retries += 1
                logger.info("MangaDex rate limit on %s; retrying in %.1f s", path, delay)
                await self._clock.asleep(delay)
                continue
            if status >= 500:
                if server_error_retries >= MAX_SERVER_ERROR_RETRIES:
                    logger.warning("MangaDex request %s kept failing with HTTP %s", path, status)
                    raise MangaDexUnavailableError(f"MangaDex answered {path} with HTTP {status}")
                server_error_retries += 1
                logger.info("MangaDex answered %s with HTTP %s; retrying", path, status)
                await self._clock.asleep(SERVER_ERROR_RETRY_DELAY_SECONDS)
                continue
            if status == 404:
                raise MangaDexNotFoundError(f"MangaDex has no resource at {path}")
            if not 200 <= status < 300:
                logger.warning("MangaDex answered %s with HTTP %s", path, status)
                raise MangaDexUnavailableError(f"MangaDex answered {path} with HTTP {status}")
            return response

    async def _get_parsed(self, path: str, params: Any, parse: Callable[[Any], T]) -> T:
        response = await self._send(API_BASE_URL + path, path, params)
        try:
            return parse(response.json())
        except (_Malformed, ValueError, TypeError, KeyError, AttributeError) as exc:
            logger.error(
                "MangaDex response for %s (HTTP %s) did not match the expected structure: %s",
                path, response.status_code, exc,
            )
            raise MangaDexDataError(
                f"unexpected MangaDex response for {path}", path=path, status=response.status_code
            ) from exc

    # --- API ------------------------------------------------------------------

    @staticmethod
    def _search_page(offset: int, limit: int) -> Callable[[Any], SearchPage]:
        def parse(payload: Any) -> SearchPage:
            items = [_parse_manga(raw) for raw in _collection(payload, "manga list")]
            page_offset = payload.get("offset", offset)
            page_limit = payload.get("limit", limit)
            return SearchPage(
                items=items,
                total=_total(payload, "manga list"),
                offset=_expect(page_offset, int, "manga list.offset"),
                limit=_expect(page_limit, int, "manga list.limit"),
            )

        return parse

    async def search_title(
        self,
        query: str,
        offset: int,
        limit: int,
        tags: list[str] | None = None,
        statuses: list[str] | None = None,
    ) -> SearchPage:
        params: list[tuple[str, Any]] = [
            ("title", query),
            ("offset", offset),
            ("limit", limit),
            ("order[relevance]", "desc"),
            *(("includes[]", include) for include in MANGA_INCLUDES),
        ]
        if tags:
            params += [("includedTags[]", tag) for tag in tags]
            params.append(("includedTagsMode", "AND"))
        if statuses:
            params += [("status[]", status) for status in statuses]
        return await self._get_parsed("/manga", params, self._search_page(offset, limit))

    async def search_author(self, query: str, offset: int, limit: int) -> SearchPage:
        authors = await self._get_parsed(
            "/author",
            [("name", query), ("limit", AUTHOR_LOOKUP_LIMIT)],
            lambda payload: [
                (_field(raw, "id", str, "author"), _field(raw, "attributes", dict, "author").get("name"))
                for raw in _collection(payload, "author list")
            ],
        )
        if not authors:
            return SearchPage(items=[], total=0, offset=offset, limit=limit)
        # The manga filter takes one creator, so prefer an exact name match over MangaDex's first hit.
        wanted = query.strip().casefold()
        author_id = next(
            (aid for aid, name in authors if isinstance(name, str) and name.strip().casefold() == wanted),
            authors[0][0],
        )
        params: list[tuple[str, Any]] = [
            ("authorOrArtist", author_id),
            ("offset", offset),
            ("limit", limit),
            *(("includes[]", include) for include in MANGA_INCLUDES),
        ]
        return await self._get_parsed("/manga", params, self._search_page(offset, limit))

    async def get_manga(self, manga_id: str) -> MangaMeta:
        params = [("includes[]", include) for include in MANGA_INCLUDES]
        return await self._get_parsed(
            f"/manga/{_segment(manga_id)}", params, lambda payload: _parse_manga(_entity(payload, "manga"))
        )

    async def get_random_manga(self) -> MangaMeta:
        # No contentRating[] is sent, so MangaDex's default ratings apply as in the title search.
        params = [("includes[]", include) for include in MANGA_INCLUDES]
        return await self._get_parsed(
            "/manga/random", params, lambda payload: _parse_manga(_entity(payload, "random manga"))
        )

    async def _chapter_feed(self, manga_id: str, language: str, external: bool) -> list[ChapterMeta]:
        path = f"/manga/{_segment(manga_id)}/feed"
        chapters: list[ChapterMeta] = []
        offset = 0
        while True:
            params: list[tuple[str, Any]] = [
                ("translatedLanguage[]", language),
                ("includeExternalUrl", 1 if external else 0),
                ("offset", offset),
                ("limit", CHAPTER_PAGE_SIZE),
                ("order[volume]", "asc"),
                ("order[chapter]", "asc"),
                *(("contentRating[]", rating) for rating in ALL_CONTENT_RATINGS),
            ]
            page, total = await self._get_parsed(
                path,
                params,
                lambda payload: (
                    [_parse_chapter(raw) for raw in _collection(payload, "chapter feed")],
                    _total(payload, "chapter feed"),
                ),
            )
            # Checked here too, so a response that ignores the filter cannot mix the two kinds.
            chapters.extend(chapter for chapter in page if (chapter.external_url is not None) == external)
            offset += len(page)
            if not page or offset >= total:
                return chapters

    async def get_chapters(self, manga_id: str, language: str) -> list[ChapterMeta]:
        return await self._chapter_feed(manga_id, language, external=False)

    async def get_external_chapters(self, manga_id: str, language: str) -> list[ChapterMeta]:
        return await self._chapter_feed(manga_id, language, external=True)

    async def count_hosted_chapters(self, manga_id: str, language: str) -> int:
        params: list[tuple[str, Any]] = [
            ("translatedLanguage[]", language),
            ("includeExternalUrl", 0),
            ("limit", 0),
            *(("contentRating[]", rating) for rating in ALL_CONTENT_RATINGS),
        ]

        def parse(payload: Any) -> int:
            _collection(payload, "chapter feed")
            return _total(payload, "chapter feed")

        return await self._get_parsed(f"/manga/{_segment(manga_id)}/feed", params, parse)

    async def get_covers(self, manga_id: str) -> list[CoverMeta]:
        covers: list[CoverMeta] = []
        offset = 0
        while True:
            params: list[tuple[str, Any]] = [
                ("manga[]", manga_id),
                ("offset", offset),
                ("limit", COVER_PAGE_SIZE),
                ("order[volume]", "asc"),
            ]
            page, total = await self._get_parsed(
                "/cover",
                params,
                lambda payload: (
                    [_parse_cover(raw, manga_id) for raw in _collection(payload, "cover list")],
                    _total(payload, "cover list"),
                ),
            )
            covers.extend(page)
            offset += len(page)
            if not page or offset >= total:
                return covers

    async def fetch_cover_bytes(self, manga_id: str, file_name: str, size: int | None = None) -> bytes:
        if size is not None and size not in COVER_SIZES:
            raise ValueError(f"cover size must be None or one of {COVER_SIZES}, got {size!r}")
        name = file_name if size is None else f"{file_name}.{size}.jpg"
        path = f"/covers/{_segment(manga_id)}/{_segment(name)}"
        response = await self._send(UPLOADS_BASE_URL + path, path)
        return response.content

    async def list_tags(self) -> list[Tag]:
        now = self._clock.monotonic()
        if self._tag_cache is not None and now - self._tag_cache_at < TAG_CACHE_SECONDS:
            return list(self._tag_cache)
        tags = await self._get_parsed(
            "/manga/tag", None, lambda payload: [_parse_tag(raw) for raw in _collection(payload, "tag list")]
        )
        self._tag_cache = tags
        self._tag_cache_at = now
        return list(tags)

