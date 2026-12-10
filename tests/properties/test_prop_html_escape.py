"""Property test: titles and descriptions with HTML metacharacters render as text, never as markup."""
from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from html.parser import HTMLParser
from typing import Optional

import pytest
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from app.constants import MANGA_DETAIL, SEARCH
from app.routers.library_dashboard import LIBRARY
from app.validators import CUSTOM_TITLE_MAX, SEARCH_QUERY_MAX
from models.models import Manga, UserMangaHistory
from services.interfaces import MangaMeta

# The app, client and database are built once per test; each example replaces the manga it renders.
reuse_fixtures = settings(suppress_health_check=[HealthCheck.function_scoped_fixture])

METACHARACTERS = "<>&\"'"
PROBE_TAG = "mangarr-probe"
PROBE_ATTRIBUTES = {"data-probe", "onerror", "onmouseover"}
PROBE_CALL = "mangarrProbe"
# The search page shortens longer descriptions, which would cut the generated text.
DESCRIPTION_MAX = 300

# Each fragment would change the page structure if it reached the HTML unescaped.
MARKUP_FRAGMENTS = [
    *METACHARACTERS,
    "&amp;",
    "&lt;b&gt;",
    "&#60;",
    "&#x3C;",
    "&copy",
    f"<{PROBE_TAG}>",
    f"</{PROBE_TAG}>",
    "</h1>",
    "</h2>",
    "</h3>",
    "</p>",
    "</li>",
    "<!--",
    "-->",
    "<b>bold</b>",
    f"<script>{PROBE_CALL}()</script>",
    '" data-probe="1',
    "' data-probe='1",
    f'"><img src=x onerror={PROBE_CALL}()>',
    f"' onmouseover='{PROBE_CALL}()",
]

plain_text = st.text(
    alphabet=st.characters(blacklist_categories=("Cc", "Cs", "Co", "Cn", "Zl", "Zp")), max_size=20
)


def untrusted_text(max_length: int):
    fragments = st.lists(st.one_of(st.sampled_from(MARKUP_FRAGMENTS), plain_text), min_size=1, max_size=8)
    # Pages collapse whitespace in places, so the generated text arrives already collapsed.
    return (
        st.tuples(fragments, st.booleans())
        .map(lambda drawn: (" " if drawn[1] else "").join(drawn[0]))
        .map(lambda text: " ".join(text.split())[:max_length].strip())
        .filter(lambda text: any(char in text for char in METACHARACTERS))
    )


titles = untrusted_text(CUSTOM_TITLE_MAX)
descriptions = untrusted_text(DESCRIPTION_MAX)


@dataclass
class ParsedPage:
    texts: list[str] = field(default_factory=list)
    attributes: dict[str, list[str]] = field(default_factory=dict)
    tags: set[str] = field(default_factory=set)
    attribute_names: set[str] = field(default_factory=set)
    script_data: list[str] = field(default_factory=list)


class _PageParser(HTMLParser):
    def __init__(self) -> None:
        # Character references are decoded, so escaped text reads back as the original string.
        super().__init__(convert_charrefs=True)
        self.page = ParsedPage()
        self._in_script = False

    def handle_starttag(self, tag: str, attrs: list[tuple[str, Optional[str]]]) -> None:
        self.page.tags.add(tag)
        for name, value in attrs:
            self.page.attribute_names.add(name)
            self.page.attributes.setdefault(name, []).append(value or "")
        self._in_script = tag == "script"

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, Optional[str]]]) -> None:
        self.handle_starttag(tag, attrs)
        self._in_script = False

    def handle_endtag(self, tag: str) -> None:
        if tag == "script":
            self._in_script = False

    def handle_data(self, data: str) -> None:
        if self._in_script:
            self.page.script_data.append(data)
        else:
            self.page.texts.append(data)


def parse(html: str) -> ParsedPage:
    parser = _PageParser()
    parser.feed(html)
    parser.close()
    return parser.page


def assert_no_injected_markup(page: ParsedPage) -> None:
    assert PROBE_TAG not in page.tags
    assert not page.attribute_names & PROBE_ATTRIBUTES
    assert not any(PROBE_CALL in data for data in page.script_data)


def assert_shown_as_text(page: ParsedPage, value: str) -> None:
    # Unescaped markup would split the value across text nodes or decode its references.
    assert any(value in text for text in page.texts), f"{value!r} is not rendered as one piece of text"


@pytest.fixture
def client(web_client):
    return web_client()


def _replace_library(session_factory, **fields) -> int:
    with session_factory() as session:
        session.query(UserMangaHistory).delete()
        session.query(Manga).delete()
        manga = Manga(mangadex_id=str(uuid.uuid4()), **fields)
        session.add(manga)
        session.commit()
        return manga.id


@reuse_fixtures
@given(title=titles)
def test_dashboard_shows_titles_and_the_title_filter_as_text(client, db_session_factory, title):
    _replace_library(db_session_factory, title=title, titles={"en": title})

    response = client.get(LIBRARY, params={"q": title})

    assert response.status_code == 200
    page = parse(response.text)
    assert_no_injected_markup(page)
    assert_shown_as_text(page, title)
    assert title in page.attributes.get("value", [])


# Each example renders a whole page, which can pass the default deadline on a loaded machine.
@settings(reuse_fixtures, deadline=None)
@given(
    main_title=titles,
    alternative_title=titles,
    custom_title=st.none() | titles,
    description=descriptions,
)
def test_detail_page_shows_titles_and_description_as_text(
    client, db_session_factory, main_title, alternative_title, custom_title, description
):
    manga_id = _replace_library(
        db_session_factory,
        title=custom_title or main_title,
        titles={"en": main_title, "ja-ro": alternative_title},
        custom_title=custom_title,
        description=description,
    )

    response = client.get(MANGA_DETAIL.format(manga_id=manga_id))

    assert response.status_code == 200
    page = parse(response.text)
    assert_no_injected_markup(page)
    for value in {main_title, alternative_title, custom_title, description} - {None}:
        assert_shown_as_text(page, value)
    if custom_title:
        assert custom_title in page.attributes.get("value", [])


@reuse_fixtures
@given(title=untrusted_text(SEARCH_QUERY_MAX), description=descriptions)
def test_search_results_show_mangadex_titles_descriptions_and_the_query_as_text(
    client, web_services, title, description
):
    mangadex = web_services.mangadex_client
    mangadex.manga.clear()
    mangadex.add_manga(
        MangaMeta(
            id=str(uuid.uuid4()),
            title=title,
            titles={"en": title},
            original_language="ja",
            description=description,
            status="ongoing",
            year=2020,
            authors=[],
            artists=[],
            tags=[],
        )
    )

    response = client.get(SEARCH, params={"q": title})

    assert response.status_code == 200
    page = parse(response.text)
    assert_no_injected_markup(page)
    assert_shown_as_text(page, title)
    assert_shown_as_text(page, description)
    # The query is echoed in the search box and the title travels in the bulk-add checkbox.
    assert title in page.attributes.get("value", [])
    assert title in page.attributes.get("data-title", [])
