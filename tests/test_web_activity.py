"""Activity page and download actions: polling, cancel, retry, an offline worker and the worker status."""
from __future__ import annotations

import math
import re
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from html.parser import HTMLParser
from typing import Optional

import pytest
from sqlalchemy import select

from app import constants
from app.routers import activity, downloads
from app.routers.downloads import (
    CANCEL_FINISHED_MESSAGE,
    CANCEL_OFFLINE_NOTICE,
    DOWNLOAD_OFFLINE_NOTICE,
    JOB_NOT_FOUND_MESSAGE,
    RETRY_NOT_FAILED_MESSAGE,
    RETRY_VOLUMES_BUSY_MESSAGE,
)
from models.models import DownloadJob, Manga, Volume, WorkerHeartbeat, utc_now
from services import worker_requests
from services.download_manager import DownloadManager
from services.interfaces import AppServices
from tests.fakes import FakeCoverCache, FakeMangaDexClient
from tests.fixtures.web import STANDARD

HTMX = {"HX-Request": "true"}
TITLE = "Blue Sky"
POLLING_TRIGGER = f"every {activity.JOBS_REFRESH_SECONDS}s, {activity.JOBS_CHANGED_EVENT} from:body"
EVENT_ONLY_TRIGGER = f"{activity.JOBS_CHANGED_EVENT} from:body"
OOB_NOTIFICATION = 'hx-swap-oob="beforeend:#notifications"'
# Must match the level styles in partials/notification.html.
LEVEL_STYLES = {
    "success": "border-emerald-700 bg-emerald-950 text-emerald-100",
    "warning": "border-amber-700 bg-amber-950 text-amber-100",
    "error": "border-red-700 bg-red-950 text-red-100",
    "info": "border-slate-700 bg-slate-900 text-slate-100",
}


# --- Page parsing ---------------------------------------------------------------


@dataclass
class JobRow:
    text: str = ""
    forms: list[dict[str, str]] = field(default_factory=list)


@dataclass
class ActivityPage:
    jobs_wrapper: Optional[dict[str, str]] = None
    status_section: Optional[dict[str, str]] = None
    status: dict[str, str] = field(default_factory=dict)
    queue: list[int] = field(default_factory=list)
    recent: list[int] = field(default_factory=list)
    rows: dict[int, JobRow] = field(default_factory=dict)


class _ActivityParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.page = ActivityPage()
        self._list: Optional[list[int]] = None
        self._in_status = False
        self._term: Optional[str] = None
        self._cell: Optional[list[str]] = None
        self._row: Optional[JobRow] = None
        self._row_text: list[str] = []
        self._form: Optional[dict[str, str]] = None

    def handle_starttag(self, tag: str, attrs: list[tuple[str, Optional[str]]]) -> None:
        attributes = {name: value or "" for name, value in attrs}
        element_id = attributes.get("id", "")
        if element_id == "activity-jobs":
            self.page.jobs_wrapper = attributes
        elif element_id == "activity-worker-status":
            self.page.status_section = attributes
            self._in_status = True
        elif tag == "section":
            heading = attributes.get("aria-labelledby")
            self._list = {"active-jobs-heading": self.page.queue, "finished-jobs-heading": self.page.recent}.get(heading)
        elif tag == "li" and element_id.startswith("download-job-"):
            job_id = int(element_id.removeprefix("download-job-"))
            self._row = self.page.rows.setdefault(job_id, JobRow())
            self._row_text = []
            if self._list is not None:
                self._list.append(job_id)
        elif tag == "form" and self._row is not None:
            self._form = {"action": attributes.get("action", ""), "method": attributes.get("method", "")}
            self._form.update({k: v for k, v in attributes.items() if k.startswith("hx-")})
            self._row.forms.append(self._form)
        elif tag == "input" and self._form is not None and attributes.get("type") == "hidden":
            self._form[f"field:{attributes.get('name')}"] = attributes.get("value", "")
        elif tag == "button" and self._form is not None:
            self._form["button"] = ""
        elif self._in_status and tag in ("dt", "dd"):
            self._cell = []

    def handle_endtag(self, tag: str) -> None:
        if tag == "section" and self._in_status:
            self._in_status = False
        elif tag == "section":
            self._list = None
        elif tag == "li" and self._row is not None:
            self._row.text = " ".join("".join(self._row_text).split())
            self._row = None
        elif tag == "form":
            self._form = None
        elif self._in_status and tag in ("dt", "dd") and self._cell is not None:
            text = " ".join("".join(self._cell).split())
            if tag == "dt":
                self._term = text
            elif self._term is not None:
                self.page.status[self._term] = text
            self._cell = None

    def handle_data(self, data: str) -> None:
        if self._cell is not None:
            self._cell.append(data)
        if self._row is not None:
            self._row_text.append(data)
        if self._form is not None and "button" in self._form:
            self._form["button"] += data.strip()


def parse(html: str) -> ActivityPage:
    parser = _ActivityParser()
    parser.feed(html)
    parser.close()
    return parser.page


def notice_level(html: str) -> str:
    match = re.search(r'class="notification-enter[^"]*"', html)
    assert match, "the response carries no notification"
    levels = [level for level, style in LEVEL_STYLES.items() if style in match.group(0)]
    assert len(levels) == 1
    return levels[0]


# --- Fixtures and data helpers -----------------------------------------------------


@pytest.fixture
def web_services():
    # The real manager, so cancel and retry hit the database the page reads.
    return AppServices(
        mangadex_client=FakeMangaDexClient(),
        cover_cache=FakeCoverCache(),
        download_queue=DownloadManager(),
        worker_requests=worker_requests,
    )


@pytest.fixture
def client(web_client):
    # Downloads are not an Administrator-only feature.
    return web_client(STANDARD)


def _whole_seconds(value: datetime) -> datetime:
    # The page shows heartbeats to the second.
    return value.replace(microsecond=0)


def set_heartbeat(session_factory, last_seen_at: Optional[datetime], activity_text: Optional[str] = "idle") -> None:
    with session_factory() as session:
        session.query(WorkerHeartbeat).delete()
        if last_seen_at is not None:
            session.add(WorkerHeartbeat(id=1, last_seen_at=last_seen_at, worker_pid=4321, current_activity=activity_text))
        session.commit()


@pytest.fixture
def worker_online(db_session_factory):
    set_heartbeat(db_session_factory, _whole_seconds(utc_now()))


@pytest.fixture(params=["no-heartbeat", "stale-heartbeat"])
def worker_offline(request, db_session_factory):
    if request.param == "stale-heartbeat":
        set_heartbeat(db_session_factory, _whole_seconds(utc_now() - timedelta(minutes=5)), "Downloading X")
    else:
        set_heartbeat(db_session_factory, None)


def add_manga(session_factory, title: str = TITLE, labels=("1", "2", "3")) -> int:
    with session_factory() as session:
        manga = Manga(mangadex_id=str(uuid.uuid4()), title=title)
        session.add(manga)
        session.flush()
        for label in labels:
            sort_key = math.inf if label == "Unknown" else float(label)
            session.add(Volume(manga_id=manga.id, volume_label=label, sort_key=sort_key, file_state="missing"))
        session.commit()
        return manga.id


def add_job(
    session_factory,
    manga_id: int,
    state: str,
    labels=("1",),
    *,
    cancel_requested: bool = False,
    error_message: Optional[str] = None,
    created_at: Optional[datetime] = None,
    progress: Optional[dict] = None,
) -> int:
    created_at = created_at or datetime(2024, 1, 1, 12, 0)
    with session_factory() as session:
        job = DownloadJob(
            manga_id=manga_id,
            scope="one" if len(labels) == 1 else "all",
            volume_labels=list(labels),
            state=state,
            cancel_requested=cancel_requested,
            error_message=error_message,
            progress=progress,
            created_at=created_at,
            updated_at=created_at,
        )
        session.add(job)
        if state in ("queued", "downloading", "converting"):
            session.query(Volume).filter(Volume.manga_id == manga_id, Volume.volume_label.in_(labels)).update(
                {"file_state": "queued"}, synchronize_session=False
            )
        session.commit()
        return job.id


def load_job(session_factory, job_id: int) -> DownloadJob:
    with session_factory() as session:
        job = session.get(DownloadJob, job_id)
        session.expunge(job)
        return job


def volume_states(session_factory, manga_id: int) -> dict[str, str]:
    with session_factory() as session:
        rows = session.execute(select(Volume.volume_label, Volume.file_state).where(Volume.manga_id == manga_id))
        return dict(rows.all())


def all_jobs(session_factory) -> list[DownloadJob]:
    with session_factory() as session:
        jobs = session.scalars(select(DownloadJob).order_by(DownloadJob.id)).all()
        session.expunge_all()
        return jobs


def cancel(client, job_id: int, **kwargs):
    return client.post(constants.DOWNLOAD_CANCEL.format(job_id=job_id), headers=HTMX, **kwargs)


def retry(client, job_id: int, **kwargs):
    return client.post(constants.DOWNLOAD_RETRY.format(job_id=job_id), headers=HTMX, **kwargs)


def enqueue(client, manga_id: int, scope: str, volume_label: Optional[str] = None):
    data = {"scope": scope}
    if volume_label is not None:
        data["volume_label"] = volume_label
    return client.post(constants.DOWNLOAD_ENQUEUE.format(manga_id=manga_id), headers=HTMX, data=data)


def activity_page(client) -> ActivityPage:
    response = client.get(constants.ACTIVITY)
    assert response.status_code == 200
    return parse(response.text)


def jobs_partial(client) -> tuple[str, ActivityPage]:
    response = client.get(activity.ACTIVITY_JOBS, headers=HTMX)
    assert response.status_code == 200
    return response.text, parse(response.text)


# --- Polling --------------------------------------------------------------------------


@pytest.mark.parametrize("state", ["queued", "downloading", "converting"])
def test_the_job_list_polls_while_a_job_is_active(client, db_session_factory, state):
    manga_id = add_manga(db_session_factory)
    add_job(db_session_factory, manga_id, "completed", ["2"])
    add_job(db_session_factory, manga_id, state, ["1"])

    wrapper = activity_page(client).jobs_wrapper

    assert wrapper is not None
    assert wrapper["hx-get"] == activity.ACTIVITY_JOBS
    assert wrapper["hx-trigger"] == POLLING_TRIGGER
    # Each refresh replaces the wrapper, so the refreshed list decides whether polling continues.
    assert wrapper["hx-swap"] == "outerHTML"


@pytest.mark.parametrize("states", [[], ["completed"], ["failed"], ["cancelled"], ["completed", "failed", "cancelled"]])
def test_the_job_list_only_waits_for_changes_while_no_job_is_active(client, db_session_factory, states):
    manga_id = add_manga(db_session_factory)
    for index, state in enumerate(states):
        add_job(db_session_factory, manga_id, state, [str(index + 1)])

    wrapper = activity_page(client).jobs_wrapper

    assert wrapper["hx-get"] == activity.ACTIVITY_JOBS
    assert wrapper["hx-trigger"] == EVENT_ONLY_TRIGGER
    assert "every" not in wrapper["hx-trigger"]


def test_the_jobs_partial_is_a_fragment_with_the_same_polling_rule(client, db_session_factory):
    manga_id = add_manga(db_session_factory)
    job_id = add_job(db_session_factory, manga_id, "downloading")

    html, page = jobs_partial(client)

    assert "<html" not in html
    assert page.jobs_wrapper["hx-get"] == activity.ACTIVITY_JOBS
    assert page.jobs_wrapper["hx-trigger"] == POLLING_TRIGGER
    assert page.jobs_wrapper["hx-swap"] == "outerHTML"
    assert page.queue == [job_id]


@pytest.mark.usefixtures("worker_online")
def test_polling_stops_once_the_last_active_job_is_cancelled(client, db_session_factory):
    manga_id = add_manga(db_session_factory)
    assert enqueue(client, manga_id, "one", "1").status_code == 200
    [job] = all_jobs(db_session_factory)
    assert jobs_partial(client)[1].jobs_wrapper["hx-trigger"] == POLLING_TRIGGER

    response = cancel(client, job.id)

    # The action's event is the one the job list listens for, so the list refreshes at once.
    assert response.headers["HX-Trigger"] == downloads.JOBS_CHANGED_EVENT
    page = jobs_partial(client)[1]
    assert page.jobs_wrapper["hx-trigger"] == f"{response.headers['HX-Trigger']} from:body"
    assert page.queue == []
    assert page.recent == [job.id]


@pytest.mark.usefixtures("worker_online")
def test_polling_starts_again_after_a_retry(client, db_session_factory):
    manga_id = add_manga(db_session_factory)
    job_id = add_job(db_session_factory, manga_id, "failed", error_message="Downloader exited with status 1.")
    assert jobs_partial(client)[1].jobs_wrapper["hx-trigger"] == EVENT_ONLY_TRIGGER

    response = retry(client, job_id)

    assert response.headers["HX-Trigger"] == activity.JOBS_CHANGED_EVENT
    page = jobs_partial(client)[1]
    assert page.jobs_wrapper["hx-trigger"] == POLLING_TRIGGER
    assert page.queue == [job_id]


# --- Cancel and retry buttons on the page -----------------------------------------------


def test_each_job_shows_only_the_actions_its_state_allows(client, db_session_factory):
    manga_id = add_manga(db_session_factory, labels=("1", "2", "3", "4", "5", "6"))
    jobs = {
        state: add_job(db_session_factory, manga_id, state, [str(index + 1)])
        for index, state in enumerate(["queued", "downloading", "converting", "completed", "failed", "cancelled"])
    }

    page = activity_page(client)

    def actions(state):
        return {form["button"]: form["action"] for form in page.rows[jobs[state]].forms}

    for state in ("queued", "downloading", "converting"):
        assert actions(state) == {"Cancel": constants.DOWNLOAD_CANCEL.format(job_id=jobs[state])}
    assert actions("failed") == {"Retry": constants.DOWNLOAD_RETRY.format(job_id=jobs["failed"])}
    assert actions("completed") == {}
    assert actions("cancelled") == {}
    assert page.queue == [jobs["queued"], jobs["downloading"], jobs["converting"]]
    assert set(page.recent) == {jobs["completed"], jobs["failed"], jobs["cancelled"]}


def test_the_action_forms_post_with_htmx_without_swapping_and_carry_the_csrf_token(client, db_session_factory):
    manga_id = add_manga(db_session_factory)
    add_job(db_session_factory, manga_id, "queued", ["1"])
    add_job(db_session_factory, manga_id, "failed", ["2"])

    forms = [form for row in activity_page(client).rows.values() for form in row.forms]

    assert len(forms) == 2
    for form in forms:
        assert form["method"] == "post"
        assert form["hx-post"] == form["action"]
        # The actions answer with an out-of-band notification only.
        assert form["hx-swap"] == "none"
        assert form[f"field:{constants.CSRF_FORM_FIELD}"] == client.csrf_token


@pytest.mark.usefixtures("worker_online")
def test_the_cancel_form_works_with_only_its_own_csrf_field(client, db_session_factory):
    manga_id = add_manga(db_session_factory)
    job_id = add_job(db_session_factory, manga_id, "queued")
    [form] = activity_page(client).rows[job_id].forms
    del client.headers[constants.CSRF_HEADER_NAME]

    response = client.post(
        form["action"], headers=HTMX, data={constants.CSRF_FORM_FIELD: form[f"field:{constants.CSRF_FORM_FIELD}"]}
    )

    assert response.status_code == 200
    assert load_job(db_session_factory, job_id).state == "cancelled"


def test_a_running_job_with_a_cancel_request_shows_as_stopping_without_a_cancel_button(client, db_session_factory):
    manga_id = add_manga(db_session_factory)
    job_id = add_job(db_session_factory, manga_id, "downloading", cancel_requested=True)

    page = activity_page(client)

    assert "Downloading (stopping)" in page.rows[job_id].text
    assert page.rows[job_id].forms == []
    # The job still runs until the worker stops it, so the list keeps polling.
    assert page.jobs_wrapper["hx-trigger"] == POLLING_TRIGGER


def test_a_failed_job_shows_its_error_output_escaped(client, db_session_factory):
    manga_id = add_manga(db_session_factory, title="Blue <Sky>")
    job_id = add_job(db_session_factory, manga_id, "failed", error_message="line one\n<script>alert(1)</script>")

    response = client.get(constants.ACTIVITY)

    assert "<script>alert(1)</script>" not in response.text
    assert "line one\n&lt;script&gt;alert(1)&lt;/script&gt;</pre>" in response.text
    assert "Blue &lt;Sky&gt;" in response.text
    assert parse(response.text).rows[job_id].forms[0]["button"] == "Retry"


# --- Cancel endpoint ----------------------------------------------------------------------


@pytest.mark.usefixtures("worker_online")
def test_cancelling_a_queued_job_cancels_it_and_releases_its_volumes(client, db_session_factory):
    manga_id = add_manga(db_session_factory)
    assert enqueue(client, manga_id, "missing").status_code == 200
    [job] = all_jobs(db_session_factory)
    assert volume_states(db_session_factory, manga_id) == {"1": "queued", "2": "queued", "3": "queued"}

    response = cancel(client, job.id)

    assert response.status_code == 200
    assert response.headers["HX-Trigger"] == downloads.JOBS_CHANGED_EVENT
    assert OOB_NOTIFICATION in response.text
    assert "Download cancelled." in response.text
    assert notice_level(response.text) == "success"
    assert load_job(db_session_factory, job.id).state == "cancelled"
    assert volume_states(db_session_factory, manga_id) == {"1": "missing", "2": "missing", "3": "missing"}


@pytest.mark.usefixtures("worker_online")
@pytest.mark.parametrize("state", ["downloading", "converting"])
def test_cancelling_a_running_job_asks_the_worker_to_stop_it(client, db_session_factory, state):
    manga_id = add_manga(db_session_factory)
    job_id = add_job(db_session_factory, manga_id, state)

    response = cancel(client, job_id)

    assert response.status_code == 200
    assert response.headers["HX-Trigger"] == downloads.JOBS_CHANGED_EVENT
    assert "Cancel requested. The download stops shortly." in response.text
    assert notice_level(response.text) == "success"
    job = load_job(db_session_factory, job_id)
    # The worker owns a claimed job, so the web side only flags it.
    assert job.state == state
    assert job.cancel_requested is True


@pytest.mark.usefixtures("worker_online")
def test_cancelling_an_already_cancelled_job_reports_it_cancelled(client, db_session_factory):
    manga_id = add_manga(db_session_factory)
    job_id = add_job(db_session_factory, manga_id, "cancelled")

    response = cancel(client, job_id)

    assert response.status_code == 200
    assert "Download cancelled." in response.text
    assert load_job(db_session_factory, job_id).state == "cancelled"


@pytest.mark.parametrize("state", ["completed", "failed"])
def test_cancelling_a_finished_job_is_refused(client, db_session_factory, state):
    manga_id = add_manga(db_session_factory)
    job_id = add_job(db_session_factory, manga_id, state)
    before = load_job(db_session_factory, job_id)

    response = cancel(client, job_id)

    assert response.status_code == 409
    assert CANCEL_FINISHED_MESSAGE in response.text
    assert notice_level(response.text) == "error"
    assert "HX-Trigger" not in response.headers
    after = load_job(db_session_factory, job_id)
    assert (after.state, after.cancel_requested, after.updated_at) == (state, False, before.updated_at)


def test_cancelling_an_unknown_job_is_not_found(client, db_session_factory):
    response = cancel(client, 999)

    assert response.status_code == 404
    assert JOB_NOT_FOUND_MESSAGE in response.text
    assert notice_level(response.text) == "error"


def test_a_full_page_cancel_redirects_to_the_activity_page(client, db_session_factory):
    manga_id = add_manga(db_session_factory)
    job_id = add_job(db_session_factory, manga_id, "queued")

    response = client.post(constants.DOWNLOAD_CANCEL.format(job_id=job_id), follow_redirects=False)

    assert response.status_code == 303
    assert response.headers["location"] == constants.ACTIVITY
    assert load_job(db_session_factory, job_id).state == "cancelled"


def test_a_cancel_without_a_csrf_token_is_rejected(client, db_session_factory):
    manga_id = add_manga(db_session_factory)
    job_id = add_job(db_session_factory, manga_id, "queued")
    del client.headers[constants.CSRF_HEADER_NAME]

    response = cancel(client, job_id)

    assert response.status_code == 403
    assert notice_level(response.text) == "error"
    assert load_job(db_session_factory, job_id).state == "queued"


# --- Retry endpoint ---------------------------------------------------------------------


@pytest.mark.usefixtures("worker_online")
def test_retrying_a_failed_job_queues_it_at_the_back_of_the_queue(client, db_session_factory):
    manga_id = add_manga(db_session_factory)
    failed_id = add_job(
        db_session_factory, manga_id, "failed", ["1", "2"], error_message="boom", created_at=datetime(2024, 1, 1)
    )
    waiting_id = add_job(db_session_factory, manga_id, "queued", ["3"], created_at=datetime(2024, 1, 2))
    started = utc_now()

    response = retry(client, failed_id)

    assert response.status_code == 200
    assert response.headers["HX-Trigger"] == downloads.JOBS_CHANGED_EVENT
    assert OOB_NOTIFICATION in response.text
    assert "Download queued again." in response.text
    assert DOWNLOAD_OFFLINE_NOTICE not in response.text
    assert notice_level(response.text) == "success"
    job = load_job(db_session_factory, failed_id)
    assert (job.state, job.error_message, job.cancel_requested) == ("queued", None, False)
    assert job.created_at >= started.replace(microsecond=0)
    assert volume_states(db_session_factory, manga_id) == {"1": "queued", "2": "queued", "3": "queued"}
    assert activity_page(client).queue == [waiting_id, failed_id]


@pytest.mark.parametrize("state", ["queued", "downloading", "completed", "cancelled"])
def test_retrying_a_job_that_did_not_fail_is_refused(client, db_session_factory, state):
    manga_id = add_manga(db_session_factory)
    job_id = add_job(db_session_factory, manga_id, state)

    response = retry(client, job_id)

    assert response.status_code == 409
    assert RETRY_NOT_FAILED_MESSAGE in response.text
    assert notice_level(response.text) == "error"
    assert "HX-Trigger" not in response.headers
    assert load_job(db_session_factory, job_id).state == state


def test_retrying_a_job_whose_volumes_are_all_queued_elsewhere_is_refused(client, db_session_factory):
    manga_id = add_manga(db_session_factory)
    failed_id = add_job(db_session_factory, manga_id, "failed", ["1"], error_message="boom")
    add_job(db_session_factory, manga_id, "queued", ["1"])

    response = retry(client, failed_id)

    assert response.status_code == 409
    assert RETRY_VOLUMES_BUSY_MESSAGE in response.text
    job = load_job(db_session_factory, failed_id)
    assert (job.state, job.error_message) == ("failed", "boom")


def test_retrying_an_unknown_job_is_not_found(client, db_session_factory):
    response = retry(client, 999)

    assert response.status_code == 404
    assert JOB_NOT_FOUND_MESSAGE in response.text


def test_a_full_page_retry_redirects_to_the_activity_page(client, db_session_factory):
    manga_id = add_manga(db_session_factory)
    job_id = add_job(db_session_factory, manga_id, "failed")

    response = client.post(constants.DOWNLOAD_RETRY.format(job_id=job_id), follow_redirects=False)

    assert response.status_code == 303
    assert response.headers["location"] == constants.ACTIVITY
    assert load_job(db_session_factory, job_id).state == "queued"


# --- An offline worker --------------------------------------------------------------------


@pytest.mark.usefixtures("worker_offline")
def test_a_download_is_queued_while_the_worker_is_offline(client, db_session_factory):
    manga_id = add_manga(db_session_factory)

    response = enqueue(client, manga_id, "missing")

    assert response.status_code == 200
    assert response.headers["HX-Trigger"] == downloads.JOBS_CHANGED_EVENT
    assert f"Download queued for the missing volumes of {TITLE}. {DOWNLOAD_OFFLINE_NOTICE}" in response.text
    assert notice_level(response.text) == "info"
    [job] = all_jobs(db_session_factory)
    assert (job.manga_id, job.scope, job.volume_labels, job.state) == (manga_id, "missing", ["1", "2", "3"], "queued")
    assert activity_page(client).queue == [job.id]


@pytest.mark.usefixtures("worker_online")
def test_a_download_queued_while_the_worker_is_online_has_no_offline_note(client, db_session_factory):
    manga_id = add_manga(db_session_factory)

    response = enqueue(client, manga_id, "missing")

    assert f"Download queued for the missing volumes of {TITLE}." in response.text
    assert DOWNLOAD_OFFLINE_NOTICE not in response.text
    assert notice_level(response.text) == "success"


@pytest.mark.usefixtures("worker_offline")
def test_a_queued_job_is_cancelled_at_once_while_the_worker_is_offline(client, db_session_factory):
    manga_id = add_manga(db_session_factory)
    job_id = add_job(db_session_factory, manga_id, "queued")

    response = cancel(client, job_id)

    assert response.status_code == 200
    assert "Download cancelled." in response.text
    assert CANCEL_OFFLINE_NOTICE not in response.text
    assert load_job(db_session_factory, job_id).state == "cancelled"
    assert volume_states(db_session_factory, manga_id)["1"] == "missing"


@pytest.mark.usefixtures("worker_offline")
def test_a_running_job_cancel_is_recorded_while_the_worker_is_offline(client, db_session_factory):
    manga_id = add_manga(db_session_factory)
    job_id = add_job(db_session_factory, manga_id, "downloading")

    response = cancel(client, job_id)

    assert response.status_code == 200
    assert response.headers["HX-Trigger"] == downloads.JOBS_CHANGED_EVENT
    assert f"Cancel requested. {CANCEL_OFFLINE_NOTICE}" in response.text
    assert notice_level(response.text) == "info"
    job = load_job(db_session_factory, job_id)
    assert (job.state, job.cancel_requested) == ("downloading", True)


@pytest.mark.usefixtures("worker_offline")
def test_a_retry_is_accepted_while_the_worker_is_offline(client, db_session_factory):
    manga_id = add_manga(db_session_factory)
    job_id = add_job(db_session_factory, manga_id, "failed", error_message="boom")

    response = retry(client, job_id)

    assert response.status_code == 200
    assert response.headers["HX-Trigger"] == downloads.JOBS_CHANGED_EVENT
    assert f"Download queued again. {DOWNLOAD_OFFLINE_NOTICE}" in response.text
    assert notice_level(response.text) == "info"
    assert load_job(db_session_factory, job_id).state == "queued"


# --- Worker status ------------------------------------------------------------------------


def test_an_online_worker_shows_its_heartbeat_and_activity(client, db_session_factory):
    seen = _whole_seconds(utc_now() - timedelta(seconds=5))
    set_heartbeat(db_session_factory, seen, "Downloading Blue Sky")

    status = activity_page(client).status

    assert status == {
        "Status": "Online",
        "Last heartbeat": f"{seen:%Y-%m-%d %H:%M:%S} UTC",
        "Current activity": "Downloading Blue Sky",
    }


@pytest.mark.parametrize("stored", ["idle", "", None])
def test_an_online_worker_with_nothing_to_do_shows_idle(client, db_session_factory, stored):
    set_heartbeat(db_session_factory, _whole_seconds(utc_now()), stored)

    status = activity_page(client).status

    assert status["Status"] == "Online"
    assert status["Current activity"] == "Idle"


def test_a_stale_heartbeat_shows_the_worker_offline_with_its_last_heartbeat(client, db_session_factory):
    seen = _whole_seconds(utc_now() - timedelta(minutes=5))
    set_heartbeat(db_session_factory, seen, "Downloading Blue Sky")

    status = activity_page(client).status

    # A stale activity would claim work an offline worker is not doing.
    assert status == {
        "Status": "Offline",
        "Last heartbeat": f"{seen:%Y-%m-%d %H:%M:%S} UTC",
        "Current activity": "None while offline",
    }


def test_a_worker_that_never_reported_shows_offline_and_never(client, db_session_factory):
    status = activity_page(client).status

    assert status == {"Status": "Offline", "Last heartbeat": "Never", "Current activity": "None while offline"}


def test_the_activity_text_is_escaped(client, db_session_factory):
    set_heartbeat(db_session_factory, _whole_seconds(utc_now()), "Downloading <b>Blue</b>")

    response = client.get(constants.ACTIVITY)

    assert "<b>Blue</b>" not in response.text
    assert parse(response.text).status["Current activity"] == "Downloading <b>Blue</b>"


def test_each_poll_refreshes_the_worker_status_out_of_band(client, db_session_factory):
    page = activity_page(client)
    # On the full page the status is part of the layout, not a swap target.
    assert "hx-swap-oob" not in page.status_section
    _, before = jobs_partial(client)
    assert before.status_section["hx-swap-oob"] == "true"
    assert before.status["Status"] == "Offline"

    set_heartbeat(db_session_factory, _whole_seconds(utc_now()), "Converting Blue Sky")
    _, after = jobs_partial(client)

    assert after.status_section["hx-swap-oob"] == "true"
    assert after.status["Status"] == "Online"
    assert after.status["Current activity"] == "Converting Blue Sky"


# --- Download progress -------------------------------------------------------------


class _ProgressParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.bars: list[dict[str, Optional[str]]] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, Optional[str]]]) -> None:
        if tag == "progress":
            self.bars.append(dict(attrs))


def progress_bars(html: str) -> list[dict[str, Optional[str]]]:
    parser = _ProgressParser()
    parser.feed(html)
    parser.close()
    return parser.bars


def _downloading(done, total, paused=False):
    return {"phase": "downloading", "done": done, "total": total, "paused": paused}


def test_a_running_job_shows_its_page_progress(client, db_session_factory):
    manga_id = add_manga(db_session_factory)
    job_id = add_job(db_session_factory, manga_id, "downloading", progress=_downloading(312, 840))

    html, page = jobs_partial(client)

    [bar] = progress_bars(html)
    assert bar["value"] == "37"
    assert bar["max"] == "100"
    assert bar["aria-label"] == f"Progress of {TITLE}"
    assert "data-stopped" not in bar
    assert "312 of 840 pages" in page.rows[job_id].text


def test_a_job_without_a_known_total_shows_an_indeterminate_bar(client, db_session_factory):
    manga_id = add_manga(db_session_factory)
    job_id = add_job(db_session_factory, manga_id, "downloading", progress=_downloading(12, None))

    html, page = jobs_partial(client)

    [bar] = progress_bars(html)
    assert "value" not in bar
    assert "12 pages" in page.rows[job_id].text


def test_a_failed_job_shows_where_it_stopped(client, db_session_factory):
    manga_id = add_manga(db_session_factory)
    job_id = add_job(
        db_session_factory, manga_id, "failed", progress=_downloading(521, 840), error_message="[ERROR] boom"
    )

    html, page = jobs_partial(client)

    [bar] = progress_bars(html)
    assert bar["value"] == "62"
    assert "data-stopped" in bar
    assert "Stopped at 62% (521 of 840 pages)" in page.rows[job_id].text


@pytest.mark.parametrize("state", ["queued", "completed"])
def test_queued_and_completed_jobs_show_no_bar(client, db_session_factory, state):
    manga_id = add_manga(db_session_factory)
    add_job(db_session_factory, manga_id, state, progress=_downloading(840, 840))

    html, _ = jobs_partial(client)

    assert progress_bars(html) == []


def test_a_rate_limited_job_says_it_is_paused(client, db_session_factory):
    manga_id = add_manga(db_session_factory)
    job_id = add_job(db_session_factory, manga_id, "downloading", progress=_downloading(10, 40, paused=True))

    _, page = jobs_partial(client)

    assert "10 of 40 pages · Paused by a MangaDex rate limit" in page.rows[job_id].text


def test_a_converting_job_shows_the_volume_it_converts(client, db_session_factory):
    manga_id = add_manga(db_session_factory)
    progress = {"phase": "converting", "done": 1, "total": 3, "current": 2}
    job_id = add_job(db_session_factory, manga_id, "converting", progress=progress)

    html, page = jobs_partial(client)

    [bar] = progress_bars(html)
    assert bar["value"] == "33"
    assert "Converting volume 2 of 3" in page.rows[job_id].text


def test_the_progress_shows_no_time_estimate(client, db_session_factory):
    manga_id = add_manga(db_session_factory)
    add_job(db_session_factory, manga_id, "downloading", labels=("1",), progress=_downloading(312, 840))
    add_job(db_session_factory, manga_id, "failed", labels=("2",), progress=_downloading(30, None))

    html = client.get(constants.ACTIVITY).text.lower()

    assert len(progress_bars(html)) == 2
    for text in ("min left", "remaining", "eta", "minutes left", "time left"):
        assert not re.search(rf"\b{text}\b", html), text
