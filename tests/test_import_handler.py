"""Import Worker_Requests: moving a waiting file into the Library and linking it to the chosen volumes."""
import os
import time
import zipfile
from datetime import datetime
from types import SimpleNamespace

import pytest
from sqlalchemy import select

from config.paths import import_dir, import_upload_dir, temp_dir
from models.models import AppSettings, DownloadJob, Manga, Volume, WorkerRequest
from services import worker_requests
from services.database_utils import session_scope
from services.errors import MangaDexUnavailableError
from services.interfaces import ChapterMeta, MangaMeta
from services.library_common import volume_sort_key
from services.worker.handlers import manual_import as handler
from tests.fakes import FakeDownloadQueue, FakeMangaDexClient

MANGADEX_ID = "0aea9f43-d4a9-4bf7-bebc-550a512f9b95"
NEW_MANGADEX_ID = "7c1f8e2a-4b3d-4e5f-9a6b-0c1d2e3f4a5b"
FOLDER = "Blue Sky"
TOKEN = "0123456789abcdef"


@pytest.fixture
def library(tmp_dir):
    root = tmp_dir / "library"
    root.mkdir()
    return root.resolve()


@pytest.fixture
def settings_row(db_session_factory, library):
    with db_session_factory.begin() as session:
        session.add(AppSettings(id=1, library_root=str(library), title_preference="english", auto_download=True))


@pytest.fixture
def inbox(tmp_dir):
    path = import_dir(tmp_dir)
    path.mkdir(parents=True)
    return path


@pytest.fixture
def client():
    return FakeMangaDexClient()


@pytest.fixture
def queue():
    return FakeDownloadQueue()


@pytest.fixture
def ctx(tmp_dir, client, queue):
    return SimpleNamespace(
        config=SimpleNamespace(data_dir=tmp_dir), mangadex_client=client, download_manager=queue, clock=None
    )


def _write(path, data=b"book"):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return path


def _seed(factory, library, labels=("1", "2", "3"), files=None):
    """Store the manga in the Library; ``files`` maps label -> file name inside its folder."""
    files = files or {}
    (library / FOLDER).mkdir(exist_ok=True)
    with factory.begin() as session:
        manga = Manga(mangadex_id=MANGADEX_ID, title=FOLDER, titles={"en": FOLDER}, folder_name=FOLDER)
        for label in labels:
            name = files.get(label)
            if name and not (library / FOLDER / name).exists():
                _write(library / FOLDER / name, f"old {label}".encode())
            manga.volumes.append(
                Volume(
                    volume_label=label,
                    sort_key=volume_sort_key(label),
                    file_state="downloaded" if name else "missing",
                    file_path=f"{FOLDER}/{name}" if name else None,
                    file_format=name.rsplit(".", 1)[1] if name else None,
                )
            )
        session.add(manga)
        session.flush()
        return manga.id


def _request(source, labels, *, mangadex_id=MANGADEX_ID, overwrite=False):
    payload = {"source": source, "mangadex_id": mangadex_id, "labels": list(labels), "overwrite": overwrite}
    return worker_requests.create(worker_requests.KIND_IMPORT, mangadex_id, payload, user_id=None)


def _result(req):
    with session_scope() as session:
        row = session.get(WorkerRequest, req.id)
        return row.state, row.result_message


def _volumes(factory, mangadex_id=MANGADEX_ID):
    with factory() as session:
        manga_id = session.scalar(select(Manga.id).where(Manga.mangadex_id == mangadex_id))
        rows = session.scalars(select(Volume).where(Volume.manga_id == manga_id))
        return {v.volume_label: (v.file_state, v.file_path, v.file_format) for v in rows}


def _tree(root):
    return sorted(p.relative_to(root).as_posix() for p in root.rglob("*"))


pytestmark = pytest.mark.usefixtures("settings_row")


# --- Successful imports -----------------------------------------------------


async def test_an_import_folder_file_is_moved_and_linked_with_the_usual_name(
    db_session_factory, library, inbox, ctx
):
    _seed(db_session_factory, library)
    source = _write(inbox / "[Group] Blue Sky v02.epub", b"new book")
    req = _request("folder:[Group] Blue Sky v02.epub", ["2"])

    await handler.handle_import(req, ctx)

    assert _result(req) == ("completed", "Imported Blue Sky Vol. 2.epub as volume 2 of Blue Sky.")
    assert not source.exists()
    assert (library / FOLDER / "Blue Sky Vol. 2.epub").read_bytes() == b"new book"
    volumes = _volumes(db_session_factory)
    assert volumes["2"] == ("downloaded", f"{FOLDER}/Blue Sky Vol. 2.epub", "epub")
    assert volumes["1"] == ("missing", None, None)
    assert not any(p.name.endswith(".part") for p in (library / FOLDER).iterdir())


async def test_a_range_links_every_chosen_volume_to_one_file(db_session_factory, library, inbox, ctx):
    _seed(db_session_factory, library, labels=("1", "2", "3", "4"))
    _write(inbox / "Blue Sky 1-3.cbz")
    req = _request("folder:Blue Sky 1-3.cbz", ["1", "2", "3"])

    await handler.handle_import(req, ctx)

    assert _result(req) == ("completed", "Imported Blue Sky Vol. 1-3.cbz as volumes 1-3 of Blue Sky.")
    linked = ("downloaded", f"{FOLDER}/Blue Sky Vol. 1-3.cbz", "cbz")
    assert _volumes(db_session_factory) == {
        "1": linked,
        "2": linked,
        "3": linked,
        "4": ("missing", None, None),
    }


async def test_a_list_of_volumes_names_each_one(db_session_factory, library, inbox, ctx):
    _seed(db_session_factory, library)
    _write(inbox / "odd.epub")
    req = _request("folder:odd.epub", ["3", "1"])

    await handler.handle_import(req, ctx)

    assert _result(req) == ("completed", "Imported Blue Sky Vol. 1, 3.epub as volumes 1 and 3 of Blue Sky.")


async def test_the_whole_manga_is_named_complete(db_session_factory, library, inbox, ctx):
    _seed(db_session_factory, library)
    _write(inbox / "Blue Sky.PDF")
    req = _request("folder:Blue Sky.PDF", ["1", "2", "3"])

    await handler.handle_import(req, ctx)

    assert _result(req) == ("completed", "Imported Blue Sky Complete.pdf as the whole of Blue Sky.")
    assert set(_volumes(db_session_factory).values()) == {("downloaded", f"{FOLDER}/Blue Sky Complete.pdf", "pdf")}


async def test_a_folder_of_page_images_becomes_a_cbz(db_session_factory, library, inbox, ctx, tmp_dir):
    _seed(db_session_factory, library)
    for name in ("p10.jpg", "p2.jpg", "p1.png"):
        _write(inbox / "Blue Sky v01" / name, name.encode())
    req = _request("folder:Blue Sky v01", ["1"])

    await handler.handle_import(req, ctx)

    assert _result(req) == ("completed", "Imported Blue Sky Vol. 1.cbz as volume 1 of Blue Sky.")
    with zipfile.ZipFile(library / FOLDER / "Blue Sky Vol. 1.cbz") as archive:
        assert archive.namelist() == ["0001.png", "0002.jpg", "0003.jpg"]
        assert archive.read("0003.jpg") == b"p10.jpg"
    assert not (inbox / "Blue Sky v01").exists()
    assert list(temp_dir(tmp_dir).glob("import-*.cbz")) == []


async def test_an_images_folder_keeps_files_that_were_not_packed(db_session_factory, library, inbox, ctx):
    _seed(db_session_factory, library)
    _write(inbox / "Pages" / "001.jpg")
    _write(inbox / "Pages" / "ComicInfo.xml", b"<xml/>")
    req = _request("folder:Pages", ["1"])

    await handler.handle_import(req, ctx)

    assert _result(req)[0] == "completed"
    assert _tree(inbox) == ["Pages", "Pages/ComicInfo.xml"]


async def test_an_emptied_folder_and_upload_folder_are_removed(db_session_factory, library, tmp_dir, ctx):
    _seed(db_session_factory, library)
    upload = import_upload_dir(tmp_dir) / TOKEN
    _write(upload / "Blue Sky" / "v01.epub")
    req = _request(f"upload:{TOKEN}/Blue Sky/v01.epub", ["1"])

    await handler.handle_import(req, ctx)

    assert _result(req)[0] == "completed"
    assert not upload.exists()
    assert (library / FOLDER / "Blue Sky Vol. 1.epub").exists()


async def test_a_folder_with_more_files_stays(db_session_factory, library, inbox, ctx):
    _seed(db_session_factory, library)
    _write(inbox / "Blue Sky" / "v01.epub")
    _write(inbox / "Blue Sky" / "v02.epub")
    req = _request("folder:Blue Sky/v01.epub", ["1"])

    await handler.handle_import(req, ctx)

    assert _tree(inbox) == ["Blue Sky", "Blue Sky/v02.epub"]


async def test_a_name_taken_by_a_file_no_volume_links_gets_a_number(db_session_factory, library, inbox, ctx):
    _seed(db_session_factory, library)
    _write(library / FOLDER / "Blue Sky Vol. 2.epub", b"stray")
    _write(inbox / "v02.epub", b"new")
    req = _request("folder:v02.epub", ["2"])

    await handler.handle_import(req, ctx)

    assert _result(req) == ("completed", "Imported Blue Sky Vol. 2 (2).epub as volume 2 of Blue Sky.")
    assert (library / FOLDER / "Blue Sky Vol. 2.epub").read_bytes() == b"stray"
    assert (library / FOLDER / "Blue Sky Vol. 2 (2).epub").read_bytes() == b"new"


# --- A manga not in the Library ---------------------------------------------


def _register_new_manga(client):
    client.add_manga(
        MangaMeta(
            id=NEW_MANGADEX_ID,
            title="Red Sea",
            titles={"en": "Red Sea"},
            original_language="ja",
            description="",
            status="ongoing",
            year=2021,
        ),
        [
            ChapterMeta(
                id=f"ch-{number}",
                chapter_number=str(number),
                volume_label=volume,
                title=None,
                language="en",
                publish_date=datetime(2024, 1, number),
            )
            for number, volume in ((1, "1"), (2, "2"), (3, "3"))
        ],
    )


async def test_a_manga_not_in_the_library_is_added_and_the_other_volumes_are_queued(
    db_session_factory, library, inbox, ctx, client, queue
):
    _register_new_manga(client)
    _write(inbox / "Red Sea v01.epub")
    req = _request("folder:Red Sea v01.epub", ["1"], mangadex_id=NEW_MANGADEX_ID)

    await handler.handle_import(req, ctx)

    assert _result(req) == ("completed", "Imported Red Sea Vol. 1.epub as volume 1 of Red Sea.")
    volumes = _volumes(db_session_factory, NEW_MANGADEX_ID)
    assert volumes["1"] == ("downloaded", "Red Sea/Red Sea Vol. 1.epub", "epub")
    assert volumes["2"] == ("missing", None, None)
    with db_session_factory() as session:
        manga_id = session.scalar(select(Manga.id).where(Manga.mangadex_id == NEW_MANGADEX_ID))
    # Only the volumes the file does not hold, and only after it is linked.
    assert queue.calls_to("enqueue") == [{"manga_id": manga_id, "scope": "missing", "volume_label": None}]


async def test_a_manga_added_without_automatic_downloads_queues_nothing(
    db_session_factory, library, inbox, ctx, client, queue
):
    with db_session_factory.begin() as session:
        session.get(AppSettings, 1).auto_download = False
    _register_new_manga(client)
    _write(inbox / "Red Sea v01.epub")
    req = _request("folder:Red Sea v01.epub", ["1"], mangadex_id=NEW_MANGADEX_ID)

    await handler.handle_import(req, ctx)

    assert _result(req)[0] == "completed"
    assert queue.calls == []


async def test_a_manga_missing_on_mangadex_fails_the_import(db_session_factory, library, inbox, ctx):
    _write(inbox / "Red Sea v01.epub")
    req = _request("folder:Red Sea v01.epub", ["1"], mangadex_id=NEW_MANGADEX_ID)

    await handler.handle_import(req, ctx)

    assert _result(req) == ("failed", "Manga not found on MangaDex.")
    assert (inbox / "Red Sea v01.epub").exists()


async def test_mangadex_unavailable_fails_the_import(db_session_factory, library, inbox, ctx, client):
    client.fail("get_manga", MangaDexUnavailableError("down"))
    _write(inbox / "Red Sea v01.epub")
    req = _request("folder:Red Sea v01.epub", ["1"], mangadex_id=NEW_MANGADEX_ID)

    await handler.handle_import(req, ctx)

    assert _result(req) == ("failed", handler.MANGADEX_MESSAGE)
    assert (inbox / "Red Sea v01.epub").exists()


# --- Existing files ---------------------------------------------------------


async def test_overwrite_replaces_the_old_file_and_deletes_it(db_session_factory, library, inbox, ctx):
    _seed(db_session_factory, library, files={"2": "Blue Sky Vol. 2.epub"})
    _write(inbox / "v02.cbz", b"new")
    req = _request("folder:v02.cbz", ["2"], overwrite=True)

    await handler.handle_import(req, ctx)

    assert _result(req)[0] == "completed"
    assert not (library / FOLDER / "Blue Sky Vol. 2.epub").exists()
    assert (library / FOLDER / "Blue Sky Vol. 2.cbz").read_bytes() == b"new"
    assert _volumes(db_session_factory)["2"] == ("downloaded", f"{FOLDER}/Blue Sky Vol. 2.cbz", "cbz")


async def test_overwrite_of_a_file_with_the_same_name_replaces_it_in_place(db_session_factory, library, inbox, ctx):
    _seed(db_session_factory, library, files={"2": "Blue Sky Vol. 2.epub"})
    _write(inbox / "v02.epub", b"new")
    req = _request("folder:v02.epub", ["2"], overwrite=True)

    await handler.handle_import(req, ctx)

    assert _result(req) == ("completed", "Imported Blue Sky Vol. 2.epub as volume 2 of Blue Sky.")
    assert (library / FOLDER / "Blue Sky Vol. 2.epub").read_bytes() == b"new"


async def test_overwrite_keeps_a_file_that_other_volumes_still_link(db_session_factory, library, inbox, ctx):
    shared = "Blue Sky Vol. 1-2.epub"
    _seed(db_session_factory, library, files={"1": shared, "2": shared})
    _write(inbox / "v02.epub", b"new")
    req = _request("folder:v02.epub", ["2"], overwrite=True)

    await handler.handle_import(req, ctx)

    assert _result(req)[0] == "completed"
    assert (library / FOLDER / shared).read_bytes() == b"old 1"
    volumes = _volumes(db_session_factory)
    assert volumes["1"] == ("downloaded", f"{FOLDER}/{shared}", "epub")
    assert volumes["2"] == ("downloaded", f"{FOLDER}/Blue Sky Vol. 2.epub", "epub")


async def test_without_overwrite_an_existing_file_fails_the_import_and_changes_nothing(
    db_session_factory, library, inbox, ctx
):
    _seed(db_session_factory, library, files={"2": "Blue Sky Vol. 2.epub"})
    _write(inbox / "v02.cbz", b"new")
    before = _volumes(db_session_factory)
    req = _request("folder:v02.cbz", ["1", "2"])

    await handler.handle_import(req, ctx)

    assert _result(req) == ("failed", "Volume 2 already has a file, so nothing was imported.")
    assert (inbox / "v02.cbz").read_bytes() == b"new"
    assert (library / FOLDER / "Blue Sky Vol. 2.epub").read_bytes() == b"old 2"
    assert _volumes(db_session_factory) == before


# --- Refusals ---------------------------------------------------------------


@pytest.mark.parametrize("state", ["queued", "downloading", "converting"])
async def test_a_busy_volume_fails_the_import(db_session_factory, library, inbox, ctx, state):
    manga_id = _seed(db_session_factory, library)
    with db_session_factory.begin() as session:
        session.add(DownloadJob(manga_id=manga_id, scope="one", state=state, volume_labels=["2"]))
    _write(inbox / "v02.epub")
    req = _request("folder:v02.epub", ["2"])

    await handler.handle_import(req, ctx)

    state_, message = _result(req)
    assert state_ == "failed"
    assert message.startswith("Volume 2 is queued or downloading.")
    assert (inbox / "v02.epub").exists()
    assert _volumes(db_session_factory)["2"] == ("missing", None, None)


async def test_a_vanished_entry_fails_the_import(db_session_factory, library, inbox, ctx):
    _seed(db_session_factory, library)
    req = _request("folder:gone.epub", ["1"])

    await handler.handle_import(req, ctx)

    assert _result(req) == ("failed", handler.GONE_MESSAGE)


async def test_a_vanished_volume_fails_the_import(db_session_factory, library, inbox, ctx):
    _seed(db_session_factory, library)
    _write(inbox / "v09.epub")
    req = _request("folder:v09.epub", ["9"])

    await handler.handle_import(req, ctx)

    assert _result(req) == ("failed", "Volume 9 is no longer listed for this manga.")
    assert (inbox / "v09.epub").exists()


async def test_a_request_without_volumes_fails(db_session_factory, library, inbox, ctx):
    _write(inbox / "v01.epub")
    req = _request("folder:v01.epub", [])

    await handler.handle_import(req, ctx)

    assert _result(req) == ("failed", handler.BAD_REQUEST_MESSAGE)


async def test_an_unset_library_root_fails_the_import(db_session_factory, library, inbox, ctx):
    _seed(db_session_factory, library)
    with db_session_factory.begin() as session:
        session.get(AppSettings, 1).library_root = ""
    _write(inbox / "v01.epub")
    req = _request("folder:v01.epub", ["1"])

    await handler.handle_import(req, ctx)

    assert _result(req) == ("failed", handler.LIBRARY_ROOT_MESSAGE)
    assert (inbox / "v01.epub").exists()


async def test_a_failed_link_puts_the_file_back(db_session_factory, library, inbox, ctx, monkeypatch):
    _seed(db_session_factory, library)
    _write(inbox / "v01.epub", b"keep me")

    def refuse(*args, **kwargs):
        raise RuntimeError("database gone")

    monkeypatch.setattr(handler, "_link", refuse)
    req = _request("folder:v01.epub", ["1"])

    await handler.handle_import(req, ctx)

    assert _result(req) == ("failed", handler.FAILED_MESSAGE)
    assert (inbox / "v01.epub").read_bytes() == b"keep me"
    assert _tree(library / FOLDER) == []


# --- Startup cleanup --------------------------------------------------------


def test_startup_removes_old_uploads_and_leftover_archives(tmp_dir, ctx):
    old = _write(import_upload_dir(tmp_dir) / TOKEN / "v01.epub").parent
    fresh = _write(import_upload_dir(tmp_dir) / "fedcba9876543210" / "v01.epub").parent
    leftover = _write(temp_dir(tmp_dir) / "import-5.cbz")
    week_and_a_day = time.time() - 8 * 86400
    os.utime(old, (week_and_a_day, week_and_a_day))

    handler.sweep_on_startup(ctx)

    assert not old.exists()
    assert fresh.exists()
    assert not leftover.exists()
