"""Manga detail page: content, cover layout, chapter expansion, view history, file-not-found refresh,
saving volume files to the device (in the user's preferred format) and 404s."""
from __future__ import annotations

import os
import re
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from html.parser import HTMLParser
from pathlib import Path
from typing import Callable, Optional
from urllib.parse import unquote

import pytest
from sqlalchemy import select

from app.constants import MANGA_DETAIL, MANGA_VOLUME_DEVICE_COPY, MANGA_VOLUME_DEVICE_COPY_FILE, MANGA_VOLUME_FILE
from app.routers.library_dashboard import LIBRARY_COVER
from app.routers.downloads import JOBS_CHANGED_EVENT
from app.routers.library_manage import MANGA_CHANGED_EVENT
from app.routers.manga_detail import (
    MANGA_DETAIL_PARTS,
    MANGA_NOT_FOUND_MESSAGE,
    MANGA_VOLUME_CHAPTERS,
    VOLUME_FILE_NOT_FOUND_MESSAGE,
    VOLUME_NOT_FOUND_MESSAGE,
)
from models.models import (
    AppSettings,
    Chapter,
    DownloadJob,
    Manga,
    UserMangaHistory,
    Volume,
    WorkerHeartbeat,
    WorkerRequest,
    utc_now,
)
from services import device_copy, worker_requests
from tests.fixtures.web import ADMIN, STANDARD

HTMX = {"HX-Request": "true"}
FRONTEND = Path(__file__).resolve().parents[1] / "frontend"
UNKNOWN = "Unknown"
_VOID_TAGS = {"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "source", "track", "wbr"}


@dataclass
class Node:
    tag: str
    attrs: dict[str, str]
    children: list["Node"] = field(default_factory=list)
    parts: list[str] = field(default_factory=list)

    @property
    def text(self) -> str:
        return " ".join("".join(self.parts).split())

    def find_all(self, match: Callable[["Node"], bool]) -> list["Node"]:
        found = []
        for child in self.children:
            if match(child):
                found.append(child)
            found.extend(child.find_all(match))
        return found

    def find(self, match: Callable[["Node"], bool]) -> "Node":
        found = self.find_all(match)
        assert found, "element not found"
        return found[0]


class _TreeParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.root = Node("#root", {})
        self._stack = [self.root]

    def handle_starttag(self, tag: str, attrs: list[tuple[str, Optional[str]]]) -> None:
        node = Node(tag, {name: value or "" for name, value in attrs})
        self._stack[-1].children.append(node)
        if tag not in _VOID_TAGS:
            self._stack.append(node)

    def handle_endtag(self, tag: str) -> None:
        for index in range(len(self._stack) - 1, 0, -1):
            if self._stack[index].tag == tag:
                del self._stack[index:]
                return

    def handle_data(self, data: str) -> None:
        # Every open element collects the text of its descendants.
        for node in self._stack:
            node.parts.append(data)


def parse(html: str) -> Node:
    parser = _TreeParser()
    parser.feed(html)
    parser.close()
    return parser.root


def tag(name: str, **attrs: str) -> Callable[[Node], bool]:
    return lambda node: node.tag == name and all(node.attrs.get(k.rstrip("_")) == v for k, v in attrs.items())


def detail_url(manga_id: int) -> str:
    return MANGA_DETAIL.format(manga_id=manga_id)


def chapters_url(manga_id: int, volume_id: int) -> str:
    return MANGA_VOLUME_CHAPTERS.format(manga_id=manga_id, volume_id=volume_id)


@pytest.fixture
def library_root(tmp_dir) -> Path:
    root = tmp_dir / "library"
    root.mkdir()
    return root


@pytest.fixture
def settings_row(db_session_factory, library_root):
    def write(**values) -> None:
        with db_session_factory() as session:
            session.merge(AppSettings(id=1, **{"library_root": str(library_root), **values}))
            session.commit()

    write()
    return write


@pytest.fixture
def add_manga(db_session_factory, settings_row):
    def add(volumes=(), chapters=(), **fields) -> int:
        values = {
            "mangadex_id": str(uuid.uuid4()),
            "title": "Blue Sky",
            "titles": {"en": "Blue Sky"},
            "folder_name": "Blue Sky",
            **fields,
        }
        with db_session_factory() as session:
            manga = Manga(**values)
            manga.volumes = [Volume(**volume) for volume in volumes]
            manga.chapters = [
                Chapter(**{"mangadex_chapter_id": str(uuid.uuid4()), **chapter}) for chapter in chapters
            ]
            session.add(manga)
            session.commit()
            return manga.id

    return add


def volume_ids(factory, manga_id: int) -> dict[str, int]:
    with factory() as session:
        return dict(session.execute(select(Volume.volume_label, Volume.id).where(Volume.manga_id == manga_id)).all())


def file_states(factory, manga_id: int) -> dict[str, str]:
    with factory() as session:
        return dict(
            session.execute(select(Volume.volume_label, Volume.file_state).where(Volume.manga_id == manga_id)).all()
        )


def history(factory) -> list[UserMangaHistory]:
    with factory() as session:
        rows = session.scalars(select(UserMangaHistory).order_by(UserMangaHistory.id)).all()
        session.expunge_all()
        return rows


def volume_rows(page: Node) -> list[Node]:
    return page.find_all(lambda node: node.tag == "li" and node.attrs.get("id", "").startswith("volume-"))


def summary_of(row: Node) -> str:
    return row.find(tag("summary")).text


def dd_after(page: Node, label: str) -> str:
    for block in page.find_all(lambda node: node.tag == "div" and any(c.tag == "dt" for c in node.children)):
        terms = [child for child in block.children if child.tag == "dt"]
        if terms and terms[0].text == label:
            return block.find(tag("dd")).text
    raise AssertionError(f"no {label!r} entry on the page")


# Detail content


def test_detail_shows_the_metadata(web_client, add_manga):
    mangadex_id = str(uuid.uuid4())
    manga_id = add_manga(
        mangadex_id=mangadex_id,
        mangadex_url=f"https://mangadex.org/title/{mangadex_id}/blue-sky",
        titles={"en": "Blue Sky", "ja": "青い空", "ja-ro": "Aoi Sora"},
        original_language="ja",
        authors=["Ann Author"],
        artists=[{"name": "Bob Artist"}, "Bob Artist"],
        tags=["Comedy", "Drama"],
        status="completed",
        description="First line.\nSecond line.",
    )
    response = web_client().get(detail_url(manga_id))
    assert response.status_code == 200
    page = parse(response.text)

    assert page.find(tag("h1")).text == "Blue Sky"
    alternatives = page.find(lambda node: node.attrs.get("aria-label") == "Alternative titles")
    assert [(item.attrs["lang"], item.text) for item in alternatives.find_all(tag("li"))] == [
        ("ja", "青い空"),
        ("ja-ro", "Aoi Sora"),
    ]
    assert dd_after(page, "Authors") == "Ann Author"
    # A MangaDex object and the same plain name collapse into one entry.
    assert dd_after(page, "Artists") == "Bob Artist"
    assert dd_after(page, "Status") == "Completed"
    tags = page.find(lambda node: node.attrs.get("aria-label") == "Tags")
    assert [item.text for item in tags.find_all(tag("li"))] == ["Comedy", "Drama"]
    assert "First line.\nSecond line." in response.text

    cover = page.find(tag("img"))
    assert cover.attrs["src"] == LIBRARY_COVER.format(manga_id=manga_id)
    assert cover.attrs["alt"] == "Cover of Blue Sky"
    link = page.find(lambda node: node.tag == "a" and node.text == "Open on MangaDex")
    assert link.attrs["href"] == f"https://mangadex.org/title/{mangadex_id}/blue-sky"
    assert set(link.attrs["rel"].split()) == {"noopener", "noreferrer"}


def test_detail_shows_unknown_for_missing_people_and_flags_unmonitored(web_client, add_manga):
    manga_id = add_manga(authors=[], artists=None, tags=[], monitored=False, status="hiatus")
    page = parse(web_client().get(detail_url(manga_id)).text)
    assert dd_after(page, "Authors") == "Unknown"
    assert dd_after(page, "Artists") == "Unknown"
    assert dd_after(page, "Status") == "Hiatus · Not monitored"
    assert not page.find_all(lambda node: node.attrs.get("aria-label") == "Tags")


@pytest.mark.parametrize("stored", [None, "javascript:alert(1)", "https://example.com/title/x"])
def test_mangadex_link_is_built_from_the_id_unless_the_stored_url_is_on_mangadex(web_client, add_manga, stored):
    mangadex_id = str(uuid.uuid4())
    manga_id = add_manga(mangadex_id=mangadex_id, mangadex_url=stored)
    response = web_client().get(detail_url(manga_id))
    link = parse(response.text).find(lambda node: node.tag == "a" and node.text == "Open on MangaDex")
    assert link.attrs["href"] == f"https://mangadex.org/title/{mangadex_id}"
    assert "javascript:" not in response.text


def test_detail_uses_the_custom_title_as_display_title(web_client, add_manga):
    manga_id = add_manga(custom_title="My Own Title", titles={"en": "Blue Sky"})
    page = parse(web_client().get(detail_url(manga_id)).text)
    assert page.find(tag("h1")).text == "My Own Title"
    assert page.find(tag("title")).text.startswith("My Own Title")
    alternatives = page.find(lambda node: node.attrs.get("aria-label") == "Alternative titles")
    assert [item.text for item in alternatives.find_all(tag("li"))] == ["Blue Sky"]


def test_totals_count_volumes_and_chapters_in_the_preferred_language(web_client, add_manga, settings_row):
    settings_row(preferred_language="fr")
    manga_id = add_manga(
        volumes=[
            {"volume_label": "1", "sort_key": 1.0, "chapter_count": 2},
            {"volume_label": UNKNOWN, "sort_key": float("inf"), "chapter_count": 1},
        ],
        chapters=[
            {"chapter_number": "1", "volume_label": "1", "language": "fr"},
            {"chapter_number": "2", "volume_label": "1", "language": "fr"},
            {"chapter_number": "2", "volume_label": "1", "language": "en"},
            {"chapter_number": "3", "volume_label": UNKNOWN, "language": None},
        ],
    )
    page = parse(web_client().get(detail_url(manga_id)).text)
    assert dd_after(page, "Volumes and chapters") == "2 volumes, 3 chapters in fr"


def test_totals_use_singular_wording_for_one(web_client, add_manga):
    manga_id = add_manga(
        volumes=[{"volume_label": "1", "sort_key": 1.0, "chapter_count": 1}],
        chapters=[{"chapter_number": "1", "volume_label": "1", "language": "en"}],
    )
    page = parse(web_client().get(detail_url(manga_id)).text)
    assert dd_after(page, "Volumes and chapters") == "1 volume, 1 chapter in en"


def test_volumes_are_listed_in_sort_key_order_with_their_details(web_client, add_manga, library_root):
    (library_root / "Blue Sky").mkdir()
    (library_root / "Blue Sky" / "Blue Sky Vol. 1.cbz").write_bytes(b"x")
    manga_id = add_manga(
        volumes=[
            {"volume_label": UNKNOWN, "sort_key": float("inf"), "chapter_count": 1},
            {"volume_label": "10", "sort_key": 10.0, "chapter_count": 0, "file_state": "queued"},
            {"volume_label": "2.5", "sort_key": 2.5, "chapter_count": 1,
             "earliest_chapter_at": datetime(2021, 3, 4), "latest_chapter_at": datetime(2021, 3, 4, 18)},
            {"volume_label": "1", "sort_key": 1.0, "chapter_count": 3,
             "earliest_chapter_at": datetime(2020, 1, 2), "latest_chapter_at": datetime(2020, 5, 6),
             "file_path": "Blue Sky/Blue Sky Vol. 1.cbz", "file_format": "cbz", "file_state": "downloaded"},
        ],
    )
    page = parse(web_client().get(detail_url(manga_id)).text)
    rows = volume_rows(page)
    names = [row.find(lambda node: node.tag == "span" and "font-medium" in node.attrs.get("class", "")).text
             for row in rows]
    assert names == ["Volume 1", "Volume 2.5", "Volume 10", "Unknown volume"]

    first = rows[0].find(tag("summary"))
    assert "3 chapters" in first.text
    assert [time.attrs["datetime"] for time in first.find_all(tag("time"))] == ["2020-01-02", "2020-05-06"]
    assert "2020-01-02 to 2020-05-06" in first.text
    assert "Downloaded" in first.text and "CBZ" in first.text

    # Chapters published on the same day show one date, not a range.
    second = rows[1].find(tag("summary"))
    assert re.search(r"\b1 chapter\b(?!s)", second.text)
    assert [time.attrs["datetime"] for time in second.find_all(tag("time"))] == ["2021-03-04"]
    assert "Missing" in second.text

    assert "0 chapters" in summary_of(rows[2]) and "Queued" in summary_of(rows[2])
    assert not rows[3].find(tag("summary")).find_all(tag("time"))


def test_detail_without_volumes_says_none_are_available(web_client, add_manga):
    page = parse(web_client().get(detail_url(add_manga())).text)
    assert volume_rows(page) == []
    assert "No volumes are available yet in en." in page.text


PUBLISHER_URL = "https://global.manga-up.com/manga/164/14826"
PUBLISHER_NOTICE = "is published on the publisher's site"


def test_a_manga_whose_chapters_are_all_external_links_to_the_publisher(web_client, add_manga):
    manga_id = add_manga(external_chapters_url=PUBLISHER_URL)

    response = web_client().get(detail_url(manga_id))

    page = parse(response.text)
    notice = page.find(lambda node: node.tag == "p" and PUBLISHER_NOTICE in node.text)
    assert notice.attrs["role"] == "status"
    assert "Every chapter in en is published on the publisher's site" in notice.text
    link = notice.find(tag("a"))
    assert link.attrs["href"] == PUBLISHER_URL
    assert link.text == "Read on global.manga-up.com"
    assert set(link.attrs["rel"].split()) == {"noopener", "noreferrer"}
    assert "No volumes are available yet" not in response.text


def test_a_manga_with_hosted_chapters_shows_no_publisher_notice(web_client, add_manga):
    manga_id = add_manga(
        volumes=[{"volume_label": "1", "sort_key": 1.0, "chapter_count": 1}],
        chapters=[{"chapter_number": "1", "volume_label": "1", "language": "en"}],
        external_chapters_url=PUBLISHER_URL,
    )

    response = web_client().get(detail_url(manga_id))

    assert PUBLISHER_NOTICE not in response.text
    assert PUBLISHER_URL not in response.text


@pytest.mark.parametrize("stored", ["javascript:alert(1)", "ftp://publisher.example/1", "https:///chapter/1"])
def test_a_stored_publisher_link_that_is_not_http_is_not_rendered(web_client, add_manga, stored):
    manga_id = add_manga(external_chapters_url=stored)

    response = web_client().get(detail_url(manga_id))

    assert PUBLISHER_NOTICE not in response.text
    assert stored not in response.text
    assert "No volumes are available yet in en." in response.text


# Chapter expansion


def test_each_volume_expands_through_htmx_with_a_plain_link_fallback(web_client, add_manga, db_session_factory):
    manga_id = add_manga(volumes=[{"volume_label": "1", "sort_key": 1.0}])
    volume_id = volume_ids(db_session_factory, manga_id)["1"]
    page = parse(web_client().get(detail_url(manga_id)).text)
    row = page.find(tag("li", id=f"volume-{volume_id}"))
    details = row.find(tag("details"))
    url = chapters_url(manga_id, volume_id)
    assert details.attrs["hx-get"] == url
    assert details.attrs["hx-trigger"] == "toggle once"
    target = details.attrs["hx-target"]
    assert target == f"#volume-{volume_id}-chapters"
    container = row.find(tag("div", id=target[1:]))
    assert container.find(tag("a")).attrs["href"] == url


def test_expanded_volume_lists_its_chapters_in_reading_order(web_client, add_manga, db_session_factory):
    manga_id = add_manga(
        volumes=[{"volume_label": "1", "sort_key": 1.0}, {"volume_label": "2", "sort_key": 2.0}],
        chapters=[
            {"chapter_number": "10", "title": "Ten", "volume_label": "1", "language": "en",
             "publish_date": datetime(2020, 3, 1, 9, 30)},
            {"chapter_number": "2", "title": "Two", "volume_label": "1", "language": "en",
             "publish_date": datetime(2020, 1, 1)},
            {"chapter_number": "2.5", "title": None, "volume_label": "1", "language": None},
            {"chapter_number": "3", "title": "Other volume", "volume_label": "2", "language": "en"},
            {"chapter_number": "4", "title": "Other language", "volume_label": "1", "language": "fr"},
        ],
    )
    volume_id = volume_ids(db_session_factory, manga_id)["1"]
    response = web_client().get(chapters_url(manga_id, volume_id), headers=HTMX)
    assert response.status_code == 200
    assert "<html" not in response.text
    items = parse(response.text).find(tag("ol")).find_all(tag("li"))
    texts = [item.find(tag("span")).text for item in items]
    assert texts == ["Chapter 2: Two", "Chapter 2.5", "Chapter 10: Ten"]
    dates = [[time.attrs["datetime"] for time in item.find_all(tag("time"))] for item in items]
    assert dates == [["2020-01-01"], [], ["2020-03-01"]]
    assert items[2].find(tag("time")).text == "2020-03-01"


def test_chapters_without_a_number_are_shown_as_oneshot(web_client, add_manga, db_session_factory):
    manga_id = add_manga(
        volumes=[{"volume_label": UNKNOWN, "sort_key": float("inf")}],
        chapters=[
            {"chapter_number": None, "title": "Special", "volume_label": UNKNOWN, "language": "en"},
            {"chapter_number": "1", "title": None, "volume_label": UNKNOWN, "language": "en"},
        ],
    )
    volume_id = volume_ids(db_session_factory, manga_id)[UNKNOWN]
    response = web_client().get(chapters_url(manga_id, volume_id), headers=HTMX)
    texts = [item.find(tag("span")).text for item in parse(response.text).find(tag("ol")).find_all(tag("li"))]
    assert texts == ["Chapter 1", "Oneshot: Special"]


def test_expanding_a_volume_without_chapters_says_so(web_client, add_manga, db_session_factory):
    manga_id = add_manga(volumes=[{"volume_label": "1", "sort_key": 1.0}])
    volume_id = volume_ids(db_session_factory, manga_id)["1"]
    response = web_client().get(chapters_url(manga_id, volume_id), headers=HTMX)
    assert response.status_code == 200
    assert "No chapters are listed for this volume." in response.text


def test_chapter_list_without_htmx_is_a_full_page(web_client, add_manga, db_session_factory):
    manga_id = add_manga(
        volumes=[{"volume_label": UNKNOWN, "sort_key": float("inf")}],
        chapters=[{"chapter_number": "7", "title": "Seven", "volume_label": UNKNOWN, "language": "en"}],
    )
    volume_id = volume_ids(db_session_factory, manga_id)[UNKNOWN]
    response = web_client().get(chapters_url(manga_id, volume_id))
    assert response.status_code == 200
    page = parse(response.text)
    assert page.find(tag("html"))
    assert page.find(tag("h1")).text == "Blue Sky: Unknown volume"
    assert "Chapter 7: Seven" in page.text
    back = page.find(lambda node: node.tag == "a" and node.text.startswith("Back to"))
    assert back.attrs["href"] == detail_url(manga_id)


# View history


def test_opening_the_page_records_the_view(web_client, add_manga, db_session_factory):
    manga_id = add_manga()
    client = web_client(STANDARD)
    before = utc_now()
    assert client.get(detail_url(manga_id)).status_code == 200
    after = utc_now()
    rows = history(db_session_factory)
    assert [(row.user_id, row.manga_id) for row in rows] == [(client.user.id, manga_id)]
    assert before - timedelta(seconds=1) <= rows[0].viewed_at <= after + timedelta(seconds=1)


def test_a_repeat_view_updates_the_view_time(web_client, add_manga, db_session_factory):
    manga_id = add_manga()
    client = web_client()
    client.get(detail_url(manga_id))
    old = datetime(2000, 1, 1)
    with db_session_factory() as session:
        session.scalars(select(UserMangaHistory)).one().viewed_at = old
        session.commit()
    client.get(detail_url(manga_id))
    rows = history(db_session_factory)
    assert len(rows) == 1
    assert rows[0].viewed_at > old + timedelta(days=365)


def test_views_are_kept_per_user_and_per_manga(web_client, add_manga, db_session_factory):
    first = add_manga()
    second = add_manga(title="Red Sea", titles={"en": "Red Sea"}, folder_name="Red Sea")
    admin = web_client()
    reader = web_client(STANDARD)
    admin.get(detail_url(first))
    reader.get(detail_url(first))
    reader.get(detail_url(second))
    assert sorted((row.user_id, row.manga_id) for row in history(db_session_factory)) == sorted(
        [(admin.user.id, first), (reader.user.id, first), (reader.user.id, second)]
    )


def test_expanding_a_volume_or_a_missing_manga_records_no_view(web_client, add_manga, db_session_factory):
    manga_id = add_manga(volumes=[{"volume_label": "1", "sort_key": 1.0}])
    volume_id = volume_ids(db_session_factory, manga_id)["1"]
    client = web_client()
    client.get(chapters_url(manga_id, volume_id), headers=HTMX)
    client.get(detail_url(manga_id + 1000))
    assert history(db_session_factory) == []


def test_anonymous_request_is_turned_away_without_recording(web_client, add_manga, db_session_factory):
    manga_id = add_manga()
    web_client()  # A user must exist, or the gate sends everyone to first-run setup.
    anonymous = web_client(None)
    response = anonymous.get(detail_url(manga_id), follow_redirects=False)
    assert response.status_code == 303
    assert response.headers["location"] == "/sign-in"
    assert history(db_session_factory) == []


# File-not-found refresh


def test_volumes_whose_file_is_gone_are_marked_file_not_found(web_client, add_manga, library_root, db_session_factory):
    folder = library_root / "Blue Sky"
    folder.mkdir()
    (folder / "Blue Sky Vol. 1.epub").write_bytes(b"x")
    manga_id = add_manga(
        volumes=[
            {"volume_label": "1", "sort_key": 1.0, "file_path": "Blue Sky/Blue Sky Vol. 1.epub",
             "file_format": "epub", "file_state": "downloaded"},
            {"volume_label": "2", "sort_key": 2.0, "file_path": "Blue Sky/Blue Sky Vol. 2.epub",
             "file_format": "epub", "file_state": "downloaded"},
            {"volume_label": UNKNOWN, "sort_key": float("inf"), "file_path": "Blue Sky/Blue Sky Vol. None.epub",
             "file_format": "epub", "file_state": "downloaded"},
        ],
    )
    page = parse(web_client().get(detail_url(manga_id)).text)
    assert file_states(db_session_factory, manga_id) == {
        "1": "downloaded",
        "2": "file-not-found",
        UNKNOWN: "file-not-found",
    }
    # The page shows the refreshed states, not the ones read before the check.
    states = [summary_of(row) for row in volume_rows(page)]
    assert "Downloaded" in states[0] and "File not found" not in states[0]
    assert "File not found" in states[1] and "File not found" in states[2]


def test_volumes_without_a_downloaded_file_are_left_alone(web_client, add_manga, db_session_factory):
    manga_id = add_manga(
        volumes=[
            {"volume_label": "1", "sort_key": 1.0, "file_state": "missing"},
            {"volume_label": "2", "sort_key": 2.0, "file_state": "queued"},
            {"volume_label": "3", "sort_key": 3.0, "file_state": "file-not-found",
             "file_path": "Blue Sky/Blue Sky Vol. 3.epub"},
        ],
    )
    web_client().get(detail_url(manga_id))
    assert file_states(db_session_factory, manga_id) == {"1": "missing", "2": "queued", "3": "file-not-found"}


def test_a_stored_path_outside_the_library_root_counts_as_not_found(
    web_client, add_manga, library_root, db_session_factory
):
    # The file exists, so only the refusal to look outside the Library_Root can mark it.
    (library_root.parent / "Outside.epub").write_bytes(b"x")
    manga_id = add_manga(
        volumes=[{"volume_label": "1", "sort_key": 1.0, "file_path": "../Outside.epub",
                  "file_format": "epub", "file_state": "downloaded"}],
    )
    assert web_client().get(detail_url(manga_id)).status_code == 200
    assert file_states(db_session_factory, manga_id) == {"1": "file-not-found"}


def test_states_are_left_unchanged_while_the_library_root_is_unset(
    web_client, add_manga, settings_row, db_session_factory
):
    manga_id = add_manga(
        volumes=[{"volume_label": "1", "sort_key": 1.0, "file_path": "Blue Sky/Blue Sky Vol. 1.epub",
                  "file_format": "epub", "file_state": "downloaded"}],
    )
    settings_row(library_root="")
    assert web_client().get(detail_url(manga_id)).status_code == 200
    assert file_states(db_session_factory, manga_id) == {"1": "downloaded"}


def test_only_the_viewed_manga_is_refreshed(web_client, add_manga, db_session_factory):
    downloaded = {"sort_key": 1.0, "volume_label": "1", "file_format": "epub", "file_state": "downloaded"}
    viewed = add_manga(volumes=[{**downloaded, "file_path": "Blue Sky/Blue Sky Vol. 1.epub"}])
    other = add_manga(
        title="Red Sea", titles={"en": "Red Sea"}, folder_name="Red Sea",
        volumes=[{**downloaded, "file_path": "Red Sea/Red Sea Vol. 1.epub"}],
    )
    web_client().get(detail_url(viewed))
    assert file_states(db_session_factory, viewed) == {"1": "file-not-found"}
    assert file_states(db_session_factory, other) == {"1": "downloaded"}


# 404


def test_unknown_manga_gives_the_404_error_page(web_client):
    response = web_client().get(detail_url(424242))
    assert response.status_code == 404
    assert "<html" in response.text
    assert MANGA_NOT_FOUND_MESSAGE in response.text


def test_unknown_manga_over_htmx_gives_a_404_notification(web_client):
    response = web_client().get(detail_url(424242), headers=HTMX)
    assert response.status_code == 404
    assert "<html" not in response.text
    assert MANGA_NOT_FOUND_MESSAGE in response.text


def test_a_deleted_manga_gives_404(web_client, add_manga, db_session_factory):
    manga_id = add_manga()
    with db_session_factory() as session:
        session.delete(session.get(Manga, manga_id))
        session.commit()
    assert web_client().get(detail_url(manga_id)).status_code == 404


# Refresh after an action on the page


def listener_for(page: Node, event: str) -> Node:
    (listener,) = page.find_all(lambda node: node.attrs.get("hx-trigger") == f"{event} from:body")
    return listener


def oob_parts(html: str) -> dict[str, Node]:
    parts = parse(html).find_all(lambda node: "hx-swap-oob" in node.attrs)
    assert all(part.attrs["hx-swap-oob"] == "true" for part in parts)
    return {part.attrs["id"]: part for part in parts}


@pytest.fixture
def two_volume_manga(add_manga, library_root, db_session_factory):
    (library_root / "Blue Sky").mkdir()
    (library_root / "Blue Sky" / "Blue Sky Vol. 1.cbz").write_bytes(b"x")
    manga_id = add_manga(
        volumes=[
            {"volume_label": "1", "sort_key": 1.0, "chapter_count": 1, "file_state": "downloaded",
             "file_path": "Blue Sky/Blue Sky Vol. 1.cbz", "file_format": "cbz"},
            {"volume_label": "2", "sort_key": 2.0, "chapter_count": 1},
        ],
    )
    return manga_id, volume_ids(db_session_factory, manga_id)


@pytest.mark.parametrize("event", [JOBS_CHANGED_EVENT, MANGA_CHANGED_EVENT])
def test_the_page_listens_for_the_events_its_actions_send(web_client, two_volume_manga, event):
    manga_id, _ = two_volume_manga
    page = parse(web_client().get(detail_url(manga_id)).text)

    listener = listener_for(page, event)

    assert listener.attrs["hx-get"].startswith(MANGA_DETAIL_PARTS.format(manga_id=manga_id))
    assert listener.attrs["hx-swap"] == "none"


def test_a_manga_change_refreshes_the_title_format_forms_and_volumes(web_client, two_volume_manga, db_session_factory):
    manga_id, ids = two_volume_manga
    client = web_client()
    page = parse(client.get(detail_url(manga_id)).text)
    url = listener_for(page, MANGA_CHANGED_EVENT).attrs["hx-get"]
    with db_session_factory() as session:
        manga = session.get(Manga, manga_id)
        manga.custom_title = "Bright Sky"
        manga.format_override = "pdf"
        volume = session.get(Volume, ids["1"])
        volume.file_state, volume.file_path, volume.file_format = "missing", None, None
        session.commit()

    response = client.get(url, headers=HTMX)

    assert response.status_code == 200
    parts = oob_parts(response.text)
    # Every part replaces an element of the same id that the page already has.
    for part_id in parts:
        assert page.find_all(lambda node, part_id=part_id: node.attrs.get("id") == part_id), part_id
    assert parts["manga-overview"].find(tag("h1")).text == "Bright Sky"
    assert dd_after(parts["manga-overview"], "Format") == "PDF"
    forms = parts["manga-manage-forms"]
    assert forms.find(lambda node: node.attrs.get("name") == "custom_title").attrs["value"] == "Bright Sky"
    assert forms.find(tag("option", value="pdf")).attrs.get("selected") is not None
    assert "Use the MangaDex title" in forms.text
    first_facts = parts[f"volume-{ids['1']}-facts"].text
    assert "Missing" in first_facts and "CBZ" not in first_facts
    assert "Delete file" not in parts[f"volume-{ids['1']}-actions"].text
    assert f"volume-{ids['2']}-facts" in parts
    # The chapter lists and the panels holding dialogs and notices are left as they are.
    assert not any(part_id.endswith(("-chapters", "-panel")) for part_id in parts)


def test_a_download_change_refreshes_only_the_volumes(web_client, two_volume_manga, db_session_factory):
    manga_id, ids = two_volume_manga
    client = web_client()
    page = parse(client.get(detail_url(manga_id)).text)
    url = listener_for(page, JOBS_CHANGED_EVENT).attrs["hx-get"]
    with db_session_factory() as session:
        session.get(Volume, ids["2"]).file_state = "queued"
        session.commit()

    response = client.get(url, headers=HTMX)

    assert response.status_code == 200
    parts = oob_parts(response.text)
    volume_parts = {f"volume-{ids[label]}-{kind}" for label in ("1", "2") for kind in ("facts", "actions")}
    assert set(parts) == volume_parts | {DOWNLOAD_PROGRESS_ID, DOWNLOAD_POLL_ID}
    assert "Queued" in parts[f"volume-{ids['2']}-facts"].text
    assert "Downloaded" in parts[f"volume-{ids['1']}-facts"].text
    assert "Delete file" in parts[f"volume-{ids['1']}-actions"].text
    # The refreshed buttons still submit with the user's CSRF token.
    assert f'value="{client.csrf_token}"' in response.text


def test_refreshing_records_no_view(web_client, two_volume_manga, db_session_factory):
    manga_id, _ = two_volume_manga
    client = web_client()

    client.get(MANGA_DETAIL_PARTS.format(manga_id=manga_id), headers=HTMX)

    assert history(db_session_factory) == []


def test_refreshing_after_the_manga_was_deleted_changes_nothing_on_the_page(web_client, add_manga, db_session_factory):
    manga_id = add_manga()
    with db_session_factory() as session:
        session.delete(session.get(Manga, manga_id))
        session.commit()

    response = web_client().get(MANGA_DETAIL_PARTS.format(manga_id=manga_id), headers=HTMX)

    # Every caller swaps nothing, so the "deleted" notice the delete action left stays in place.
    assert response.status_code == 286
    assert response.text == ""


# Refresh while the Background_Worker works on the manga's downloads


DOWNLOAD_POLL_ID = "manga-download-poll"


def download_poll(node: Node) -> Node:
    (poll,) = node.find_all(lambda child: child.attrs.get("id") == DOWNLOAD_POLL_ID)
    return poll


def assert_polls_the_volumes(poll: Node, manga_id: int) -> None:
    assert re.fullmatch(r"every \d+s", poll.attrs.get("hx-trigger", "")), poll.attrs
    assert poll.attrs["hx-get"] == f"{MANGA_DETAIL_PARTS.format(manga_id=manga_id)}?volumes_only=true"
    assert poll.attrs["hx-swap"] == "none"


def assert_not_polling(poll: Node) -> None:
    assert "hx-trigger" not in poll.attrs and "hx-get" not in poll.attrs, poll.attrs


def add_job(factory, manga_id: int, state: str) -> int:
    with factory() as session:
        job = DownloadJob(manga_id=manga_id, scope="one", volume_labels=["2"], state=state)
        session.add(job)
        session.commit()
        return job.id


@pytest.mark.parametrize("state", ["queued", "downloading", "converting"])
def test_the_page_polls_its_volumes_while_a_download_of_the_manga_is_active(
    web_client, two_volume_manga, db_session_factory, state
):
    manga_id, _ = two_volume_manga
    add_job(db_session_factory, manga_id, state)

    page = parse(web_client().get(detail_url(manga_id)).text)

    assert_polls_the_volumes(download_poll(page), manga_id)


@pytest.mark.parametrize("state", [None, "completed", "failed", "cancelled", "other-manga"])
def test_the_page_does_not_poll_without_an_active_download_of_the_manga(
    web_client, two_volume_manga, add_manga, db_session_factory, state
):
    manga_id, _ = two_volume_manga
    if state == "other-manga":
        other = add_manga(title="Red Sea", titles={"en": "Red Sea"}, folder_name="Red Sea")
        add_job(db_session_factory, other, "downloading")
    elif state is not None:
        add_job(db_session_factory, manga_id, state)

    page = parse(web_client().get(detail_url(manga_id)).text)

    assert_not_polling(download_poll(page))


def test_polling_shows_a_download_the_worker_finished_and_then_stops(
    web_client, two_volume_manga, library_root, db_session_factory
):
    manga_id, ids = two_volume_manga
    job_id = add_job(db_session_factory, manga_id, "downloading")
    with db_session_factory() as session:
        session.get(Volume, ids["2"]).file_state = "queued"
        session.commit()
    client = web_client()
    url = download_poll(parse(client.get(detail_url(manga_id)).text)).attrs["hx-get"]

    still_running = oob_parts(client.get(url, headers=HTMX).text)
    assert "Queued" in still_running[f"volume-{ids['2']}-facts"].text
    assert_polls_the_volumes(still_running[DOWNLOAD_POLL_ID], manga_id)

    # The Background_Worker finishes the job and links the file.
    (library_root / "Blue Sky" / "Blue Sky Vol. 2.cbz").write_bytes(b"x")
    with db_session_factory() as session:
        session.get(DownloadJob, job_id).state = "completed"
        volume = session.get(Volume, ids["2"])
        volume.file_state, volume.file_path, volume.file_format = "downloaded", "Blue Sky/Blue Sky Vol. 2.cbz", "cbz"
        session.commit()
    finished = oob_parts(client.get(url, headers=HTMX).text)

    assert "Downloaded" in finished[f"volume-{ids['2']}-facts"].text
    assert "Delete file" in finished[f"volume-{ids['2']}-actions"].text
    assert_not_polling(finished[DOWNLOAD_POLL_ID])


def test_a_download_queued_from_the_page_starts_polling(web_client, two_volume_manga, db_session_factory):
    manga_id, _ = two_volume_manga
    client = web_client()
    page = parse(client.get(detail_url(manga_id)).text)
    assert_not_polling(download_poll(page))
    add_job(db_session_factory, manga_id, "queued")

    parts = oob_parts(client.get(listener_for(page, JOBS_CHANGED_EVENT).attrs["hx-get"], headers=HTMX).text)

    assert_polls_the_volumes(parts[DOWNLOAD_POLL_ID], manga_id)


def test_deleting_the_manga_from_its_page_during_a_download_stops_the_polling(
    web_client, two_volume_manga, db_session_factory
):
    manga_id, _ = two_volume_manga
    add_job(db_session_factory, manga_id, "queued")
    client = web_client()
    page = parse(client.get(detail_url(manga_id)).text)
    poll = download_poll(page)
    assert_polls_the_volumes(poll, manga_id)
    delete_form = page.find(lambda node: node.tag == "form" and node.text == "Delete manga")

    deleted = client.post(delete_form.attrs["hx-post"], data={"confirm": "yes"}, headers=HTMX)

    assert "Cancelled 1 queued download." in deleted.text
    # The deletion swaps only the manage panel, so the poll element stays and fires once more.
    assert DOWNLOAD_POLL_ID not in deleted.text
    response = client.get(poll.attrs["hx-get"], headers=HTMX)
    # 286 is htmx's signal to stop polling the element.
    assert response.status_code == 286
    assert response.text == ""


@pytest.mark.parametrize("headers", [{}, HTMX])
def test_chapters_of_an_unknown_or_foreign_volume_give_404(web_client, add_manga, db_session_factory, headers):
    first = add_manga(volumes=[{"volume_label": "1", "sort_key": 1.0}])
    second = add_manga(title="Red Sea", titles={"en": "Red Sea"}, folder_name="Red Sea",
                       volumes=[{"volume_label": "1", "sort_key": 1.0}])
    own = volume_ids(db_session_factory, first)["1"]
    foreign = volume_ids(db_session_factory, second)["1"]
    client = web_client()

    for url, message in (
        (chapters_url(first, foreign), VOLUME_NOT_FOUND_MESSAGE),
        (chapters_url(first, 999999), VOLUME_NOT_FOUND_MESSAGE),
        (chapters_url(999999, own), MANGA_NOT_FOUND_MESSAGE),
    ):
        response = client.get(url, headers=headers)
        assert response.status_code == 404, url
        assert message in response.text


# Cover layout

_CSS_RULE = re.compile(r"([^{}]+)\{([^{}]*)\}")
_CSS_COMMENT = re.compile(r"/\*.*?\*/", re.S)


def winning_width(classes: list[str]) -> Optional[str]:
    """The width the page's stylesheets give an element with these classes, ignoring media queries."""
    links = re.findall(r'href="/static/css/([\w.-]+\.css)"', (FRONTEND / "templates" / "base.html").read_text())
    assert links, "base.html links no stylesheets"
    selectors = {f".{name}" for name in classes}
    width = None
    # Single-class rules share one specificity, so the last width in link order wins.
    for name in links:
        css = _CSS_COMMENT.sub("", (FRONTEND / "static" / "css" / name).read_text(encoding="utf-8"))
        for rule_selectors, body in _CSS_RULE.findall(css):
            if not any(part.strip() in selectors for part in rule_selectors.split(",")):
                continue
            for declaration in body.split(";"):
                prop, _, value = declaration.partition(":")
                if prop.strip() == "width":
                    width = value.strip()
    return width


def test_the_detail_cover_keeps_a_fixed_width_beside_the_details(web_client, add_manga):
    page = parse(web_client().get(detail_url(add_manga())).text)
    cover = page.find(lambda node: node.tag == "img" and node.attrs.get("alt", "").startswith("Cover of"))
    width = winning_width(cover.attrs["class"].split())
    # A full-width cover leaves the title and metadata beside it no room at all.
    assert width is not None and width != "100%"
    # The grid tiles of the dashboard and search pages still fill their cells.
    assert winning_width(["cover"]) == "100%"


# Saving a volume file to the device

def file_url(manga_id: int, volume_id: int) -> str:
    return MANGA_VOLUME_FILE.format(manga_id=manga_id, volume_id=volume_id)


def attachment_name(header: str) -> str:
    kind, _, parameter = header.partition(";")
    assert kind == "attachment"
    key, _, value = parameter.strip().partition("=")
    if key == "filename*":
        charset, _, encoded = value.partition("''")
        return unquote(encoded, encoding=charset)
    assert key == "filename"
    return value.strip('"')


def save_links(page: Node, volume_id: int) -> list[Node]:
    actions = page.find(tag("div", id=f"volume-{volume_id}-actions"))
    return actions.find_all(lambda node: node.tag == "a" and node.text == "Save to device")


@pytest.fixture
def downloaded_volume(add_manga, library_root, db_session_factory):
    (library_root / "Blue Sky").mkdir()
    (library_root / "Blue Sky" / "Blue Sky Vol. 1.epub").write_bytes(b"epub bytes")
    manga_id = add_manga(
        volumes=[{"volume_label": "1", "sort_key": 1.0, "file_state": "downloaded",
                  "file_path": "Blue Sky/Blue Sky Vol. 1.epub", "file_format": "epub"}],
    )
    return manga_id, volume_ids(db_session_factory, manga_id)["1"]


@pytest.mark.parametrize("role", [ADMIN, STANDARD])
def test_a_signed_in_user_saves_the_volume_file(web_client, downloaded_volume, role):
    manga_id, volume_id = downloaded_volume
    response = web_client(role).get(file_url(manga_id, volume_id))
    assert response.status_code == 200
    assert response.content == b"epub bytes"
    assert response.headers["content-type"] == "application/epub+zip"
    assert attachment_name(response.headers["content-disposition"]) == "Blue Sky Vol. 1.epub"


def test_saving_records_no_view(web_client, downloaded_volume, db_session_factory):
    manga_id, volume_id = downloaded_volume
    web_client().get(file_url(manga_id, volume_id))
    assert history(db_session_factory) == []


def test_a_volume_without_a_file_gives_404(web_client, add_manga, db_session_factory):
    manga_id = add_manga(volumes=[{"volume_label": "1", "sort_key": 1.0}])
    response = web_client().get(file_url(manga_id, volume_ids(db_session_factory, manga_id)["1"]))
    assert response.status_code == 404
    assert VOLUME_FILE_NOT_FOUND_MESSAGE in response.text
    assert file_states(db_session_factory, manga_id) == {"1": "missing"}


def test_a_missing_file_gives_404_and_marks_the_volume_not_found(
    web_client, downloaded_volume, library_root, db_session_factory
):
    manga_id, volume_id = downloaded_volume
    (library_root / "Blue Sky" / "Blue Sky Vol. 1.epub").unlink()
    response = web_client().get(file_url(manga_id, volume_id))
    assert response.status_code == 404
    assert VOLUME_FILE_NOT_FOUND_MESSAGE in response.text
    assert file_states(db_session_factory, manga_id) == {"1": "file-not-found"}


def test_a_stored_path_outside_the_library_root_is_refused(
    web_client, add_manga, library_root, db_session_factory
):
    # The file exists, so only the refusal to look outside the Library_Root keeps it from being sent.
    (library_root.parent / "Outside.epub").write_bytes(b"secret")
    manga_id = add_manga(
        volumes=[{"volume_label": "1", "sort_key": 1.0, "file_path": "../Outside.epub",
                  "file_format": "epub", "file_state": "downloaded"}],
    )
    response = web_client().get(file_url(manga_id, volume_ids(db_session_factory, manga_id)["1"]))
    assert response.status_code == 404
    assert b"secret" not in response.content
    assert file_states(db_session_factory, manga_id) == {"1": "file-not-found"}


def test_saving_while_the_library_root_is_unset_gives_404(web_client, downloaded_volume, settings_row):
    manga_id, volume_id = downloaded_volume
    settings_row(library_root="")
    assert web_client().get(file_url(manga_id, volume_id)).status_code == 404


def test_saving_an_unknown_or_foreign_volume_gives_404(web_client, downloaded_volume, add_manga, db_session_factory):
    manga_id, volume_id = downloaded_volume
    other = add_manga(title="Red Sea", titles={"en": "Red Sea"}, folder_name="Red Sea")
    client = web_client()
    for url, message in (
        (file_url(other, volume_id), VOLUME_NOT_FOUND_MESSAGE),
        (file_url(manga_id, 999999), VOLUME_NOT_FOUND_MESSAGE),
        (file_url(999999, volume_id), MANGA_NOT_FOUND_MESSAGE),
    ):
        response = client.get(url)
        assert response.status_code == 404, url
        assert message in response.text


def test_saving_anonymously_is_turned_away(web_client, downloaded_volume):
    manga_id, volume_id = downloaded_volume
    web_client()  # A user must exist, or the gate sends everyone to first-run setup.
    response = web_client(None).get(file_url(manga_id, volume_id), follow_redirects=False)
    assert response.status_code == 303
    assert response.headers["location"] == "/sign-in"


def test_only_a_volume_with_a_file_offers_saving_to_the_device(web_client, two_volume_manga):
    manga_id, ids = two_volume_manga
    page = parse(web_client(STANDARD).get(detail_url(manga_id)).text)
    [link] = save_links(page, ids["1"])
    assert link.attrs["href"] == file_url(manga_id, ids["1"])
    # A plain link, so the browser saves the file instead of HTMX swapping it into the page.
    assert not any(name.startswith("hx-") for name in link.attrs)
    assert save_links(page, ids["2"]) == []


def test_a_volume_whose_file_is_gone_does_not_offer_saving(web_client, two_volume_manga, library_root):
    manga_id, ids = two_volume_manga
    (library_root / "Blue Sky" / "Blue Sky Vol. 1.cbz").unlink()
    page = parse(web_client().get(detail_url(manga_id)).text)
    assert save_links(page, ids["1"]) == []


def test_refreshed_volumes_keep_the_save_button(web_client, two_volume_manga):
    manga_id, ids = two_volume_manga
    response = web_client().get(MANGA_DETAIL_PARTS.format(manga_id=manga_id) + "?volumes_only=true", headers=HTMX)
    [link] = save_links(parse(response.text), ids["1"])
    assert link.attrs["href"] == file_url(manga_id, ids["1"])


# Download progress at the top of the volume list

DOWNLOAD_PROGRESS_ID = "manga-download-progress"


def add_job_with_progress(factory, manga_id: int, state: str, progress: dict, created_at: datetime) -> int:
    with factory() as session:
        job = DownloadJob(
            manga_id=manga_id,
            scope="one",
            volume_labels=["2"],
            state=state,
            progress=progress,
            created_at=created_at,
        )
        session.add(job)
        session.commit()
        return job.id


def _downloading(done: int, total: Optional[int]) -> dict:
    return {"phase": "downloading", "done": done, "total": total, "paused": False}


def download_progress(node: Node) -> Node:
    (wrapper,) = node.find_all(lambda child: child.attrs.get("id") == DOWNLOAD_PROGRESS_ID)
    return wrapper


def test_the_running_download_shows_one_bar_above_the_volumes(web_client, two_volume_manga, db_session_factory):
    manga_id, _ = two_volume_manga
    add_job_with_progress(db_session_factory, manga_id, "downloading", _downloading(312, 840), datetime(2024, 1, 1))
    add_job_with_progress(db_session_factory, manga_id, "queued", _downloading(5, 10), datetime(2024, 1, 2))

    page = parse(web_client().get(detail_url(manga_id)).text)

    [bar] = page.find_all(tag("progress"))
    assert bar.attrs["value"] == "37"
    assert bar.attrs["aria-label"] == "Progress of Blue Sky"
    section = page.find(tag("section", **{"aria-labelledby": "volumes-heading"}))
    order = [child.attrs.get("id") or child.tag for child in section.children]
    assert order.index(DOWNLOAD_PROGRESS_ID) < order.index("ul")
    assert download_progress(section).find_all(tag("progress")) == [bar]
    assert "312 of 840 pages" in download_progress(section).text


def test_the_volume_refresh_replaces_the_bar(web_client, two_volume_manga, db_session_factory):
    manga_id, _ = two_volume_manga
    add_job_with_progress(db_session_factory, manga_id, "downloading", _downloading(12, None), datetime(2024, 1, 1))

    response = web_client().get(MANGA_DETAIL_PARTS.format(manga_id=manga_id) + "?volumes_only=true", headers=HTMX)

    wrapper = download_progress(parse(response.text))
    assert wrapper.attrs["hx-swap-oob"] == "true"
    [bar] = wrapper.find_all(tag("progress"))
    assert "value" not in bar.attrs
    assert "12 pages" in wrapper.text


@pytest.mark.parametrize("state", ["completed", "failed", "cancelled"])
def test_the_bar_goes_away_when_no_job_is_running(web_client, two_volume_manga, db_session_factory, state):
    manga_id, _ = two_volume_manga
    add_job_with_progress(db_session_factory, manga_id, state, _downloading(30, 40), datetime(2024, 1, 1))

    response = web_client().get(MANGA_DETAIL_PARTS.format(manga_id=manga_id) + "?volumes_only=true", headers=HTMX)

    wrapper = download_progress(parse(response.text))
    assert wrapper.attrs["hx-swap-oob"] == "true"
    assert wrapper.children == [] and wrapper.text == ""


def test_a_queued_job_shows_no_bar(web_client, two_volume_manga, db_session_factory):
    manga_id, _ = two_volume_manga
    add_job_with_progress(db_session_factory, manga_id, "queued", _downloading(5, 10), datetime(2024, 1, 1))

    page = parse(web_client().get(detail_url(manga_id)).text)

    assert page.find_all(tag("progress")) == []
    assert download_progress(page).children == []


# Saving to the device in the user's preferred format

COPY_FILE_PATH = "Blue Sky/Blue Sky Vol. 1.epub"


def copy_url(manga_id: int, volume_id: int) -> str:
    return MANGA_VOLUME_DEVICE_COPY.format(manga_id=manga_id, volume_id=volume_id)


def copy_file_url(manga_id: int, volume_id: int) -> str:
    return MANGA_VOLUME_DEVICE_COPY_FILE.format(manga_id=manga_id, volume_id=volume_id)


def current_fingerprint(library_root: Path) -> str:
    return device_copy.fingerprint(COPY_FILE_PATH, (library_root / COPY_FILE_PATH).stat())


def copy_requests(factory) -> list[WorkerRequest]:
    with factory() as session:
        return list(
            session.scalars(
                select(WorkerRequest)
                .where(WorkerRequest.kind == worker_requests.KIND_DEVICE_COPY)
                .order_by(WorkerRequest.id)
            )
        )


def copy_panel(html: str, volume_id: int) -> Node:
    (panel,) = parse(html).find_all(tag("div", id=f"volume-{volume_id}-device-copy"))
    return panel


def worker_online(factory) -> None:
    with factory() as session:
        session.merge(WorkerHeartbeat(id=1, last_seen_at=utc_now()))
        session.commit()


def write_cached_copy(tmp_dir: Path, library_root: Path, volume_id: int, fmt: str = "mobi") -> Path:
    path = device_copy.copy_path(tmp_dir, volume_id, current_fingerprint(library_root), fmt)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"mobi copy")
    return path


def copy_request(factory, library_root: Path, volume_id: int, fmt: str = "mobi") -> WorkerRequest:
    fingerprint = current_fingerprint(library_root)
    return worker_requests.create(
        worker_requests.KIND_DEVICE_COPY,
        device_copy.request_scope(volume_id, fmt, fingerprint),
        {"volume_id": volume_id, "format": fmt, "fingerprint": fingerprint},
        session_factory=factory,
    )


def copy_forms(page: Node, volume_id: int) -> list[Node]:
    actions = page.find(tag("div", id=f"volume-{volume_id}-actions"))
    return actions.find_all(lambda node: node.tag == "form" and node.text == "Save to device")


@pytest.mark.parametrize("preferred", [None, "epub"])
def test_without_a_preference_or_with_the_file_s_format_save_to_device_is_the_plain_link(
    web_client, downloaded_volume, preferred
):
    manga_id, volume_id = downloaded_volume

    page = parse(web_client(STANDARD, preferred_format=preferred).get(detail_url(manga_id)).text)

    [link] = save_links(page, volume_id)
    assert link.attrs["href"] == file_url(manga_id, volume_id)
    assert copy_forms(page, volume_id) == []


def test_a_mobi_preference_makes_save_to_device_ask_for_a_copy(web_client, downloaded_volume):
    manga_id, volume_id = downloaded_volume

    page = parse(web_client(STANDARD, preferred_format="mobi").get(detail_url(manga_id)).text)

    [form] = copy_forms(page, volume_id)
    assert form.attrs["hx-post"] == form.attrs["action"] == copy_url(manga_id, volume_id)
    assert form.attrs["hx-target"] == f"#volume-{volume_id}-panel"
    assert save_links(page, volume_id) == []


def test_refreshed_volumes_keep_the_copy_button(web_client, downloaded_volume):
    manga_id, volume_id = downloaded_volume
    client = web_client(preferred_format="pdf")

    response = client.get(MANGA_DETAIL_PARTS.format(manga_id=manga_id) + "?volumes_only=true", headers=HTMX)

    [form] = copy_forms(parse(response.text), volume_id)
    assert form.attrs["hx-post"] == copy_url(manga_id, volume_id)


def test_a_cbz_preference_saves_the_library_file_and_says_why(web_client, downloaded_volume):
    manga_id, volume_id = downloaded_volume

    page = parse(web_client(preferred_format="cbz").get(detail_url(manga_id)).text)

    [link] = save_links(page, volume_id)
    assert link.attrs["href"] == file_url(manga_id, volume_id)
    actions = page.find(tag("div", id=f"volume-{volume_id}-actions"))
    assert "Calibre cannot create CBZ files, so you get the EPUB file from the Library." in actions.text


def test_asking_for_a_copy_queues_one_request_and_asking_again_reuses_it(
    web_client, downloaded_volume, library_root, db_session_factory
):
    manga_id, volume_id = downloaded_volume
    worker_online(db_session_factory)
    client = web_client(preferred_format="mobi")

    first = client.post(copy_url(manga_id, volume_id), headers=HTMX)
    second = client.post(copy_url(manga_id, volume_id), headers=HTMX)

    assert first.status_code == second.status_code == 200
    [req] = copy_requests(db_session_factory)
    fingerprint = current_fingerprint(library_root)
    assert req.state == "pending"
    assert req.scope == device_copy.request_scope(volume_id, "mobi", fingerprint)
    assert req.payload == {"volume_id": volume_id, "format": "mobi", "fingerprint": fingerprint,
                           "user_id": client.user.id}
    panel = copy_panel(second.text, volume_id)
    assert panel.attrs["data-copy-state"] == "waiting"
    assert "Your MOBI copy is waiting for the background worker." in panel.text


def test_with_the_worker_offline_the_copy_waits_and_the_library_file_is_offered(
    web_client, downloaded_volume, db_session_factory
):
    manga_id, volume_id = downloaded_volume

    response = web_client(preferred_format="mobi").post(copy_url(manga_id, volume_id), headers=HTMX)

    panel = copy_panel(response.text, volume_id)
    assert "The background worker is offline. Your MOBI copy is made when it is back online." in panel.text
    [link] = panel.find_all(lambda node: node.tag == "a" and node.text == "Save the EPUB file from the Library instead")
    assert link.attrs["href"] == file_url(manga_id, volume_id)
    assert [req.state for req in copy_requests(db_session_factory)] == ["pending"]


def test_a_copy_already_made_is_offered_at_once(
    web_client, downloaded_volume, tmp_dir, library_root, db_session_factory
):
    manga_id, volume_id = downloaded_volume
    write_cached_copy(tmp_dir, library_root, volume_id)

    response = web_client(preferred_format="mobi").post(copy_url(manga_id, volume_id), headers=HTMX)

    panel = copy_panel(response.text, volume_id)
    assert panel.attrs["data-copy-state"] == "ready"
    [link] = panel.find_all(lambda node: node.tag == "a" and node.text == "Save the MOBI file")
    assert link.attrs["href"] == copy_file_url(manga_id, volume_id)
    assert "download" in link.attrs
    assert copy_requests(db_session_factory) == []


def test_the_copy_is_saved_under_the_volume_s_name_with_the_preferred_format(
    web_client, downloaded_volume, tmp_dir, library_root
):
    manga_id, volume_id = downloaded_volume
    write_cached_copy(tmp_dir, library_root, volume_id)

    response = web_client(STANDARD, preferred_format="mobi").get(copy_file_url(manga_id, volume_id))

    assert response.status_code == 200
    assert response.content == b"mobi copy"
    assert response.headers["content-type"] == "application/x-mobipocket-ebook"
    assert attachment_name(response.headers["content-disposition"]) == "Blue Sky Vol. 1.mobi"


def test_the_copy_file_gives_404_before_the_copy_is_ready(web_client, downloaded_volume):
    manga_id, volume_id = downloaded_volume

    response = web_client(preferred_format="mobi").get(copy_file_url(manga_id, volume_id))

    assert response.status_code == 404


def test_a_copy_of_an_older_library_file_is_never_served(web_client, downloaded_volume, tmp_dir, library_root):
    manga_id, volume_id = downloaded_volume
    write_cached_copy(tmp_dir, library_root, volume_id)
    # A re-download replaces the Library file with a new version.
    path = library_root / COPY_FILE_PATH
    stat = path.stat()
    path.write_bytes(b"new epub bytes")
    os.utime(path, ns=(stat.st_atime_ns, stat.st_mtime_ns + 1_000_000_000))
    client = web_client(preferred_format="mobi")

    assert client.get(copy_file_url(manga_id, volume_id)).status_code == 404
    panel = copy_panel(client.get(copy_url(manga_id, volume_id), headers=HTMX).text, volume_id)
    assert panel.attrs["data-copy-state"] == "none"
    assert panel.find_all(lambda node: node.tag == "form" and node.text == "Save to device")


def test_a_failed_copy_shows_its_message_and_can_be_tried_again(
    web_client, downloaded_volume, library_root, db_session_factory
):
    manga_id, volume_id = downloaded_volume
    req = copy_request(db_session_factory, library_root, volume_id)
    worker_requests.finish(
        req, worker_requests.STATE_FAILED, "The MOBI copy could not be made: bad epub",
        session_factory=db_session_factory,
    )
    client = web_client(preferred_format="mobi")

    panel = copy_panel(client.get(copy_url(manga_id, volume_id), headers=HTMX).text, volume_id)

    assert panel.attrs["data-copy-state"] == "failed"
    assert "The MOBI copy could not be made: bad epub" in panel.text
    [retry] = panel.find_all(lambda node: node.tag == "form" and node.text == "Try again")
    assert retry.attrs["hx-post"] == copy_url(manga_id, volume_id)
    [link] = panel.find_all(lambda node: node.tag == "a" and node.text == "Save the EPUB file from the Library instead")
    assert link.attrs["href"] == file_url(manga_id, volume_id)
    client.post(retry.attrs["hx-post"], headers=HTMX)
    assert [r.state for r in copy_requests(db_session_factory)] == ["failed", "pending"]


@pytest.mark.parametrize(
    ("step", "state", "polls"),
    [
        ("pending", "waiting", True),
        ("running", "converting", True),
        ("failed", "failed", False),
        ("ready", "ready", False),
        ("nothing", "none", False),
    ],
)
def test_the_panel_polls_only_while_the_copy_is_waiting_or_being_made(
    web_client, downloaded_volume, tmp_dir, library_root, db_session_factory, step, state, polls
):
    manga_id, volume_id = downloaded_volume
    if step in ("pending", "running", "failed"):
        req = copy_request(db_session_factory, library_root, volume_id)
    if step == "running":
        worker_requests.claim_next(utc_now(), session_factory=db_session_factory)
    if step == "failed":
        worker_requests.finish(req, worker_requests.STATE_FAILED, "bad", session_factory=db_session_factory)
    if step == "ready":
        write_cached_copy(tmp_dir, library_root, volume_id)

    response = web_client(preferred_format="mobi").get(copy_url(manga_id, volume_id), headers=HTMX)

    panel = copy_panel(response.text, volume_id)
    assert panel.attrs["data-copy-state"] == state
    if polls:
        assert re.fullmatch(r"every \d+s", panel.attrs["hx-trigger"])
        assert panel.attrs["hx-get"] == copy_url(manga_id, volume_id)
        assert panel.attrs["hx-swap"] == "outerHTML"
    else:
        assert "hx-trigger" not in panel.attrs and "hx-get" not in panel.attrs


def test_asking_without_htmx_redirects_to_a_full_status_page(web_client, downloaded_volume, db_session_factory):
    manga_id, volume_id = downloaded_volume
    client = web_client(preferred_format="azw3")

    response = client.post(copy_url(manga_id, volume_id), follow_redirects=False)

    assert response.status_code == 303
    assert response.headers["location"] == copy_url(manga_id, volume_id)
    assert [req.state for req in copy_requests(db_session_factory)] == ["pending"]
    page = client.get(response.headers["location"])
    assert page.status_code == 200
    assert "<html" in page.text.lower()
    tree = parse(page.text)
    assert tree.find(tag("h1")).text == "Blue Sky: Volume 1"
    assert copy_panel(page.text, volume_id).attrs["data-copy-state"] == "waiting"
    assert tree.find_all(lambda node: node.tag == "a" and node.attrs.get("href") == copy_url(manga_id, volume_id))
    assert tree.find_all(lambda node: node.tag == "a" and node.attrs.get("href") == detail_url(manga_id))


def test_asking_for_a_copy_of_a_volume_without_a_file_gives_404(web_client, add_manga, db_session_factory):
    manga_id = add_manga(volumes=[{"volume_label": "1", "sort_key": 1.0}])
    volume_id = volume_ids(db_session_factory, manga_id)["1"]

    response = web_client(preferred_format="mobi").post(copy_url(manga_id, volume_id), headers=HTMX)

    assert response.status_code == 404
    assert VOLUME_FILE_NOT_FOUND_MESSAGE in response.text
    assert copy_requests(db_session_factory) == []
