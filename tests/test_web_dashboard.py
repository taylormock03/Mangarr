"""Library dashboard: sort orders, filters, URL state and paging against a temporary database."""
from __future__ import annotations

import re
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from html.parser import HTMLParser
from typing import Any, Optional
from urllib.parse import parse_qs, urlsplit

import pytest

from app.constants import MANGA_DETAIL
from app.routers.library_dashboard import LIBRARY, PAGE_SIZE
from models.models import Manga, Volume
from tests import stand_in_gate

BASE_TIME = datetime(2024, 1, 1, 12, 0, 0)
_DETAIL_HREF = re.compile("^" + re.escape(MANGA_DETAIL).replace(r"\{manga_id\}", r"(\d+)") + "$")


@dataclass
class DashboardPage:
    tile_ids: list[int] = field(default_factory=list)
    tile_titles: list[str] = field(default_factory=list)
    tile_texts: list[str] = field(default_factory=list)
    inputs: dict[str, str] = field(default_factory=dict)
    selected: dict[str, Optional[str]] = field(default_factory=dict)
    options: dict[str, list[str]] = field(default_factory=dict)
    rel_links: dict[str, str] = field(default_factory=dict)
    clear_links: list[str] = field(default_factory=list)
    text: str = ""


class _DashboardParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.page = DashboardPage()
        self._in_grid = False
        self._in_tile_title = False
        self._tile_text: Optional[list[str]] = None
        self._select: Optional[str] = None
        self._anchor: Optional[dict[str, Any]] = None
        self._text: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, Optional[str]]]) -> None:
        attributes = {name: value or "" for name, value in attrs}
        if tag == "ul" and "cover-grid" in attributes.get("class", "").split():
            self._in_grid = True
        elif tag == "a":
            self._anchor = {"href": attributes.get("href", ""), "text": []}
            match = _DETAIL_HREF.match(self._anchor["href"])
            if self._in_grid and match:
                self.page.tile_ids.append(int(match.group(1)))
                self._tile_text = []
            if attributes.get("rel"):
                self.page.rel_links[attributes["rel"]] = attributes["href"]
        elif tag == "h2" and self._tile_text is not None:
            self._in_tile_title = True
            self.page.tile_titles.append("")
        elif tag == "input" and attributes.get("name"):
            self.page.inputs[attributes["name"]] = attributes.get("value", "")
        elif tag == "select":
            self._select = attributes.get("name")
            self.page.selected[self._select] = None
            self.page.options[self._select] = []
        elif tag == "option" and self._select:
            self.page.options[self._select].append(attributes.get("value", ""))
            if "selected" in attributes:
                self.page.selected[self._select] = attributes.get("value", "")

    def handle_endtag(self, tag: str) -> None:
        if tag == "ul" and self._in_grid:
            self._in_grid = False
        elif tag == "h2":
            self._in_tile_title = False
        elif tag == "select" and self._select:
            # A browser submits the first option when none is marked selected.
            if self.page.selected[self._select] is None and self.page.options[self._select]:
                self.page.selected[self._select] = self.page.options[self._select][0]
            self._select = None
        elif tag == "a" and self._anchor is not None:
            if " ".join("".join(self._anchor["text"]).split()) == "Clear filters":
                self.page.clear_links.append(self._anchor["href"])
            if self._tile_text is not None:
                self.page.tile_texts.append(" ".join("".join(self._tile_text).split()))
                self._tile_text = None
            self._anchor = None

    def handle_data(self, data: str) -> None:
        self._text.append(data)
        if self._anchor is not None:
            self._anchor["text"].append(data)
        if self._tile_text is not None:
            self._tile_text.append(data)
        if self._in_tile_title:
            self.page.tile_titles[-1] += data

    def close(self) -> None:
        super().close()
        self.page.text = " ".join("".join(self._text).split())


def parse(html: str) -> DashboardPage:
    parser = _DashboardParser()
    parser.feed(html)
    parser.close()
    return parser.page


def query_of(url: str) -> dict[str, list[str]]:
    parts = urlsplit(url)
    assert parts.path == LIBRARY
    return parse_qs(parts.query)


@pytest.fixture
def client(web_app, db_session_factory, web_client):
    stand_in_gate.install(web_app, db_session_factory)
    return web_client()


@pytest.fixture
def add_manga(db_session_factory):
    """Insert a manga; ``volumes`` is a list of file states, one Volume_Record each."""

    def add(title: str, volumes: tuple[str, ...] = (), **fields: Any) -> int:
        fields.setdefault("created_at", BASE_TIME)
        with db_session_factory() as session:
            manga = Manga(mangadex_id=str(uuid.uuid4()), title=title, **fields)
            session.add(manga)
            session.flush()
            for index, state in enumerate(volumes, start=1):
                session.add(Volume(manga_id=manga.id, volume_label=str(index), sort_key=float(index), file_state=state))
            session.commit()
            return manga.id

    return add


def get_page(client, url: str = LIBRARY, **params: Any) -> DashboardPage:
    response = client.get(url, params=params or None)
    assert response.status_code == 200, response.text
    return parse(response.text)


def titles(client, url: str = LIBRARY, **params: Any) -> list[str]:
    return get_page(client, url, **params).tile_titles


# Sorting


@pytest.fixture
def sortable(add_manga):
    add_manga("banana", created_at=BASE_TIME + timedelta(days=2), latest_new_volume_at=BASE_TIME + timedelta(days=1))
    add_manga("Apple", created_at=BASE_TIME + timedelta(days=3))
    add_manga("cherry", created_at=BASE_TIME + timedelta(days=1), latest_new_volume_at=BASE_TIME + timedelta(days=5))
    add_manga("Date", created_at=BASE_TIME + timedelta(days=4), latest_new_volume_at=BASE_TIME + timedelta(days=3))


@pytest.mark.parametrize(
    ("sort", "expected"),
    [
        ("title_asc", ["Apple", "banana", "cherry", "Date"]),
        ("title_desc", ["Date", "cherry", "banana", "Apple"]),
        ("added_newest", ["Date", "Apple", "banana", "cherry"]),
        ("added_oldest", ["cherry", "banana", "Apple", "Date"]),
        # Apple never gained a new volume, so it goes after every manga that did.
        ("latest_volume", ["cherry", "Date", "banana", "Apple"]),
    ],
)
def test_each_sort_order(client, sortable, sort, expected):
    assert titles(client, sort=sort) == expected


def test_default_sort_is_title_ascending_ignoring_case(client, sortable):
    assert titles(client) == ["Apple", "banana", "cherry", "Date"]
    assert titles(client, sort="") == ["Apple", "banana", "cherry", "Date"]


def test_equal_titles_keep_a_stable_order(client, add_manga):
    first = add_manga("Same")
    second = add_manga("same")
    assert get_page(client, sort="title_asc").tile_ids == [first, second]
    assert get_page(client, sort="title_desc").tile_ids == [second, first]


def test_unknown_sort_is_rejected(client, sortable):
    response = client.get(LIBRARY, params={"sort": "popularity"})
    assert response.status_code == 422
    assert "Unknown sort order" in response.text


# Filtering


@pytest.fixture
def filterable(add_manga):
    add_manga("Blue Sky", status="ongoing", monitored=True, tags=["Action", "Comedy"])
    add_manga("Blue Lagoon", status="completed", monitored=True, tags=["Action"])
    add_manga("Red Sky", status="ongoing", monitored=False, tags=["Comedy"])
    add_manga("Green Field", status="hiatus", monitored=True, tags=[{"name": "Action", "group": "genre"}])
    add_manga("100% Juice", status="completed", monitored=False, tags=[])


@pytest.mark.parametrize(
    ("params", "expected"),
    [
        ({"status": "ongoing"}, ["Blue Sky", "Red Sky"]),
        ({"status": "cancelled"}, []),
        ({"monitored": "yes"}, ["Blue Lagoon", "Blue Sky", "Green Field"]),
        ({"monitored": "no"}, ["100% Juice", "Red Sky"]),
        ({"tag": "Comedy"}, ["Blue Sky", "Red Sky"]),
        # Tags stored as MangaDex tag objects match by their name.
        ({"tag": "Action"}, ["Blue Lagoon", "Blue Sky", "Green Field"]),
        ({"tag": "action"}, []),
        ({"q": "sky"}, ["Blue Sky", "Red Sky"]),
        ({"q": "  BLUE  "}, ["Blue Lagoon", "Blue Sky"]),
        # LIKE wildcards in the text are literal characters.
        ({"q": "%"}, ["100% Juice"]),
        ({"q": "_"}, []),
    ],
)
def test_single_filter(client, filterable, params, expected):
    assert titles(client, **params) == expected


@pytest.mark.parametrize(
    ("params", "expected"),
    [
        ({"status": "ongoing", "monitored": "yes"}, ["Blue Sky"]),
        ({"status": "ongoing", "tag": "Comedy"}, ["Blue Sky", "Red Sky"]),
        ({"monitored": "yes", "tag": "Action", "q": "blue"}, ["Blue Lagoon", "Blue Sky"]),
        ({"status": "completed", "monitored": "no", "q": "juice"}, ["100% Juice"]),
        ({"status": "ongoing", "monitored": "no", "tag": "Comedy", "q": "red"}, ["Red Sky"]),
        ({"status": "ongoing", "monitored": "no", "tag": "Action"}, []),
        ({"status": "hiatus", "q": "blue"}, []),
    ],
)
def test_combined_filters_must_all_match(client, filterable, params, expected):
    assert titles(client, **params) == expected


def test_filters_combine_with_sort_order(client, add_manga):
    add_manga("Alpha", status="ongoing", created_at=BASE_TIME + timedelta(days=1))
    add_manga("Beta", status="completed", created_at=BASE_TIME + timedelta(days=2))
    add_manga("Gamma", status="ongoing", created_at=BASE_TIME + timedelta(days=3))
    add_manga("Delta", status="ongoing", monitored=False, created_at=BASE_TIME + timedelta(days=4))
    assert titles(client, status="ongoing", sort="added_newest") == ["Delta", "Gamma", "Alpha"]
    assert titles(client, status="ongoing", monitored="yes", sort="title_desc") == ["Gamma", "Alpha"]


def test_filtered_count_shows_matches_out_of_the_library(client, filterable):
    assert "2 of 5 manga" in get_page(client, status="ongoing").text
    assert "5 manga" in get_page(client).text
    assert " of 5 manga" not in get_page(client).text


def test_no_matches_offers_to_clear_filters(client, filterable):
    page = get_page(client, status="cancelled", sort="title_desc")
    assert page.tile_ids == []
    assert "No manga match these filters." in page.text
    assert page.clear_links and all(query_of(link) == {"sort": ["title_desc"]} for link in page.clear_links)


def test_empty_library_offers_search_instead(client):
    page = get_page(client)
    assert page.tile_ids == []
    assert "Your Library is empty." in page.text
    assert page.clear_links == []


@pytest.mark.parametrize(
    ("params", "message"),
    [
        ({"status": "finished"}, "Unknown status filter"),
        ({"monitored": "maybe"}, "Unknown Monitored filter"),
        ({"tag": "x" * 101}, "Tag filter must be at most"),
        ({"q": "x" * 201}, "Title filter must be at most"),
    ],
)
def test_invalid_filters_are_rejected(client, filterable, params, message):
    response = client.get(LIBRARY, params=params)
    assert response.status_code == 422
    assert message in response.text


def test_tile_shows_status_monitoring_and_volume_counts(client, add_manga):
    manga_id = add_manga(
        "Counted", status="completed", monitored=False, volumes=("downloaded", "missing", "downloaded", "queued")
    )
    add_manga("Other", volumes=("downloaded",) * 5)
    page = get_page(client, q="Counted")
    assert page.tile_ids == [manga_id]
    tile = page.tile_texts[0]
    assert "Completed" in tile
    assert "Not monitored" in tile
    assert "2 / 4 volumes downloaded" in tile


# URL state


def test_form_controls_reflect_the_url(client, filterable):
    page = get_page(client, sort="added_oldest", status="ongoing", monitored="no", tag="Comedy", q="red")
    assert page.inputs["q"] == "red"
    assert page.selected == {"status": "ongoing", "monitored": "no", "tag": "Comedy", "sort": "added_oldest"}
    assert page.tile_titles == ["Red Sky"]


def test_unfiltered_form_selects_the_defaults(client, filterable):
    page = get_page(client)
    assert page.inputs["q"] == ""
    assert page.selected == {"status": "", "monitored": "", "tag": "", "sort": "title_asc"}
    assert page.options["tag"] == ["", "Action", "Comedy"]
    assert page.clear_links == []


def test_tag_from_the_url_stays_selected_when_no_manga_has_it(client, filterable):
    page = get_page(client, tag="Romance")
    assert page.selected["tag"] == "Romance"
    assert page.options["tag"].count("Romance") == 1
    assert page.tile_ids == []


def test_submitted_form_with_empty_fields_is_the_default_view(client, filterable):
    submitted = get_page(client, q="", status="", monitored="", tag="", sort="title_asc")
    assert submitted.tile_titles == get_page(client).tile_titles


def test_reloading_the_url_restores_the_same_view(client, filterable):
    url = LIBRARY + "?sort=title_desc&status=ongoing&tag=Comedy"
    first = get_page(client, url)
    second = get_page(client, url)
    assert first.tile_titles == second.tile_titles == ["Red Sky", "Blue Sky"]
    assert first.selected == second.selected


def test_clear_filters_keeps_the_sort_order(client, filterable):
    page = get_page(client, sort="added_newest", status="ongoing", q="sky")
    assert page.clear_links
    for link in page.clear_links:
        assert query_of(link) == {"sort": ["added_newest"]}


def test_clear_filters_with_the_default_sort_returns_to_the_plain_url(client, filterable):
    page = get_page(client, monitored="yes")
    assert page.clear_links == [LIBRARY]


# Paging


@pytest.fixture
def large_library(add_manga):
    """Titles "Manga 001" upwards, every third one completed, oldest first."""

    def build(count: int) -> list[str]:
        names = []
        for number in range(1, count + 1):
            name = f"Manga {number:03d}"
            status = "completed" if number % 3 == 0 else "ongoing"
            add_manga(name, status=status, created_at=BASE_TIME + timedelta(minutes=number))
            names.append(name)
        return names

    return build


def test_exactly_one_page_has_no_page_links(client, large_library):
    names = large_library(PAGE_SIZE)
    page = get_page(client)
    assert page.tile_titles == names
    assert page.rel_links == {}
    assert "Page 1 of" not in page.text


def test_pages_hold_fifty_tiles_each(client, large_library):
    names = large_library(PAGE_SIZE * 2 + 3)
    first = get_page(client)
    assert first.tile_titles == names[:PAGE_SIZE]
    assert "Page 1 of 3" in first.text
    assert "prev" not in first.rel_links

    second = get_page(client, first.rel_links["next"])
    assert second.tile_titles == names[PAGE_SIZE : PAGE_SIZE * 2]
    assert "Page 2 of 3" in second.text

    third = get_page(client, second.rel_links["next"])
    assert third.tile_titles == names[PAGE_SIZE * 2 :]
    assert "Page 3 of 3" in third.text
    assert "next" not in third.rel_links
    assert query_of(third.rel_links["prev"]) == {"page": ["2"]}


def test_page_links_carry_the_sort_and_filters(client, large_library):
    names = large_library(PAGE_SIZE * 3)
    ongoing = [name for number, name in enumerate(names, start=1) if number % 3 != 0]
    expected = list(reversed(ongoing))
    first = get_page(client, sort="added_newest", status="ongoing", q="manga")
    assert first.tile_titles == expected[:PAGE_SIZE]
    assert f"{len(ongoing)} of {len(names)} manga" in first.text

    next_link = first.rel_links["next"]
    assert query_of(next_link) == {"sort": ["added_newest"], "status": ["ongoing"], "q": ["manga"], "page": ["2"]}
    second = get_page(client, next_link)
    assert second.tile_titles == expected[PAGE_SIZE:]
    assert second.selected["sort"] == "added_newest"
    assert second.selected["status"] == "ongoing"
    assert second.inputs["q"] == "manga"

    # Page 1 is the default, so the link back leaves it out of the URL.
    assert query_of(second.rel_links["prev"]) == {"sort": ["added_newest"], "status": ["ongoing"], "q": ["manga"]}


def test_default_sort_stays_out_of_page_links(client, large_library):
    large_library(PAGE_SIZE + 1)
    page = get_page(client, sort="title_asc")
    assert query_of(page.rel_links["next"]) == {"page": ["2"]}


def test_filter_that_fits_one_page_has_no_page_links(client, large_library):
    names = large_library(PAGE_SIZE * 2)
    completed = names[2::3]
    assert len(completed) < PAGE_SIZE
    page = get_page(client, status="completed")
    assert page.tile_titles == completed
    assert page.rel_links == {}


def test_page_past_the_end_shows_the_last_page(client, large_library):
    names = large_library(PAGE_SIZE + 5)
    page = get_page(client, page="9")
    assert page.tile_titles == names[PAGE_SIZE:]
    assert "Page 2 of 2" in page.text
    assert "next" not in page.rel_links


def test_page_on_an_empty_result_shows_the_empty_view(client, large_library):
    large_library(3)
    page = get_page(client, status="hiatus", page="4")
    assert page.tile_ids == []
    assert "No manga match these filters." in page.text


@pytest.mark.parametrize("value", ["0", "-1", "two", "1.5", "²"])
def test_invalid_page_is_rejected(client, large_library, value):
    large_library(3)
    response = client.get(LIBRARY, params={"page": value})
    assert response.status_code == 422
    assert "Page must be a whole number" in response.text
