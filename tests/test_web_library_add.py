"""Add endpoints: single-add notifications, the bulk-add limit and the bulk-add status view."""
import re
import uuid
from datetime import datetime
from types import SimpleNamespace

import pytest
from sqlalchemy import select

from app import MANGADEX_UNAVAILABLE_MESSAGE, constants
from app.routers.library_add import STATUS_POLL_SECONDS
from models.models import Manga, WorkerRequest
from services import worker_requests
from services.database_utils import get_or_create_app_settings
from services.errors import MangaDexUnavailableError
from services.interfaces import ChapterMeta, MangaMeta
from services.library_add import BULK_ADD_LIMIT
from services.worker.handlers.bulk_add import MANGADEX_UNAVAILABLE_REASON, handle_bulk_add
from tests import stand_in_gate

HTMX = {"HX-Request": "true"}
ADDED = "Added to the Library."
NO_CHAPTERS = "Added to the Library. No chapters are available yet in the preferred language (en)."
ALREADY_IN_LIBRARY = "This manga is already in the Library."
NOT_FOUND = "Manga not found on MangaDex."
INVALID_REF = "Enter a MangaDex ID or a mangadex.org link that contains one."
LIMIT_MESSAGE = f"Select at most {BULK_ADD_LIMIT} manga for one bulk add."
# Must match the level styles shared by partials/notification.html and library_add/add_result.html.
LEVEL_STYLES = {
    "success": "border-emerald-700 bg-emerald-950 text-emerald-100",
    "warning": "border-amber-700 bg-amber-950 text-amber-100",
    "error": "border-red-700 bg-red-950 text-red-100",
    "info": "border-slate-700 bg-slate-900 text-slate-100",
}
POLL_TRIGGER = f'hx-trigger="every {STATUS_POLL_SECONDS}s"'


@pytest.fixture(autouse=True)
def signed_in_state(web_app, db_session_factory):
    stand_in_gate.install(web_app, db_session_factory)


@pytest.fixture(autouse=True)
def library_root(db_session_factory, tmp_dir):
    root = tmp_dir / "library"
    root.mkdir()
    with db_session_factory() as session:
        get_or_create_app_settings(session).library_root = str(root)
        session.commit()
    return root


@pytest.fixture
def client(web_client):
    return web_client()


@pytest.fixture
def mangadex(web_services):
    return web_services.mangadex_client


def manga_meta(title="Blue Sky"):
    return MangaMeta(
        id=str(uuid.uuid4()), title=title, titles={"en": title}, original_language="ja",
        description="", status="ongoing", year=2020,
    )


def chapter(number, volume="1"):
    return ChapterMeta(
        id=str(uuid.uuid4()), chapter_number=str(number), volume_label=volume, title=None,
        language="en", publish_date=datetime(2024, 1, number),
    )


def library_manga(session_factory):
    with session_factory() as session:
        rows = session.scalars(select(Manga).order_by(Manga.id)).all()
        session.expunge_all()
        return rows


def insert_manga(session_factory, mangadex_id, title):
    with session_factory() as session:
        manga = Manga(mangadex_id=mangadex_id, title=title)
        session.add(manga)
        session.commit()
        return manga.id


def bulk_requests(session_factory):
    with session_factory() as session:
        query = (
            select(WorkerRequest)
            .where(WorkerRequest.kind == worker_requests.KIND_BULK_ADD)
            .order_by(WorkerRequest.id)
        )
        rows = session.scalars(query).all()
        session.expunge_all()
        return rows


def notice_level(html):
    match = re.search(r'class="notification-enter[^"]*"', html)
    assert match, "the response carries no notification"
    levels = [level for level, style in LEVEL_STYLES.items() if style in match.group(0)]
    assert len(levels) == 1
    return levels[0]


def add_one(client, ref):
    return client.post(constants.LIBRARY_ADD, data={"ref": ref}, headers=HTMX)


def submit_bulk(client, refs, headers=HTMX):
    return client.post(constants.LIBRARY_BULK_ADD, data={"refs": refs}, headers=headers)


def status_url_of(session_factory):
    batch_ids = {req.payload["batch_id"] for req in bulk_requests(session_factory)}
    assert len(batch_ids) == 1
    return constants.LIBRARY_BULK_ADD_STATUS.format(batch_id=batch_ids.pop())


def status_rows(html):
    """Return ``(row html, badge label)`` for each manga in the status view, in order."""
    rows = []
    for block in re.findall(r"<li\b.*?</li>", html, re.S):
        badges = re.findall(r"<span\b[^>]*>([^<]*)</span>", block)
        assert badges, "a status row has no state badge"
        rows.append((block, badges[-1].strip()))
    return rows


def is_polling(html, url):
    return f'hx-get="{url}"' in html and POLL_TRIGGER in html


async def run_worker(mangadex_client, download_queue):
    # The registered handler does the work; claiming mirrors the worker's poll loop.
    ctx = SimpleNamespace(mangadex_client=mangadex_client, download_manager=download_queue, clock=None)
    while (req := worker_requests.claim_next(datetime.utcnow())) is not None:
        await handle_bulk_add(req, ctx)


# Single add


def test_added_manga_gives_a_success_notification_linking_to_the_new_manga(client, mangadex, db_session_factory):
    meta = mangadex.add_manga(manga_meta(), [chapter(1)])

    response = add_one(client, meta.id)

    assert response.status_code == 200
    [manga] = library_manga(db_session_factory)
    assert manga.mangadex_id == meta.id
    assert ADDED in response.text
    assert notice_level(response.text) == "success"
    assert f'href="{constants.MANGA_DETAIL.format(manga_id=manga.id)}"' in response.text
    assert "Open the manga" in response.text


def test_single_add_result_is_sent_to_the_notifications_area(client, mangadex):
    meta = mangadex.add_manga(manga_meta(), [chapter(1)])

    response = add_one(client, meta.id)

    assert response.headers["HX-Retarget"] == "#notifications"
    assert response.headers["HX-Reswap"] == "beforeend"
    assert "<html" not in response.text


def test_manga_without_chapters_in_the_preferred_language_gives_the_no_chapters_notice(
    client, mangadex, db_session_factory
):
    meta = mangadex.add_manga(manga_meta())

    response = add_one(client, meta.id)

    assert response.status_code == 200
    [manga] = library_manga(db_session_factory)
    assert NO_CHAPTERS in response.text
    assert notice_level(response.text) == "info"
    assert f'href="{constants.MANGA_DETAIL.format(manga_id=manga.id)}"' in response.text


def test_manga_already_in_the_library_gives_a_notice_linking_to_the_existing_manga(
    client, mangadex, db_session_factory
):
    meta = mangadex.add_manga(manga_meta("Fresh Title"), [chapter(1)])
    existing_id = insert_manga(db_session_factory, meta.id, "Stored Title")

    response = add_one(client, meta.id)

    assert response.status_code == 200
    assert ALREADY_IN_LIBRARY in response.text
    assert notice_level(response.text) == "info"
    assert f'href="{constants.MANGA_DETAIL.format(manga_id=existing_id)}"' in response.text
    assert "Open the existing manga" in response.text
    [manga] = library_manga(db_session_factory)
    assert (manga.id, manga.title) == (existing_id, "Stored Title")


def test_manga_missing_on_mangadex_gives_a_not_found_error_without_a_link(client, db_session_factory):
    response = add_one(client, str(uuid.uuid4()))

    assert response.status_code == 404
    assert NOT_FOUND in response.text
    assert notice_level(response.text) == "error"
    assert "href=" not in response.text
    assert library_manga(db_session_factory) == []


def test_invalid_reference_gives_an_error_notification(client, mangadex, db_session_factory):
    response = add_one(client, "https://example.com/title/not-mangadex")

    assert response.status_code == 422
    assert INVALID_REF in response.text
    assert notice_level(response.text) == "error"
    assert mangadex.calls == []
    assert library_manga(db_session_factory) == []


def test_mangadex_outage_gives_an_unavailable_error_notification(client, mangadex, db_session_factory):
    mangadex.fail("get_manga", MangaDexUnavailableError("down"))

    response = add_one(client, str(uuid.uuid4()))

    assert response.status_code == 503
    assert MANGADEX_UNAVAILABLE_MESSAGE in response.text
    assert notice_level(response.text) == "error"
    assert library_manga(db_session_factory) == []


# Bulk-add limit


def test_selection_over_the_limit_is_rejected_as_a_whole(client, db_session_factory):
    refs = [str(uuid.uuid4()) for _ in range(BULK_ADD_LIMIT + 1)]

    response = submit_bulk(client, refs)

    assert response.status_code == 422
    assert LIMIT_MESSAGE in response.text
    assert notice_level(response.text) == "error"
    assert bulk_requests(db_session_factory) == []


def test_full_page_submit_over_the_limit_shows_the_limit_on_the_error_page(client, db_session_factory):
    refs = [str(uuid.uuid4()) for _ in range(BULK_ADD_LIMIT + 1)]

    response = submit_bulk(client, refs, headers={})

    assert response.status_code == 422
    assert "<html" in response.text
    assert LIMIT_MESSAGE in response.text
    assert bulk_requests(db_session_factory) == []


def test_selection_at_the_limit_is_accepted(client, db_session_factory):
    refs = [str(uuid.uuid4()) for _ in range(BULK_ADD_LIMIT)]

    response = submit_bulk(client, refs)

    assert response.status_code == 200
    assert [req.scope for req in bulk_requests(db_session_factory)] == refs


# Bulk-add status view


def test_submit_creates_one_pending_request_per_manga_and_shows_the_polling_status_view(
    client, db_session_factory
):
    refs = [str(uuid.uuid4()) for _ in range(3)]

    response = submit_bulk(client, refs)

    assert response.status_code == 200
    requests = bulk_requests(db_session_factory)
    assert [req.scope for req in requests] == refs
    assert {req.state for req in requests} == {worker_requests.STATE_PENDING}
    url = status_url_of(db_session_factory)
    assert response.headers["HX-Push-Url"] == url
    assert is_polling(response.text, url)
    assert [badge for _, badge in status_rows(response.text)] == ["Pending"] * 3
    assert "Queued 3 manga to add." in response.text


def test_status_view_keeps_polling_while_an_item_is_running(client, db_session_factory):
    submit_bulk(client, [str(uuid.uuid4()), str(uuid.uuid4())])
    url = status_url_of(db_session_factory)
    worker_requests.claim_next(datetime.utcnow())

    response = client.get(url, headers=HTMX)

    assert response.status_code == 200
    assert is_polling(response.text, url)
    assert [badge for _, badge in status_rows(response.text)] == ["Adding", "Pending"]


def test_status_view_keeps_polling_while_one_item_is_still_pending(client, db_session_factory):
    submit_bulk(client, [str(uuid.uuid4()), str(uuid.uuid4())])
    url = status_url_of(db_session_factory)
    first = worker_requests.claim_next(datetime.utcnow())
    worker_requests.finish(first, worker_requests.STATE_FAILED, "not_found")

    response = client.get(url, headers=HTMX)

    assert is_polling(response.text, url)
    assert [badge for _, badge in status_rows(response.text)] == ["Failed", "Pending"]


def test_full_status_page_polls_while_items_are_pending(client, db_session_factory):
    submit_bulk(client, [str(uuid.uuid4())])
    url = status_url_of(db_session_factory)

    response = client.get(url)

    assert response.status_code == 200
    assert "<html" in response.text
    assert is_polling(response.text, url)


async def test_finished_status_view_shows_each_outcome_and_stops_polling(
    client, mangadex, web_services, db_session_factory
):
    added = mangadex.add_manga(manga_meta("Blue Sky"), [chapter(1)])
    no_chapters = mangadex.add_manga(manga_meta("Quiet Sea"))
    existing = mangadex.add_manga(manga_meta("Red Moon"), [chapter(1)])
    existing_id = insert_manga(db_session_factory, existing.id, "Red Moon")
    missing_id = str(uuid.uuid4())
    unreachable_id = str(uuid.uuid4())
    real_get_manga = mangadex.get_manga

    async def get_manga(manga_id):
        if manga_id == unreachable_id:
            raise MangaDexUnavailableError("down")
        return await real_get_manga(manga_id)

    mangadex.get_manga = get_manga
    submit_bulk(client, [added.id, no_chapters.id, existing.id, missing_id, unreachable_id])
    url = status_url_of(db_session_factory)

    await run_worker(mangadex, web_services.download_queue)
    response = client.get(url, headers=HTMX)

    assert response.status_code == 200
    assert not is_polling(response.text, url)
    assert "hx-get" not in response.text
    assert "Finished." in response.text
    ids = {manga.mangadex_id: manga.id for manga in library_manga(db_session_factory)}
    rows = status_rows(response.text)
    assert [badge for _, badge in rows] == ["Added", "Added", "Already in the Library", "Failed", "Failed"]
    added_row, no_chapters_row, existing_row, missing_row, unreachable_row = (row for row, _ in rows)
    assert f'href="{constants.MANGA_DETAIL.format(manga_id=ids[added.id])}"' in added_row
    assert "Blue Sky" in added_row
    assert f'href="{constants.MANGA_DETAIL.format(manga_id=ids[no_chapters.id])}"' in no_chapters_row
    assert "No chapters are available yet" in no_chapters_row
    assert f'href="{constants.MANGA_DETAIL.format(manga_id=existing_id)}"' in existing_row
    assert missing_id in missing_row
    assert NOT_FOUND in missing_row
    assert unreachable_id in unreachable_row
    assert MANGADEX_UNAVAILABLE_REASON in unreachable_row
