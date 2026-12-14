"""Stop monitoring / Start monitoring on the manga page, and what the scheduled update check then skips."""
from __future__ import annotations

import asyncio
import uuid
from datetime import datetime
from html.parser import HTMLParser
from typing import Optional

import pytest
from sqlalchemy import select

from app.constants import CSRF_HEADER_NAME, MANGA_DETAIL
from app.routers.manga_detail import MANGA_CHANGED_EVENT
from app.routers.manga_monitoring import (
    INVALID_VALUE_MESSAGE,
    MANGA_MONITORING,
    MANGA_NOT_FOUND_MESSAGE,
    STARTED_MESSAGE,
    STOPPED_MESSAGE,
)
from models.models import AppSettings, Chapter, Manga, Volume
from services.interfaces import ChapterMeta, MangaMeta
from services.update_checker import UpdateChecker
from tests.fakes import FakeMangaDexClient
from tests.fixtures.web import STANDARD

HTMX = {"HX-Request": "true"}
OOB_NOTIFICATION = 'hx-swap-oob="beforeend:#notifications"'


class _Elements(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.found: list[tuple[str, dict[str, str]]] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, Optional[str]]]) -> None:
        self.found.append((tag, {name: value or "" for name, value in attrs}))


def elements(html: str) -> list[tuple[str, dict[str, str]]]:
    parser = _Elements()
    parser.feed(html)
    parser.close()
    return parser.found


def monitoring_url(manga_id: int) -> str:
    return MANGA_MONITORING.format(manga_id=manga_id)


def button(html: str, manga_id: int) -> tuple[dict[str, str], str]:
    """The monitoring form's attributes and the value its hidden field submits."""
    found = elements(html)
    forms = [attrs for tag, attrs in found if tag == "form" and attrs.get("id") == f"monitoring-{manga_id}"]
    assert len(forms) == 1, forms
    [value] = [attrs["value"] for tag, attrs in found if tag == "input" and attrs.get("name") == "monitored"]
    return forms[0], value


@pytest.fixture
def library_root(tmp_dir):
    root = tmp_dir / "library"
    root.mkdir()
    return root.resolve()


@pytest.fixture(autouse=True)
def settings_row(db_session_factory, library_root):
    with db_session_factory() as session:
        session.merge(AppSettings(id=1, library_root=str(library_root), preferred_language="en", auto_download=False))
        session.commit()


@pytest.fixture
def add_manga(db_session_factory, library_root):
    def add(monitored=True, with_files=False, **fields) -> int:
        values = {
            "mangadex_id": str(uuid.uuid4()),
            "title": "Blue Sky",
            "titles": {"en": "Blue Sky"},
            "folder_name": "Blue Sky",
            "monitored": monitored,
            **fields,
        }
        with db_session_factory() as session:
            manga = Manga(**values)
            if with_files:
                (library_root / "Blue Sky").mkdir()
                (library_root / "Blue Sky" / "Blue Sky Vol. 1.epub").write_bytes(b"volume 1")
                manga.volumes = [
                    Volume(
                        volume_label="1",
                        sort_key=1.0,
                        chapter_count=1,
                        file_path="Blue Sky/Blue Sky Vol. 1.epub",
                        file_format="epub",
                        file_state="downloaded",
                    )
                ]
                manga.chapters = [Chapter(mangadex_chapter_id="c1", chapter_number="1", volume_label="1")]
            session.add(manga)
            session.commit()
            return manga.id

    return add


def monitored_flag(factory, manga_id: int):
    with factory() as session:
        return session.scalar(select(Manga.monitored).where(Manga.id == manga_id))


def snapshot(factory, manga_id: int):
    with factory() as session:
        volumes = session.execute(
            select(Volume.volume_label, Volume.file_path, Volume.file_state, Volume.chapter_count).where(
                Volume.manga_id == manga_id
            )
        ).all()
        chapters = session.scalars(select(Chapter.mangadex_chapter_id).where(Chapter.manga_id == manga_id)).all()
        return sorted(volumes), sorted(chapters)


# --- The button -------------------------------------------------------------------


@pytest.mark.parametrize(
    "monitored, label, submits",
    [(True, "Stop monitoring", "false"), (False, "Start monitoring", "true")],
    ids=["monitored", "not-monitored"],
)
def test_the_button_offers_the_opposite_of_the_current_state(web_client, add_manga, monitored, label, submits):
    manga_id = add_manga(monitored=monitored)

    html = web_client().get(MANGA_DETAIL.format(manga_id=manga_id)).text

    form, value = button(html, manga_id)
    assert form["action"] == form["hx-post"] == monitoring_url(manga_id)
    assert form["hx-swap"] == "outerHTML"
    assert value == submits
    assert label in html


# --- Stopping and starting ------------------------------------------------------------


def test_stop_then_start_monitoring(web_client, add_manga, db_session_factory):
    manga_id = add_manga()
    client = web_client()
    detail = MANGA_DETAIL.format(manga_id=manga_id)

    stopped = client.post(monitoring_url(manga_id), data={"monitored": "false"}, headers=HTMX)

    assert stopped.status_code == 200
    assert monitored_flag(db_session_factory, manga_id) is False
    assert button(stopped.text, manga_id)[1] == "true"
    assert "Start monitoring" in stopped.text
    assert STOPPED_MESSAGE in stopped.text and OOB_NOTIFICATION in stopped.text
    assert stopped.headers["HX-Trigger"] == MANGA_CHANGED_EVENT
    assert "Not monitored" in client.get(detail).text

    started = client.post(monitoring_url(manga_id), data={"monitored": "true"}, headers=HTMX)

    assert monitored_flag(db_session_factory, manga_id) is True
    assert button(started.text, manga_id)[1] == "false"
    assert "Stop monitoring" in started.text
    assert STARTED_MESSAGE in started.text
    assert started.headers["HX-Trigger"] == MANGA_CHANGED_EVENT
    assert "Not monitored" not in client.get(detail).text


def test_a_repeated_click_keeps_the_chosen_state(web_client, add_manga, db_session_factory):
    manga_id = add_manga()
    client = web_client()

    client.post(monitoring_url(manga_id), data={"monitored": "false"}, headers=HTMX)
    client.post(monitoring_url(manga_id), data={"monitored": "false"}, headers=HTMX)

    assert monitored_flag(db_session_factory, manga_id) is False


def test_stopping_keeps_the_volumes_files_and_chapters(web_client, add_manga, db_session_factory, library_root):
    manga_id = add_manga(with_files=True)
    before = snapshot(db_session_factory, manga_id)

    web_client().post(monitoring_url(manga_id), data={"monitored": "false"}, headers=HTMX)

    assert snapshot(db_session_factory, manga_id) == before
    assert (library_root / "Blue Sky" / "Blue Sky Vol. 1.epub").read_bytes() == b"volume 1"


@pytest.mark.parametrize("value", ["", "yes", "0"], ids=["empty", "yes", "zero"])
def test_an_invalid_value_changes_nothing(web_client, add_manga, db_session_factory, value):
    manga_id = add_manga()

    response = web_client().post(monitoring_url(manga_id), data={"monitored": value}, headers=HTMX)

    assert response.status_code == 422
    assert INVALID_VALUE_MESSAGE in response.text
    assert monitored_flag(db_session_factory, manga_id) is True


@pytest.mark.parametrize("headers", [HTMX, {}], ids=["htmx", "full-page"])
def test_a_missing_manga_gives_404(web_client, headers):
    response = web_client().post(monitoring_url(424242), data={"monitored": "false"}, headers=headers)

    assert response.status_code == 404
    assert MANGA_NOT_FOUND_MESSAGE in response.text


def test_without_htmx_the_toggle_redirects_to_the_manga_page(web_client, add_manga, db_session_factory):
    manga_id = add_manga()

    response = web_client().post(monitoring_url(manga_id), data={"monitored": "false"}, follow_redirects=False)

    assert response.status_code == 303
    assert response.headers["location"] == MANGA_DETAIL.format(manga_id=manga_id)
    assert monitored_flag(db_session_factory, manga_id) is False


def test_the_toggle_needs_the_csrf_token(web_client, add_manga, db_session_factory):
    manga_id = add_manga()
    client = web_client()
    del client.headers[CSRF_HEADER_NAME]

    response = client.post(monitoring_url(manga_id), data={"monitored": "false"}, headers=HTMX)

    assert response.status_code == 403
    assert monitored_flag(db_session_factory, manga_id) is True


def test_a_standard_user_may_stop_monitoring(web_client, add_manga, db_session_factory):
    manga_id = add_manga()

    response = web_client(STANDARD).post(monitoring_url(manga_id), data={"monitored": "false"}, headers=HTMX)

    assert response.status_code == 200
    assert monitored_flag(db_session_factory, manga_id) is False


# --- The update check honours the flag ---------------------------------------------------


def _register(client: FakeMangaDexClient, mangadex_id: str) -> None:
    meta = MangaMeta(
        id=mangadex_id,
        title="Blue Sky",
        titles={"en": "Blue Sky"},
        original_language="ja",
        description="",
        status="ongoing",
        year=None,
    )
    chapter = ChapterMeta(
        id=f"{mangadex_id}-c1",
        chapter_number="1",
        volume_label="1",
        title=None,
        language="en",
        publish_date=datetime(2024, 1, 1),
    )
    client.add_manga(meta, [chapter])


def _mangadex_id(factory, manga_id: int) -> str:
    with factory() as session:
        return session.get(Manga, manga_id).mangadex_id


def test_the_scheduled_check_skips_a_manga_whose_monitoring_was_stopped(web_client, add_manga, db_session_factory):
    kept = add_manga()
    stopped = add_manga()
    web_client().post(monitoring_url(stopped), data={"monitored": "false"}, headers=HTMX)
    client = FakeMangaDexClient()
    for manga_id in (kept, stopped):
        _register(client, _mangadex_id(db_session_factory, manga_id))

    summary = asyncio.run(UpdateChecker(client, None, db_session_factory).run(None))

    assert [call["manga_id"] for call in client.calls_to("get_manga")] == [_mangadex_id(db_session_factory, kept)]
    assert summary.checked == 1


def test_check_now_still_checks_a_manga_whose_monitoring_was_stopped(web_client, add_manga, db_session_factory):
    stopped = add_manga()
    web_client().post(monitoring_url(stopped), data={"monitored": "false"}, headers=HTMX)
    client = FakeMangaDexClient()
    _register(client, _mangadex_id(db_session_factory, stopped))

    summary = asyncio.run(UpdateChecker(client, None, db_session_factory).run(scope=stopped))

    assert [call["manga_id"] for call in client.calls_to("get_manga")] == [_mangadex_id(db_session_factory, stopped)]
    assert summary.checked == 1
