"""Import pages through the real app: listing, uploads, matching, the overwrite question and the status panel."""
import dataclasses
import html
from datetime import datetime
from urllib.parse import urlencode

import pytest
from sqlalchemy import select

from app import constants
from app.constants import CSRF_HEADER_NAME
from app.routers.manual_import import (
    ENTRY_NOT_FOUND_MESSAGE,
    IMPORT_CONFIRM,
    IMPORT_MATCH,
    IMPORT_REQUEST,
    IMPORT_UPLOADS,
    NO_MANGA_MESSAGE,
    NO_VOLUMES_MESSAGE,
    OFFLINE_NOTICE,
)
from app.security import CSRF_FAILED_MESSAGE
from config.paths import import_dir, import_upload_dir
from models.models import AppSettings, DownloadJob, Manga, Volume, WorkerHeartbeat, WorkerRequest, utc_now
from services import manual_import, worker_requests
from services.database_utils import session_scope
from services.interfaces import ChapterMeta, MangaMeta
from services.library_common import volume_sort_key
from tests.fixtures.web import STANDARD

HTMX = {"HX-Request": "true"}
MANGADEX_ID = "0aea9f43-d4a9-4bf7-bebc-550a512f9b95"
OTHER_MANGADEX_ID = "7c1f8e2a-4b3d-4e5f-9a6b-0c1d2e3f4a5b"
TOKEN = "0123456789abcdef"
MB = 1024 * 1024


@pytest.fixture
def admin(web_client):
    return web_client()


@pytest.fixture
def library(tmp_dir, db_session_factory):
    root = tmp_dir / "library"
    root.mkdir()
    with db_session_factory.begin() as session:
        session.add(AppSettings(id=1, library_root=str(root), title_preference="english"))
    return root.resolve()


@pytest.fixture
def inbox(tmp_dir):
    path = import_dir(tmp_dir)
    path.mkdir(parents=True)
    return path


@pytest.fixture
def mangadex(web_services):
    return web_services.mangadex_client


def _write(path, data=b"book"):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return path


def _text(response):
    return html.unescape(response.text)


def _meta(mangadex_id, title, cover=None):
    return MangaMeta(
        id=mangadex_id,
        title=title,
        titles={"en": title},
        original_language="ja",
        description="",
        status="ongoing",
        year=2019,
        cover_file_name=cover,
    )


def _chapters(*volumes):
    return [
        ChapterMeta(
            id=f"ch-{number}",
            chapter_number=str(number),
            volume_label=volume,
            title=None,
            language="en",
            publish_date=datetime(2024, 1, number),
        )
        for number, volume in enumerate(volumes, start=1)
    ]


def _seed(factory, library, files=None, labels=("1", "2", "3")):
    files = files or {}
    with factory.begin() as session:
        manga = Manga(mangadex_id=MANGADEX_ID, title="Blue Sky", titles={"en": "Blue Sky"}, folder_name="Blue Sky")
        for label in labels:
            name = files.get(label)
            if name:
                _write(library / "Blue Sky" / name)
            manga.volumes.append(
                Volume(
                    volume_label=label,
                    sort_key=volume_sort_key(label),
                    file_state="downloaded" if name else "missing",
                    file_path=f"Blue Sky/{name}" if name else None,
                    file_format="epub" if name else None,
                )
            )
        session.add(manga)
        session.flush()
        return manga.id


def _import_requests(factory):
    with factory() as session:
        return session.scalars(
            select(WorkerRequest).where(WorkerRequest.kind == worker_requests.KIND_IMPORT).order_by(WorkerRequest.id)
        ).all()


def _confirm(client, **fields):
    data = {"source": "folder:v02.epub", "mangadex_id": MANGADEX_ID, "volumes": "", "whole": "", "overwrite": ""}
    data.update(fields)
    return client.post(IMPORT_CONFIRM, data=data, headers=HTMX)


def _upload(client, *files, htmx=True):
    return client.post(
        IMPORT_UPLOADS,
        files=[("files", (name, data, "application/octet-stream")) for name, data in files],
        headers=HTMX if htmx else None,
        follow_redirects=False,
    )


def _match_url(source, q=None):
    params = {"source": source} if q is None else {"source": source, "q": q}
    return f"{IMPORT_MATCH}?{urlencode(params)}"


# --- Access -----------------------------------------------------------------


@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("get", constants.IMPORT),
        ("post", IMPORT_UPLOADS),
        ("get", f"{IMPORT_MATCH}?source=folder%3Av01.epub"),
        ("post", IMPORT_CONFIRM),
        ("get", IMPORT_REQUEST.format(request_id=1)),
    ],
)
def test_a_standard_user_is_refused_every_import_route(web_client, method, path):
    reader = web_client(STANDARD)

    response = getattr(reader, method)(path)

    assert response.status_code == 403


def test_every_import_route_requires_the_csrf_token_to_change_anything(
    admin, library, inbox, tmp_dir, db_session_factory
):
    _seed(db_session_factory, library)
    _write(inbox / "v02.epub")
    del admin.headers[CSRF_HEADER_NAME]

    upload = _upload(admin, ("a.epub", b"book"))
    confirm = _confirm(admin, volumes="2")

    assert upload.status_code == 403
    assert confirm.status_code == 403
    assert CSRF_FAILED_MESSAGE in _text(upload)
    assert not import_upload_dir(tmp_dir).exists()
    assert _import_requests(db_session_factory) == []


# --- The import page --------------------------------------------------------


def test_the_page_creates_the_import_folder_and_lists_entries_from_both_sources(admin, tmp_dir):
    _write(import_upload_dir(tmp_dir) / TOKEN / "Red Sea" / "v01.epub", b"x" * 2048)

    response = admin.get(constants.IMPORT)

    assert response.status_code == 200
    assert import_dir(tmp_dir).is_dir()
    markup = _text(response)
    assert str(import_dir(tmp_dir)) in markup
    assert "Up to 2048 MB per upload" in markup
    assert "Red Sea/v01.epub" in markup
    assert "Upload · Red Sea/v01.epub" in markup
    assert "2.0 KB" in markup
    assert _match_url(f"upload:{TOKEN}/Red Sea/v01.epub") in markup

    _write(import_dir(tmp_dir) / "Pages" / "001.jpg")
    markup = _text(admin.get(constants.IMPORT))
    assert "Import folder · Pages" in markup
    assert "1 page image, imported as one CBZ" in markup


def test_the_page_says_when_nothing_is_waiting(admin, tmp_dir):
    assert "Nothing is waiting to be imported." in _text(admin.get(constants.IMPORT))


# --- Uploads ----------------------------------------------------------------


def test_an_upload_saves_the_files_and_lists_them(admin, tmp_dir):
    response = _upload(admin, ("Blue Sky v01.epub", b"one"), ("Blue Sky v02.epub", b"two"))

    assert response.status_code == 200
    markup = _text(response)
    assert 'id="import-entries"' in markup
    assert "Upload saved: 2 files to import." in markup
    [token] = [p.name for p in import_upload_dir(tmp_dir).iterdir()]
    assert (import_upload_dir(tmp_dir) / token / "Blue Sky v02.epub").read_bytes() == b"two"


def test_a_folder_upload_keeps_its_relative_paths(admin, tmp_dir):
    response = _upload(admin, ("Blue Sky/v01.epub", b"one"), ("Pages/001.jpg", b"img"), ("Pages/002.jpg", b"img"))

    assert response.status_code == 200
    sources = [entry.source for entry in manual_import.list_entries(tmp_dir)]
    [token] = [p.name for p in import_upload_dir(tmp_dir).iterdir()]
    assert sources == [f"upload:{token}/Blue Sky/v01.epub", f"upload:{token}/Pages"]


def test_an_upload_without_htmx_returns_to_the_import_page(admin):
    response = _upload(admin, ("v01.epub", b"one"), htmx=False)

    assert response.status_code == 303
    assert response.headers["location"] == constants.IMPORT


def test_an_upload_with_a_path_out_of_its_folder_is_refused(admin, tmp_dir):
    response = _upload(admin, ("ok.epub", b"ok"), ("../x.epub", b"bad"))

    assert response.status_code == 400
    assert "../x.epub" in _text(response)
    assert manual_import.list_entries(tmp_dir) == []
    assert not (tmp_dir / "x.epub").exists()


def test_an_upload_without_an_ebook_or_image_is_refused(admin, tmp_dir):
    response = _upload(admin, ("notes.txt", b"text"))

    assert response.status_code == 400
    assert manual_import.NO_USABLE_FILE_MESSAGE in _text(response)


def test_an_upload_announcing_more_than_the_limit_is_refused_before_it_is_read(admin, web_app, web_config, tmp_dir):
    web_app.state.config = dataclasses.replace(web_config, import_max_upload_mb=1)

    response = _upload(admin, ("big.epub", b"x" * (3 * MB)))

    assert response.status_code == 413
    assert "larger than 1 MB" in _text(response)
    assert not import_upload_dir(tmp_dir).exists()


def test_an_upload_whose_files_pass_the_limit_keeps_nothing(admin, web_app, web_config, tmp_dir):
    web_app.state.config = dataclasses.replace(web_config, import_max_upload_mb=1)

    response = _upload(admin, ("a.epub", b"x" * (MB // 2 + 10)), ("b.epub", b"x" * (MB // 2 + 10)))

    assert response.status_code == 413
    assert manual_import.list_entries(tmp_dir) == []


# --- Matching ---------------------------------------------------------------


def test_the_match_page_searches_mangadex_for_the_guessed_title(admin, inbox, library, db_session_factory, mangadex):
    _seed(db_session_factory, library)
    mangadex.add_manga(_meta(MANGADEX_ID, "Blue Sky", cover="c.jpg"))
    mangadex.add_manga(_meta(OTHER_MANGADEX_ID, "Blue Sky Again"))
    _write(inbox / "[Group] Blue Sky v03 (2019).epub")

    response = admin.get(_match_url("folder:[Group] Blue Sky v03 (2019).epub"))

    assert response.status_code == 200
    assert mangadex.calls_to("search_title") == [
        {"query": "Blue Sky", "offset": 0, "limit": 5, "tags": None, "statuses": None}
    ]
    markup = _text(response)
    assert "Blue Sky Again" in markup
    assert f'value="{MANGADEX_ID}"' in markup
    assert "In library · volumes 1, 2, 3" in markup
    assert markup.count("In library") == 1
    assert f"/search/covers/{MANGADEX_ID}/c.jpg" in markup


def test_search_again_uses_the_corrected_title(admin, inbox, mangadex):
    mangadex.add_manga(_meta(OTHER_MANGADEX_ID, "Red Sea"))
    _write(inbox / "Blue Sky v01.epub")

    response = admin.get(_match_url("folder:Blue Sky v01.epub", "Red Sea"))

    assert [call["query"] for call in mangadex.calls_to("search_title")] == ["Red Sea"]
    assert "Red Sea" in _text(response)


def test_the_match_page_of_an_unknown_source_is_404(admin, inbox):
    response = admin.get(_match_url("folder:../mangarr.db"))

    assert response.status_code == 404
    assert ENTRY_NOT_FOUND_MESSAGE in _text(response)


# --- Confirming -------------------------------------------------------------


def test_confirm_without_volumes_shows_the_error_and_queues_nothing(admin, inbox, library, db_session_factory):
    _seed(db_session_factory, library)
    _write(inbox / "v02.epub")

    response = _confirm(admin)

    assert response.status_code == 422
    assert manual_import.VOLUMES_EMPTY_MESSAGE in _text(response)
    assert _import_requests(db_session_factory) == []


def test_confirm_without_a_manga_shows_the_error(admin, inbox, library, db_session_factory):
    _write(inbox / "v02.epub")

    response = _confirm(admin, mangadex_id="", volumes="2")

    assert response.status_code == 422
    assert NO_MANGA_MESSAGE in _text(response)


def test_confirm_of_an_unknown_volume_names_it(admin, inbox, library, db_session_factory):
    _seed(db_session_factory, library)
    _write(inbox / "v02.epub")

    response = _confirm(admin, volumes="9")

    assert response.status_code == 422
    assert "This manga has no volume 9." in _text(response)


def test_confirm_of_volumes_with_files_asks_first_and_queues_nothing(admin, inbox, library, db_session_factory):
    _seed(db_session_factory, library, files={"2": "Blue Sky Vol. 2.epub"})
    _write(inbox / "v02.epub")

    response = _confirm(admin, volumes="2")

    assert response.status_code == 200
    markup = _text(response)
    assert "<dialog" in markup
    assert "Volume 2 already has a file: <span" in markup
    assert ">Blue Sky Vol. 2.epub</span>." in markup
    assert "Replace it with the imported file?" in markup
    assert '<input type="hidden" name="overwrite" value="yes">' in markup
    assert '<input type="hidden" name="volumes" value="2">' in markup
    assert _import_requests(db_session_factory) == []


def test_confirm_with_overwrite_queues_one_import_request(admin, inbox, library, db_session_factory):
    _seed(db_session_factory, library, files={"2": "Blue Sky Vol. 2.epub"})
    _write(inbox / "v02.epub")

    response = _confirm(admin, volumes="2-3", overwrite="yes")

    assert response.status_code == 200
    [req] = _import_requests(db_session_factory)
    assert req.scope == MANGADEX_ID
    assert req.state == worker_requests.STATE_PENDING
    assert req.payload == {
        "source": "folder:v02.epub",
        "mangadex_id": MANGADEX_ID,
        "labels": ["2", "3"],
        "overwrite": True,
        "user_id": admin.user.id,
    }
    markup = _text(response)
    assert f'hx-get="{IMPORT_REQUEST.format(request_id=req.id)}"' in markup
    assert 'hx-trigger="every 2s"' in markup


def test_confirm_of_the_whole_manga_takes_every_volume(admin, inbox, library, db_session_factory):
    _seed(db_session_factory, library)
    _write(inbox / "v02.epub")

    _confirm(admin, whole="yes")

    [req] = _import_requests(db_session_factory)
    assert req.payload["labels"] == ["1", "2", "3"]


def test_confirm_of_a_busy_volume_is_refused(admin, inbox, library, db_session_factory):
    manga_id = _seed(db_session_factory, library)
    with db_session_factory.begin() as session:
        session.add(DownloadJob(manga_id=manga_id, scope="one", state="queued", volume_labels=["2"]))
    _write(inbox / "v02.epub")

    response = _confirm(admin, volumes="2")

    assert response.status_code == 409
    assert "Volume 2 is queued or downloading." in _text(response)
    assert _import_requests(db_session_factory) == []


def test_volumes_of_a_manga_not_in_the_library_come_from_mangadex(admin, inbox, library, db_session_factory, mangadex):
    mangadex.add_manga(_meta(OTHER_MANGADEX_ID, "Red Sea"), _chapters("1", "1", "2", None))
    _write(inbox / "v02.epub")

    response = _confirm(admin, mangadex_id=OTHER_MANGADEX_ID, volumes="2, unknown")

    assert response.status_code == 200
    assert mangadex.calls_to("get_chapters") == [{"manga_id": OTHER_MANGADEX_ID, "language": "en"}]
    [req] = _import_requests(db_session_factory)
    assert req.payload["labels"] == ["2", "Unknown"]


def test_a_manga_without_chapters_has_no_volume_to_import_into(admin, inbox, library, db_session_factory, mangadex):
    mangadex.add_manga(_meta(OTHER_MANGADEX_ID, "Red Sea"), [])
    _write(inbox / "v02.epub")

    response = _confirm(admin, mangadex_id=OTHER_MANGADEX_ID, volumes="1")

    assert response.status_code == 422
    assert NO_VOLUMES_MESSAGE.format(language="en") in _text(response)
    assert _import_requests(db_session_factory) == []


def test_confirm_of_a_vanished_file_is_404(admin, inbox, library):
    response = _confirm(admin, volumes="2")

    assert response.status_code == 404
    assert ENTRY_NOT_FOUND_MESSAGE in _text(response)


def test_confirm_without_htmx_goes_to_the_status_page(admin, inbox, library, db_session_factory):
    _seed(db_session_factory, library)
    _write(inbox / "v02.epub")

    response = admin.post(
        IMPORT_CONFIRM,
        data={"source": "folder:v02.epub", "mangadex_id": MANGADEX_ID, "volumes": "2"},
        follow_redirects=False,
    )

    assert response.status_code == 303
    [req] = _import_requests(db_session_factory)
    assert response.headers["location"] == IMPORT_REQUEST.format(request_id=req.id)


def test_a_full_page_confirm_error_shows_the_match_page_with_the_error(admin, inbox, library, db_session_factory, mangadex):
    _seed(db_session_factory, library)
    mangadex.add_manga(_meta(MANGADEX_ID, "Blue Sky"))
    _write(inbox / "v02.epub")

    response = admin.post(
        IMPORT_CONFIRM,
        data={"source": "folder:v02.epub", "mangadex_id": MANGADEX_ID, "volumes": "9", "q": "Blue Sky"},
    )

    assert response.status_code == 422
    markup = _text(response)
    assert "<html" in markup.lower()
    assert "This manga has no volume 9." in markup
    assert 'value="9"' in markup


# --- The status panel -------------------------------------------------------


def _create_request(state=worker_requests.STATE_PENDING, message=None, kind=worker_requests.KIND_IMPORT):
    payload = {"source": "folder:v02.epub", "mangadex_id": MANGADEX_ID, "labels": ["2"], "overwrite": False}
    req = worker_requests.create(kind, MANGADEX_ID, payload, user_id=None)
    if state != worker_requests.STATE_PENDING:
        with session_scope() as session:
            row = session.get(WorkerRequest, req.id)
            row.state = state
            row.result_message = message
    return req.id


def test_the_status_polls_while_the_import_waits_and_says_when_the_worker_is_offline(admin, library):
    request_id = _create_request()

    response = admin.get(IMPORT_REQUEST.format(request_id=request_id), headers=HTMX)

    markup = _text(response)
    assert 'hx-trigger="every 2s"' in markup
    assert "The import is waiting for the background worker." in markup
    assert OFFLINE_NOTICE in markup


def test_the_status_of_a_running_import_with_the_worker_online_has_no_offline_notice(admin, library):
    with session_scope() as session:
        session.add(WorkerHeartbeat(id=1, last_seen_at=utc_now(), worker_pid=1, current_activity="idle"))
    request_id = _create_request(worker_requests.STATE_RUNNING)

    markup = _text(admin.get(IMPORT_REQUEST.format(request_id=request_id), headers=HTMX))

    assert "Importing the file." in markup
    assert OFFLINE_NOTICE not in markup


def test_the_status_of_a_finished_import_shows_the_result_and_stops_polling(admin, library, db_session_factory):
    manga_id = _seed(db_session_factory, library)
    request_id = _create_request(worker_requests.STATE_COMPLETED, "Imported Blue Sky Vol. 2.epub as volume 2 of Blue Sky.")

    response = admin.get(IMPORT_REQUEST.format(request_id=request_id), headers=HTMX)

    markup = _text(response)
    assert "hx-trigger" not in markup
    assert "Imported Blue Sky Vol. 2.epub as volume 2 of Blue Sky." in markup
    assert f'href="{constants.MANGA_DETAIL.format(manga_id=manga_id)}"' in markup


def test_the_status_of_a_failed_import_shows_the_reason(admin, library):
    request_id = _create_request(worker_requests.STATE_FAILED, "Volume 2 already has a file, so nothing was imported.")

    markup = _text(admin.get(IMPORT_REQUEST.format(request_id=request_id), headers=HTMX))

    assert "hx-trigger" not in markup
    assert "Volume 2 already has a file, so nothing was imported." in markup


def test_the_status_page_without_htmx_is_a_full_page(admin, library):
    request_id = _create_request()

    response = admin.get(IMPORT_REQUEST.format(request_id=request_id))

    assert response.status_code == 200
    assert "<html" in response.text.lower()


@pytest.mark.parametrize("kind", [None, worker_requests.KIND_CHECK_NOW])
def test_the_status_of_an_unknown_or_other_request_is_404(admin, library, kind):
    request_id = 999 if kind is None else _create_request(kind=kind)

    response = admin.get(IMPORT_REQUEST.format(request_id=request_id), headers=HTMX)

    assert response.status_code == 404
