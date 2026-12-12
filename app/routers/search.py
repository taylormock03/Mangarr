"""MangaDex search pages and HTMX partials."""
from __future__ import annotations

import logging
import math
from dataclasses import dataclass
from typing import Any, Optional
from urllib.parse import quote, urlencode

from fastapi import APIRouter, Depends, Query, Request
from fastapi import Path as PathParam
from fastapi.responses import FileResponse, Response

from app import MANGADEX_UNAVAILABLE_MESSAGE, STATIC_DIR, render
from app.constants import MANGA_DETAIL, SEARCH
from app.dependencies import current_user, get_services, get_settings, is_htmx
from app.validators import SEARCH_QUERY_MAX, STATUSES, ValidationError, is_uuid
from services.errors import MangaDexError
from services.interfaces import AppServices, SettingsSnapshot, Tag
from services.library_common import display_title
from services.search_service import PAGE_SIZE, RESULT_WINDOW, SearchResult, SearchResults, SearchService

logger = logging.getLogger(__name__)

router = APIRouter()

SEARCH_RESULTS = "/search/results"
SEARCH_RANDOM = "/search/random"
SEARCH_COVER = "/search/covers/{manga_id}/{file_name}"
SEARCH_HOSTED = "/search/hosted-chapters/{manga_id}"
HOSTED_MARKER_TEMPLATE = "search/_hosted_marker.html"

MODES = {"title": "Title", "author": "Author or artist"}
DEFAULT_MODE = "title"
DESCRIPTION_LENGTH = 300
# MangaDex's own tag groups, in the order the form lists them.
TAG_GROUPS = {"genre": "Genres", "theme": "Themes", "format": "Formats", "content": "Content"}

PLACEHOLDER_COVER = STATIC_DIR / "images" / "cover-placeholder.svg"
PLACEHOLDER_COVER_URL = "/static/images/cover-placeholder.svg"
RESULTS_TARGET = "#search-results"


@dataclass(frozen=True)
class SearchQuery:
    q: str = ""
    mode: str = DEFAULT_MODE
    tags: tuple[str, ...] = ()
    statuses: tuple[str, ...] = ()

    def params(self, page: int = 1) -> list[tuple[str, str]]:
        params = [("q", self.q)]
        if self.mode != DEFAULT_MODE:
            params.append(("mode", self.mode))
        params += [("tag", value) for value in self.tags]
        params += [("status", value) for value in self.statuses]
        if page > 1:
            params.append(("page", str(page)))
        return params

    def url(self, path: str, page: int = 1) -> str:
        return path + "?" + urlencode(self.params(page))


@dataclass(frozen=True)
class ResultView:
    mangadex_id: str
    title: str
    authors: str
    status: Optional[str]
    year: Optional[int]
    description: str
    cover_url: str
    library_url: Optional[str]
    language: str
    no_hosted_chapters: bool
    # Set when the search result cannot tell; the result then asks for the marker after the page loads.
    hosted_check_url: Optional[str]


def _unique(values: list[str]) -> tuple[str, ...]:
    return tuple(dict.fromkeys(value.strip() for value in values if value.strip()))


def _parse_query(q: str, mode: str, tags: list[str], statuses: list[str]) -> SearchQuery:
    mode = mode.strip() or DEFAULT_MODE
    if mode not in MODES:
        raise ValidationError("mode", f"Unknown search type: {mode}")
    if mode == "author":
        # MangaDex's author search cannot be filtered, so filters would silently do nothing.
        return SearchQuery(q=q, mode=mode)
    return SearchQuery(q=q, mode=mode, tags=_unique(tags), statuses=_unique(statuses))


def _raw_query(q: str, mode: str, tags: list[str], statuses: list[str]) -> SearchQuery:
    # Keeps the submitted values in the form when they fail validation.
    return SearchQuery(q=q, mode=mode.strip(), tags=_unique(tags), statuses=_unique(statuses))


def _parse_page(raw: str) -> int:
    raw = raw.strip()
    if not raw:
        return 1
    if not raw.isascii() or not raw.isdigit() or int(raw) < 1:
        raise ValidationError("page", "Page must be a whole number of 1 or more.")
    return int(raw)


def _snippet(description: str) -> str:
    text = " ".join((description or "").split())
    if len(text) <= DESCRIPTION_LENGTH:
        return text
    return text[:DESCRIPTION_LENGTH].rstrip() + "…"


def _cover_url(result: SearchResult) -> str:
    file_name = result.meta.cover_file_name
    if not file_name:
        return PLACEHOLDER_COVER_URL
    return SEARCH_COVER.format(manga_id=quote(result.meta.id, safe=""), file_name=quote(file_name, safe=""))


def _result_view(result: SearchResult, settings: SettingsSnapshot) -> ResultView:
    meta = result.meta
    language = settings.preferred_language
    # A language MangaDex does not list has no chapters at all, so it needs no lookup.
    no_hosted = meta.available_languages is not None and language not in meta.available_languages
    return ResultView(
        mangadex_id=meta.id,
        title=display_title(meta, settings) or meta.id,
        authors=", ".join(meta.authors),
        status=meta.status,
        year=meta.year,
        description=_snippet(meta.description),
        cover_url=_cover_url(result),
        library_url=MANGA_DETAIL.format(manga_id=result.library_id) if result.in_library else None,
        language=language,
        no_hosted_chapters=no_hosted,
        hosted_check_url=None if no_hosted else SEARCH_HOSTED.format(manga_id=quote(meta.id, safe="")),
    )


def _tag_groups(tags: list[Tag]) -> list[tuple[str, list[Tag]]]:
    grouped: dict[str, list[Tag]] = {}
    for tag in tags:
        grouped.setdefault(tag.group, []).append(tag)
    order = list(TAG_GROUPS) + sorted(set(grouped) - set(TAG_GROUPS))
    return [
        (TAG_GROUPS.get(group, group.capitalize() or "Other"), sorted(grouped[group], key=lambda t: t.name.casefold()))
        for group in order
        if group in grouped
    ]


async def _search(
    request: Request, services: AppServices, query: SearchQuery, page: int
) -> SearchResults:
    user = current_user(request)
    service = SearchService(services.mangadex_client)
    user_id = user.id if user is not None else None
    if query.mode == "author":
        return await service.search_author(query.q, page, user_id=user_id)
    return await service.search_title(
        query.q, page, tags=list(query.tags), statuses=list(query.statuses), user_id=user_id
    )


def _results_context(query: SearchQuery, results: SearchResults, settings: SettingsSnapshot) -> dict[str, Any]:
    reachable = min(results.total, RESULT_WINDOW)
    return {
        "query": query,
        "results": results,
        "items": [_result_view(item, settings) for item in results.items],
        "page_count": max(1, math.ceil(reachable / PAGE_SIZE)),
        "search_url": SEARCH,
        "results_url": SEARCH_RESULTS,
    }


def _log_mangadex_failure(request: Request, exc: MangaDexError) -> None:
    logger.warning("MangaDex request failed on %s %s: %s", request.method, request.url.path, exc)


_Q_DESCRIPTION = (
    f"The title, or the author or artist name, to look for on MangaDex, 1 to {SEARCH_QUERY_MAX} characters."
)
_MODE_DESCRIPTION = (
    "\"title\" matches manga titles and alternative titles; \"author\" finds every manga by a matching author or "
    "artist. Empty means title."
)
_TAG_DESCRIPTION = (
    "MangaDex tag ids, repeated once per tag, so users can narrow a title search to manga that carry every "
    "selected tag. Ignored for author searches."
)
_STATUS_DESCRIPTION = (
    "Publication statuses (ongoing, completed, hiatus or cancelled), repeated once per status, so users can "
    "narrow a title search to manga with any of them. Ignored for author searches."
)
_PAGE_DESCRIPTION = "Page of 20 results to show, starting at 1, for searches with more results than one page."


async def _page_context(request: Request, services: AppServices, query: SearchQuery) -> dict[str, Any]:
    context: dict[str, Any] = {
        "query": query,
        "modes": MODES,
        "statuses": STATUSES,
        "tag_groups": [],
        "tags_unavailable": False,
        "errors": {},
        "error": None,
        "results": None,
        "items": [],
        "search_url": SEARCH,
        "results_url": SEARCH_RESULTS,
        "random_url": SEARCH_RANDOM,
        "query_max": SEARCH_QUERY_MAX,
    }
    try:
        context["tag_groups"] = _tag_groups(await services.mangadex_client.list_tags())
    except MangaDexError as exc:
        # Searching without tag filters can still work, so the page is served without them.
        _log_mangadex_failure(request, exc)
        context["tags_unavailable"] = True
    return context


@router.get(
    SEARCH,
    summary="Search page",
    description=(
        "Lets users find manga on MangaDex by title or by author, so they can add them to the Library one at a "
        "time or select several for a bulk add. Without a query it shows only the search form."
    ),
)
async def search_page(
    request: Request,
    q: Optional[str] = Query(None, description=_Q_DESCRIPTION),
    mode: str = Query("", description=_MODE_DESCRIPTION),
    tag: list[str] = Query([], description=_TAG_DESCRIPTION),
    status: list[str] = Query([], description=_STATUS_DESCRIPTION),
    page: str = Query("", description=_PAGE_DESCRIPTION),
    services: AppServices = Depends(get_services),
    settings: SettingsSnapshot = Depends(get_settings),
) -> Response:
    context = await _page_context(request, services, _raw_query(q or "", mode, tag, status))
    status_code = 200
    if q is not None:
        try:
            query = _parse_query(q, mode, tag, status)
            context["query"] = query
            results = await _search(request, services, query, _parse_page(page))
            context.update(_results_context(query, results, settings))
        except ValidationError as exc:
            context["errors"] = {exc.field: exc.message}
            context["error"] = exc.message
            status_code = 422
        except MangaDexError as exc:
            _log_mangadex_failure(request, exc)
            context["error"] = MANGADEX_UNAVAILABLE_MESSAGE
            status_code = 503
    return render(request, "search/index.html", context, status_code=status_code)


@router.get(
    SEARCH_RESULTS,
    summary="Search results",
    description=(
        "The results list of the search page, loaded in place when users search or change pages so the form "
        "and their bulk-add selection stay on screen."
    ),
)
async def search_results(
    request: Request,
    q: str = Query("", description=_Q_DESCRIPTION),
    mode: str = Query("", description=_MODE_DESCRIPTION),
    tag: list[str] = Query([], description=_TAG_DESCRIPTION),
    status: list[str] = Query([], description=_STATUS_DESCRIPTION),
    page: str = Query("", description=_PAGE_DESCRIPTION),
    services: AppServices = Depends(get_services),
    settings: SettingsSnapshot = Depends(get_settings),
) -> Response:
    try:
        query = _parse_query(q, mode, tag, status)
        current_page = _parse_page(page)
        results = await _search(request, services, query, current_page)
    except ValidationError as exc:
        return _results_error(request, exc.message, 422)
    except MangaDexError as exc:
        _log_mangadex_failure(request, exc)
        return _results_error(request, MANGADEX_UNAVAILABLE_MESSAGE, 503)
    return render(
        request,
        "search/_results.html",
        _results_context(query, results, settings),
        # The address bar follows the results so reloads and shared links show the same search.
        headers={"HX-Push-Url": query.url(SEARCH, current_page)},
    )


@router.get(
    SEARCH_RANDOM,
    summary="Random manga",
    description=(
        "A few random manga from MangaDex with chapters in the preferred language, shown in the search results "
        "so users can discover manga they would not have searched for and add the ones they like. Nothing is "
        "added until users choose Add."
    ),
)
async def random_manga(
    request: Request,
    services: AppServices = Depends(get_services),
    settings: SettingsSnapshot = Depends(get_settings),
) -> Response:
    service = SearchService(services.mangadex_client)
    query = SearchQuery()
    if is_htmx(request):
        try:
            results = await service.random_manga(settings.preferred_language)
        except MangaDexError as exc:
            _log_mangadex_failure(request, exc)
            return _results_error(request, MANGADEX_UNAVAILABLE_MESSAGE, 503)
        # No HX-Push-Url: reloading a random pick would show different manga anyway.
        return render(request, "search/_results.html", _results_context(query, results, settings))
    context = await _page_context(request, services, query)
    status_code = 200
    try:
        results = await service.random_manga(settings.preferred_language)
        context.update(_results_context(query, results, settings))
    except MangaDexError as exc:
        _log_mangadex_failure(request, exc)
        context["error"] = MANGADEX_UNAVAILABLE_MESSAGE
        status_code = 503
    return render(request, "search/index.html", context, status_code=status_code)


def _results_error(request: Request, message: str, status_code: int) -> Response:
    headers = None
    if is_htmx(request):
        # Errors default to the notification area; the message belongs where the results would be.
        headers = {"HX-Retarget": RESULTS_TARGET, "HX-Reswap": "innerHTML"}
    return render(request, "search/_results.html", {"error": message}, status_code=status_code, headers=headers)


@router.get(
    SEARCH_COVER,
    summary="Search result cover",
    description=(
        "Cover thumbnails for the search results, served by Mangarr so the browser never loads images from "
        "MangaDex. Covers that cannot be fetched get a placeholder image."
    ),
)
async def search_cover(
    manga_id: str = PathParam(description="MangaDex_ID of the manga whose cover a search result shows."),
    file_name: str = PathParam(description="MangaDex file name of the cover, as listed with the search result."),
    services: AppServices = Depends(get_services),
) -> Response:
    path = await services.cover_cache.get_thumbnail(manga_id, file_name)
    if path is None or not path.is_file():
        return FileResponse(PLACEHOLDER_COVER, media_type="image/svg+xml")
    return FileResponse(path)


@router.get(
    SEARCH_HOSTED,
    summary="Hosted chapters marker",
    description=(
        "Loaded by each search result after the results appear, so users can see before adding a manga that "
        "MangaDex hosts none of its chapters in the preferred language, for example when they are only "
        "published on the publisher's site."
    ),
)
async def search_hosted_chapters(
    request: Request,
    manga_id: str = PathParam(description="MangaDex_ID of the manga a search result shows."),
    services: AppServices = Depends(get_services),
    settings: SettingsSnapshot = Depends(get_settings),
) -> Response:
    if not is_uuid(manga_id):
        return Response(status_code=404)
    language = settings.preferred_language
    try:
        count = await services.mangadex_client.count_hosted_chapters(manga_id, language)
    except MangaDexError as exc:
        # The marker is a hint; without an answer the result simply shows none.
        _log_mangadex_failure(request, exc)
        return Response("")
    return render(request, HOSTED_MARKER_TEMPLATE, {"no_hosted_chapters": count == 0, "language": language})
