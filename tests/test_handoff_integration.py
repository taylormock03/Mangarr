"""Web-to-worker hand-off through Database rows only.

The Web_App comes from ``main.create_web_app()`` and is driven with the test client;
the Background_Worker context comes from ``bootstrap.build_context()`` and is driven one
poll iteration at a time on a stepped clock. MangaDex answers through a mocked transport,
and fakes stand in for the Downloader and the Converter.
"""
import asyncio
from datetime import timedelta
from functools import partial
from pathlib import Path
from urllib.parse import unquote

import pytest
from sqlalchemy import select

from app.constants import (
    CHECK_NOW_LIBRARY,
    CHECK_NOW_MANGA,
    DOWNLOAD_CANCEL,
    DOWNLOAD_ENQUEUE,
    HEALTH,
    LIBRARY_BULK_ADD,
    MANGA_VOLUME_DEVICE_COPY,
    MANGA_VOLUME_DEVICE_COPY_FILE,
    SETTINGS,
)
from app.routers.checks import OFFLINE_NOTICE
from app.routers.downloads import DOWNLOAD_OFFLINE_NOTICE, JOBS_CHANGED_EVENT
from app.routers.settings_routes import SAVED_MESSAGE
from models.models import Manga, ScheduledTask, User, Volume, utc_now
from services import worker_requests
from services.database_utils import read_settings_snapshot, session_scope
from services.library_add import OUTCOME_ADDED, OUTCOME_NOT_FOUND
from services.scheduler import JOB_ID
from services.worker.handlers.check_now import LIBRARY_CHECK_FINISHED_MESSAGE, MANGA_CHECK_FINISHED_MESSAGE
from services.worker.heartbeat import ACTIVITY_IDLE, HEARTBEAT_INTERVAL
from tests.worker_wiring import (  # noqa: F401 (fixtures)
    HTMX,
    MANGA_ID,
    POLL_SECONDS,
    TITLE,
    SteppedClock,
    WorkerDriver,
    admin,
    catalog,
    converter,
    data_dir,
    downloader,
    heartbeat_row,
    job_row,
    job_rows,
    manga_id,
    request_rows,
    until,
    volume_rows,
    web_app,
    worker,
    worker_clock,
    worker_context,
    worker_registry,
    write_volume_files,
)

PICKUP_LIMIT = timedelta(seconds=5)
CANCEL_LIMIT = timedelta(seconds=10)
CHECK_NOW_LIMIT = timedelta(seconds=10)
RESCHEDULE_LIMIT = timedelta(seconds=10)
OFFLINE_BANNER = "Background worker offline"
MISSING_MANGA_ID = "00000000-0000-4000-8000-00000000dead"


def _enqueue(client, manga_id, scope="one", label="1"):
    data = {"scope": scope, "volume_label": label} if scope == "one" else {"scope": scope}
    return client.post(DOWNLOAD_ENQUEUE.format(manga_id=manga_id), data=data, headers=HTMX)


def _update_check_task():
    with session_scope() as session:
        return session.scalars(select(ScheduledTask)).one()


async def _run_for(worker, seconds):
    """Let ``seconds`` pass a second at a time, with a poll iteration every poll interval."""
    for second in range(1, seconds + 1):
        worker.clock.advance(1)
        if second % POLL_SECONDS == 0:
            await worker.step()
        for _ in range(50):
            await asyncio.sleep(0)


async def test_a_download_queued_on_the_web_starts_on_the_next_poll_within_five_seconds(
    admin, worker, manga_id, downloader
):
    await worker.step()

    response = _enqueue(admin, manga_id)

    assert response.status_code == 200
    assert response.headers["HX-Trigger"] == JOBS_CHANGED_EVENT
    assert f"Download queued for volume 1 of {TITLE}." in response.text
    (job,) = job_rows()
    assert (job.state, job.scope, job.volume_labels) == ("queued", "one", ["1"])
    assert volume_rows(manga_id)["1"].file_state == "queued"
    assert downloader.calls_to("run") == []

    await worker.poll_after()

    claimed = job_row(job.id)
    assert claimed.state != "queued"
    assert claimed.updated_at - job.created_at <= PICKUP_LIMIT
    await until(lambda: job_row(job.id).state == "completed")
    assert [call["volume_range"] for call in downloader.calls_to("run")] == [("1", "1")]
    volume = volume_rows(manga_id)["1"]
    assert (volume.file_state, volume.file_path) == ("downloaded", f"{TITLE}/{TITLE} Vol. 1.epub")
    assert volume_rows(manga_id)["2"].file_state == "missing"


async def test_a_download_cancelled_on_the_web_while_queued_never_starts(admin, worker, manga_id, downloader):
    await worker.step()
    _enqueue(admin, manga_id)
    (job,) = job_rows()

    response = admin.post(DOWNLOAD_CANCEL.format(job_id=job.id), headers=HTMX)

    assert response.status_code == 200
    assert "Download cancelled." in response.text
    for _ in range(3):
        await worker.poll_after()
    assert job_row(job.id).state == "cancelled"
    assert volume_rows(manga_id)["1"].file_state == "missing"
    assert downloader.calls_to("run") == []


async def test_a_download_cancelled_on_the_web_while_running_stops_within_ten_seconds(
    admin, worker, manga_id, downloader
):
    # The Downloader finishes the first volume, then keeps running until it is stopped.
    downloader.block = True
    downloader.on_run = partial(write_volume_files, limit=1)
    await worker.step()
    _enqueue(admin, manga_id, scope="all")
    (job,) = job_rows()
    await worker.poll_after()
    await until(lambda: downloader.calls_to("run") != [])
    assert job_row(job.id).state == "downloading"

    response = admin.post(DOWNLOAD_CANCEL.format(job_id=job.id), headers=HTMX)
    cancelled_at = worker.clock.now()

    assert "Cancel requested. The download stops shortly." in response.text
    assert job_row(job.id).cancel_requested is True
    await _run_for(worker, int(CANCEL_LIMIT.total_seconds()))
    stopped = job_row(job.id)
    assert stopped.state == "cancelled"
    assert stopped.updated_at - cancelled_at <= CANCEL_LIMIT
    assert downloader.terminate_count >= 1
    # The volume finished before the cancel stays linked; the other one is free to queue again.
    volumes = volume_rows(manga_id)
    assert (volumes["1"].file_state, volumes["1"].file_path) == ("downloaded", f"{TITLE}/{TITLE} Vol. 1.epub")
    assert volumes["2"].file_state == "missing"


async def test_a_bulk_add_submitted_on_the_web_is_carried_out_by_the_worker(admin, worker, catalog):
    await worker.step()

    response = admin.post(LIBRARY_BULK_ADD, data={"refs": [MANGA_ID, MISSING_MANGA_ID]}, follow_redirects=False)

    assert response.status_code == 303
    status_url = response.headers["location"]
    assert admin.get(status_url).text.count("Pending") >= 2
    requests = request_rows()
    assert [(r.kind, r.scope, r.state) for r in requests] == [
        (worker_requests.KIND_BULK_ADD, MANGA_ID, "pending"),
        (worker_requests.KIND_BULK_ADD, MISSING_MANGA_ID, "pending"),
    ]
    assert {r.payload["user_id"] for r in requests} == {admin.user.id}
    with session_scope() as session:
        assert session.scalars(select(Manga)).first() is None

    # One request per poll iteration, oldest first.
    await worker.poll_after()
    assert [r.state for r in request_rows()] == ["completed", "pending"]
    await worker.poll_after()

    assert [(r.state, r.result_message) for r in request_rows()] == [
        ("completed", OUTCOME_ADDED),
        ("failed", OUTCOME_NOT_FOUND),
    ]
    with session_scope() as session:
        (manga,) = session.scalars(select(Manga)).all()
        assert (manga.mangadex_id, manga.title, manga.user_id) == (MANGA_ID, TITLE, admin.user.id)
    # Auto-download is on by default, so the worker's add queued one job per volume.
    assert sorted(job.volume_labels for job in job_rows()) == [["1"], ["2"]]
    page = admin.get(status_url).text
    assert "Added" in page
    assert "Manga not found on MangaDex." in page


@pytest.mark.parametrize("scope", ["library", "manga"])
async def test_check_now_requested_on_the_web_runs_within_ten_seconds(admin, worker, manga_id, catalog, scope):
    await worker.step()
    catalog.chapters.append(("4", "3"))
    path = CHECK_NOW_LIBRARY if scope == "library" else CHECK_NOW_MANGA.format(manga_id=manga_id)

    response = admin.post(path, headers=HTMX)

    assert response.status_code == 200
    assert "Check queued for" in response.text
    (req,) = request_rows()
    expected_scope = None if scope == "library" else str(manga_id)
    assert (req.kind, req.scope, req.state) == (worker_requests.KIND_CHECK_NOW, expected_scope, "pending")
    assert catalog.hosted_feed_requests() == []

    await worker.poll_after()
    await until(lambda: request_rows()[0].state == "completed")

    finished = request_rows()[0]
    assert finished.updated_at - req.created_at <= CHECK_NOW_LIMIT
    expected = LIBRARY_CHECK_FINISHED_MESSAGE if scope == "library" else MANGA_CHECK_FINISHED_MESSAGE
    assert finished.result_message == expected
    assert len(catalog.hosted_feed_requests()) == 1
    assert volume_rows(manga_id)["3"].chapter_count == 1
    (job,) = job_rows()
    assert (job.volume_labels, job.state) == (["3"], "queued")
    task = _update_check_task()
    assert task.last_run_at is not None
    assert task.running_since is None


async def test_a_check_interval_saved_on_the_web_reschedules_the_update_checker(admin, worker):
    await worker.step()
    before = read_settings_snapshot()

    def trigger():
        return worker.ctx.scheduler._scheduler.get_job(JOB_ID).trigger

    assert trigger().interval == timedelta(hours=before.check_interval)
    form = {
        "default_format": before.default_format,
        "preferred_language": before.preferred_language,
        "title_preference": before.title_preference,
        "library_root": before.library_root,
        "check_interval": str(before.check_interval * 2),
        "auto_download": "on",
        "image_quality": before.image_quality,
    }

    response = admin.post(SETTINGS, data=form)
    saved_at = utc_now()

    assert response.status_code == 200
    assert SAVED_MESSAGE in response.text
    assert read_settings_snapshot().revision == before.revision + 1
    assert trigger().interval == timedelta(hours=before.check_interval)

    await worker.poll_after()

    # The first poll after the save, one poll interval later, already runs on the new interval.
    assert timedelta(seconds=POLL_SECONDS) <= RESCHEDULE_LIMIT
    assert trigger().interval == timedelta(hours=before.check_interval * 2)
    # No check has run yet, so the next one is a full new interval after the reschedule.
    next_run_at = _update_check_task().next_run_at
    assert abs(next_run_at - (saved_at + timedelta(hours=before.check_interval * 2))) < timedelta(minutes=1)
    assert admin.get("/").status_code == 200


async def test_the_heartbeat_is_written_on_the_last_poll_before_it_turns_ten_seconds_old(
    admin, worker, manga_id, downloader
):
    downloader.block = True
    started = worker.clock.now()

    await worker.step()

    first = heartbeat_row()
    assert (first.last_seen_at, first.current_activity) == (started, ACTIVITY_IDLE)
    assert admin.get(HEALTH).json()["worker"] == "online"
    _enqueue(admin, manga_id)
    writes = []
    for _ in range(3):
        await worker.poll_after()
        writes.append(heartbeat_row().last_seen_at)
    # Polls at 3 and 6 seconds keep the beat; waiting for the poll at 12 seconds would let it turn 10 seconds old.
    assert writes == [started] * 2 + [started + timedelta(seconds=3 * POLL_SECONDS)]
    assert writes[-1] - started <= HEARTBEAT_INTERVAL
    assert heartbeat_row().current_activity == f"Downloading {TITLE}"


async def test_an_offline_worker_is_reported_and_its_queued_work_runs_once_it_is_back(
    admin, worker_context, manga_id, downloader
):
    # The worker's last heartbeat lies five minutes back, as after a crash.
    worker_context.clock = SteppedClock(utc_now() - timedelta(minutes=5))
    worker = WorkerDriver(worker_context)
    await worker.start()
    try:
        page = admin.get("/").text
        assert OFFLINE_BANNER in page
        assert "Last heartbeat: never" in page
        await worker.step()
        assert OFFLINE_BANNER in admin.get("/").text
        assert admin.get(HEALTH).json()["worker"] == "offline"

        download = _enqueue(admin, manga_id)
        check = admin.post(CHECK_NOW_MANGA.format(manga_id=manga_id), headers=HTMX)

        assert download.status_code == 200
        assert DOWNLOAD_OFFLINE_NOTICE in download.text
        assert check.status_code == 200
        assert OFFLINE_NOTICE in check.text
        (job,) = job_rows()
        (req,) = request_rows()
        assert (job.state, req.state) == ("queued", "pending")

        await worker.poll_after(timedelta(minutes=5).total_seconds())

        assert OFFLINE_BANNER not in admin.get("/").text
        assert admin.get(HEALTH).json()["worker"] == "online"
        await until(lambda: job_row(job.id).state == "completed" and request_rows()[0].state == "completed")
        assert [call["volume_range"] for call in downloader.calls_to("run")] == [("1", "1")]
    finally:
        await worker.shutdown()


async def test_a_device_copy_asked_for_on_the_web_is_made_by_the_worker_and_served(
    admin, worker, manga_id, converter
):
    library_file = Path(read_settings_snapshot().library_root) / TITLE / f"{TITLE} Vol. 1.epub"
    library_file.write_bytes(b"volume file")
    with session_scope() as session:
        volume = session.get(Volume, volume_rows(manga_id)["1"].id)
        volume.file_path, volume.file_format, volume.file_state = f"{TITLE}/{library_file.name}", "epub", "downloaded"
        session.get(User, admin.user.id).preferred_format = "mobi"
        volume_id = volume.id
    await worker.step()
    ids = {"manga_id": manga_id, "volume_id": volume_id}

    response = admin.post(MANGA_VOLUME_DEVICE_COPY.format(**ids), headers=HTMX)

    assert response.status_code == 200
    assert "Your MOBI copy is waiting for the background worker." in response.text
    (req,) = request_rows()
    assert (req.kind, req.state) == (worker_requests.KIND_DEVICE_COPY, "pending")
    assert admin.get(MANGA_VOLUME_DEVICE_COPY_FILE.format(**ids)).status_code == 404

    await worker.poll_after()
    await until(lambda: request_rows()[0].state == "completed")

    saved = admin.get(MANGA_VOLUME_DEVICE_COPY_FILE.format(**ids))
    assert saved.status_code == 200
    assert saved.content == b"fake copy mobi"
    assert unquote(saved.headers["content-disposition"]).endswith(f"{TITLE} Vol. 1.mobi")
    [call] = converter.calls_to("convert_copy")
    assert call["source"] == library_file.resolve()
    assert library_file.read_bytes() == b"volume file"
    assert "Save the MOBI file" in admin.get(MANGA_VOLUME_DEVICE_COPY.format(**ids), headers=HTMX).text
