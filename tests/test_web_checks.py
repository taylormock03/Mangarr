"""Check-now endpoints: request creation, same-scope reuse and the worker-offline notice."""
import re
import uuid
from datetime import datetime, timedelta

import pytest
from sqlalchemy import select

from app import constants
from app.routers.checks import CHECK_RUNNING_MESSAGE, MANGA_NOT_FOUND_MESSAGE, OFFLINE_NOTICE
from models.models import Manga, ScheduledTask, WorkerHeartbeat, WorkerRequest
from services.worker_requests import KIND_CHECK_NOW, STATE_COMPLETED, STATE_PENDING, STATE_RUNNING
from tests import stand_in_gate

HTMX = {"HX-Request": "true"}
LIBRARY_QUEUED = "Check queued for the whole Library."
LIBRARY_ALREADY_QUEUED = "A check is already queued for the whole Library."
MANGA_QUEUED = "Check queued for this manga."
MANGA_ALREADY_QUEUED = "A check is already queued for this manga."
MANGA_ALREADY_RUNNING = "A check is already running for this manga."

# Must match the level styles in partials/notification.html.
LEVEL_STYLES = {
    "success": "border-emerald-700 bg-emerald-950 text-emerald-100",
    "warning": "border-amber-700 bg-amber-950 text-amber-100",
    "error": "border-red-700 bg-red-950 text-red-100",
    "info": "border-slate-700 bg-slate-900 text-slate-100",
}


@pytest.fixture(autouse=True)
def signed_in_state(web_app, db_session_factory):
    stand_in_gate.install(web_app, db_session_factory)


@pytest.fixture
def client(web_client):
    return web_client()


@pytest.fixture
def worker_online(db_session_factory):
    set_heartbeat(db_session_factory, datetime.utcnow())


def set_heartbeat(session_factory, last_seen_at):
    with session_factory() as session:
        session.merge(WorkerHeartbeat(id=1, last_seen_at=last_seen_at))
        session.commit()


def add_manga(session_factory, title="Blue Sky"):
    with session_factory() as session:
        manga = Manga(mangadex_id=str(uuid.uuid4()), title=title)
        session.add(manga)
        session.commit()
        return manga.id


def add_request(session_factory, scope, state):
    now = datetime.utcnow()
    with session_factory() as session:
        req = WorkerRequest(
            kind=KIND_CHECK_NOW, scope=scope, payload={}, state=state, created_at=now, updated_at=now
        )
        session.add(req)
        session.commit()
        return req.id


def mark_check_running(session_factory):
    with session_factory() as session:
        session.add(ScheduledTask(running_since=datetime.utcnow()))
        session.commit()


def check_requests(session_factory):
    with session_factory() as session:
        query = select(WorkerRequest).where(WorkerRequest.kind == KIND_CHECK_NOW).order_by(WorkerRequest.id)
        rows = session.scalars(query).all()
        session.expunge_all()
        return rows


def notice_level(html):
    match = re.search(r'class="notification-enter[^"]*"', html)
    assert match, "the response carries no notification"
    levels = [level for level, style in LEVEL_STYLES.items() if style in match.group(0)]
    assert len(levels) == 1
    return levels[0]


def check_library(client, **kwargs):
    return client.post(constants.CHECK_NOW_LIBRARY, headers=HTMX, **kwargs)


def check_manga(client, manga_id, **kwargs):
    return client.post(constants.CHECK_NOW_MANGA.format(manga_id=manga_id), headers=HTMX, **kwargs)


@pytest.mark.usefixtures("worker_online")
def test_library_check_creates_a_pending_request_for_the_whole_library(client, db_session_factory):
    response = check_library(client)

    assert response.status_code == 200
    [req] = check_requests(db_session_factory)
    assert req.scope is None
    assert req.state == STATE_PENDING
    assert req.payload["user_id"] == client.user.id
    assert LIBRARY_QUEUED in response.text
    assert OFFLINE_NOTICE not in response.text
    assert notice_level(response.text) == "success"


@pytest.mark.usefixtures("worker_online")
def test_manga_check_creates_a_pending_request_scoped_to_that_manga(client, db_session_factory):
    manga_id = add_manga(db_session_factory)

    response = check_manga(client, manga_id)

    assert response.status_code == 200
    [req] = check_requests(db_session_factory)
    assert req.scope == str(manga_id)
    assert req.state == STATE_PENDING
    assert req.payload["user_id"] == client.user.id
    assert MANGA_QUEUED in response.text
    assert notice_level(response.text) == "success"


@pytest.mark.usefixtures("worker_online")
def test_response_replaces_the_button_for_its_scope(client, db_session_factory):
    manga_id = add_manga(db_session_factory)

    library = check_library(client).text
    manga = check_manga(client, manga_id).text

    assert 'id="check-now-library"' in library
    assert f'id="check-now-manga-{manga_id}"' in manga
    # The notice rides along with the button swap.
    assert 'hx-swap-oob="beforeend:#notifications"' in manga


@pytest.mark.usefixtures("worker_online")
def test_second_library_check_reuses_the_pending_request(client, db_session_factory):
    check_library(client)
    response = check_library(client)

    assert response.status_code == 200
    [req] = check_requests(db_session_factory)
    assert req.state == STATE_PENDING
    assert LIBRARY_ALREADY_QUEUED in response.text
    assert notice_level(response.text) == "info"


@pytest.mark.usefixtures("worker_online")
def test_second_manga_check_reuses_the_pending_request(client, db_session_factory):
    manga_id = add_manga(db_session_factory)

    check_manga(client, manga_id)
    response = check_manga(client, manga_id)

    [req] = check_requests(db_session_factory)
    assert req.scope == str(manga_id)
    assert MANGA_ALREADY_QUEUED in response.text
    assert notice_level(response.text) == "info"


@pytest.mark.usefixtures("worker_online")
def test_reuse_spans_users(web_client, db_session_factory):
    first, second = web_client(), web_client("standard")

    check_library(first)
    response = check_library(second)

    [req] = check_requests(db_session_factory)
    assert req.payload["user_id"] == first.user.id
    assert LIBRARY_ALREADY_QUEUED in response.text


@pytest.mark.usefixtures("worker_online")
def test_different_scopes_get_their_own_requests(client, db_session_factory):
    first = add_manga(db_session_factory, "Blue Sky")
    second = add_manga(db_session_factory, "Red Sea")

    responses = [check_library(client), check_manga(client, first), check_manga(client, second)]

    assert [req.scope for req in check_requests(db_session_factory)] == [None, str(first), str(second)]
    for response in responses:
        assert notice_level(response.text) == "success"


@pytest.mark.usefixtures("worker_online")
def test_running_request_for_the_same_scope_is_not_duplicated(client, db_session_factory):
    manga_id = add_manga(db_session_factory)
    running_id = add_request(db_session_factory, str(manga_id), STATE_RUNNING)

    response = check_manga(client, manga_id)

    assert [req.id for req in check_requests(db_session_factory)] == [running_id]
    assert MANGA_ALREADY_RUNNING in response.text
    assert notice_level(response.text) == "warning"


@pytest.mark.usefixtures("worker_online")
def test_finished_request_is_not_reused(client, db_session_factory):
    finished_id = add_request(db_session_factory, None, STATE_COMPLETED)

    response = check_library(client)

    rows = check_requests(db_session_factory)
    assert [req.state for req in rows] == [STATE_COMPLETED, STATE_PENDING]
    assert rows[1].id != finished_id
    assert LIBRARY_QUEUED in response.text


@pytest.mark.usefixtures("worker_online")
def test_check_already_running_warns_and_queues_nothing(client, db_session_factory):
    manga_id = add_manga(db_session_factory)
    mark_check_running(db_session_factory)

    library = check_library(client)
    manga = check_manga(client, manga_id)

    assert check_requests(db_session_factory) == []
    for response in (library, manga):
        assert response.status_code == 200
        assert CHECK_RUNNING_MESSAGE in response.text
        assert notice_level(response.text) == "warning"


@pytest.mark.usefixtures("worker_online")
def test_check_already_running_warns_even_with_a_pending_request(client, db_session_factory):
    pending_id = add_request(db_session_factory, None, STATE_PENDING)
    mark_check_running(db_session_factory)

    response = check_library(client)

    assert [req.id for req in check_requests(db_session_factory)] == [pending_id]
    assert CHECK_RUNNING_MESSAGE in response.text
    assert notice_level(response.text) == "warning"


@pytest.mark.parametrize(
    "last_seen_ago", [None, timedelta(seconds=61), timedelta(hours=2)], ids=["never-seen", "just-stale", "long-gone"]
)
def test_offline_worker_still_gets_the_request_and_the_user_is_told(client, db_session_factory, last_seen_ago):
    if last_seen_ago is not None:
        set_heartbeat(db_session_factory, datetime.utcnow() - last_seen_ago)

    response = check_library(client)

    [req] = check_requests(db_session_factory)
    assert req.state == STATE_PENDING
    assert f"{LIBRARY_QUEUED} {OFFLINE_NOTICE}" in response.text
    assert notice_level(response.text) == "info"


def test_offline_reuse_keeps_the_offline_notice(client, db_session_factory):
    manga_id = add_manga(db_session_factory)

    check_manga(client, manga_id)
    response = check_manga(client, manga_id)

    assert len(check_requests(db_session_factory)) == 1
    assert f"{MANGA_ALREADY_QUEUED} {OFFLINE_NOTICE}" in response.text
    assert notice_level(response.text) == "info"


def test_offline_with_a_running_request_for_the_same_scope(client, db_session_factory):
    running_id = add_request(db_session_factory, None, STATE_RUNNING)

    response = check_library(client)

    assert [req.id for req in check_requests(db_session_factory)] == [running_id]
    assert OFFLINE_NOTICE in response.text
    assert notice_level(response.text) == "info"


def test_offline_worker_ignores_a_running_mark_it_left_behind(client, db_session_factory):
    # A worker that stopped mid-run leaves the mark set; the request waits for its restart instead.
    mark_check_running(db_session_factory)

    response = check_library(client)

    assert len(check_requests(db_session_factory)) == 1
    assert CHECK_RUNNING_MESSAGE not in response.text
    assert f"{LIBRARY_QUEUED} {OFFLINE_NOTICE}" in response.text


def test_worker_just_inside_the_threshold_counts_as_online(client, db_session_factory):
    set_heartbeat(db_session_factory, datetime.utcnow() - timedelta(seconds=30))

    response = check_library(client)

    assert OFFLINE_NOTICE not in response.text
    assert notice_level(response.text) == "success"


@pytest.mark.usefixtures("worker_online")
@pytest.mark.parametrize("htmx", [True, False], ids=["htmx", "full-page"])
def test_unknown_manga_is_not_found_and_queues_nothing(client, db_session_factory, htmx):
    headers = HTMX if htmx else {}

    response = client.post(constants.CHECK_NOW_MANGA.format(manga_id=9999), headers=headers)

    assert response.status_code == 404
    assert MANGA_NOT_FOUND_MESSAGE in response.text
    assert check_requests(db_session_factory) == []


@pytest.mark.usefixtures("worker_online")
def test_full_page_library_check_creates_the_request_and_returns_to_the_dashboard(client, db_session_factory):
    response = client.post(constants.CHECK_NOW_LIBRARY, follow_redirects=False)

    assert response.status_code == 303
    assert response.headers["location"] == "/"
    [req] = check_requests(db_session_factory)
    assert req.scope is None


def test_full_page_manga_check_creates_the_request_and_returns_to_the_manga(client, db_session_factory):
    manga_id = add_manga(db_session_factory)

    response = client.post(constants.CHECK_NOW_MANGA.format(manga_id=manga_id), follow_redirects=False)

    assert response.status_code == 303
    assert response.headers["location"] == constants.MANGA_DETAIL.format(manga_id=manga_id)
    [req] = check_requests(db_session_factory)
    assert req.scope == str(manga_id)
