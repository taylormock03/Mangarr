"""Search page: full-page and HTMX responses, input rejection, covers and MangaDex failures."""
from __future__ import annotations

import asyncio
from html.parser import HTMLParser
from typing import Optional
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest

from app import MANGADEX_UNAVAILABLE_MESSAGE, STATIC_DIR, create_app
from app.constants import CSRF_HEADER_NAME, LIBRARY_ADD, LIBRARY_BULK_ADD, MANGA_DETAIL, SEARCH, SESSION_COOKIE_NAME
from app.routers.search import PLACEHOLDER_COVER_URL, SEARCH_COVER, SEARCH_HOSTED, SEARCH_RANDOM, SEARCH_RESULTS
from models.models import Manga, UserMangaSearch
from services import worker_requests
from services.cover_cache import CoverCache
from services.errors import (
    MangaDexDataError,
    MangaDexError,
    MangaDexNotFoundError,
    MangaDexTimeoutError,
    MangaDexUnavailableError,
)
from services.interfaces import AppServices, ChapterMeta, MangaMeta, Tag
from services.mangadex_client import MangaDexClient
from services.search_service import RANDOM_FEW_MESSAGE, RANDOM_NONE_MESSAGE
from tests.fakes import (
    FakeClock,
    FakeDownloadQueue,
    MangaDexMock,
    mangadex_collection,
    mangadex_entity,
    mangadex_error,
)
from tests.fixtures.web import TEST_SECRET_KEY, WebClient, create_signed_in_user

HTMX = {"HX-Request": "true"}
QUERY_RULE = "Search query must be 1 to 200 characters."
PLACEHOLDER_SVG = (STATIC_DIR / "images" / "cover-placeholder.svg").read_bytes()

SKY_ID = "11111111-1111-4111-8111-111111111111"
MOON_ID = "22222222-2222-4222-8222-222222222222"
STAR_ID = "33333333-3333-4333-8333-333333333333"

ACTION = Tag(id="aaaaaaaa-0000-4000-8000-000000000001", name="Action", group="genre")
ISEKAI = Tag(id="bbbbbbbb-0000-4000-8000-000000000002", name="Isekai", group="theme")

SKY = MangaMeta(
    id=SKY_ID,
    title="Blue Sky",
    titles={"en": "Blue Sky"},
    original_language="ja",
    description="word " * 100,
    status="ongoing",
    year=2020,
    authors=["Ann Author"],
    tags=[ACTION, ISEKAI],
    cover_file_name="sky.jpg",
)
MOON = MangaMeta(
    id=MOON_ID,
    title="Blue Moon",
    titles={"en": "Blue Moon"},
    original_language="en",
    description="Short.",
    status="completed",
    year=None,
    authors=[],
    tags=[ACTION],
    cover_file_name=None,
)
STAR = MangaMeta(
    id=STAR_ID,
    title="Blue Star",
    titles={"en": "Blue Star"},
    original_language="en",
    description="",
    status="hiatus",
    year=2001,
    authors=["Bea Artist"],
    tags=[],
    cover_file_name="star.png",
)


class _Elements(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.elements: list[tuple[str, dict[str, str]]] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, Optional[str]]]) -> None:
        self.elements.append((tag, {name: value or "" for name, value in attrs}))


def elements(html: str, tag: str, **attrs: str) -> list[dict[str, str]]:
    parser = _Elements()
    parser.feed(html)
    return [
        found for name, found in parser.elements
        if name == tag and all(found.get(key.replace("_", "-")) == value for key, value in attrs.items())
    ]


def results_area(page_html: str) -> str:
    # Everything the full page renders after the results container opens.
    return page_html.split('id="search-results"', 1)[1]


@pytest.fixture
def mangadex(web_services):
    client = web_services.mangadex_client
    client.tags = [ACTION, ISEKAI]
    for meta in (SKY, MOON, STAR):
        client.add_manga(meta)
    return client


@pytest.fixture
def moon_in_library(db_session_factory):
    with db_session_factory() as session:
        manga = Manga(mangadex_id=MOON_ID, title="Blue Moon")
        session.add(manga)
        session.commit()
        return manga.id


@pytest.fixture
def client(web_client, mangadex):
    return web_client()


def search_history(db_session_factory) -> list[UserMangaSearch]:
    with db_session_factory() as session:
        return session.query(UserMangaSearch).all()


# --- full page -------------------------------------------------------------------------------------------


def test_the_page_without_a_query_shows_only_the_form(client, mangadex):
    response = client.get(SEARCH)

    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/html")
    assert "<html" in response.text
    (form,) = elements(response.text, "form", role="search")
    assert form["action"] == SEARCH and form["method"] == "get"
    assert form["hx-get"] == SEARCH_RESULTS and form["hx-target"] == "#search-results"
    assert {box["value"] for box in elements(response.text, "input", type="checkbox", name="tag")} == {
        ACTION.id,
        ISEKAI.id,
    }
    assert {box["value"] for box in elements(response.text, "input", type="checkbox", name="status")} == {
        "ongoing",
        "completed",
        "hiatus",
        "cancelled",
    }
    assert "Results" not in results_area(response.text)
    assert mangadex.calls_to("search_title") == []


def test_a_full_page_search_renders_the_results_inside_the_page(client, mangadex, moon_in_library):
    response = client.get(SEARCH, params={"q": "blue"})

    assert response.status_code == 200
    assert "<html" in response.text
    (search_box,) = elements(response.text, "input", name="q")
    assert search_box["value"] == "blue"
    results = results_area(response.text)
    for text in ("Blue Sky", "Ann Author", "Ongoing", "2020", "Blue Moon", "Completed", "Blue Star", "Hiatus"):
        assert text in results
    assert "3 manga found" in results
    assert mangadex.calls_to("search_title")[0]["query"] == "blue"


def test_result_rows_show_the_description_cut_to_300_characters(client):
    results = results_area(client.get(SEARCH, params={"q": "sky"}).text)

    full = " ".join(SKY.description.split())
    assert full[:300].rstrip() + "…" in results
    assert full[:301] not in results


def test_a_library_manga_links_to_its_detail_page_and_others_can_be_added(client, moon_in_library):
    html = client.get(SEARCH, params={"q": "blue"}).text

    assert [link["href"] for link in elements(html, "a") if link["href"].startswith("/manga/")] == [
        MANGA_DETAIL.format(manga_id=moon_in_library)
    ]
    assert "In library" in html
    add_forms = elements(html, "form", action=LIBRARY_ADD)
    assert len(add_forms) == 2 and all(form["hx-post"] == LIBRARY_ADD for form in add_forms)
    assert {field["value"] for field in elements(html, "input", name="ref")} == {SKY_ID, STAR_ID}
    assert {box["data-manga-id"] for box in elements(html, "input", type="checkbox") if "data-manga-id" in box} == {
        SKY_ID,
        STAR_ID,
    }
    (bulk,) = elements(html, "form", action=LIBRARY_BULK_ADD)
    assert bulk["hx-post"] == LIBRARY_BULK_ADD
    assert all(field["value"] == client.csrf_token for field in elements(html, "input", name="csrf_token"))


def test_a_completed_search_is_recorded_in_the_users_history(client, db_session_factory):
    client.get(SEARCH, params={"q": "blue", "tag": ACTION.id})

    (entry,) = search_history(db_session_factory)
    assert entry.user_id == client.user.id
    assert entry.search_query == "blue"
    assert entry.results_count == 2


# --- HTMX partial ----------------------------------------------------------------------------------------


def test_the_htmx_partial_returns_only_the_results(client):
    response = client.get(SEARCH_RESULTS, params={"q": "blue"}, headers=HTMX)

    assert response.status_code == 200
    assert "<html" not in response.text
    assert elements(response.text, "form", role="search") == []
    assert 'id="search-results"' not in response.text
    for title in ("Blue Sky", "Blue Moon", "Blue Star"):
        assert title in response.text


def test_the_htmx_partial_pushes_a_search_url_that_reloads_the_same_results(client):
    params = {"q": "blue", "tag": ACTION.id, "status": ["ongoing", "completed"]}
    response = client.get(SEARCH_RESULTS, params=params, headers=HTMX)

    pushed = response.headers["HX-Push-Url"]
    assert urlsplit(pushed).path == SEARCH
    assert parse_qs(urlsplit(pushed).query) == {"q": ["blue"], "tag": [ACTION.id], "status": ["ongoing", "completed"]}
    reloaded = client.get(pushed)
    assert reloaded.status_code == 200
    for html in (response.text, results_area(reloaded.text)):
        assert "Blue Sky" in html and "Blue Moon" in html and "Blue Star" not in html


def test_filters_are_passed_through_and_narrow_the_results(client, mangadex):
    response = client.get(SEARCH_RESULTS, params={"q": "blue", "tag": [ACTION.id, ISEKAI.id]}, headers=HTMX)

    assert "Blue Sky" in response.text
    assert "Blue Moon" not in response.text and "Blue Star" not in response.text
    assert mangadex.calls_to("search_title")[-1]["tags"] == [ACTION.id, ISEKAI.id]

    response = client.get(SEARCH_RESULTS, params={"q": "blue", "status": "hiatus"}, headers=HTMX)
    assert "Blue Star" in response.text and "Blue Sky" not in response.text


def test_page_links_point_at_the_full_page_and_load_the_partial(client, mangadex):
    for number in range(25):
        mangadex.add_manga(
            MangaMeta(
                id=f"44444444-0000-4000-8000-{number:012d}",
                title=f"Blue Extra {number}",
                titles={"en": f"Blue Extra {number}"},
                original_language="en",
                description="",
                status="ongoing",
                year=None,
            )
        )

    response = client.get(SEARCH_RESULTS, params={"q": "blue"}, headers=HTMX)

    (next_link,) = elements(response.text, "a", rel="next")
    assert next_link["href"] == f"{SEARCH}?q=blue&page=2"
    assert next_link["hx-get"] == f"{SEARCH_RESULTS}?q=blue&page=2"
    assert elements(response.text, "a", rel="prev") == []

    second = client.get(next_link["hx-get"], headers=HTMX)
    assert second.headers["HX-Push-Url"] == next_link["href"]
    assert elements(second.text, "a", rel="next") == []
    assert elements(second.text, "a", rel="prev")[0]["href"] == f"{SEARCH}?q=blue"


@pytest.mark.parametrize(
    "path",
    [
        SEARCH,
        SEARCH_RESULTS,
        SEARCH_COVER.format(manga_id=SKY_ID, file_name="sky.jpg"),
        SEARCH_HOSTED.format(manga_id=SKY_ID),
        SEARCH_RANDOM,
    ],
)
def test_signed_out_requests_never_reach_the_search(web_client, mangadex, path):
    web_client()  # an account exists, so the gate sends visitors to sign-in rather than setup
    anonymous = web_client(None)

    page = anonymous.get(path, params={"q": "blue"}, follow_redirects=False)
    partial = anonymous.get(path, params={"q": "blue"}, headers=HTMX, follow_redirects=False)

    assert page.status_code == 303 and page.headers["location"] == "/sign-in"
    assert partial.status_code == 401 and partial.headers["HX-Redirect"] == "/sign-in"
    assert mangadex.calls_to("search_title") == []
    assert mangadex.calls_to("count_hosted_chapters") == []
    assert mangadex.calls_to("get_random_manga") == []


# --- invalid queries -------------------------------------------------------------------------------------


@pytest.mark.parametrize("query", ["", "   ", "\t\n", "x" * 201, " " + "x" * 201 + " "])
def test_the_full_page_rejects_a_query_outside_the_length_rule(client, mangadex, db_session_factory, query):
    response = client.get(SEARCH, params={"q": query})

    assert response.status_code == 422
    assert QUERY_RULE in response.text
    # The form stays usable, with the field flagged and the input kept.
    (search_box,) = elements(response.text, "input", name="q")
    assert search_box["aria-invalid"] == "true"
    assert search_box["value"] == query
    assert mangadex.calls_to("search_title") == []
    assert search_history(db_session_factory) == []


@pytest.mark.parametrize("query", ["", "   ", "x" * 201])
def test_the_htmx_partial_rejects_a_query_outside_the_length_rule(client, mangadex, query):
    response = client.get(SEARCH_RESULTS, params={"q": query}, headers=HTMX)

    assert response.status_code == 422
    assert QUERY_RULE in response.text
    assert "<html" not in response.text
    # base.html sends error responses to the notification area unless they are retargeted.
    assert response.headers["HX-Retarget"] == "#search-results"
    assert response.headers["HX-Reswap"] == "innerHTML"
    assert mangadex.calls_to("search_title") == []


def test_the_author_search_applies_the_same_length_rule(client, mangadex):
    response = client.get(SEARCH, params={"q": " ", "mode": "author"})

    assert response.status_code == 422 and QUERY_RULE in response.text
    assert mangadex.calls_to("search_author") == []


@pytest.mark.parametrize("query", ["x", " x ", "x" * 200, "  " + "x" * 200 + "  "])
def test_queries_inside_the_length_rule_are_searched_trimmed(client, mangadex, query):
    response = client.get(SEARCH_RESULTS, params={"q": query}, headers=HTMX)

    assert response.status_code == 200
    assert mangadex.calls_to("search_title")[-1]["query"] == query.strip()


def test_a_query_error_is_not_retargeted_outside_htmx(client):
    response = client.get(SEARCH_RESULTS, params={"q": ""})

    assert response.status_code == 422
    assert "HX-Retarget" not in response.headers


@pytest.mark.parametrize("page", ["0", "-1", "abc", "1.5"])
def test_an_invalid_page_number_is_rejected(client, mangadex, page):
    page_response = client.get(SEARCH, params={"q": "blue", "page": page})
    partial = client.get(SEARCH_RESULTS, params={"q": "blue", "page": page}, headers=HTMX)

    assert page_response.status_code == 422 and partial.status_code == 422
    assert mangadex.calls_to("search_title") == []


# --- invalid filters -------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "params, invalid",
    [
        ({"tag": "not-a-tag"}, "Unknown tag filter: not-a-tag"),
        ({"tag": [ACTION.id, "cccccccc-0000-4000-8000-000000000003"]},
         "Unknown tag filter: cccccccc-0000-4000-8000-000000000003"),
        ({"status": "finished"}, "Unknown status filter: finished"),
        ({"status": ["ongoing", "paused"]}, "Unknown status filter: paused"),
    ],
)
def test_an_unknown_filter_value_is_rejected_and_named(client, mangadex, db_session_factory, params, invalid):
    page_response = client.get(SEARCH, params={"q": "blue", **params})
    partial = client.get(SEARCH_RESULTS, params={"q": "blue", **params}, headers=HTMX)

    assert page_response.status_code == 422
    assert invalid in page_response.text
    assert len(elements(page_response.text, "form", role="search")) == 1
    assert partial.status_code == 422
    assert invalid in partial.text
    assert partial.headers["HX-Retarget"] == "#search-results"
    assert mangadex.calls_to("search_title") == []
    assert search_history(db_session_factory) == []


def test_an_unknown_filter_value_is_escaped_when_named(client):
    response = client.get(SEARCH_RESULTS, params={"q": "blue", "status": "<b>bold</b>"}, headers=HTMX)

    assert response.status_code == 422
    assert "<b>bold</b>" not in response.text
    assert "Unknown status filter: &lt;b&gt;bold&lt;/b&gt;" in response.text


def test_an_unknown_search_type_is_rejected(client, mangadex):
    response = client.get(SEARCH_RESULTS, params={"q": "blue", "mode": "publisher"}, headers=HTMX)

    assert response.status_code == 422
    assert "publisher" in response.text
    assert mangadex.calls_to("search_title") == []


# --- covers ----------------------------------------------------------------------------------------------


def test_a_result_without_a_cover_uses_the_placeholder_and_others_use_mangarr_urls(client):
    html = client.get(SEARCH_RESULTS, params={"q": "blue"}, headers=HTMX).text

    covers = [image["src"] for image in elements(html, "img")]
    assert covers == [
        SEARCH_COVER.format(manga_id=SKY_ID, file_name="sky.jpg"),
        PLACEHOLDER_COVER_URL,
        SEARCH_COVER.format(manga_id=STAR_ID, file_name="star.png"),
    ]
    # The browser must never load images from MangaDex directly.
    assert "mangadex.org" not in html


def test_the_placeholder_image_is_served(client):
    response = client.get(PLACEHOLDER_COVER_URL)

    assert response.status_code == 200
    assert response.headers["content-type"].startswith("image/svg+xml")
    assert response.content == PLACEHOLDER_SVG


def test_the_cover_route_serves_the_placeholder_when_no_thumbnail_can_be_fetched(client, web_services):
    response = client.get(SEARCH_COVER.format(manga_id=SKY_ID, file_name="sky.jpg"))

    assert response.status_code == 200
    assert response.headers["content-type"].startswith("image/svg+xml")
    assert response.content == PLACEHOLDER_SVG
    assert web_services.cover_cache.calls_to("get_thumbnail") == [{"manga_id": SKY_ID, "file_name": "sky.jpg"}]


def test_the_cover_route_serves_the_placeholder_when_the_cached_file_is_gone(client, web_services, tmp_dir):
    web_services.cover_cache.add_thumbnail(SKY_ID, "sky.jpg", tmp_dir / "missing.jpg")

    response = client.get(SEARCH_COVER.format(manga_id=SKY_ID, file_name="sky.jpg"))

    assert response.status_code == 200 and response.content == PLACEHOLDER_SVG


def test_the_cover_route_serves_a_cached_thumbnail(client, web_services, tmp_dir):
    thumbnail = tmp_dir / "sky.jpg.256.jpg"
    thumbnail.write_bytes(b"\xff\xd8\xff thumbnail")
    web_services.cover_cache.add_thumbnail(SKY_ID, "sky.jpg", thumbnail)

    response = client.get(SEARCH_COVER.format(manga_id=SKY_ID, file_name="sky.jpg"))

    assert response.status_code == 200
    assert response.headers["content-type"] == "image/jpeg"
    assert response.content == b"\xff\xd8\xff thumbnail"


# --- MangaDex unavailable --------------------------------------------------------------------------------

MANGADEX_FAILURES = [
    MangaDexUnavailableError("connection refused"),
    MangaDexTimeoutError("no answer within 10 s"),
    MangaDexDataError("unexpected MangaDex response for /manga", path="/manga", status=200),
    MangaDexNotFoundError("no resource"),
    MangaDexError("anything else"),
]


@pytest.mark.parametrize("error", MANGADEX_FAILURES, ids=lambda error: type(error).__name__)
def test_a_failed_title_search_shows_mangadex_unavailable_on_the_full_page(client, mangadex, db_session_factory, error):
    mangadex.fail("search_title", error)

    response = client.get(SEARCH, params={"q": "blue", "status": "ongoing"})

    assert response.status_code == 503
    assert MANGADEX_UNAVAILABLE_MESSAGE in results_area(response.text)
    assert str(error) not in response.text
    # The rest of the page keeps working: the form is there with the search filled in and the filters offered.
    (search_box,) = elements(response.text, "input", name="q")
    assert search_box["value"] == "blue"
    statuses = elements(response.text, "input", type="checkbox", name="status")
    assert [box["value"] for box in statuses if "checked" in box] == ["ongoing"]
    assert len(elements(response.text, "input", type="checkbox", name="tag")) == 2
    assert search_history(db_session_factory) == []


@pytest.mark.parametrize("error", MANGADEX_FAILURES, ids=lambda error: type(error).__name__)
def test_a_failed_search_shows_mangadex_unavailable_in_the_htmx_results(client, mangadex, error):
    mangadex.fail("search_title", error)

    response = client.get(SEARCH_RESULTS, params={"q": "blue"}, headers=HTMX)

    assert response.status_code == 503
    assert MANGADEX_UNAVAILABLE_MESSAGE in response.text
    assert "<html" not in response.text
    assert response.headers["HX-Retarget"] == "#search-results"
    assert response.headers["HX-Reswap"] == "innerHTML"
    assert "HX-Push-Url" not in response.headers


def test_a_failed_author_search_shows_mangadex_unavailable(client, mangadex):
    mangadex.fail("search_author", MangaDexUnavailableError("down"))

    page_response = client.get(SEARCH, params={"q": "ann", "mode": "author"})
    partial = client.get(SEARCH_RESULTS, params={"q": "ann", "mode": "author"}, headers=HTMX)

    assert page_response.status_code == 503 and MANGADEX_UNAVAILABLE_MESSAGE in page_response.text
    assert partial.status_code == 503 and MANGADEX_UNAVAILABLE_MESSAGE in partial.text


def test_the_page_still_works_when_the_tag_list_cannot_be_fetched(client, mangadex):
    mangadex.fail("list_tags", MangaDexUnavailableError("down"))

    form_only = client.get(SEARCH)
    searched = client.get(SEARCH, params={"q": "blue", "status": "hiatus"})

    assert form_only.status_code == 200
    assert "Tag filters are unavailable" in form_only.text
    assert len(elements(form_only.text, "form", role="search")) == 1
    assert searched.status_code == 200
    assert "Blue Star" in results_area(searched.text)


def test_a_tag_filtered_search_shows_mangadex_unavailable_when_tags_cannot_be_checked(client, mangadex):
    mangadex.fail("list_tags", MangaDexUnavailableError("down"))

    response = client.get(SEARCH, params={"q": "blue", "tag": ACTION.id})

    assert response.status_code == 503
    assert MANGADEX_UNAVAILABLE_MESSAGE in results_area(response.text)
    # The tags from the URL are kept so a retry repeats the same search.
    assert [field["value"] for field in elements(response.text, "input", type="hidden", name="tag")] == [ACTION.id]
    assert mangadex.calls_to("search_title") == []


def test_a_search_works_again_once_mangadex_recovers(client, mangadex):
    mangadex.fail("search_title", MangaDexUnavailableError("down"))
    assert client.get(SEARCH_RESULTS, params={"q": "blue"}, headers=HTMX).status_code == 503

    mangadex.clear_failure("search_title")

    response = client.get(SEARCH_RESULTS, params={"q": "blue"}, headers=HTMX)
    assert response.status_code == 200 and "Blue Sky" in response.text


# --- random manga ----------------------------------------------------------------------------------------


def _random_meta(number: int, languages: Optional[tuple[str, ...]] = ("en",)) -> MangaMeta:
    return MangaMeta(
        id=f"66666666-0000-4000-8000-{number:012d}",
        title=f"Random Pick {number}",
        titles={"en": f"Random Pick {number}"},
        original_language="ja",
        description="",
        status="ongoing",
        year=None,
        available_languages=languages,
    )


def manga_count(db_session_factory) -> int:
    with db_session_factory() as session:
        return session.query(Manga).count()


def test_the_search_form_offers_a_random_button(client):
    html = client.get(SEARCH).text

    (link,) = [link for link in elements(html, "a") if link.get("href") == SEARCH_RANDOM]
    assert link["hx-get"] == SEARCH_RANDOM
    assert link["hx-target"] == "#search-results"
    assert ">Random</a>" in html


def test_random_shows_up_to_five_manga_each_with_an_add_button(client, mangadex, db_session_factory):
    mangadex.random_manga = [_random_meta(number) for number in range(7)]

    response = client.get(SEARCH_RANDOM, headers=HTMX)

    assert response.status_code == 200
    html = response.text
    assert "<html" not in html
    assert "Random manga" in html and "manga found" not in html
    assert [number for number in range(7) if f"Random Pick {number}" in html] == [0, 1, 2, 3, 4]
    assert len(elements(html, "form", action=LIBRARY_ADD)) == 5
    assert {field["value"] for field in elements(html, "input", name="ref")} == {
        _random_meta(number).id for number in range(5)
    }
    assert len(mangadex.calls_to("get_random_manga")) == 5
    # Nothing is added until the user presses Add.
    assert manga_count(db_session_factory) == 0
    assert "HX-Push-Url" not in response.headers


def test_random_marks_a_library_manga_in_library(client, mangadex, moon_in_library):
    mangadex.random_manga = [MOON, SKY]

    html = client.get(SEARCH_RANDOM, headers=HTMX).text

    assert "In library" in html
    assert [link["href"] for link in elements(html, "a") if link["href"].startswith("/manga/")] == [
        MANGA_DETAIL.format(manga_id=moon_in_library)
    ]
    assert {field["value"] for field in elements(html, "input", name="ref")} == {SKY_ID}


def test_random_leaves_out_manga_without_chapters_in_the_preferred_language_and_says_so(client, mangadex):
    mangadex.random_manga = [_random_meta(0), _random_meta(1, ("ja",)), _random_meta(2)]

    html = client.get(SEARCH_RANDOM, headers=HTMX).text

    assert "Random Pick 0" in html and "Random Pick 2" in html
    assert "Random Pick 1" not in html
    assert RANDOM_FEW_MESSAGE.format(kept=2, attempts=8, language="en") in html

    mangadex.random_manga = [_random_meta(1, ("ja",))]

    html = client.get(SEARCH_RANDOM, headers=HTMX).text

    assert "Random Pick 1" not in html
    assert RANDOM_NONE_MESSAGE.format(attempts=8, language="en") in html
    assert "No manga matched your search." not in html


def test_random_results_load_the_hosted_chapters_marker(client, mangadex):
    external_only = mangadex.add_manga(
        _random_meta(0), chapters=[_chapter("ext-1", "https://publisher.example/1")]
    )
    unlisted = mangadex.add_manga(_random_meta(1, None))
    mangadex.random_manga = [external_only, unlisted]

    html = client.get(SEARCH_RANDOM, headers=HTMX).text

    for meta in (external_only, unlisted):
        (placeholder,) = elements(html, "p", hx_get=_hosted_url(meta.id))
        assert placeholder["hx-trigger"] == "load"
    assert NO_HOSTED_MARKER in client.get(_hosted_url(external_only.id), headers=HTMX).text


def test_random_stops_after_eight_attempts(client, mangadex):
    mangadex.random_manga = [SKY]

    html = client.get(SEARCH_RANDOM, headers=HTMX).text

    assert len(mangadex.calls_to("get_random_manga")) == 8
    assert len(elements(html, "input", name="ref")) == 1
    assert RANDOM_FEW_MESSAGE.format(kept=1, attempts=8, language="en") in html


def test_random_without_htmx_renders_the_full_page(client, mangadex):
    mangadex.random_manga = [SKY]

    response = client.get(SEARCH_RANDOM)

    assert response.status_code == 200
    assert "<html" in response.text
    assert len(elements(response.text, "form", role="search")) == 1
    results = results_area(response.text)
    assert "Random manga" in results and "Blue Sky" in results


def test_random_is_not_recorded_in_search_history(client, mangadex, db_session_factory):
    mangadex.random_manga = [SKY, STAR]

    client.get(SEARCH_RANDOM, headers=HTMX)
    client.get(SEARCH_RANDOM)

    assert search_history(db_session_factory) == []


def test_a_failed_random_lookup_shows_mangadex_unavailable(client, mangadex):
    mangadex.random_manga = [SKY]
    mangadex.fail("get_random_manga", MangaDexUnavailableError("down"))

    partial = client.get(SEARCH_RANDOM, headers=HTMX)
    page_response = client.get(SEARCH_RANDOM)

    assert partial.status_code == 503
    assert MANGADEX_UNAVAILABLE_MESSAGE in partial.text
    assert partial.headers["HX-Retarget"] == "#search-results"
    assert partial.headers["HX-Reswap"] == "innerHTML"
    assert page_response.status_code == 503
    assert MANGADEX_UNAVAILABLE_MESSAGE in results_area(page_response.text)
    assert len(elements(page_response.text, "form", role="search")) == 1


# --- the real MangaDex_Client and cover cache over a mocked transport ------------------------------------


def _manga_json(meta: MangaMeta) -> dict:
    relationships = [{"id": "a0000000-0000-4000-8000-000000000000", "type": "author", "attributes": {"name": name}}
                     for name in meta.authors]
    if meta.cover_file_name:
        relationships.append(
            {"id": "c0000000-0000-4000-8000-000000000000", "type": "cover_art",
             "attributes": {"fileName": meta.cover_file_name}}
        )
    return {
        "id": meta.id,
        "type": "manga",
        "attributes": {
            "title": {"en": meta.title},
            "altTitles": [],
            "description": {"en": meta.description},
            "originalLanguage": meta.original_language,
            "status": meta.status,
            "year": meta.year,
            "tags": [],
        },
        "relationships": relationships,
    }


TAG_LIST = mangadex_collection(
    [{"id": ACTION.id, "type": "tag", "attributes": {"name": {"en": "Action"}, "group": "genre"}}]
)


@pytest.fixture
def live(db_session_factory, web_config, tmp_dir):
    """A signed-in client of an app that uses the real MangaDex_Client and CoverCache over a mock transport."""
    transport = MangaDexMock({("GET", "/manga/tag"): TAG_LIST})
    # The fake clock lets the client's retry delays pass without waiting.
    mangadex_client = MangaDexClient("web", transport=transport.transport, clock=FakeClock())
    services = AppServices(
        mangadex_client=mangadex_client,
        cover_cache=CoverCache(mangadex_client, tmp_dir / "data"),
        download_queue=FakeDownloadQueue(),
        worker_requests=worker_requests,
    )
    user, token, csrf_token = create_signed_in_user(db_session_factory)
    with WebClient(create_app(web_config, services, secret_key=TEST_SECRET_KEY)) as http:
        http.cookies.set(SESSION_COOKIE_NAME, token)
        http.headers[CSRF_HEADER_NAME] = csrf_token
        http.user, http.csrf_token = user, csrf_token
        http.mock = transport
        yield http
    asyncio.run(mangadex_client.aclose())


def test_live_search_renders_results_from_the_mangadex_api(live):
    live.mock.add("GET", "/manga", mangadex_collection([_manga_json(SKY)], limit=20))

    response = live.get(SEARCH, params={"q": "blue"})

    assert response.status_code == 200
    assert "Blue Sky" in results_area(response.text) and "Ann Author" in response.text
    (request,) = live.mock.requests_to("/manga")
    assert request.url.params["title"] == "blue"


@pytest.mark.parametrize(
    "answer",
    [
        mangadex_error(503, "maintenance"),
        mangadex_error(403, "blocked"),
        httpx.ConnectError,
        httpx.ReadTimeout,
        {"result": "ok", "data": "not a list"},
    ],
    ids=["server-error", "forbidden", "connection-error", "timeout", "malformed"],
)
def test_live_search_failures_show_mangadex_unavailable(live, answer):
    live.mock.add("GET", "/manga", answer)

    page_response = live.get(SEARCH, params={"q": "blue"})
    partial = live.get(SEARCH_RESULTS, params={"q": "blue"}, headers=HTMX)

    assert page_response.status_code == 503
    assert MANGADEX_UNAVAILABLE_MESSAGE in results_area(page_response.text)
    assert len(elements(page_response.text, "form", role="search")) == 1
    assert partial.status_code == 503
    assert MANGADEX_UNAVAILABLE_MESSAGE in partial.text


def test_live_server_errors_are_retried_before_mangadex_is_reported_unavailable(live):
    live.mock.add("GET", "/manga", mangadex_error(503))

    response = live.get(SEARCH_RESULTS, params={"q": "blue"}, headers=HTMX)

    assert response.status_code == 503
    assert len(live.mock.requests_to("/manga")) == 3


def test_live_random_asks_the_mangadex_api_for_random_manga(live):
    live.mock.add(
        "GET", "/manga/random", *[mangadex_entity(_manga_json(_random_meta(number))) for number in range(5)]
    )

    response = live.get(SEARCH_RANDOM, headers=HTMX)

    assert response.status_code == 200
    assert all(f"Random Pick {number}" in response.text for number in range(5))
    requests = live.mock.requests_to("/manga/random")
    assert len(requests) == 5
    for request in requests:
        assert request.url.params.get_list("includes[]") == ["author", "artist", "cover_art"]
        assert "contentRating[]" not in request.url.params


@pytest.mark.parametrize(
    "answer",
    [mangadex_error(404, "gone"), mangadex_error(503, "down"), httpx.ConnectError, httpx.Response(200, content=b"")],
    ids=["not-found", "server-error", "connection-error", "empty"],
)
def test_live_cover_failures_serve_the_placeholder(live, answer):
    live.mock.add("GET", "/covers/" + SKY_ID + "/sky.jpg.256.jpg", answer)

    response = live.get(SEARCH_COVER.format(manga_id=SKY_ID, file_name="sky.jpg"))

    assert response.status_code == 200
    assert response.headers["content-type"].startswith("image/svg+xml")
    assert response.content == PLACEHOLDER_SVG


def test_live_cover_is_fetched_once_and_then_served_from_the_cache(live):
    live.mock.add("GET", "/covers/" + SKY_ID + "/sky.jpg.256.jpg", httpx.Response(200, content=b"\xff\xd8jpeg"))

    first = live.get(SEARCH_COVER.format(manga_id=SKY_ID, file_name="sky.jpg"))
    second = live.get(SEARCH_COVER.format(manga_id=SKY_ID, file_name="sky.jpg"))

    assert first.content == second.content == b"\xff\xd8jpeg"
    assert first.headers["content-type"] == "image/jpeg"
    assert len(live.mock.requests_to("/covers/" + SKY_ID + "/sky.jpg.256.jpg")) == 1


@pytest.mark.parametrize("manga_id, file_name", [("not-a-uuid", "sky.jpg"), (SKY_ID, ".hidden")])
def test_live_cover_rejects_unsafe_names_with_the_placeholder_and_no_request(live, manga_id, file_name):
    response = live.get(SEARCH_COVER.format(manga_id=manga_id, file_name=file_name))

    assert response.status_code == 200 and response.content == PLACEHOLDER_SVG
    assert [request for request in live.mock.requests if "/covers/" in request.url.path] == []


# --- hosted chapters marker ------------------------------------------------------------------------------

NO_HOSTED_MARKER = "No downloadable chapters in en"


def _hosted_url(manga_id):
    return SEARCH_HOSTED.format(manga_id=manga_id)


def _chapter(chapter_id, external_url=None):
    return ChapterMeta(
        id=chapter_id,
        chapter_number="1",
        volume_label="1",
        title=None,
        language="en",
        publish_date=None,
        external_url=external_url,
    )


def test_a_result_with_no_hosted_chapters_in_the_preferred_language_is_marked(client, mangadex):
    mangadex.add_manga(
        MangaMeta(
            id="55555555-5555-4555-8555-555555555555",
            title="Blue Diaries",
            titles={"en": "Blue Diaries"},
            original_language="ja",
            description="",
            status="ongoing",
            year=None,
            available_languages=("ja",),
        )
    )

    html = client.get(SEARCH_RESULTS, params={"q": "blue diaries"}, headers=HTMX).text

    assert NO_HOSTED_MARKER in html
    assert elements(html, "p", hx_get=_hosted_url("55555555-5555-4555-8555-555555555555")) == []
    assert mangadex.calls_to("count_hosted_chapters") == []


def test_other_results_load_the_marker_after_the_page(client, mangadex):
    html = client.get(SEARCH_RESULTS, params={"q": "sky"}, headers=HTMX).text

    (placeholder,) = elements(html, "p", hx_get=_hosted_url(SKY_ID))
    assert placeholder["hx-trigger"] == "load"
    assert NO_HOSTED_MARKER not in html
    assert mangadex.calls_to("count_hosted_chapters") == []


def test_the_marker_shows_for_a_manga_whose_chapters_are_all_external(client, mangadex):
    mangadex.chapters[SKY_ID] = [_chapter("ext-1", "https://publisher.example/1")]

    response = client.get(_hosted_url(SKY_ID), headers=HTMX)

    assert response.status_code == 200
    assert NO_HOSTED_MARKER in response.text
    assert mangadex.calls_to("count_hosted_chapters") == [{"manga_id": SKY_ID, "language": "en"}]


def test_the_marker_is_empty_when_chapters_are_hosted(client, mangadex):
    mangadex.chapters[SKY_ID] = [_chapter("hosted-1"), _chapter("ext-1", "https://publisher.example/1")]

    response = client.get(_hosted_url(SKY_ID), headers=HTMX)

    assert response.status_code == 200
    assert response.text.strip() == ""


def test_the_marker_is_empty_when_mangadex_fails(client, mangadex):
    mangadex.fail("count_hosted_chapters", MangaDexUnavailableError("down"))

    response = client.get(_hosted_url(SKY_ID), headers=HTMX)

    assert response.status_code == 200
    assert response.text.strip() == ""


@pytest.mark.parametrize("manga_id", ["not-a-uuid", "..%2F..%2Fmanga"])
def test_the_marker_rejects_an_id_that_is_not_a_uuid(client, mangadex, manga_id):
    response = client.get(_hosted_url(manga_id), headers=HTMX)

    assert response.status_code == 404
    assert mangadex.calls_to("count_hosted_chapters") == []
