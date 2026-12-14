"""Re-downloading a volume that already has a file keeps that file in use until the new one is ready."""
import asyncio
from datetime import datetime
from pathlib import Path

import pytest
from sqlalchemy import select

from models.models import AppSettings, DownloadJob, Manga, Volume, utc_now
from services import file_registration
from services.database_utils import session_scope
from services.download_manager import DownloadManager
from services.downloader_runner import DownloaderRunner
from services.errors import ConversionError
from services.interfaces import ChapterMeta, DownloaderResult, MangaMeta, WorkerContext
from services.library_common import is_converted_format, manga_folder, target_format, volume_sort_key
from tests.fakes import FakeClock, FakeConverterRunner, FakeDownloaderRunner, FakeMangaDexClient

MANGADEX_ID = "0aea9f43-d4a9-4bf7-bebc-550a512f9b95"
FOLDER = "Blue Sky"
OLD = b"old book"
NEW = b"new book"
VOL_1_EPUB = f"{FOLDER} Vol. 1.epub"
LINKED_EPUB = ("downloaded", f"{FOLDER}/{VOL_1_EPUB}", "epub")
STAGING = ".mangarr-staging"

EXTERNAL_GROUP = "22222222-bbbb-4bbb-8bbb-000000000002"
HOSTED_GROUP = "11111111-aaaa-4aaa-8aaa-000000000001"


@pytest.fixture
def library(tmp_dir):
    root = tmp_dir / "library"
    root.mkdir()
    return root


def _seed(factory, library, volumes=None, *, default_format="epub", format_override=None, cover=False):
    """Insert App_Settings and one manga; ``volumes`` maps label -> (file_state, file name or None, bytes)."""
    if volumes is None:
        volumes = {"1": ("downloaded", VOL_1_EPUB, OLD), "2": ("missing", None, None)}
    folder = library / FOLDER
    folder.mkdir(exist_ok=True)
    with session_scope(factory) as session:
        session.add(AppSettings(id=1, library_root=str(library), default_format=default_format))
        manga = Manga(
            mangadex_id=MANGADEX_ID,
            title=FOLDER,
            titles={"en": FOLDER},
            folder_name=FOLDER,
            format_override=format_override,
        )
        if cover:
            (folder / "cover.jpg").write_bytes(b"jpeg")
            manga.cover_path = f"{FOLDER}/cover.jpg"
        session.add(manga)
        session.flush()
        for label, (state, file_name, data) in volumes.items():
            if file_name:
                (folder / file_name).write_bytes(data)
            session.add(
                Volume(
                    manga_id=manga.id,
                    volume_label=label,
                    sort_key=volume_sort_key(label),
                    file_state=state,
                    file_path=f"{FOLDER}/{file_name}" if file_name else None,
                    file_format=Path(file_name).suffix.lstrip(".") if file_name else None,
                )
            )
        return manga.id


def _volumes(factory, manga_id):
    with session_scope(factory) as session:
        rows = session.scalars(select(Volume).where(Volume.manga_id == manga_id))
        return {v.volume_label: (v.file_state, v.file_path, v.file_format) for v in rows}


def _job(factory, job_id):
    with session_scope(factory) as session:
        return session.get(DownloadJob, job_id)


def _set_job(factory, job_id, **values):
    with session_scope(factory) as session:
        job = session.get(DownloadJob, job_id)
        for name, value in values.items():
            setattr(job, name, value)


def _context(manager, *, downloader=None, converter=None, mangadex_client=None):
    return WorkerContext(
        config=None,
        mangadex_client=mangadex_client,
        download_manager=manager,
        downloader=downloader or FakeDownloaderRunner(),
        converter=converter or FakeConverterRunner(),
        file_registrar=file_registration,
        update_checker=None,
        scheduler=None,
        clock=FakeClock(),
    )


async def _run_next(manager, ctx):
    job = manager.claim_next_job(utc_now())
    assert job is not None
    return job.id, await manager.run_job(job, ctx)


def _downloader(writes=None, *, result=None, block=False, during=None):
    """Stands in for mangadex-downloader, which deletes a volume's file before refetching it with --replace."""

    def on_run(manga, settings, volume_range):
        folder = manga_folder(settings.library_root, manga, settings)
        folder.mkdir(parents=True, exist_ok=True)
        fmt = target_format(manga, settings)
        native = "epub" if is_converted_format(fmt) else fmt
        # Only a numbered range is given --replace; the Unknown_Volume run keeps complete files.
        if volume_range is not None and volume_range[0] != "Unknown":
            (folder / f"{FOLDER} Vol. {volume_range[0]}.{native}").unlink(missing_ok=True)
        if during is not None:
            during(manga, settings, volume_range)
        for name, data in (writes or {}).items():
            (folder / name).write_bytes(data)

    return FakeDownloaderRunner(result=result, block=block, on_run=on_run)


def _no_staging_left(library):
    return not (library / STAGING).exists()


# --- The existing file stays linked ---------------------------------------------


async def test_a_failed_redownload_keeps_the_existing_file_linked(db_session_factory, library):
    manga_id = _seed(db_session_factory, library)
    manager = DownloadManager(db_session_factory)
    downloader = _downloader(result=DownloaderResult(returncode=1, error_output="HTTP 503"))
    ctx = _context(manager, downloader=downloader)
    job_id = await manager.enqueue(manga_id, "one", "1")

    assert await _run_next(manager, ctx) == (job_id, "failed")

    assert _job(db_session_factory, job_id).error_message == "HTTP 503"
    assert (library / FOLDER / VOL_1_EPUB).read_bytes() == OLD
    assert _volumes(db_session_factory, manga_id)["1"] == LINKED_EPUB


async def test_a_cancelled_redownload_keeps_the_existing_file_linked(db_session_factory, library):
    manga_id = _seed(db_session_factory, library)
    manager = DownloadManager(db_session_factory, cancel_poll_seconds=0.01)

    def cancel_during_the_run(manga, settings, volume_range):
        _set_job(db_session_factory, job_id, cancel_requested=True)

    downloader = _downloader({VOL_1_EPUB: b"half a book"}, block=True, during=cancel_during_the_run)
    ctx = _context(manager, downloader=downloader)
    job_id = await manager.enqueue(manga_id, "one", "1")

    assert await asyncio.wait_for(_run_next(manager, ctx), 5) == (job_id, "cancelled")

    assert (library / FOLDER / VOL_1_EPUB).read_bytes() == OLD
    assert _volumes(db_session_factory, manga_id)["1"] == LINKED_EPUB


async def test_the_existing_file_stays_active_while_its_volume_is_redownloaded(db_session_factory, library):
    manga_id = _seed(db_session_factory, library)
    manager = DownloadManager(db_session_factory)
    seen = []

    def look_at_the_library(manga, settings, volume_range):
        seen.append((_volumes(db_session_factory, manga_id)["1"], (library / FOLDER / VOL_1_EPUB).is_file()))

    ctx = _context(manager, downloader=_downloader({VOL_1_EPUB: NEW}, during=look_at_the_library))
    job_id = await manager.enqueue(manga_id, "one", "1")

    assert await _run_next(manager, ctx) == (job_id, "completed")

    assert seen == [(LINKED_EPUB, True)]


async def test_queueing_a_redownload_keeps_the_volume_downloaded(db_session_factory, library):
    manga_id = _seed(db_session_factory, library)
    manager = DownloadManager(db_session_factory)
    ctx = _context(manager, downloader=_downloader(result=DownloaderResult(returncode=1, error_output="HTTP 503")))

    job_id = await manager.enqueue(manga_id, "one", "1")
    assert _volumes(db_session_factory, manga_id)["1"] == LINKED_EPUB

    assert await _run_next(manager, ctx) == (job_id, "failed")
    await manager.retry(job_id)

    assert _job(db_session_factory, job_id).state == "queued"
    assert _volumes(db_session_factory, manga_id)["1"] == LINKED_EPUB


# --- The swap -------------------------------------------------------------------


async def test_a_successful_redownload_replaces_the_file_in_place(db_session_factory, library):
    manga_id = _seed(db_session_factory, library)
    manager = DownloadManager(db_session_factory)
    downloader = _downloader({VOL_1_EPUB: NEW})
    ctx = _context(manager, downloader=downloader)
    job_id = await manager.enqueue(manga_id, "one", "1")

    assert await _run_next(manager, ctx) == (job_id, "completed")

    assert (library / FOLDER / VOL_1_EPUB).read_bytes() == NEW
    assert _volumes(db_session_factory, manga_id) == {"1": LINKED_EPUB, "2": ("missing", None, None)}
    [run] = downloader.calls_to("run")
    assert STAGING in Path(run["settings"].library_root).parts
    assert _no_staging_left(library)


async def test_a_redownload_to_a_converted_format_converts_in_staging_then_swaps(db_session_factory, library):
    volumes = {"1": ("downloaded", f"{FOLDER} Vol. 1.mobi", OLD)}
    manga_id = _seed(db_session_factory, library, volumes, default_format="mobi", cover=True)
    manager = DownloadManager(db_session_factory)
    converter = FakeConverterRunner()
    ctx = _context(manager, downloader=_downloader({VOL_1_EPUB: b"epub"}), converter=converter)
    job_id = await manager.enqueue(manga_id, "one", "1")

    assert await _run_next(manager, ctx) == (job_id, "completed")

    [convert] = converter.calls_to("convert")
    assert STAGING in convert["epub_path"].parts
    assert (convert["epub_path"].name, convert["target_format"]) == (VOL_1_EPUB, "mobi")
    [cover] = converter.calls_to("embed_cover")
    assert cover["file_path"] == convert["epub_path"].with_suffix(".mobi")
    assert cover["cover_path"] == (library / FOLDER / "cover.jpg").resolve()
    assert (library / FOLDER / f"{FOLDER} Vol. 1.mobi").read_bytes() == b"fake mobi"
    assert not (library / FOLDER / VOL_1_EPUB).exists()
    assert _volumes(db_session_factory, manga_id)["1"] == ("downloaded", f"{FOLDER}/{FOLDER} Vol. 1.mobi", "mobi")
    assert _no_staging_left(library)


async def test_a_failed_conversion_keeps_the_existing_file_linked(db_session_factory, library):
    volumes = {"1": ("downloaded", f"{FOLDER} Vol. 1.mobi", OLD)}
    manga_id = _seed(db_session_factory, library, volumes, default_format="mobi")
    manager = DownloadManager(db_session_factory)
    converter = FakeConverterRunner()
    converter.fail("convert", ConversionError("ebook-convert exited with status 1"))
    ctx = _context(manager, downloader=_downloader({VOL_1_EPUB: b"epub"}), converter=converter)
    job_id = await manager.enqueue(manga_id, "one", "1")

    assert await _run_next(manager, ctx) == (job_id, "failed")

    assert _job(db_session_factory, job_id).error_message == "ebook-convert exited with status 1"
    assert (library / FOLDER / f"{FOLDER} Vol. 1.mobi").read_bytes() == OLD
    assert not (library / FOLDER / VOL_1_EPUB).exists()
    assert _volumes(db_session_factory, manga_id)["1"] == ("downloaded", f"{FOLDER}/{FOLDER} Vol. 1.mobi", "mobi")
    assert _no_staging_left(library)


async def test_a_target_change_links_the_new_format_and_removes_the_old_file(db_session_factory, library):
    manga_id = _seed(db_session_factory, library, format_override="azw3")
    manager = DownloadManager(db_session_factory)
    ctx = _context(manager, downloader=_downloader({VOL_1_EPUB: b"epub"}))
    job_id = await manager.enqueue(manga_id, "one", "1")

    assert await _run_next(manager, ctx) == (job_id, "completed")

    assert (library / FOLDER / f"{FOLDER} Vol. 1.azw3").read_bytes() == b"fake azw3"
    assert not (library / FOLDER / VOL_1_EPUB).exists()
    assert _volumes(db_session_factory, manga_id)["1"] == ("downloaded", f"{FOLDER}/{FOLDER} Vol. 1.azw3", "azw3")
    assert _no_staging_left(library)


async def test_only_the_job_s_volume_is_swapped_in(db_session_factory, library):
    volumes = {
        "1": ("downloaded", VOL_1_EPUB, OLD),
        "Unknown": ("downloaded", f"{FOLDER} Vol. None.epub", b"old unknown"),
    }
    manga_id = _seed(db_session_factory, library, volumes)
    manager = DownloadManager(db_session_factory)
    # A numbered range also fetches the chapters without a volume.
    writes = {VOL_1_EPUB: NEW, f"{FOLDER} Vol. None.epub": b"new unknown"}
    ctx = _context(manager, downloader=_downloader(writes))
    job_id = await manager.enqueue(manga_id, "one", "1")

    assert await _run_next(manager, ctx) == (job_id, "completed")

    assert (library / FOLDER / VOL_1_EPUB).read_bytes() == NEW
    assert (library / FOLDER / f"{FOLDER} Vol. None.epub").read_bytes() == b"old unknown"
    assert _volumes(db_session_factory, manga_id) == {
        "1": LINKED_EPUB,
        "Unknown": ("downloaded", f"{FOLDER}/{FOLDER} Vol. None.epub", "epub"),
    }
    assert _no_staging_left(library)


async def test_a_redownload_of_one_volume_of_a_shared_file_keeps_that_file_for_the_others(
    db_session_factory, library
):
    shared = f"{FOLDER} Vol. 1-2.epub"
    volumes = {"1": ("downloaded", shared, OLD), "2": ("downloaded", shared, OLD)}
    manga_id = _seed(db_session_factory, library, volumes)
    manager = DownloadManager(db_session_factory)
    ctx = _context(manager, downloader=_downloader({f"{FOLDER} Vol. 2.epub": NEW}))
    job_id = await manager.enqueue(manga_id, "one", "2")

    assert await _run_next(manager, ctx) == (job_id, "completed")

    assert (library / FOLDER / shared).read_bytes() == OLD
    assert (library / FOLDER / f"{FOLDER} Vol. 2.epub").read_bytes() == NEW
    assert _volumes(db_session_factory, manga_id) == {
        "1": ("downloaded", f"{FOLDER}/{shared}", "epub"),
        "2": ("downloaded", f"{FOLDER}/{FOLDER} Vol. 2.epub", "epub"),
    }
    assert _no_staging_left(library)


async def test_an_unknown_volume_redownload_is_staged_and_linked(db_session_factory, library):
    volumes = {
        "1": ("downloaded", VOL_1_EPUB, OLD),
        "Unknown": ("downloaded", f"{FOLDER} Vol. None.epub", b"old unknown"),
    }
    manga_id = _seed(db_session_factory, library, volumes)
    manager = DownloadManager(db_session_factory)
    downloader = _downloader({f"{FOLDER} Vol. None.epub": b"new unknown"})
    ctx = _context(manager, downloader=downloader)
    job_id = await manager.enqueue(manga_id, "one", "Unknown")

    assert await _run_next(manager, ctx) == (job_id, "completed")

    [run] = downloader.calls_to("run")
    assert STAGING in Path(run["settings"].library_root).parts
    assert (library / FOLDER / f"{FOLDER} Vol. None.epub").read_bytes() == b"new unknown"
    assert (library / FOLDER / VOL_1_EPUB).read_bytes() == OLD
    assert _volumes(db_session_factory, manga_id) == {
        "1": LINKED_EPUB,
        "Unknown": ("downloaded", f"{FOLDER}/{FOLDER} Vol. None.epub", "epub"),
    }
    assert _no_staging_left(library)


async def test_a_redownload_that_writes_no_file_keeps_the_existing_one(db_session_factory, library):
    manga_id = _seed(db_session_factory, library)
    manager = DownloadManager(db_session_factory)
    ctx = _context(manager, downloader=_downloader())
    job_id = await manager.enqueue(manga_id, "one", "1")

    assert await _run_next(manager, ctx) == (job_id, "completed")

    assert (library / FOLDER / VOL_1_EPUB).read_bytes() == OLD
    assert _volumes(db_session_factory, manga_id)["1"] == LINKED_EPUB
    assert _no_staging_left(library)


# --- The Downloader in staging --------------------------------------------------


async def test_the_downloader_is_pointed_at_the_staging_folder_with_the_manga_s_file_names(
    db_session_factory, library, subprocess_recorder
):
    manga_id = _seed(db_session_factory, library)
    tracker = library / FOLDER / "download.db"
    tracker.write_bytes(b"tracker")
    manager = DownloadManager(db_session_factory)
    ctx = _context(manager, downloader=DownloaderRunner(program="mangadex-downloader"))
    job_id = await manager.enqueue(manga_id, "one", "1")

    assert await _run_next(manager, ctx) == (job_id, "completed")

    [argv] = subprocess_recorder.calls
    staged_folder = library.resolve() / STAGING / f"job-{job_id}" / FOLDER
    assert argv[argv.index("--path") + 1] == str(staged_folder)
    assert argv[argv.index("--filename-volume") + 1] == f"{FOLDER} Vol. " + "{volume}{file_ext}"
    assert argv[argv.index("--start-volume") + 1] == "1"
    assert argv[argv.index("--end-volume") + 1] == "1"
    assert "--replace" in argv
    assert tracker.read_bytes() == b"tracker"
    assert (library / FOLDER / VOL_1_EPUB).read_bytes() == OLD
    assert _no_staging_left(library)


def _feed_chapter(chapter_id, volume, group, external_url=None):
    return ChapterMeta(
        id=chapter_id,
        chapter_number=chapter_id,
        volume_label=volume,
        title=None,
        language="en",
        publish_date=datetime(2024, 1, 1),
        external_url=external_url,
        group_ids=(group,),
    )


async def test_a_staged_redownload_passes_the_external_only_group_blacklist(db_session_factory, library):
    manga_id = _seed(db_session_factory, library)
    client = FakeMangaDexClient()
    meta = MangaMeta(
        id=MANGADEX_ID, title=FOLDER, titles={"en": FOLDER}, original_language="ja",
        description="", status="ongoing", year=None,
    )
    client.add_manga(
        meta,
        [
            _feed_chapter("1", "1", HOSTED_GROUP),
            _feed_chapter("2", "1", EXTERNAL_GROUP, "https://publisher.example/2"),
        ],
    )
    manager = DownloadManager(db_session_factory)
    downloader = _downloader({VOL_1_EPUB: NEW})
    ctx = _context(manager, downloader=downloader, mangadex_client=client)
    job_id = await manager.enqueue(manga_id, "one", "1")

    assert await _run_next(manager, ctx) == (job_id, "completed")

    [run] = downloader.calls_to("run")
    assert tuple(run["group_blacklist"]) == (EXTERNAL_GROUP,)
    assert STAGING in Path(run["settings"].library_root).parts


# --- Jobs that are not staged ---------------------------------------------------


async def test_a_first_download_of_a_volume_still_runs_in_the_manga_folder(db_session_factory, library):
    manga_id = _seed(db_session_factory, library)
    manager = DownloadManager(db_session_factory)
    downloader = _downloader({f"{FOLDER} Vol. 2.epub": NEW})
    ctx = _context(manager, downloader=downloader)

    job_id = await manager.enqueue(manga_id, "one", "2")
    assert _volumes(db_session_factory, manga_id)["2"][0] == "queued"
    assert await _run_next(manager, ctx) == (job_id, "completed")

    [run] = downloader.calls_to("run")
    assert run["settings"].library_root == str(library)
    assert _volumes(db_session_factory, manga_id)["2"] == ("downloaded", f"{FOLDER}/{FOLDER} Vol. 2.epub", "epub")
    assert _no_staging_left(library)


async def test_scope_all_still_marks_downloaded_volumes_queued(db_session_factory, library):
    manga_id = _seed(db_session_factory, library)
    manager = DownloadManager(db_session_factory)

    await manager.enqueue(manga_id, "all")

    assert {row[0] for row in _volumes(db_session_factory, manga_id).values()} == {"queued"}


def test_a_leftover_staging_folder_is_removed_on_startup(db_session_factory, library):
    _seed(db_session_factory, library)
    leftover = library / STAGING / "job-9" / FOLDER
    leftover.mkdir(parents=True)
    (leftover / VOL_1_EPUB).write_bytes(b"half a book")
    manager = DownloadManager(db_session_factory)

    assert manager.recover_on_startup() == 0

    assert _no_staging_left(library)
    assert (library / FOLDER / VOL_1_EPUB).read_bytes() == OLD
