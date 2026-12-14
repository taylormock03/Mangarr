"""Download queue, Downloader runner and conversion wiring, against a temporary database."""
import asyncio
import logging
import os
import signal
import sqlite3
import sys
import time
from datetime import datetime
from pathlib import Path

import pytest
from sqlalchemy import select

from models.models import AppSettings, Chapter, DownloadJob, Manga, Volume, utc_now
from services.database_utils import session_scope
from services.download_manager import TIMEOUT_MESSAGE, DownloadManager
from services.download_progress import ProgressTracker, describe_progress
from services.downloader_launcher import FALLBACK_WARNING
from services.downloader_runner import DOWNLOAD_TIMEOUT_SECONDS, LAUNCHER_PATH, DownloaderRunner
from services.errors import (
    ConflictError,
    ConversionError,
    DownloadError,
    MangaDexUnavailableError,
    NotFoundError,
)
from services.interfaces import ChapterMeta, DownloaderResult, MangaMeta, WorkerContext
from services.library_common import volume_sort_key
from tests.fakes import (
    FakeClock,
    FakeConverterRunner,
    FakeDownloaderRunner,
    FakeFileRegistrar,
    FakeMangaDexClient,
    make_settings,
)
from tests.fixtures.downloader_lines import (
    FETCHING_CHAPTERS,
    GETTING_IMAGES,
    PAGE_1,
    PAGE_2,
    PAGE_3,
    RATE_LIMITED,
    VOLUME_1_DONE,
)

MANGADEX_ID = "0aea9f43-d4a9-4bf7-bebc-550a512f9b95"
FOLDER = "Blue Sky"


@pytest.fixture
def library(tmp_dir):
    root = tmp_dir / "library"
    root.mkdir()
    return root


def _seed(factory, library, volumes, *, default_format="epub", format_override=None,
          mangadex_id=MANGADEX_ID, cover=False):
    """Insert App_Settings and one manga; ``volumes`` maps label -> (file_state, file name or None)."""
    folder = library / FOLDER
    folder.mkdir(exist_ok=True)
    with session_scope(factory) as session:
        session.add(AppSettings(id=1, library_root=str(library), default_format=default_format))
        manga = Manga(
            mangadex_id=mangadex_id,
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
        for label, (state, file_name) in volumes.items():
            if file_name:
                (folder / file_name).write_bytes(b"book")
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


def _job_count(factory):
    with session_scope(factory) as session:
        return len(list(session.scalars(select(DownloadJob.id))))


def _set_job(factory, job_id, **values):
    with session_scope(factory) as session:
        job = session.get(DownloadJob, job_id)
        for name, value in values.items():
            setattr(job, name, value)


def _context(manager, *, downloader=None, converter=None, registrar=None, clock=None, mangadex_client=None):
    return WorkerContext(
        config=None,
        mangadex_client=mangadex_client,
        download_manager=manager,
        downloader=downloader or FakeDownloaderRunner(),
        converter=converter or FakeConverterRunner(),
        file_registrar=registrar or FakeFileRegistrar(),
        update_checker=None,
        scheduler=None,
        clock=clock,
    )


async def _run_next(manager, ctx):
    job = manager.claim_next_job(utc_now())
    assert job is not None
    return job.id, await manager.run_job(job, ctx)


class LinkingRegistrar(FakeFileRegistrar):
    """Links the given files to their volumes, as the real registrar does after a download."""

    def __init__(self, factory, library, files):
        super().__init__()
        self._factory = factory
        self._library = library
        # label -> file name inside the manga folder
        self._files = files

    def register_files(self, manga, job=None):
        super().register_files(manga, job)
        with session_scope(self._factory) as session:
            for label, name in self._files.items():
                volume = session.scalar(
                    select(Volume).where(Volume.manga_id == manga.id, Volume.volume_label == label)
                )
                volume.file_path = f"{FOLDER}/{name}"
                volume.file_format = Path(name).suffix.lstrip(".")
                volume.file_state = "downloaded"
        return [(self._library / FOLDER / name).resolve() for name in self._files.values()]


class StateProbeConverter(FakeConverterRunner):
    """Records the job state seen at each conversion, to show the job moved to converting."""

    def __init__(self, factory):
        super().__init__()
        self._factory = factory
        self.states_seen = []

    async def convert(self, epub_path, target_format):
        with session_scope(self._factory) as session:
            self.states_seen.extend(session.scalars(select(DownloadJob.state)))
        return await super().convert(epub_path, target_format)


def _write_epubs(library, names):
    def on_run(manga, settings, volume_range):
        for name in names:
            (library / FOLDER / name).write_bytes(b"epub")
    return on_run


MIXED_VOLUMES = {
    "1": ("missing", None),
    "2": ("downloaded", f"{FOLDER} Vol. 2.epub"),
    "3": ("file-not-found", None),
    "Unknown": ("missing", None),
}


# --- Enqueue scopes ------------------------------------------------------------


async def test_enqueue_one_queues_only_that_volume(db_session_factory, library):
    manga_id = _seed(db_session_factory, library, MIXED_VOLUMES)
    manager = DownloadManager(db_session_factory)

    job_id = await manager.enqueue(manga_id, "one", "Unknown")

    job = _job(db_session_factory, job_id)
    assert (job.scope, job.state, job.volume_labels) == ("one", "queued", ["Unknown"])
    states = {label: row[0] for label, row in _volumes(db_session_factory, manga_id).items()}
    assert states == {"1": "missing", "2": "downloaded", "3": "file-not-found", "Unknown": "queued"}


async def test_enqueue_missing_queues_every_volume_without_a_downloaded_file(db_session_factory, library):
    manga_id = _seed(db_session_factory, library, MIXED_VOLUMES)
    manager = DownloadManager(db_session_factory)

    job_id = await manager.enqueue(manga_id, "missing")

    job = _job(db_session_factory, job_id)
    assert (job.scope, job.state, job.volume_labels) == ("missing", "queued", ["1", "3", "Unknown"])
    volumes = _volumes(db_session_factory, manga_id)
    assert volumes["2"] == ("downloaded", f"{FOLDER}/{FOLDER} Vol. 2.epub", "epub")
    assert {volumes[label][0] for label in ("1", "3", "Unknown")} == {"queued"}


async def test_enqueue_all_queues_every_volume_in_volume_order(db_session_factory, library):
    manga_id = _seed(db_session_factory, library, MIXED_VOLUMES)
    manager = DownloadManager(db_session_factory)

    job_id = await manager.enqueue(manga_id, "all")

    job = _job(db_session_factory, job_id)
    assert (job.scope, job.state, job.volume_labels) == ("all", "queued", ["1", "2", "3", "Unknown"])
    assert {row[0] for row in _volumes(db_session_factory, manga_id).values()} == {"queued"}


async def test_enqueue_convert_takes_linked_files_in_another_format(db_session_factory, library):
    volumes = {
        "1": ("downloaded", f"{FOLDER} Vol. 1.epub"),
        "2": ("downloaded", f"{FOLDER} Vol. 2.mobi"),
        "3": ("missing", None),
    }
    manga_id = _seed(db_session_factory, library, volumes, default_format="mobi")
    manager = DownloadManager(db_session_factory)

    job_id = await manager.enqueue(manga_id, "convert")

    job = _job(db_session_factory, job_id)
    assert (job.scope, job.state, job.volume_labels) == ("convert", "queued", ["1"])
    # The files stay linked while they are converted, so their state does not change.
    states = {label: row[0] for label, row in _volumes(db_session_factory, manga_id).items()}
    assert states == {"1": "downloaded", "2": "downloaded", "3": "missing"}


async def test_enqueue_convert_leaves_out_a_file_that_holds_several_volumes(db_session_factory, library):
    volumes = {
        "1": ("downloaded", f"{FOLDER} Vol. 1-2.epub"),
        "2": ("downloaded", f"{FOLDER} Vol. 1-2.epub"),
        "3": ("downloaded", f"{FOLDER} Vol. 3.epub"),
    }
    manga_id = _seed(db_session_factory, library, volumes, default_format="mobi")
    manager = DownloadManager(db_session_factory)

    job_id = await manager.enqueue(manga_id, "convert")

    assert _job(db_session_factory, job_id).volume_labels == ["3"]


async def test_enqueue_convert_of_only_shared_files_queues_nothing(db_session_factory, library):
    volumes = {
        "1": ("downloaded", f"{FOLDER} Complete.epub"),
        "2": ("downloaded", f"{FOLDER} Complete.epub"),
    }
    manga_id = _seed(db_session_factory, library, volumes, default_format="mobi")
    manager = DownloadManager(db_session_factory)

    assert await manager.enqueue(manga_id, "convert") is None
    assert _job_count(db_session_factory) == 0


async def test_enqueue_rejects_bad_requests(db_session_factory, library):
    manga_id = _seed(db_session_factory, library, MIXED_VOLUMES)
    manager = DownloadManager(db_session_factory)

    with pytest.raises(ValueError):
        await manager.enqueue(manga_id, "everything")
    with pytest.raises(ValueError):
        await manager.enqueue(manga_id, "one")
    with pytest.raises(NotFoundError):
        await manager.enqueue(manga_id, "one", "99")
    with pytest.raises(NotFoundError):
        await manager.enqueue(manga_id + 1, "all")
    assert _job_count(db_session_factory) == 0


# --- Duplicate skipping --------------------------------------------------------


@pytest.mark.parametrize("state", ["queued", "downloading", "converting"])
async def test_enqueue_skips_a_volume_already_in_an_active_job(db_session_factory, library, state):
    manga_id = _seed(db_session_factory, library, MIXED_VOLUMES)
    manager = DownloadManager(db_session_factory)
    first = await manager.enqueue(manga_id, "one", "1")
    _set_job(db_session_factory, first, state=state)

    assert await manager.enqueue(manga_id, "one", "1") is None

    assert _job_count(db_session_factory) == 1
    assert _job(db_session_factory, first).state == state


async def test_enqueue_leaves_out_volumes_owned_by_another_active_job(db_session_factory, library):
    manga_id = _seed(db_session_factory, library, MIXED_VOLUMES)
    manager = DownloadManager(db_session_factory)
    first = await manager.enqueue(manga_id, "one", "3")

    second = await manager.enqueue(manga_id, "all")

    assert _job(db_session_factory, first).volume_labels == ["3"]
    assert _job(db_session_factory, second).volume_labels == ["1", "2", "Unknown"]
    assert await manager.enqueue(manga_id, "missing") is None
    assert _job_count(db_session_factory) == 2


@pytest.mark.parametrize("state", ["completed", "failed", "cancelled"])
async def test_finished_jobs_do_not_block_a_new_request(db_session_factory, library, state):
    manga_id = _seed(db_session_factory, library, MIXED_VOLUMES)
    manager = DownloadManager(db_session_factory)
    first = await manager.enqueue(manga_id, "one", "1")
    _set_job(db_session_factory, first, state=state)

    second = await manager.enqueue(manga_id, "one", "1")

    assert second is not None and second != first
    assert _job(db_session_factory, second).volume_labels == ["1"]


# --- Retry ---------------------------------------------------------------------


async def test_retry_returns_a_failed_job_to_the_back_of_the_queue(db_session_factory, library):
    manga_id = _seed(db_session_factory, library, MIXED_VOLUMES)
    manager = DownloadManager(db_session_factory)
    failing = FakeDownloaderRunner(result=DownloaderResult(returncode=1, error_output="HTTP 503"))
    ctx = _context(manager, downloader=failing, clock=FakeClock())
    first = await manager.enqueue(manga_id, "one", "1")
    assert await _run_next(manager, ctx) == (first, "failed")
    assert _job(db_session_factory, first).error_message == "HTTP 503"
    assert _volumes(db_session_factory, manga_id)["1"][0] == "missing"
    second = await manager.enqueue(manga_id, "one", "3")
    old = datetime(2000, 1, 1)
    _set_job(db_session_factory, first, created_at=old, cancel_requested=True)

    await manager.retry(first)

    job = _job(db_session_factory, first)
    assert (job.state, job.error_message, job.cancel_requested) == ("queued", None, False)
    assert job.created_at > old
    assert _volumes(db_session_factory, manga_id)["1"][0] == "queued"
    # The job queued after the failure runs first.
    assert manager.claim_next_job(utc_now()).id == second
    assert manager.claim_next_job(utc_now()).id == first


@pytest.mark.parametrize("state", ["queued", "downloading", "completed", "cancelled"])
async def test_retry_refuses_a_job_that_has_not_failed(db_session_factory, library, state):
    manga_id = _seed(db_session_factory, library, MIXED_VOLUMES)
    manager = DownloadManager(db_session_factory)
    job_id = await manager.enqueue(manga_id, "one", "1")
    _set_job(db_session_factory, job_id, state=state)

    with pytest.raises(ConflictError):
        await manager.retry(job_id)

    assert _job(db_session_factory, job_id).state == state


async def test_retry_of_an_unknown_job_raises_not_found(db_session_factory, library):
    _seed(db_session_factory, library, MIXED_VOLUMES)

    with pytest.raises(NotFoundError):
        await DownloadManager(db_session_factory).retry(404)


async def test_retry_drops_volumes_another_active_job_now_owns(db_session_factory, library):
    manga_id = _seed(db_session_factory, library, MIXED_VOLUMES)
    manager = DownloadManager(db_session_factory)
    failed = await manager.enqueue(manga_id, "missing")
    _set_job(db_session_factory, failed, state="failed")
    await manager.enqueue(manga_id, "one", "3")

    await manager.retry(failed)

    job = _job(db_session_factory, failed)
    assert (job.state, job.volume_labels) == ("queued", ["1", "Unknown"])


async def test_retry_keeps_the_job_failed_when_every_volume_is_owned_elsewhere(db_session_factory, library):
    manga_id = _seed(db_session_factory, library, MIXED_VOLUMES)
    manager = DownloadManager(db_session_factory)
    failed = await manager.enqueue(manga_id, "one", "1")
    _set_job(db_session_factory, failed, state="failed", error_message="HTTP 503")
    await manager.enqueue(manga_id, "one", "1")

    with pytest.raises(ConflictError):
        await manager.retry(failed)

    job = _job(db_session_factory, failed)
    assert (job.state, job.error_message, job.volume_labels) == ("failed", "HTTP 503", ["1"])


# --- Timeout -------------------------------------------------------------------


def test_the_download_timeout_is_120_minutes():
    assert DOWNLOAD_TIMEOUT_SECONDS == 120 * 60


async def test_runner_stops_the_downloader_when_it_times_out(subprocess_recorder, library):
    subprocess_recorder.queue(hang=True, stderr=b"\x1b[32mchapter 3 of 9\x1b[0m\r\n")
    runner = DownloaderRunner(program="mangadex-downloader", timeout=0.05, terminate_grace=0.05)
    manga = Manga(mangadex_id=MANGADEX_ID, title=FOLDER, titles={"en": FOLDER}, folder_name=FOLDER)

    result = await runner.run(manga, make_settings(library_root=str(library)))

    assert result.timed_out and not result.terminated
    first, *rest = result.error_output.split("\n")
    assert first.startswith("The Downloader timed out after")
    assert rest == ["chapter 3 of 9"]
    assert subprocess_recorder.processes[0].signals == [signal.SIGTERM]


async def test_a_timed_out_download_fails_the_job_with_the_timeout_message(
    db_session_factory, library, subprocess_recorder
):
    manga_id = _seed(db_session_factory, library, MIXED_VOLUMES)
    subprocess_recorder.queue(hang=True)
    manager = DownloadManager(db_session_factory, cancel_poll_seconds=0.01)
    runner = DownloaderRunner(program="mangadex-downloader", timeout=0.05, terminate_grace=0.05)
    registrar = FakeFileRegistrar()
    converter = FakeConverterRunner()
    ctx = _context(manager, downloader=runner, converter=converter, registrar=registrar)
    job_id = await manager.enqueue(manga_id, "one", "1")

    assert await _run_next(manager, ctx) == (job_id, "failed")

    assert _job(db_session_factory, job_id).error_message == TIMEOUT_MESSAGE
    assert subprocess_recorder.processes[0].signals == [signal.SIGTERM]
    assert _volumes(db_session_factory, manga_id)["1"][0] == "missing"
    # Files finished before the timeout are still linked; nothing is converted.
    assert len(registrar.calls_to("register_files")) == 1
    assert converter.calls == []


# --- Invalid stored MangaDex_ID ------------------------------------------------


@pytest.mark.parametrize(
    "bad_id",
    ["not-a-uuid", "../../etc/passwd", f"{MANGADEX_ID}; rm -rf /", f"{MANGADEX_ID}\n", "", None],
)
async def test_runner_rejects_an_invalid_mangadex_id_before_starting_a_process(
    subprocess_recorder, library, bad_id
):
    runner = DownloaderRunner(program="mangadex-downloader")
    manga = Manga(mangadex_id=bad_id, title=FOLDER, titles={"en": FOLDER}, folder_name=FOLDER)

    with pytest.raises(DownloadError):
        await runner.run(manga, make_settings(library_root=str(library)))

    assert subprocess_recorder.processes == []


async def test_a_job_with_an_invalid_stored_id_fails_without_starting_the_downloader(
    db_session_factory, library, subprocess_recorder
):
    manga_id = _seed(db_session_factory, library, MIXED_VOLUMES, mangadex_id="not-a-uuid")
    manager = DownloadManager(db_session_factory)
    registrar = FakeFileRegistrar()
    ctx = _context(
        manager,
        downloader=DownloaderRunner(program="mangadex-downloader"),
        registrar=registrar,
        clock=FakeClock(),
    )
    job_id = await manager.enqueue(manga_id, "all")

    assert await _run_next(manager, ctx) == (job_id, "failed")

    assert "not a valid UUID" in _job(db_session_factory, job_id).error_message
    assert subprocess_recorder.processes == []
    assert registrar.calls == []
    assert "queued" not in {row[0] for row in _volumes(db_session_factory, manga_id).values()}


async def test_a_downloader_error_from_the_runner_fails_the_job(db_session_factory, library):
    manga_id = _seed(db_session_factory, library, MIXED_VOLUMES)
    manager = DownloadManager(db_session_factory)
    downloader = FakeDownloaderRunner()
    downloader.fail("run", DownloadError("The Downloader could not be started: no such file"))
    ctx = _context(manager, downloader=downloader, clock=FakeClock())
    job_id = await manager.enqueue(manga_id, "one", "1")

    assert await _run_next(manager, ctx) == (job_id, "failed")

    assert _job(db_session_factory, job_id).error_message == (
        "The Downloader could not be started: no such file"
    )


# --- Conversion wiring ---------------------------------------------------------


def test_a_converted_target_format_downloads_epub(library):
    runner = DownloaderRunner(program="mangadex-downloader")
    manga = Manga(
        mangadex_id=MANGADEX_ID, title=FOLDER, titles={"en": FOLDER}, folder_name=FOLDER, format_override="azw3"
    )

    argv = runner.build_downloader_argv(manga, make_settings(library_root=str(library)))

    assert argv[argv.index("--save-as") + 1] == "epub-volume"


async def test_downloaded_epubs_are_converted_linked_and_given_the_cover(db_session_factory, library):
    volumes = {"1": ("missing", None), "2": ("missing", None)}
    manga_id = _seed(db_session_factory, library, volumes, default_format="mobi", cover=True)
    names = {"1": f"{FOLDER} Vol. 1.epub", "2": f"{FOLDER} Vol. 2.epub"}
    manager = DownloadManager(db_session_factory)
    downloader = FakeDownloaderRunner(on_run=_write_epubs(library, names.values()))
    converter = StateProbeConverter(db_session_factory)
    registrar = LinkingRegistrar(db_session_factory, library, names)
    ctx = _context(manager, downloader=downloader, converter=converter, registrar=registrar, clock=FakeClock())
    job_id = await manager.enqueue(manga_id, "missing")

    assert await _run_next(manager, ctx) == (job_id, "completed")

    folder = (library / FOLDER).resolve()
    assert [call["volume_range"] for call in downloader.calls_to("run")] == [None]
    assert converter.calls_to("convert") == [
        {"epub_path": folder / names["1"], "target_format": "mobi"},
        {"epub_path": folder / names["2"], "target_format": "mobi"},
    ]
    assert converter.states_seen == ["converting", "converting"]
    assert converter.calls_to("embed_cover") == [
        {"file_path": folder / f"{FOLDER} Vol. 1.mobi", "cover_path": folder / "cover.jpg"},
        {"file_path": folder / f"{FOLDER} Vol. 2.mobi", "cover_path": folder / "cover.jpg"},
    ]
    assert _volumes(db_session_factory, manga_id) == {
        "1": ("downloaded", f"{FOLDER}/{FOLDER} Vol. 1.mobi", "mobi"),
        "2": ("downloaded", f"{FOLDER}/{FOLDER} Vol. 2.mobi", "mobi"),
    }


async def test_a_native_target_format_is_not_converted(db_session_factory, library):
    manga_id = _seed(db_session_factory, library, {"1": ("missing", None)}, cover=True)
    names = {"1": f"{FOLDER} Vol. 1.epub"}
    manager = DownloadManager(db_session_factory)
    converter = FakeConverterRunner()
    ctx = _context(
        manager,
        downloader=FakeDownloaderRunner(on_run=_write_epubs(library, names.values())),
        converter=converter,
        registrar=LinkingRegistrar(db_session_factory, library, names),
        clock=FakeClock(),
    )
    job_id = await manager.enqueue(manga_id, "one", "1")

    assert await _run_next(manager, ctx) == (job_id, "completed")

    folder = (library / FOLDER).resolve()
    assert converter.calls_to("convert") == []
    assert converter.calls_to("embed_cover") == [
        {"file_path": folder / names["1"], "cover_path": folder / "cover.jpg"}
    ]
    assert _volumes(db_session_factory, manga_id)["1"] == ("downloaded", f"{FOLDER}/{names['1']}", "epub")


async def test_a_failed_conversion_keeps_the_epub_linked_and_fails_the_job(db_session_factory, library):
    manga_id = _seed(db_session_factory, library, {"1": ("missing", None)}, format_override="azw3")
    names = {"1": f"{FOLDER} Vol. 1.epub"}
    manager = DownloadManager(db_session_factory)
    converter = FakeConverterRunner()
    converter.fail("convert", ConversionError("ebook-convert exited with status 1"))
    ctx = _context(
        manager,
        downloader=FakeDownloaderRunner(on_run=_write_epubs(library, names.values())),
        converter=converter,
        registrar=LinkingRegistrar(db_session_factory, library, names),
        clock=FakeClock(),
    )
    job_id = await manager.enqueue(manga_id, "one", "1")

    assert await _run_next(manager, ctx) == (job_id, "failed")

    assert _job(db_session_factory, job_id).error_message == "ebook-convert exited with status 1"
    assert _volumes(db_session_factory, manga_id)["1"] == ("downloaded", f"{FOLDER}/{names['1']}", "epub")
    assert (library / FOLDER / names["1"]).is_file()


async def test_a_convert_job_converts_linked_files_without_downloading(db_session_factory, library):
    volumes = {
        "1": ("downloaded", f"{FOLDER} Vol. 1.epub"),
        "2": ("downloaded", f"{FOLDER} Vol. 2.azw3"),
        "3": ("missing", None),
    }
    manga_id = _seed(db_session_factory, library, volumes, format_override="azw3")
    manager = DownloadManager(db_session_factory)
    downloader = FakeDownloaderRunner()
    converter = FakeConverterRunner()
    registrar = FakeFileRegistrar()
    ctx = _context(manager, downloader=downloader, converter=converter, registrar=registrar, clock=FakeClock())
    job_id = await manager.enqueue(manga_id, "convert")

    assert await _run_next(manager, ctx) == (job_id, "completed")

    folder = (library / FOLDER).resolve()
    assert downloader.calls == [] and registrar.calls == []
    assert converter.calls_to("convert") == [
        {"epub_path": folder / f"{FOLDER} Vol. 1.epub", "target_format": "azw3"}
    ]
    assert _volumes(db_session_factory, manga_id) == {
        "1": ("downloaded", f"{FOLDER}/{FOLDER} Vol. 1.azw3", "azw3"),
        "2": ("downloaded", f"{FOLDER}/{FOLDER} Vol. 2.azw3", "azw3"),
        "3": ("missing", None, None),
    }


# --- Unknown_Volume-only downloads ---------------------------------------------


def _volumes_the_downloader_fetches(argv, folder, labels):
    """Mirror mangadex-downloader's volume filter and its keep-existing-file rule for ``argv``."""

    def option(name):
        # The Downloader treats 0 like an unset bound.
        return float(argv[argv.index(name) + 1]) if name in argv else None

    start, end = option("--start-volume"), option("--end-volume")
    ext = "." + argv[argv.index("--save-as") + 1].split("-")[0]
    fetched = []
    for label in labels:
        try:
            number = float(label)
        except ValueError:
            number = None
        # Only numbered volumes above 0 are filtered; the rest always pass.
        if number is not None and number > 0:
            if (start and number < start) or (end and number > end):
                continue
        if "--replace" not in argv and (folder / f"{folder.name} Vol. {label}{ext}").exists():
            continue
        fetched.append(label)
    return fetched


@pytest.mark.parametrize("target", ["epub", "cbz", "mobi", "azw3"])
async def test_an_unknown_volume_only_job_fetches_only_the_unknown_volume(
    db_session_factory, library, subprocess_recorder, target
):
    # A converted target keeps only the converted file, as the Converter deletes the source EPUB.
    volumes = {
        "1": ("downloaded", f"{FOLDER} Vol. 1.{target}"),
        "2": ("downloaded", f"{FOLDER} Vol. 2.{target}"),
        "Unknown": ("missing", None),
    }
    manga_id = _seed(db_session_factory, library, volumes, default_format=target)
    manager = DownloadManager(db_session_factory)
    ctx = _context(manager, downloader=DownloaderRunner(program="mangadex-downloader"), clock=FakeClock())

    job_id = await manager.enqueue(manga_id, "one", "Unknown")
    assert await _run_next(manager, ctx) == (job_id, "completed")

    [argv] = subprocess_recorder.calls
    assert "--replace" not in argv
    assert _volumes_the_downloader_fetches(argv, library / FOLDER, ["1", "2", "None"]) == ["None"]


@pytest.mark.parametrize("target", ["epub", "cbz", "mobi", "azw3"])
async def test_a_volume_0_only_job_fetches_only_volume_0_and_keeps_the_numbered_volumes(
    db_session_factory, library, subprocess_recorder, target
):
    volumes = {
        "0": ("missing", None),
        "1": ("downloaded", f"{FOLDER} Vol. 1.{target}"),
        "2": ("downloaded", f"{FOLDER} Vol. 2.{target}"),
    }
    manga_id = _seed(db_session_factory, library, volumes, default_format=target)
    manager = DownloadManager(db_session_factory)
    ctx = _context(manager, downloader=DownloaderRunner(program="mangadex-downloader"), clock=FakeClock())

    job_id = await manager.enqueue(manga_id, "one", "0")
    assert await _run_next(manager, ctx) == (job_id, "completed")

    [argv] = subprocess_recorder.calls
    # The Downloader reads a bound of 0 as unset, so passing it would fetch every volume.
    assert "0" not in argv
    assert "--replace" not in argv
    assert _volumes_the_downloader_fetches(argv, library / FOLDER, ["0", "1", "2"]) == ["0"]


# --- External chapters ---------------------------------------------------------

HOSTED_GROUP = "11111111-aaaa-4aaa-8aaa-000000000001"
EXTERNAL_GROUP = "22222222-bbbb-4bbb-8bbb-000000000002"
MIXED_GROUP = "33333333-cccc-4ccc-8ccc-000000000003"


def _manga():
    return Manga(mangadex_id=MANGADEX_ID, title=FOLDER, titles={"en": FOLDER}, folder_name=FOLDER)


def _feed_chapter(chapter_id, volume, groups, external_url=None):
    return ChapterMeta(
        id=chapter_id,
        chapter_number=chapter_id,
        volume_label=volume,
        title=None,
        language="en",
        publish_date=datetime(2024, 1, 1),
        external_url=external_url,
        group_ids=tuple(groups),
    )


def _client_with_mixed_groups():
    client = FakeMangaDexClient()
    meta = MangaMeta(
        id=MANGADEX_ID, title=FOLDER, titles={"en": FOLDER}, original_language="ja",
        description="", status="ongoing", year=None,
    )
    client.add_manga(
        meta,
        [
            _feed_chapter("1", "1", [HOSTED_GROUP]),
            _feed_chapter("2", "1", [EXTERNAL_GROUP], "https://publisher.example/2"),
            _feed_chapter("3", "3", [MIXED_GROUP]),
            _feed_chapter("4", "3", [MIXED_GROUP], "https://publisher.example/4"),
        ],
    )
    return client


async def test_the_downloader_runs_through_the_launcher(subprocess_recorder, library):
    runner = DownloaderRunner()

    await runner.run(_manga(), make_settings(library_root=str(library)))

    [argv] = subprocess_recorder.calls
    assert argv[:3] == [sys.executable, str(LAUNCHER_PATH), f"https://mangadex.org/title/{MANGADEX_ID}"]


async def test_a_blacklist_is_passed_only_in_the_downloader_environment(subprocess_recorder, library):
    runner = DownloaderRunner()

    await runner.run(
        _manga(),
        make_settings(library_root=str(library)),
        group_blacklist=[EXTERNAL_GROUP, "not-a-uuid", EXTERNAL_GROUP, MIXED_GROUP],
    )

    [process] = subprocess_recorder.processes
    assert process.kwargs["env"]["MANGADEXDL_GROUP_BLACKLIST"] == f"{EXTERNAL_GROUP},{MIXED_GROUP}"
    assert process.kwargs["env"]["PATH"] == os.environ["PATH"]
    assert "MANGADEXDL_GROUP_BLACKLIST" not in os.environ


@pytest.mark.parametrize("blacklist", [(), ("not-a-uuid",)])
async def test_no_environment_is_set_without_a_blacklist(subprocess_recorder, library, blacklist):
    runner = DownloaderRunner()

    await runner.run(_manga(), make_settings(library_root=str(library)), group_blacklist=blacklist)

    [process] = subprocess_recorder.processes
    assert "env" not in process.kwargs


async def test_the_launcher_warning_is_logged(subprocess_recorder, library, caplog):
    subprocess_recorder.queue(stderr=(FALLBACK_WARNING + "\n").encode() * 2)
    runner = DownloaderRunner()

    with caplog.at_level(logging.WARNING, logger="services.downloader_runner"):
        result = await runner.run(_manga(), make_settings(library_root=str(library)))

    assert result.returncode == 0
    warnings = [r.getMessage() for r in caplog.records if "external chapters are not filtered out" in r.getMessage()]
    assert warnings == [f"mangadex-downloader {MANGADEX_ID}: external chapters are not filtered out"]


async def test_groups_with_only_external_chapters_are_blacklisted_for_that_run_only(db_session_factory, library):
    manga_id = _seed(db_session_factory, library, MIXED_VOLUMES)
    manager = DownloadManager(db_session_factory)
    downloader = FakeDownloaderRunner()
    client = _client_with_mixed_groups()
    ctx = _context(manager, downloader=downloader, clock=FakeClock(), mangadex_client=client)
    job_id = await manager.enqueue(manga_id, "missing")

    assert await _run_next(manager, ctx) == (job_id, "completed")

    runs = downloader.calls_to("run")
    assert len(runs) > 1
    assert {tuple(run["group_blacklist"]) for run in runs} == {(EXTERNAL_GROUP,)}
    assert client.calls_to("get_chapters") == [{"manga_id": MANGADEX_ID, "language": "en"}]
    assert client.calls_to("get_external_chapters") == [{"manga_id": MANGADEX_ID, "language": "en"}]


async def test_a_failed_external_lookup_still_runs_the_download(db_session_factory, library):
    manga_id = _seed(db_session_factory, library, MIXED_VOLUMES)
    manager = DownloadManager(db_session_factory)
    downloader = FakeDownloaderRunner()
    client = _client_with_mixed_groups()
    client.fail("get_external_chapters", MangaDexUnavailableError("MangaDex is down"))
    ctx = _context(manager, downloader=downloader, clock=FakeClock(), mangadex_client=client)
    job_id = await manager.enqueue(manga_id, "one", "1")

    assert await _run_next(manager, ctx) == (job_id, "completed")

    [run] = downloader.calls_to("run")
    assert tuple(run["group_blacklist"]) == ()


async def test_a_cancel_during_the_external_lookup_cancels_the_job(db_session_factory, library):
    manga_id = _seed(db_session_factory, library, MIXED_VOLUMES)
    manager = DownloadManager(db_session_factory, cancel_poll_seconds=0.01)
    downloader = FakeDownloaderRunner()

    class SlowClient(FakeMangaDexClient):
        async def get_external_chapters(self, manga_id, language):
            _set_job(db_session_factory, job_id, cancel_requested=True)
            # MangaDex never answers; only the cancel can end the wait.
            await asyncio.Event().wait()

    client = SlowClient()
    client.add_manga(_client_with_mixed_groups().manga[MANGADEX_ID])
    ctx = _context(manager, downloader=downloader, clock=FakeClock(), mangadex_client=client)
    job_id = await manager.enqueue(manga_id, "one", "1")

    assert await asyncio.wait_for(_run_next(manager, ctx), 5) == (job_id, "cancelled")

    assert downloader.calls_to("run") == []


# --- Downloader output for progress --------------------------------------------


async def test_the_runner_hands_each_downloader_line_to_the_callback(subprocess_recorder, library):
    subprocess_recorder.queue(
        stderr=(
            b"\x1b[32m[INFO] Fetching all chapters...\x1b[0m\r\n"
            b"[INFO] Downloading [Group A] Chapter. 1 page 1\r"
            b"\r\n"
            b"[INFO] Downloading [Group A] Chapter. 1 page 2"
        )
    )
    runner = DownloaderRunner(program="mangadex-downloader")
    seen = []

    result = await runner.run(_manga(), make_settings(library_root=str(library)), on_line=seen.append)

    assert result.returncode == 0
    assert seen == [
        "[INFO] Fetching all chapters...",
        "[INFO] Downloading [Group A] Chapter. 1 page 1",
        "[INFO] Downloading [Group A] Chapter. 1 page 2",
    ]


async def test_a_failing_line_callback_does_not_fail_the_download(subprocess_recorder, library, caplog):
    subprocess_recorder.queue(stderr=b"one\ntwo\nthree\n")
    runner = DownloaderRunner(program="mangadex-downloader")
    calls = []

    def broken(line):
        calls.append(line)
        raise RuntimeError("progress went wrong")

    with caplog.at_level(logging.ERROR, logger="services.downloader_runner"):
        result = await runner.run(_manga(), make_settings(library_root=str(library)), on_line=broken)

    assert result.returncode == 0
    assert calls == ["one"]
    assert [r.getMessage() for r in caplog.records] == ["Could not process a line of Downloader output"]


async def test_the_error_tail_is_kept_with_a_line_callback(subprocess_recorder, library):
    subprocess_recorder.queue(returncode=1, stderr=b"[INFO] Downloading x page 1\n[ERROR] Chapter not found\n")
    runner = DownloaderRunner(program="mangadex-downloader")
    seen = []

    result = await runner.run(_manga(), make_settings(library_root=str(library)), on_line=seen.append)

    assert result.returncode == 1
    assert result.error_output == "[INFO] Downloading x page 1\n[ERROR] Chapter not found"
    assert seen == ["[INFO] Downloading x page 1", "[ERROR] Chapter not found"]


# --- Download progress ---------------------------------------------------------

PROGRESS_VOLUMES = {"1": ("missing", None), "2": ("missing", None)}


def _seed_chapters(factory, manga_id, *chapters):
    """Store chapters as ``(volume_label, chapter_number, pages)``."""
    with session_scope(factory) as session:
        for label, number, pages in chapters:
            session.add(
                Chapter(
                    manga_id=manga_id,
                    mangadex_chapter_id=f"chapter-{label}-{number}",
                    volume_label=label,
                    chapter_number=number,
                    pages=pages,
                    language="en",
                )
            )


def _seed_progress_manga(factory, library, **fields):
    manga_id = _seed(factory, library, PROGRESS_VOLUMES, **fields)
    _seed_chapters(factory, manga_id, ("1", "1", 10), ("2", "2", 6))
    return manga_id


def _spy_on_progress_writes(manager):
    writes = []
    write = manager._write_progress

    def spy(job_id, progress):
        writes.append(progress)
        write(job_id, progress)

    manager._write_progress = spy
    return writes


class TickingClock(FakeClock):
    """Moves 5 seconds on every reading, so no progress write is held back."""

    def now(self):
        self.advance(5)
        return super().now()


def _downloading(done, total, paused=False):
    return {"phase": "downloading", "done": done, "total": total, "paused": paused}


async def test_a_download_records_page_progress(db_session_factory, library):
    manga_id = _seed_progress_manga(db_session_factory, library)
    manager = DownloadManager(db_session_factory)
    writes = _spy_on_progress_writes(manager)
    downloader = FakeDownloaderRunner(lines=[FETCHING_CHAPTERS, GETTING_IMAGES, PAGE_1, PAGE_2, PAGE_3, VOLUME_1_DONE])
    ctx = _context(manager, downloader=downloader, clock=TickingClock())
    job_id = await manager.enqueue(manga_id, "one", "1")

    assert await _run_next(manager, ctx) == (job_id, "completed")

    assert [call["has_on_line"] for call in downloader.calls_to("run")] == [True]
    assert writes == [
        _downloading(0, None),
        _downloading(1, 10),
        _downloading(2, 10),
        _downloading(3, 10),
        _downloading(10, 10),
        _downloading(10, 10),
    ]
    assert _job(db_session_factory, job_id).progress == _downloading(10, 10)


async def test_progress_writes_are_throttled(db_session_factory, library):
    manga_id = _seed_progress_manga(db_session_factory, library)
    manager = DownloadManager(db_session_factory)
    writes = _spy_on_progress_writes(manager)
    downloader = FakeDownloaderRunner(lines=[PAGE_1, RATE_LIMITED, PAGE_2, PAGE_3])
    ctx = _context(manager, downloader=downloader, clock=FakeClock())
    job_id = await manager.enqueue(manga_id, "one", "1")

    assert await _run_next(manager, ctx) == (job_id, "completed")

    # Page 1 and page 3 come too soon after a write; the pause and its end are written at once.
    assert writes == [
        _downloading(0, None),
        _downloading(1, 10, paused=True),
        _downloading(2, 10),
        _downloading(10, 10),
    ]


async def test_a_failed_job_keeps_its_last_progress(db_session_factory, library):
    manga_id = _seed_progress_manga(db_session_factory, library)
    manager = DownloadManager(db_session_factory)
    downloader = FakeDownloaderRunner(
        result=DownloaderResult(returncode=1, error_output="[ERROR] Chapter not found"),
        lines=[PAGE_1, PAGE_2, PAGE_3],
    )
    ctx = _context(manager, downloader=downloader, clock=FakeClock())
    job_id = await manager.enqueue(manga_id, "one", "1")

    assert await _run_next(manager, ctx) == (job_id, "failed")

    job = _job(db_session_factory, job_id)
    assert job.progress == _downloading(3, 10)
    assert describe_progress(job.state, job.progress).label == "Stopped at 30% (3 of 10 pages)"


async def test_a_cancelled_job_keeps_its_last_progress(db_session_factory, library):
    manga_id = _seed_progress_manga(db_session_factory, library)
    manager = DownloadManager(db_session_factory, cancel_poll_seconds=0.01)

    def cancel_during_the_run(manga, settings, volume_range):
        _set_job(db_session_factory, job_id, cancel_requested=True)

    downloader = FakeDownloaderRunner(block=True, on_run=cancel_during_the_run, lines=[PAGE_1, PAGE_2])
    ctx = _context(manager, downloader=downloader, clock=FakeClock())
    job_id = await manager.enqueue(manga_id, "one", "1")

    assert await asyncio.wait_for(_run_next(manager, ctx), 5) == (job_id, "cancelled")

    job = _job(db_session_factory, job_id)
    assert job.progress == _downloading(2, 10)
    assert describe_progress(job.state, job.progress).label == "Stopped at 20% (2 of 10 pages)"


async def test_claim_retry_requeue_and_recovery_clear_progress(db_session_factory, library):
    manga_id = _seed_progress_manga(db_session_factory, library)
    manager = DownloadManager(db_session_factory)
    ctx = _context(manager, clock=FakeClock())
    job_id = await manager.enqueue(manga_id, "one", "1")
    stale = _downloading(4, 10)

    _set_job(db_session_factory, job_id, progress=stale)
    manager.claim_next_job(utc_now())
    assert _job(db_session_factory, job_id).progress is None

    _set_job(db_session_factory, job_id, progress=stale)
    manager._requeue(job_id, ctx)
    assert (_job(db_session_factory, job_id).state, _job(db_session_factory, job_id).progress) == ("queued", None)

    manager.claim_next_job(utc_now())
    _set_job(db_session_factory, job_id, progress=stale)
    assert manager.recover_on_startup() == 1
    assert (_job(db_session_factory, job_id).state, _job(db_session_factory, job_id).progress) == ("queued", None)

    _set_job(db_session_factory, job_id, state="failed", progress=stale)
    await manager.retry(job_id)
    assert (_job(db_session_factory, job_id).state, _job(db_session_factory, job_id).progress) == ("queued", None)


class ProgressProbeConverter(FakeConverterRunner):
    """Records the stored job progress at each conversion."""

    def __init__(self, factory):
        super().__init__()
        self._factory = factory
        self.progress_seen = []

    async def convert(self, epub_path, target_format):
        with session_scope(self._factory) as session:
            self.progress_seen.extend(session.scalars(select(DownloadJob.progress)))
        return await super().convert(epub_path, target_format)


@pytest.mark.parametrize("scope", ["missing", "convert"])
async def test_conversion_progress_counts_volumes(db_session_factory, library, scope):
    names = {"1": f"{FOLDER} Vol. 1.epub", "2": f"{FOLDER} Vol. 2.epub"}
    if scope == "convert":
        volumes = {label: ("downloaded", name) for label, name in names.items()}
        manga_id = _seed(db_session_factory, library, volumes, default_format="mobi")
    else:
        manga_id = _seed_progress_manga(db_session_factory, library, default_format="mobi")
    manager = DownloadManager(db_session_factory)
    converter = ProgressProbeConverter(db_session_factory)
    ctx = _context(
        manager,
        downloader=FakeDownloaderRunner(on_run=_write_epubs(library, names.values())),
        converter=converter,
        registrar=LinkingRegistrar(db_session_factory, library, names),
        clock=FakeClock(),
    )
    job_id = await manager.enqueue(manga_id, scope)

    assert await _run_next(manager, ctx) == (job_id, "completed")

    assert converter.progress_seen == [
        {"phase": "converting", "done": 0, "total": 2, "current": 1},
        {"phase": "converting", "done": 1, "total": 2, "current": 2},
    ]


async def test_progress_is_indeterminate_when_no_line_matches(db_session_factory, library):
    manga_id = _seed_progress_manga(db_session_factory, library)
    manager = DownloadManager(db_session_factory)
    downloader = FakeDownloaderRunner(lines=[FETCHING_CHAPTERS, GETTING_IMAGES, "[INFO] Downloading 3 images"])
    ctx = _context(manager, downloader=downloader, clock=TickingClock())
    job_id = await manager.enqueue(manga_id, "one", "1")

    assert await _run_next(manager, ctx) == (job_id, "completed")

    progress = _job(db_session_factory, job_id).progress
    assert progress == _downloading(0, None)
    assert describe_progress("downloading", progress).percent is None


async def test_a_busy_database_skips_the_progress_write_without_waiting(db_session_factory, library, db_path):
    manga_id = _seed_progress_manga(db_session_factory, library)
    manager = DownloadManager(db_session_factory)
    job_id = await manager.enqueue(manga_id, "one", "1")
    manager.claim_next_job(utc_now())
    blocker = sqlite3.connect(db_path, isolation_level=None)
    try:
        blocker.execute("BEGIN IMMEDIATE")
        started = time.monotonic()
        manager._write_progress(job_id, _downloading(3, 10))
        elapsed = time.monotonic() - started
    finally:
        blocker.execute("ROLLBACK")
        blocker.close()

    assert elapsed < 1
    assert _job(db_session_factory, job_id).progress is None
    # The connection is back to waiting for locks, and later writes go through.
    manager._write_progress(job_id, _downloading(4, 10))
    assert _job(db_session_factory, job_id).progress == _downloading(4, 10)


async def test_a_progress_failure_does_not_fail_the_job(db_session_factory, library, monkeypatch, caplog):
    manga_id = _seed_progress_manga(db_session_factory, library)

    def broken(self, line):
        raise RuntimeError("progress went wrong")

    monkeypatch.setattr(ProgressTracker, "feed", broken)
    manager = DownloadManager(db_session_factory)
    downloader = FakeDownloaderRunner(lines=[PAGE_1, PAGE_2])
    ctx = _context(manager, downloader=downloader, clock=FakeClock())
    job_id = await manager.enqueue(manga_id, "one", "1")

    with caplog.at_level(logging.ERROR, logger="services.download_manager"):
        assert await _run_next(manager, ctx) == (job_id, "completed")

    assert [r.getMessage() for r in caplog.records] == [f"Could not track the progress of download job {job_id}"]
