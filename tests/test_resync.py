"""Resyncing one manga from MangaDex in the Background_Worker: data, cover, rename and the request handler."""
from datetime import datetime
from types import SimpleNamespace

import pytest
from sqlalchemy import select

from models.models import AppSettings, Chapter, DownloadJob, Manga, Volume, WorkerRequest
from services import worker_requests
from services.database_utils import session_scope
from services.errors import MangaDexUnavailableError, NotFoundError
from services.interfaces import ChapterMeta, MangaMeta, Tag
from services.library_common import volume_sort_key
from services.update_checker import UpdateChecker
from services.worker.handlers import resync
from tests.fakes import FakeDownloadQueue, FakeMangaDexClient

MD_A = "aaaaaaaa-0000-0000-0000-000000000001"
FOLDER = "Blue Sky"


def _meta(**fields):
    values = {
        "id": MD_A,
        "title": "Blue Sky",
        "titles": {"en": "Blue Sky"},
        "original_language": "ja",
        "description": "A story.",
        "status": "ongoing",
        "year": 2020,
        "authors": ["Author"],
        "artists": ["Artist"],
        "tags": [Tag(id="t1", name="Action", group="genre")],
        "cover_file_name": "main.jpg",
    }
    values.update(fields)
    return MangaMeta(**values)


def _chapter(chapter_id, volume, number="1", day=1, external_url=None):
    return ChapterMeta(
        id=chapter_id,
        chapter_number=number,
        volume_label=volume,
        title=None,
        language="en",
        publish_date=datetime(2024, 1, day),
        external_url=external_url,
    )


@pytest.fixture
def library_root(tmp_dir):
    root = tmp_dir / "library"
    (root / FOLDER).mkdir(parents=True)
    return root.resolve()


@pytest.fixture
def factory(db_session_factory, library_root):
    with session_scope(db_session_factory) as session:
        session.add(
            AppSettings(
                id=1,
                library_root=str(library_root),
                auto_download=False,
                preferred_language="en",
                title_preference="english",
            )
        )
    return db_session_factory


@pytest.fixture
def client():
    return FakeMangaDexClient()


@pytest.fixture
def queue():
    return FakeDownloadQueue()


@pytest.fixture
def checker(client, queue, factory, fake_clock):
    return UpdateChecker(client, queue, factory, fake_clock)


def _seed_manga(factory, library_root, chapters=(), volumes=(), cover=b"old cover", **fields):
    """Store the manga with chapters ``(id, label)``, volumes ``(label, count, has_file)`` and a cover file."""
    values = {
        "mangadex_id": MD_A,
        "title": "Blue Sky",
        "titles": {"en": "Blue Sky"},
        "original_language": "ja",
        "description": "A story.",
        "status": "ongoing",
        "authors": ["Author"],
        "artists": ["Artist"],
        "tags": ["Action"],
        "mangadex_url": f"https://mangadex.org/title/{MD_A}",
        "monitored": True,
        "folder_name": FOLDER,
    }
    if cover is not None:
        (library_root / FOLDER / "cover.jpg").write_bytes(cover)
        values["cover_path"] = f"{FOLDER}/cover.jpg"
    values.update(fields)
    with session_scope(factory) as session:
        manga = Manga(**values)
        session.add(manga)
        session.flush()
        for chapter_id, label in chapters:
            session.add(
                Chapter(
                    manga_id=manga.id,
                    mangadex_chapter_id=chapter_id,
                    chapter_number="1",
                    volume_label=label,
                    language="en",
                    publish_date=datetime(2024, 1, 1),
                )
            )
        for label, count, has_file in volumes:
            file_path = None
            if has_file:
                file_path = f"{FOLDER}/{FOLDER} Vol. {label}.epub"
                (library_root / file_path).write_bytes(f"volume {label}".encode())
            session.add(
                Volume(
                    manga_id=manga.id,
                    volume_label=label,
                    sort_key=volume_sort_key(label),
                    chapter_count=count,
                    file_path=file_path,
                    file_format="epub" if has_file else None,
                    file_state="downloaded" if has_file else "missing",
                )
            )
        return manga.id


def _manga(factory, manga_id):
    with session_scope(factory) as session:
        return session.get(Manga, manga_id)


def _volumes(factory, manga_id):
    with session_scope(factory) as session:
        rows = session.query(Volume).filter(Volume.manga_id == manga_id).all()
        return {volume.volume_label: volume for volume in rows}


def _chapter_ids(factory, manga_id):
    with session_scope(factory) as session:
        rows = session.query(Chapter).filter(Chapter.manga_id == manga_id).all()
        return {chapter.mangadex_chapter_id: chapter.volume_label for chapter in rows}


def _requests(factory, kind, manga_id):
    with session_scope(factory) as session:
        rows = session.scalars(
            select(WorkerRequest)
            .where(WorkerRequest.kind == kind, WorkerRequest.scope == str(manga_id))
            .order_by(WorkerRequest.id)
        )
        return [(row.state, row.result_message) for row in rows]


# --- Metadata, chapters and volumes ---------------------------------------------


async def test_resync_refreshes_titles_description_tags_status_and_original_language(
    factory, library_root, client, checker
):
    manga_id = _seed_manga(factory, library_root)
    client.add_manga(
        _meta(
            titles={"en": "Blue Sky", "ja-ro": "Aoi Sora"},
            original_language="ko",
            description="A new story.",
            status="completed",
            tags=[Tag(id="t2", name="Drama", group="genre")],
            authors=["New Author"],
        ),
        [_chapter("c1", "1")],
    )
    client.add_cover_bytes(MD_A, "main.jpg", b"new cover")

    result = await checker.resync(manga_id)

    manga = _manga(factory, manga_id)
    assert manga.titles == {"en": "Blue Sky", "ja-ro": "Aoi Sora"}
    assert manga.original_language == "ko"
    assert manga.description == "A new story."
    assert manga.status == "completed"
    assert manga.tags == ["Drama"]
    assert manga.authors == ["New Author"]
    assert result.titles_changed and result.metadata_changed
    # The Display_Title stayed the same, so nothing was renamed.
    assert manga.folder_name == FOLDER
    assert _requests(factory, worker_requests.KIND_RENAME, manga_id) == []


async def test_an_update_check_still_leaves_the_titles_alone(factory, library_root, client, checker):
    manga_id = _seed_manga(factory, library_root)
    client.add_manga(_meta(titles={"en": "Clear Sky"}, original_language="ko"), [_chapter("c1", "1")])

    result = await checker.run(scope=manga_id)

    manga = _manga(factory, manga_id)
    assert result.checked == 1
    assert manga.titles == {"en": "Blue Sky"}
    assert manga.original_language == "ja"


async def test_resync_adds_new_volumes_and_updates_counts(factory, library_root, client, checker):
    manga_id = _seed_manga(factory, library_root, chapters=[("c1", "1")], volumes=[("1", 1, True)])
    client.add_manga(
        _meta(),
        [_chapter("c1", "1"), _chapter("c1b", "1", number="1.5"), _chapter("c2", "2", number="2", day=5)],
    )
    client.add_cover_bytes(MD_A, "main.jpg", b"new cover")

    result = await checker.resync(manga_id)

    volumes = _volumes(factory, manga_id)
    assert result.new_volumes == ["2"]
    assert volumes["1"].chapter_count == 2
    assert volumes["1"].file_state == "downloaded"
    assert volumes["2"].chapter_count == 1
    assert volumes["2"].file_state == "missing"


async def test_resync_queues_new_volumes_when_automatic_download_is_on(
    factory, library_root, client, queue, checker
):
    with session_scope(factory) as session:
        session.get(AppSettings, 1).auto_download = True
    manga_id = _seed_manga(factory, library_root, chapters=[("c1", "1")], volumes=[("1", 1, True)])
    client.add_manga(_meta(), [_chapter("c1", "1"), _chapter("c2", "2", number="2")])
    client.add_cover_bytes(MD_A, "main.jpg", b"new cover")

    result = await checker.resync(manga_id)

    assert queue.calls_to("enqueue") == [{"manga_id": manga_id, "scope": "one", "volume_label": "2"}]
    assert result.queued_volumes == ["2"]


async def test_resync_drops_stored_chapters_that_mangadex_now_lists_as_external(
    factory, library_root, client, checker
):
    manga_id = _seed_manga(
        factory, library_root, chapters=[("a1", "1"), ("ext-1", "1")], volumes=[("1", 2, False)]
    )
    external = _chapter("ext-1", "1", external_url="https://publisher.example/1")
    client.add_manga(_meta(), [_chapter("a1", "1"), external])
    client.add_cover_bytes(MD_A, "main.jpg", b"new cover")

    await checker.resync(manga_id)

    assert _chapter_ids(factory, manga_id) == {"a1": "1"}
    assert _volumes(factory, manga_id)["1"].chapter_count == 1
    assert _manga(factory, manga_id).external_chapters_url == "https://publisher.example/1"


async def test_an_unmonitored_manga_is_still_resynced(factory, library_root, client, checker):
    manga_id = _seed_manga(factory, library_root, monitored=False)
    client.add_manga(_meta(status="hiatus"), [_chapter("c1", "1")])
    client.add_cover_bytes(MD_A, "main.jpg", b"new cover")

    await checker.resync(manga_id)

    manga = _manga(factory, manga_id)
    assert manga.status == "hiatus"
    assert manga.monitored is False
    assert set(_volumes(factory, manga_id)) == {"1"}


async def test_resync_of_a_manga_not_in_the_library_raises_not_found(factory, client, checker):
    with pytest.raises(NotFoundError):
        await checker.resync(424242)
    assert client.calls_to("get_manga") == []


# --- Cover ---------------------------------------------------------------------


async def test_resync_downloads_the_cover_without_a_pending_retry_and_replaces_it_in_place(
    factory, library_root, client, checker
):
    manga_id = _seed_manga(factory, library_root)
    client.add_manga(_meta(), [_chapter("c1", "1")])
    client.add_cover_bytes(MD_A, "main.jpg", b"new cover")

    result = await checker.resync(manga_id)

    assert result.cover_saved and not result.cover_failed
    assert (library_root / FOLDER / "cover.jpg").read_bytes() == b"new cover"
    assert _manga(factory, manga_id).cover_path == f"{FOLDER}/cover.jpg"
    assert sorted(path.name for path in (library_root / FOLDER).iterdir()) == ["cover.jpg"]


async def test_a_cover_with_a_new_extension_replaces_the_old_file(factory, library_root, client, checker):
    manga_id = _seed_manga(factory, library_root)
    client.add_manga(_meta(cover_file_name="main.png"), [_chapter("c1", "1")])
    client.add_cover_bytes(MD_A, "main.png", b"new cover")

    await checker.resync(manga_id)

    assert _manga(factory, manga_id).cover_path == f"{FOLDER}/cover.png"
    assert (library_root / FOLDER / "cover.png").read_bytes() == b"new cover"
    assert not (library_root / FOLDER / "cover.jpg").exists()


async def test_an_old_cover_outside_the_manga_folder_is_not_deleted(factory, library_root, client, checker):
    (library_root / "Elsewhere").mkdir()
    (library_root / "Elsewhere" / "cover.jpg").write_bytes(b"someone else's")
    manga_id = _seed_manga(factory, library_root, cover=None, cover_path="Elsewhere/cover.jpg")
    client.add_manga(_meta(cover_file_name="main.png"), [_chapter("c1", "1")])
    client.add_cover_bytes(MD_A, "main.png", b"new cover")

    await checker.resync(manga_id)

    assert _manga(factory, manga_id).cover_path == f"{FOLDER}/cover.png"
    assert (library_root / "Elsewhere" / "cover.jpg").read_bytes() == b"someone else's"


async def test_a_failed_cover_download_keeps_the_old_cover(factory, library_root, client, checker):
    manga_id = _seed_manga(factory, library_root)
    # No cover bytes registered, so the download fails.
    client.add_manga(_meta(status="completed"), [_chapter("c1", "1")])

    result = await checker.resync(manga_id)

    manga = _manga(factory, manga_id)
    assert result.cover_failed and not result.cover_saved
    assert (library_root / FOLDER / "cover.jpg").read_bytes() == b"old cover"
    assert manga.cover_path == f"{FOLDER}/cover.jpg"
    # The rest of the resync still went through.
    assert manga.status == "completed"
    assert set(_volumes(factory, manga_id)) == {"1"}


# --- Rename after a new Display_Title -------------------------------------------


async def test_a_new_display_title_renames_the_folder_and_files(factory, library_root, client, checker):
    manga_id = _seed_manga(factory, library_root, chapters=[("c1", "1")], volumes=[("1", 1, True)])
    client.add_manga(_meta(titles={"en": "Clear Sky"}), [_chapter("c1", "1")])
    client.add_cover_bytes(MD_A, "main.jpg", b"new cover")

    await checker.resync(manga_id)

    manga = _manga(factory, manga_id)
    assert manga.title == "Clear Sky"
    assert manga.folder_name == "Clear Sky"
    assert manga.cover_path == "Clear Sky/cover.jpg"
    assert _volumes(factory, manga_id)["1"].file_path == "Clear Sky/Clear Sky Vol. 1.epub"
    assert (library_root / "Clear Sky" / "cover.jpg").read_bytes() == b"new cover"
    assert (library_root / "Clear Sky" / "Clear Sky Vol. 1.epub").read_bytes() == b"volume 1"
    assert not (library_root / FOLDER).exists()


async def test_a_new_display_title_waits_for_a_running_job_of_the_manga(factory, library_root, client, checker):
    manga_id = _seed_manga(factory, library_root, chapters=[("c1", "1")], volumes=[("1", 1, True)])
    with session_scope(factory) as session:
        session.add(DownloadJob(manga_id=manga_id, scope="missing", state="downloading"))
    client.add_manga(_meta(titles={"en": "Clear Sky"}), [_chapter("c1", "1")])
    client.add_cover_bytes(MD_A, "main.jpg", b"new cover")

    await checker.resync(manga_id)

    manga = _manga(factory, manga_id)
    assert manga.titles == {"en": "Clear Sky"}
    assert manga.folder_name == FOLDER
    assert (library_root / FOLDER / f"{FOLDER} Vol. 1.epub").exists()
    assert _requests(factory, worker_requests.KIND_RENAME, manga_id) == [(worker_requests.STATE_PENDING, None)]


async def test_a_custom_title_keeps_the_folder_when_the_mangadex_title_changes(
    factory, library_root, client, checker
):
    manga_id = _seed_manga(factory, library_root, custom_title="Blue Sky")
    client.add_manga(_meta(titles={"en": "Clear Sky"}), [_chapter("c1", "1")])
    client.add_cover_bytes(MD_A, "main.jpg", b"new cover")

    await checker.resync(manga_id)

    manga = _manga(factory, manga_id)
    assert manga.titles == {"en": "Clear Sky"}
    assert manga.folder_name == FOLDER
    assert _requests(factory, worker_requests.KIND_RENAME, manga_id) == []


# --- Request handler -------------------------------------------------------------


class _RaisingChecker:
    def __init__(self, error):
        self.error = error

    async def resync(self, manga_id):
        raise self.error


def _claimed_request(scope, fake_clock):
    worker_requests.create(worker_requests.KIND_RESYNC, scope)
    return worker_requests.claim_next(fake_clock.now())


def _ctx(update_checker, fake_clock):
    return SimpleNamespace(update_checker=update_checker, clock=fake_clock)


def _finished(req):
    with session_scope() as session:
        row = session.get(WorkerRequest, req.id)
        return row.state, row.result_message


async def test_handler_completes_with_the_resynced_message(factory, library_root, client, checker, fake_clock):
    manga_id = _seed_manga(factory, library_root)
    client.add_manga(_meta(), [])
    client.add_cover_bytes(MD_A, "main.jpg", b"new cover")
    req = _claimed_request(manga_id, fake_clock)

    await resync.handle_resync(req, _ctx(checker, fake_clock))

    assert _finished(req) == (worker_requests.STATE_COMPLETED, resync.RESYNCED_MESSAGE)


@pytest.mark.parametrize(
    "new_chapters, expected",
    [
        ([_chapter("c2", "2", number="2")], "Resynced from MangaDex. Found 1 new volume."),
        (
            [_chapter("c2", "2", number="2"), _chapter("c3", "3", number="3")],
            "Resynced from MangaDex. Found 2 new volumes.",
        ),
    ],
    ids=["one", "two"],
)
async def test_handler_reports_new_volumes(
    factory, library_root, client, checker, fake_clock, new_chapters, expected
):
    manga_id = _seed_manga(factory, library_root, chapters=[("c1", "1")], volumes=[("1", 1, False)])
    client.add_manga(_meta(), [_chapter("c1", "1"), *new_chapters])
    client.add_cover_bytes(MD_A, "main.jpg", b"new cover")
    req = _claimed_request(manga_id, fake_clock)

    await resync.handle_resync(req, _ctx(checker, fake_clock))

    assert _finished(req) == (worker_requests.STATE_COMPLETED, expected)


async def test_handler_reports_a_cover_that_could_not_be_downloaded(
    factory, library_root, client, checker, fake_clock
):
    manga_id = _seed_manga(factory, library_root)
    client.add_manga(_meta(), [])
    req = _claimed_request(manga_id, fake_clock)

    await resync.handle_resync(req, _ctx(checker, fake_clock))

    assert _finished(req) == (
        worker_requests.STATE_COMPLETED,
        f"{resync.RESYNCED_MESSAGE} {resync.COVER_FAILED_MESSAGE}",
    )


async def test_handler_fails_for_a_deleted_manga(factory, checker, fake_clock):
    req = _claimed_request(424242, fake_clock)

    await resync.handle_resync(req, _ctx(checker, fake_clock))

    assert _finished(req) == (worker_requests.STATE_FAILED, resync.MANGA_DELETED_MESSAGE)


async def test_handler_fails_when_mangadex_cannot_be_reached(
    factory, library_root, client, checker, fake_clock, caplog
):
    manga_id = _seed_manga(factory, library_root)
    client.add_manga(_meta(), [])
    client.fail("get_manga", MangaDexUnavailableError("MangaDex is down"))
    req = _claimed_request(manga_id, fake_clock)

    await resync.handle_resync(req, _ctx(checker, fake_clock))

    assert _finished(req) == (worker_requests.STATE_FAILED, resync.MANGADEX_FAILED_MESSAGE)
    assert _manga(factory, manga_id).description == "A story."
    assert not any(record.exc_info for record in caplog.records if record.name == resync.logger.name)


async def test_handler_fails_when_mangadex_no_longer_lists_the_manga(
    factory, library_root, checker, fake_clock
):
    # Nothing registered on the fake MangaDex, so get_manga answers "not found".
    manga_id = _seed_manga(factory, library_root)
    req = _claimed_request(manga_id, fake_clock)

    await resync.handle_resync(req, _ctx(checker, fake_clock))

    assert _finished(req) == (worker_requests.STATE_FAILED, resync.NOT_ON_MANGADEX_MESSAGE)


async def test_handler_fails_for_a_request_without_a_manga(factory, checker, fake_clock):
    req = _claimed_request("not-a-number", fake_clock)

    await resync.handle_resync(req, _ctx(checker, fake_clock))

    assert _finished(req) == (worker_requests.STATE_FAILED, resync.NO_MANGA_MESSAGE)


async def test_handler_logs_an_unexpected_error_and_fails(factory, fake_clock, caplog):
    req = _claimed_request(5, fake_clock)

    await resync.handle_resync(req, _ctx(_RaisingChecker(RuntimeError("boom")), fake_clock))

    assert _finished(req) == (worker_requests.STATE_FAILED, resync.RESYNC_FAILED_MESSAGE)
    [record] = [record for record in caplog.records if record.name == resync.logger.name]
    assert record.exc_info is not None


def test_the_handler_is_registered_for_resync_requests():
    from services.worker import registry

    assert registry.get_request_handler(worker_requests.KIND_RESYNC) is resync.handle_resync


def test_result_message_lists_new_volumes_before_the_cover_warning():
    result = SimpleNamespace(new_volumes=["4", "5"], cover_failed=True)
    assert resync.result_message(result) == (
        f"{resync.RESYNCED_MESSAGE} Found 2 new volumes. {resync.COVER_FAILED_MESSAGE}"
    )
