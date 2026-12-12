"""Unit tests for the MangaDex_Client and the cover cache it feeds, over a mocked transport."""
import asyncio
import logging

import httpx
import pytest

from services import mangadex_client
from services.cover_cache import CoverCache
from services.errors import (
    MangaDexDataError,
    MangaDexNotFoundError,
    MangaDexTimeoutError,
    MangaDexUnavailableError,
)
from services.mangadex_client import (
    MANGARR_VERSION,
    REQUEST_TIMEOUT_SECONDS,
    TAG_CACHE_SECONDS,
    MangaDexClient,
)
from tests.fakes import MangaDexMock, mangadex_collection, mangadex_entity, mangadex_error
from tests.fixtures.mangadex_feeds import (
    HOSTED_2_2,
    HOSTED_GROUP_ID,
    HOSTED_ONE_PIECE,
    MANGA_UP_FEED,
    MANGA_UP_FIRST_URL,
    MANGA_UP_GROUP_ID,
    MANGA_UP_MANGA_ID,
    feed_route,
)

MANGA_ID = "11111111-1111-1111-1111-111111111111"
COVER_FILE = "cover.png"
THUMBNAIL_PATH = f"/covers/{MANGA_ID}/{COVER_FILE}.256.jpg"


def _manga(manga_id=MANGA_ID, title="Blue Sky"):
    return {
        "id": manga_id,
        "type": "manga",
        "attributes": {"title": {"en": title}, "originalLanguage": "ja", "status": "ongoing", "tags": []},
        "relationships": [],
    }


def _tag(tag_id, name):
    return {"id": tag_id, "type": "tag", "attributes": {"name": {"en": name}, "group": "genre"}}


@pytest.fixture
async def make_client(fake_clock):
    clients = []

    def make(routes=None, role="worker"):
        mock = MangaDexMock(routes)
        client = MangaDexClient(role, transport=mock.transport, clock=fake_clock)
        clients.append(client)
        return client, mock

    yield make
    for client in clients:
        await client.aclose()


# --- User-Agent ------------------------------------------------------------------


@pytest.mark.parametrize("role", ["worker", "web"])
async def test_api_requests_send_a_user_agent_naming_mangarr_and_its_version(make_client, role):
    client, mock = make_client({("GET", f"/manga/{MANGA_ID}"): mangadex_entity(_manga())}, role=role)

    await client.get_manga(MANGA_ID)

    (request,) = mock.requests
    user_agent = request.headers["User-Agent"]
    assert "Mangarr" in user_agent
    assert MANGARR_VERSION in user_agent


async def test_cover_downloads_send_the_same_user_agent(make_client):
    client, mock = make_client({("GET", THUMBNAIL_PATH): httpx.Response(200, content=b"jpeg")})

    await client.fetch_cover_bytes(MANGA_ID, COVER_FILE, 256)

    (request,) = mock.requests
    assert request.url.host == "uploads.mangadex.org"
    assert request.headers["User-Agent"] == f"Mangarr/{MANGARR_VERSION}"


# --- timeouts --------------------------------------------------------------------


async def test_requests_are_given_a_ten_second_timeout(make_client):
    client, mock = make_client({("GET", "/manga/tag"): mangadex_collection([])})

    await client.list_tags()

    assert REQUEST_TIMEOUT_SECONDS == 10.0
    (request,) = mock.requests
    assert request.extensions["timeout"] == {"connect": 10.0, "read": 10.0, "write": 10.0, "pool": 10.0}


@pytest.mark.parametrize("failure", [httpx.ConnectTimeout, httpx.ReadTimeout, httpx.PoolTimeout])
async def test_transport_timeouts_are_reported_as_timeout_errors_without_retrying(make_client, failure):
    client, mock = make_client({("GET", f"/manga/{MANGA_ID}"): failure})

    with pytest.raises(MangaDexTimeoutError):
        await client.get_manga(MANGA_ID)

    assert len(mock.requests) == 1


async def test_a_response_that_never_completes_is_aborted_and_reported_as_a_timeout(make_client, monkeypatch):
    # Shrinks the overall deadline so the test does not wait the real 10 seconds.
    monkeypatch.setattr(mangadex_client, "REQUEST_TIMEOUT_SECONDS", 0.05)
    cancelled = asyncio.Event()

    async def stall(request):
        try:
            await asyncio.sleep(30)
        except asyncio.CancelledError:
            cancelled.set()
            raise
        return httpx.Response(200, json=mangadex_entity(_manga()))

    client, _ = make_client({("GET", f"/manga/{MANGA_ID}"): stall})

    with pytest.raises(MangaDexTimeoutError):
        await asyncio.wait_for(client.get_manga(MANGA_ID), timeout=5)

    assert cancelled.is_set()


# --- malformed responses ---------------------------------------------------------


@pytest.mark.parametrize(
    "response",
    [
        pytest.param(httpx.Response(200, content=b"<html>maintenance</html>"), id="not-json"),
        pytest.param(httpx.Response(200, content=b'{"result": "ok", "data": '), id="truncated-json"),
        pytest.param([{"id": MANGA_ID}], id="array-instead-of-object"),
        pytest.param({"result": "error", "data": _manga()}, id="result-not-ok"),
        pytest.param({"result": "ok"}, id="no-data"),
        pytest.param({"result": "ok", "data": [_manga()]}, id="data-wrong-type"),
        pytest.param(mangadex_entity({"attributes": {"title": {"en": "Blue Sky"}}}), id="no-id"),
        pytest.param(mangadex_entity({"id": MANGA_ID, "attributes": "Blue Sky"}), id="attributes-wrong-type"),
        pytest.param(
            mangadex_entity({**_manga(), "attributes": {**_manga()["attributes"], "year": "2001"}}),
            id="year-wrong-type",
        ),
    ],
)
async def test_malformed_manga_responses_raise_a_data_error_and_log_path_and_status(make_client, caplog, response):
    path = f"/manga/{MANGA_ID}"
    client, _ = make_client({("GET", path): response})

    with caplog.at_level(logging.ERROR, logger="services.mangadex_client"):
        with pytest.raises(MangaDexDataError) as caught:
            await client.get_manga(MANGA_ID)

    assert caught.value.path == path
    assert caught.value.status == 200
    logged = [record.getMessage() for record in caplog.records if record.levelno >= logging.ERROR]
    assert any(path in message and "200" in message for message in logged)


@pytest.mark.parametrize(
    "body",
    [
        pytest.param({"result": "ok", "data": [], "offset": 0, "limit": 20}, id="no-total"),
        pytest.param({**mangadex_collection([]), "total": "many"}, id="total-wrong-type"),
        pytest.param(mangadex_collection(["not a manga"]), id="item-wrong-type"),
    ],
)
async def test_malformed_search_pages_raise_a_data_error(make_client, body):
    client, _ = make_client({("GET", "/manga"): body})

    with pytest.raises(MangaDexDataError) as caught:
        await client.search_title("blue", 0, 20)

    assert caught.value.path == "/manga"


async def test_a_malformed_tag_list_raises_a_data_error(make_client):
    client, _ = make_client({("GET", "/manga/tag"): mangadex_collection([{"type": "tag", "attributes": {}}])})

    with pytest.raises(MangaDexDataError) as caught:
        await client.list_tags()

    assert caught.value.path == "/manga/tag"


# --- 404 mapping -----------------------------------------------------------------


async def test_a_missing_manga_raises_not_found_without_retrying(make_client):
    client, mock = make_client({("GET", f"/manga/{MANGA_ID}"): mangadex_error(404, "Manga not found")})

    with pytest.raises(MangaDexNotFoundError):
        await client.get_manga(MANGA_ID)

    assert len(mock.requests) == 1


async def test_a_missing_chapter_feed_raises_not_found(make_client):
    client, _ = make_client({("GET", f"/manga/{MANGA_ID}/feed"): mangadex_error(404)})

    with pytest.raises(MangaDexNotFoundError):
        await client.get_chapters(MANGA_ID, "en")


async def test_a_missing_cover_image_raises_not_found(make_client):
    client, _ = make_client({("GET", THUMBNAIL_PATH): httpx.Response(404, content=b"")})

    with pytest.raises(MangaDexNotFoundError):
        await client.fetch_cover_bytes(MANGA_ID, COVER_FILE, 256)


async def test_other_client_errors_are_not_reported_as_not_found(make_client):
    client, _ = make_client({("GET", f"/manga/{MANGA_ID}"): mangadex_error(400, "Bad request")})

    with pytest.raises(MangaDexUnavailableError):
        await client.get_manga(MANGA_ID)


# --- tag cache -------------------------------------------------------------------


async def test_the_tag_list_is_served_from_cache_for_24_hours(make_client, fake_clock):
    client, mock = make_client({("GET", "/manga/tag"): mangadex_collection([_tag("t1", "Action")])})

    first = await client.list_tags()
    fake_clock.advance(TAG_CACHE_SECONDS - 1)
    second = await client.list_tags()

    assert TAG_CACHE_SECONDS == 24 * 60 * 60
    assert [tag.name for tag in first] == ["Action"]
    assert second == first
    assert len(mock.requests_to("/manga/tag")) == 1


async def test_the_tag_list_is_fetched_again_once_the_cache_expires(make_client, fake_clock):
    client, mock = make_client(
        {
            ("GET", "/manga/tag"): (
                mangadex_collection([_tag("t1", "Action")]),
                mangadex_collection([_tag("t1", "Action"), _tag("t2", "Romance")]),
            )
        }
    )

    await client.list_tags()
    fake_clock.advance(TAG_CACHE_SECONDS)
    refreshed = await client.list_tags()
    again = await client.list_tags()

    assert [tag.id for tag in refreshed] == ["t1", "t2"]
    assert again == refreshed
    assert len(mock.requests_to("/manga/tag")) == 2


async def test_callers_cannot_change_the_cached_tag_list(make_client):
    client, _ = make_client({("GET", "/manga/tag"): mangadex_collection([_tag("t1", "Action")])})

    (await client.list_tags()).clear()

    assert [tag.id for tag in await client.list_tags()] == ["t1"]


async def test_a_failed_refresh_after_expiry_reports_the_error(make_client, fake_clock):
    client, mock = make_client(
        {("GET", "/manga/tag"): (mangadex_collection([_tag("t1", "Action")]), mangadex_error(400))}
    )

    await client.list_tags()
    fake_clock.advance(TAG_CACHE_SECONDS)

    with pytest.raises(MangaDexUnavailableError):
        await client.list_tags()
    assert len(mock.requests_to("/manga/tag")) == 2


# --- cover cache failure ---------------------------------------------------------


def _cached_files(data_dir):
    return sorted(path for path in data_dir.rglob("*") if path.is_file())


@pytest.mark.parametrize(
    "response",
    [
        pytest.param(httpx.Response(404, content=b""), id="not-found"),
        pytest.param(httpx.Response(503, content=b""), id="server-error"),
        pytest.param(mangadex_error(429, headers={"Retry-After": "600"}), id="rate-limited"),
        pytest.param(httpx.ConnectError, id="unreachable"),
        pytest.param(httpx.ReadTimeout, id="timeout"),
        pytest.param(httpx.Response(200, content=b""), id="empty-image"),
    ],
)
async def test_a_failed_thumbnail_fetch_gives_no_path_and_leaves_no_file(make_client, tmp_dir, response):
    client, mock = make_client({("GET", THUMBNAIL_PATH): response}, role="web")
    cache = CoverCache(client, tmp_dir)

    assert await cache.get_thumbnail(MANGA_ID, COVER_FILE) is None
    assert mock.requests_to(THUMBNAIL_PATH)
    assert _cached_files(tmp_dir) == []


async def test_a_failed_thumbnail_fetch_is_retried_on_the_next_request(make_client, tmp_dir):
    client, mock = make_client(
        {("GET", THUMBNAIL_PATH): (httpx.Response(404, content=b""), httpx.Response(200, content=b"jpeg"))},
        role="web",
    )
    cache = CoverCache(client, tmp_dir)

    assert await cache.get_thumbnail(MANGA_ID, COVER_FILE) is None
    path = await cache.get_thumbnail(MANGA_ID, COVER_FILE)

    assert path is not None
    assert path.read_bytes() == b"jpeg"
    assert _cached_files(tmp_dir) == [path]
    assert len(mock.requests_to(THUMBNAIL_PATH)) == 2


@pytest.mark.parametrize(
    ("manga_id", "file_name"),
    [("not-a-uuid", COVER_FILE), (MANGA_ID, "../secret.png"), (MANGA_ID, ".hidden.png"), (MANGA_ID, "")],
)
async def test_unsafe_thumbnail_requests_give_no_path_without_calling_mangadex(
    make_client, tmp_dir, manga_id, file_name
):
    client, mock = make_client(role="web")
    cache = CoverCache(client, tmp_dir)

    assert await cache.get_thumbnail(manga_id, file_name) is None
    assert mock.requests == []
    assert _cached_files(tmp_dir) == []


# --- external chapters -----------------------------------------------------------


def _feed_params(mock, manga_id):
    return [request.url.params for request in mock.requests_to(f"/manga/{manga_id}/feed")]


async def test_the_chapter_feed_asks_mangadex_to_leave_out_external_chapters(make_client):
    client, mock = make_client({("GET", f"/manga/{MANGA_ID}/feed"): mangadex_collection([])})

    await client.get_chapters(MANGA_ID, "en")

    (params,) = _feed_params(mock, MANGA_ID)
    assert params["includeExternalUrl"] == "0"


async def test_external_chapters_in_the_feed_are_not_returned_as_chapters(make_client):
    # Served whatever the query says, as an older API or a cache might.
    client, _ = make_client(
        {("GET", f"/manga/{MANGA_UP_MANGA_ID}/feed"): mangadex_collection(MANGA_UP_FEED, limit=500)}
    )

    assert await client.get_chapters(MANGA_UP_MANGA_ID, "en") == []


async def test_external_chapters_are_fetched_with_their_link_and_groups(make_client):
    client, mock = make_client(
        {("GET", f"/manga/{MANGA_UP_MANGA_ID}/feed"): feed_route([*MANGA_UP_FEED, HOSTED_2_2])}
    )

    chapters = await client.get_external_chapters(MANGA_UP_MANGA_ID, "en")

    (params,) = _feed_params(mock, MANGA_UP_MANGA_ID)
    assert params["includeExternalUrl"] == "1"
    assert [chapter.id for chapter in chapters] == [item["id"] for item in MANGA_UP_FEED]
    assert chapters[0].external_url == MANGA_UP_FIRST_URL
    assert {chapter.group_ids for chapter in chapters} == {(MANGA_UP_GROUP_ID,)}


async def test_hosted_chapters_are_counted_without_fetching_them(make_client):
    feed = [HOSTED_ONE_PIECE, *MANGA_UP_FEED, HOSTED_2_2]
    client, mock = make_client({("GET", f"/manga/{MANGA_ID}/feed"): feed_route(feed)})

    count = await client.count_hosted_chapters(MANGA_ID, "en")

    (params,) = _feed_params(mock, MANGA_ID)
    assert params["limit"] == "0"
    assert params["includeExternalUrl"] == "0"
    assert params.get_list("translatedLanguage[]") == ["en"]
    assert count == 2


async def test_hosted_chapters_carry_their_scanlation_groups(make_client):
    client, _ = make_client({("GET", f"/manga/{MANGA_ID}/feed"): feed_route([HOSTED_ONE_PIECE])})

    (chapter,) = await client.get_chapters(MANGA_ID, "en")

    assert chapter.id == HOSTED_ONE_PIECE["id"]
    assert chapter.external_url is None
    assert chapter.group_ids == (HOSTED_GROUP_ID,)


async def test_a_chapter_with_a_malformed_relationship_raises_a_data_error(make_client):
    item = {**HOSTED_ONE_PIECE, "relationships": ["not an object"]}
    client, _ = make_client({("GET", f"/manga/{MANGA_ID}/feed"): mangadex_collection([item])})

    with pytest.raises(MangaDexDataError):
        await client.get_chapters(MANGA_ID, "en")


@pytest.mark.parametrize(
    ("languages", "expected"),
    [(["ja", "en"], ("ja", "en")), (None, None), ("missing", None)],
)
async def test_available_languages_are_read_from_the_manga(make_client, languages, expected):
    data = _manga()
    if languages != "missing":
        data["attributes"]["availableTranslatedLanguages"] = languages
    client, _ = make_client({("GET", f"/manga/{MANGA_ID}"): mangadex_entity(data)})

    meta = await client.get_manga(MANGA_ID)

    assert meta.available_languages == expected


async def test_available_languages_of_the_wrong_type_raise_a_data_error(make_client):
    data = _manga()
    data["attributes"]["availableTranslatedLanguages"] = "en"
    client, _ = make_client({("GET", f"/manga/{MANGA_ID}"): mangadex_entity(data)})

    with pytest.raises(MangaDexDataError):
        await client.get_manga(MANGA_ID)


async def test_a_random_manga_is_parsed_from_the_entity_response(make_client):
    data = _manga(title="Lucky Pick")
    data["attributes"]["availableTranslatedLanguages"] = ["en"]
    client, mock = make_client({("GET", "/manga/random"): mangadex_entity(data)}, role="web")

    meta = await client.get_random_manga()

    assert (meta.id, meta.title, meta.available_languages) == (MANGA_ID, "Lucky Pick", ("en",))
    (request,) = mock.requests_to("/manga/random")
    assert request.url.params.get_list("includes[]") == ["author", "artist", "cover_art"]
    assert "contentRating[]" not in request.url.params


@pytest.mark.parametrize(
    "body",
    [
        pytest.param(mangadex_collection([_manga()]), id="collection-instead-of-entity"),
        pytest.param({"result": "error", "data": _manga()}, id="result-not-ok"),
        pytest.param(mangadex_entity({"attributes": {"title": {"en": "Blue Sky"}}}), id="no-id"),
    ],
)
async def test_a_malformed_random_manga_response_raises_a_data_error(make_client, body):
    client, _ = make_client({("GET", "/manga/random"): body}, role="web")

    with pytest.raises(MangaDexDataError) as caught:
        await client.get_random_manga()

    assert caught.value.path == "/manga/random"


async def test_chapter_page_counts_are_read_from_the_feed(make_client):
    client, _ = make_client({("GET", f"/manga/{MANGA_ID}/feed"): feed_route([HOSTED_ONE_PIECE])})
    (chapter,) = await client.get_chapters(MANGA_ID, "en")
    assert chapter.pages == 14


async def test_a_chapter_without_a_page_count_has_none(make_client):
    attributes = {key: value for key, value in HOSTED_ONE_PIECE["attributes"].items() if key != "pages"}
    item = {**HOSTED_ONE_PIECE, "attributes": attributes}
    client, _ = make_client({("GET", f"/manga/{MANGA_ID}/feed"): mangadex_collection([item])})
    (chapter,) = await client.get_chapters(MANGA_ID, "en")
    assert chapter.pages is None


@pytest.mark.parametrize("pages", ["14", True, 14.5, -1])
async def test_a_page_count_of_the_wrong_type_raises_a_data_error(make_client, pages):
    item = {**HOSTED_ONE_PIECE, "attributes": {**HOSTED_ONE_PIECE["attributes"], "pages": pages}}
    client, _ = make_client({("GET", f"/manga/{MANGA_ID}/feed"): mangadex_collection([item])})
    with pytest.raises(MangaDexDataError):
        await client.get_chapters(MANGA_ID, "en")
