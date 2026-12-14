"""Resync from MangaDex on the manga page: request creation, progress polling and the refreshed cover."""
from __future__ import annotations

import os
import uuid
from html.parser import HTMLParser
from typing import Optional

import pytest
from sqlalchemy import select

from app.constants import CSRF_HEADER_NAME, MANGA_DETAIL
from app.routers.library_dashboard import LIBRARY_COVER
from app.routers.manga_detail import MANGA_CHANGED_EVENT, MANGA_DETAIL_PARTS
from app.routers.manga_resync import (
    ALREADY_QUEUED_MESSAGE,
    ALREADY_RUNNING_MESSAGE,
    MANGA_NOT_FOUND_MESSAGE,
    MANGA_RESYNC,
    OFFLINE_NOTICE,
    POLL_SECONDS,
    QUEUED_MESSAGE,
)
from models.models import AppSettings, Manga, WorkerHeartbeat, WorkerRequest, utc_now
from services.worker_requests import (
    KIND_CHECK_NOW,
    KIND_RESYNC,
    STATE_COMPLETED,
    STATE_FAILED,
    STATE_PENDING,
    STATE_RUNNING,
)
from tests.fixtures.web import STANDARD

HTMX = {"HX-Request": "true"}
PANEL_ID = "manga-resync-panel"
# Must match the level styles in partials/notification.html.
SUCCESS_STYLE = "border-emerald-700 bg-emerald-950 text-emerald-100"
ERROR_STYLE = "border-red-700 bg-red-950 text-red-100"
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


def by_id(html: str, element_id: str) -> dict[str, str]:
    matches = [attrs for _, attrs in elements(html) if attrs.get("id") == element_id]
    assert len(matches) == 1, (element_id, matches)
    return matches[0]


def resync_url(manga_id: int) -> str:
    return MANGA_RESYNC.format(manga_id=manga_id)


def status_url(manga_id: int, request_id: int) -> str:
    return f"{resync_url(manga_id)}?request_id={request_id}"


@pytest.fixture
def library_root(tmp_dir):
    root = tmp_dir / "library"
    root.mkdir()
    return root.resolve()


@pytest.fixture(autouse=True)
def settings_row(db_session_factory, library_root):
    with db_session_factory() as session:
        session.merge(AppSettings(id=1, library_root=str(library_root)))
        session.commit()


@pytest.fixture
def worker_online(db_session_factory):
    with db_session_factory() as session:
        session.merge(WorkerHeartbeat(id=1, last_seen_at=utc_now()))
        session.commit()


@pytest.fixture
def add_manga(db_session_factory):
    def add(**fields) -> int:
        values = {"mangadex_id": str(uuid.uuid4()), "title": "Blue Sky", "titles": {"en": "Blue Sky"}, **fields}
        with db_session_factory() as session:
            manga = Manga(**values)
            session.add(manga)
            session.commit()
            return manga.id

    return add


def resync_requests(factory) -> list[WorkerRequest]:
    with factory() as session:
        rows = session.scalars(
            select(WorkerRequest).where(WorkerRequest.kind == KIND_RESYNC).order_by(WorkerRequest.id)
        ).all()
        session.expunge_all()
        return rows


def add_request(factory, manga_id, state, message=None, kind=KIND_RESYNC) -> int:
    now = utc_now()
    with factory() as session:
        req = WorkerRequest(
            kind=kind,
            scope=str(manga_id),
            payload={},
            state=state,
            result_message=message,
            created_at=now,
            updated_at=now,
        )
        session.add(req)
        session.commit()
        return req.id


def assert_polls(panel: dict[str, str], manga_id: int, request_id: int) -> None:
    assert panel["hx-get"] == status_url(manga_id, request_id)
    assert panel["hx-trigger"] == f"every {POLL_SECONDS}s"
    assert panel["hx-swap"] == "outerHTML"


# --- The button ------------------------------------------------------------------


def test_the_detail_page_has_the_resync_button_and_its_status_area(web_client, add_manga):
    manga_id = add_manga()
    html = web_client().get(MANGA_DETAIL.format(manga_id=manga_id)).text

    forms = [attrs for tag, attrs in elements(html) if tag == "form" and attrs.get("action") == resync_url(manga_id)]
    assert len(forms) == 1
    assert forms[0]["hx-post"] == resync_url(manga_id)
    assert forms[0]["hx-target"] == "#manga-resync-status"
    assert "Resync from MangaDex" in html
    status = by_id(html, "manga-resync-status")
    assert status["aria-live"] == "polite"


# --- Queuing a resync ---------------------------------------------------------------


@pytest.mark.usefixtures("worker_online")
def test_a_resync_creates_one_request_and_polls_for_it(web_client, add_manga, db_session_factory):
    manga_id = add_manga()
    client = web_client()

    response = client.post(resync_url(manga_id), headers=HTMX)

    assert response.status_code == 200
    [req] = resync_requests(db_session_factory)
    assert (req.scope, req.state, req.payload["user_id"]) == (str(manga_id), STATE_PENDING, client.user.id)
    assert_polls(by_id(response.text, PANEL_ID), manga_id, req.id)
    assert QUEUED_MESSAGE in response.text
    assert OOB_NOTIFICATION in response.text
    assert SUCCESS_STYLE in response.text


@pytest.mark.usefixtures("worker_online")
def test_a_second_resync_joins_the_queued_one(web_client, add_manga, db_session_factory):
    manga_id = add_manga()
    client = web_client()
    client.post(resync_url(manga_id), headers=HTMX)

    response = client.post(resync_url(manga_id), headers=HTMX)

    [req] = resync_requests(db_session_factory)
    assert ALREADY_QUEUED_MESSAGE in response.text
    assert_polls(by_id(response.text, PANEL_ID), manga_id, req.id)


@pytest.mark.usefixtures("worker_online")
def test_a_resync_while_one_runs_joins_the_running_one(web_client, add_manga, db_session_factory):
    manga_id = add_manga()
    request_id = add_request(db_session_factory, manga_id, STATE_RUNNING)

    response = web_client().post(resync_url(manga_id), headers=HTMX)

    assert [req.id for req in resync_requests(db_session_factory)] == [request_id]
    assert ALREADY_RUNNING_MESSAGE in response.text
    assert "Resyncing from MangaDex." in response.text


@pytest.mark.usefixtures("worker_online")
def test_a_finished_resync_does_not_stop_a_new_one(web_client, add_manga, db_session_factory):
    manga_id = add_manga()
    add_request(db_session_factory, manga_id, STATE_COMPLETED, "Resynced from MangaDex.")

    response = web_client().post(resync_url(manga_id), headers=HTMX)

    assert [req.state for req in resync_requests(db_session_factory)] == [STATE_COMPLETED, STATE_PENDING]
    assert QUEUED_MESSAGE in response.text


def test_an_offline_worker_is_mentioned_and_the_request_is_kept(web_client, add_manga, db_session_factory):
    manga_id = add_manga()

    response = web_client().post(resync_url(manga_id), headers=HTMX)

    assert f"{QUEUED_MESSAGE} {OFFLINE_NOTICE}" in response.text
    assert len(resync_requests(db_session_factory)) == 1


@pytest.mark.parametrize("headers", [HTMX, {}], ids=["htmx", "full-page"])
def test_a_missing_manga_gives_404_and_queues_nothing(web_client, db_session_factory, headers):
    response = web_client().post(resync_url(424242), headers=headers)

    assert response.status_code == 404
    assert MANGA_NOT_FOUND_MESSAGE in response.text
    assert resync_requests(db_session_factory) == []


@pytest.mark.usefixtures("worker_online")
def test_without_htmx_the_resync_redirects_to_the_manga_page(web_client, add_manga, db_session_factory):
    manga_id = add_manga()

    response = web_client().post(resync_url(manga_id), follow_redirects=False)

    assert response.status_code == 303
    assert response.headers["location"] == MANGA_DETAIL.format(manga_id=manga_id)
    assert len(resync_requests(db_session_factory)) == 1


def test_a_resync_needs_the_csrf_token(web_client, add_manga, db_session_factory):
    manga_id = add_manga()
    client = web_client()
    del client.headers[CSRF_HEADER_NAME]

    response = client.post(resync_url(manga_id), headers=HTMX)

    assert response.status_code == 403
    assert resync_requests(db_session_factory) == []


@pytest.mark.usefixtures("worker_online")
def test_a_standard_user_may_resync(web_client, add_manga, db_session_factory):
    manga_id = add_manga()

    response = web_client(STANDARD).post(resync_url(manga_id), headers=HTMX)

    assert response.status_code == 200
    assert len(resync_requests(db_session_factory)) == 1


# --- Progress -----------------------------------------------------------------------


@pytest.mark.usefixtures("worker_online")
@pytest.mark.parametrize("state", [STATE_PENDING, STATE_RUNNING])
def test_the_panel_keeps_polling_while_the_resync_is_active(web_client, add_manga, db_session_factory, state):
    manga_id = add_manga()
    request_id = add_request(db_session_factory, manga_id, state)

    response = web_client().get(status_url(manga_id, request_id), headers=HTMX)

    assert response.status_code == 200
    assert_polls(by_id(response.text, PANEL_ID), manga_id, request_id)
    assert "HX-Trigger" not in response.headers
    assert OOB_NOTIFICATION not in response.text


def test_a_pending_resync_says_when_the_worker_is_offline(web_client, add_manga, db_session_factory):
    manga_id = add_manga()
    request_id = add_request(db_session_factory, manga_id, STATE_PENDING)

    response = web_client().get(status_url(manga_id, request_id), headers=HTMX)

    assert OFFLINE_NOTICE in response.text


@pytest.mark.usefixtures("worker_online")
def test_a_finished_resync_shows_its_result_and_refreshes_the_page(web_client, add_manga, db_session_factory):
    manga_id = add_manga()
    message = "Resynced from MangaDex. Found 1 new volume."
    request_id = add_request(db_session_factory, manga_id, STATE_COMPLETED, message)

    response = web_client().get(status_url(manga_id, request_id), headers=HTMX)

    assert response.status_code == 200
    panel = by_id(response.text, PANEL_ID)
    assert "hx-get" not in panel and "hx-trigger" not in panel
    assert response.headers["HX-Trigger"] == MANGA_CHANGED_EVENT
    assert message in response.text
    assert OOB_NOTIFICATION in response.text
    assert SUCCESS_STYLE in response.text


@pytest.mark.usefixtures("worker_online")
def test_a_failed_resync_shows_its_error(web_client, add_manga, db_session_factory):
    manga_id = add_manga()
    message = "MangaDex could not be reached. Try again later."
    request_id = add_request(db_session_factory, manga_id, STATE_FAILED, message)

    response = web_client().get(status_url(manga_id, request_id), headers=HTMX)

    assert "hx-get" not in by_id(response.text, PANEL_ID)
    assert response.headers["HX-Trigger"] == MANGA_CHANGED_EVENT
    assert message in response.text
    assert ERROR_STYLE in response.text


def test_an_unknown_request_stops_the_polling(web_client, add_manga, db_session_factory):
    manga_id = add_manga()
    other_manga = add_manga()
    other_request = add_request(db_session_factory, other_manga, STATE_PENDING)
    check_request = add_request(db_session_factory, manga_id, STATE_PENDING, kind=KIND_CHECK_NOW)
    client = web_client()

    for request_id in (424242, other_request, check_request):
        response = client.get(status_url(manga_id, request_id), headers=HTMX)
        assert response.status_code == 286, request_id
        assert response.text == ""


# --- The refreshed cover ----------------------------------------------------------


def cover_src(html: str) -> str:
    return by_id(html, "manga-cover")["src"]


def test_the_cover_address_changes_when_the_cover_file_changes(web_client, add_manga, library_root):
    (library_root / "Blue Sky").mkdir()
    cover = library_root / "Blue Sky" / "cover.jpg"
    cover.write_bytes(b"old cover")
    os.utime(cover, ns=(1_000_000_000, 1_000_000_000))
    manga_id = add_manga(folder_name="Blue Sky", cover_path="Blue Sky/cover.jpg")
    client = web_client()
    parts_url = MANGA_DETAIL_PARTS.format(manga_id=manga_id)

    page_src = cover_src(client.get(MANGA_DETAIL.format(manga_id=manga_id)).text)
    before = client.get(parts_url, headers=HTMX)
    cover.write_bytes(b"new cover")
    os.utime(cover, ns=(2_000_000_000, 2_000_000_000))
    after = client.get(parts_url, headers=HTMX)

    base = LIBRARY_COVER.format(manga_id=manga_id)
    assert page_src == f"{base}?v=1000000000"
    assert by_id(before.text, "manga-cover")["hx-swap-oob"] == "true"
    assert cover_src(before.text) == page_src
    assert cover_src(after.text) == f"{base}?v=2000000000"


def test_a_manga_without_a_cover_file_uses_the_plain_cover_address(web_client, add_manga):
    manga_id = add_manga(cover_path="Blue Sky/cover.jpg")

    html = web_client().get(MANGA_DETAIL.format(manga_id=manga_id)).text

    assert cover_src(html) == LIBRARY_COVER.format(manga_id=manga_id)


def test_a_volumes_only_refresh_leaves_the_cover_alone(web_client, add_manga):
    manga_id = add_manga()

    response = web_client().get(f"{MANGA_DETAIL_PARTS.format(manga_id=manga_id)}?volumes_only=true", headers=HTMX)

    assert 'id="manga-cover"' not in response.text


@pytest.mark.parametrize("with_file", [True, False], ids=["cover", "placeholder"])
def test_the_library_cover_is_revalidated_on_every_load(web_client, add_manga, library_root, with_file):
    fields = {}
    if with_file:
        (library_root / "Blue Sky").mkdir()
        (library_root / "Blue Sky" / "cover.jpg").write_bytes(b"cover")
        fields["cover_path"] = "Blue Sky/cover.jpg"
    manga_id = add_manga(**fields)

    response = web_client().get(LIBRARY_COVER.format(manga_id=manga_id))

    assert response.status_code == 200
    assert response.headers["Cache-Control"] == "no-cache"
