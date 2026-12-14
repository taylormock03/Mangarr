"""Scheduled tasks page: the task list, run history, recent log lines and Run now."""
from datetime import timedelta

import pytest
from sqlalchemy import select

from app import constants
from app.routers.checks import CHECK_RUNNING_MESSAGE
from app.routers.scheduled_tasks import OFFLINE_NOTICE, TASK_RUN, TASKS_LIST
from models.models import ScheduledTask, TaskRun, WorkerHeartbeat, WorkerRequest, utc_now
from services import log_files, scheduled_tasks
from services.worker_requests import KIND_CHECK_NOW, KIND_RUN_TASK, STATE_PENDING, STATE_RUNNING
from tests.fixtures.web import STANDARD

HTMX = {"HX-Request": "true"}
UPDATE_CHECK_RUN = TASK_RUN.format(task_key=scheduled_tasks.TASK_UPDATE_CHECK)
CLEANUP_RUN = TASK_RUN.format(task_key=scheduled_tasks.TASK_REQUEST_CLEANUP)


@pytest.fixture
def admin(web_client):
    return web_client()


@pytest.fixture
def worker_online(db_session_factory):
    with db_session_factory() as session:
        session.merge(WorkerHeartbeat(id=1, last_seen_at=utc_now()))
        session.commit()


def _utc(value):
    return value.strftime("%Y-%m-%d %H:%M") + " UTC"


def _requests(factory):
    with factory() as session:
        rows = session.scalars(select(WorkerRequest).order_by(WorkerRequest.id)).all()
        session.expunge_all()
        return rows


def _add_run(factory, task_key, started_at, outcome="succeeded", trigger="scheduled", message=None):
    with factory() as session:
        session.add(
            TaskRun(
                task_key=task_key,
                trigger=trigger,
                started_at=started_at,
                finished_at=started_at + timedelta(seconds=90),
                duration_seconds=90.0,
                outcome=outcome,
                message=message,
            )
        )
        session.commit()


def _add_update_check_row(factory, **fields):
    with factory() as session:
        session.add(ScheduledTask(task_type=scheduled_tasks.UPDATE_CHECK_TASK_TYPE, failure_count=0, **fields))
        session.commit()


def _section(html, task_key):
    """The part of the page that belongs to one task card."""
    start = html.index(f'id="task-{task_key}"')
    end = html.find('<section id="task-', start + 1)
    return html[start:] if end < 0 else html[start:end]


def _write_worker_log(data_dir, lines):
    path = log_files.log_file_path(data_dir, log_files.PROCESS_WORKER)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


# --- Access ---------------------------------------------------------------------


def test_a_standard_user_gets_403_and_cannot_run_a_task(web_client, db_session_factory):
    reader = web_client(STANDARD)

    assert reader.get(constants.TASKS).status_code == 403
    assert reader.get(TASKS_LIST, headers=HTMX).status_code == 403
    assert reader.post(CLEANUP_RUN, headers=HTMX).status_code == 403
    assert _requests(db_session_factory) == []


def test_run_now_needs_the_csrf_token(admin, db_session_factory):
    del admin.headers[constants.CSRF_HEADER_NAME]

    response = admin.post(CLEANUP_RUN, headers=HTMX)

    assert response.status_code == 403
    assert _requests(db_session_factory) == []


# --- The page ---------------------------------------------------------------------


@pytest.mark.usefixtures("worker_online")
def test_the_page_lists_both_tasks_with_interval_next_run_and_last_outcome(admin, db_session_factory):
    now = utc_now().replace(second=0, microsecond=0)
    next_run = now + timedelta(hours=3)
    _add_update_check_row(db_session_factory, next_run_at=next_run)
    _add_run(db_session_factory, scheduled_tasks.TASK_UPDATE_CHECK, now - timedelta(hours=3), outcome="failed")

    response = admin.get(constants.TASKS)

    assert response.status_code == 200
    html = response.text
    update_check = _section(html, scheduled_tasks.TASK_UPDATE_CHECK)
    cleanup = _section(html, scheduled_tasks.TASK_REQUEST_CLEANUP)
    assert "Library update check" in update_check
    assert "Every 6 hours" in update_check
    assert _utc(next_run) in update_check
    assert "Failed" in update_check
    assert "1 min 30 s" in update_check
    assert "Worker request cleanup" in cleanup
    assert "Every day" in cleanup
    assert scheduled_tasks.NEXT_RUN_ON_WORKER_START in cleanup
    assert "No runs recorded yet." in cleanup


def test_the_history_shows_runs_newest_first_with_trigger_and_message(admin, db_session_factory):
    now = utc_now()
    _add_run(db_session_factory, scheduled_tasks.TASK_REQUEST_CLEANUP, now - timedelta(days=2), message="older run")
    _add_run(
        db_session_factory,
        scheduled_tasks.TASK_REQUEST_CLEANUP,
        now - timedelta(days=1),
        trigger="manual",
        message="newer run",
    )

    cleanup = _section(admin.get(constants.TASKS).text, scheduled_tasks.TASK_REQUEST_CLEANUP)

    assert cleanup.index("newer run") < cleanup.index("older run")
    assert "Run now · 1 min 30 s" in cleanup
    assert "Scheduled · 1 min 30 s" in cleanup


def test_each_task_shows_its_own_recent_log_lines_escaped_with_tracebacks(admin, tmp_dir):
    _write_worker_log(
        tmp_dir,
        [
            "2024-05-01 10:00:00,000 INFO [42] services.scheduler: Update_Checker rescheduled",
            "2024-05-01 10:00:01,000 INFO [42] services.worker.handlers.download_jobs: Download of Blue Sky started",
            "2024-05-01 10:00:02,000 ERROR [42] services.update_checker: Update check failed for <script>x</script>",
            "Traceback (most recent call last):",
            '  File "update_checker.py", line 1, in run',
            "2024-05-01 10:00:03,000 INFO [42] services.worker.poller.cleanup: Deleted 3 finished worker request(s)",
        ],
    )

    html = admin.get(constants.TASKS).text
    update_check = _section(html, scheduled_tasks.TASK_UPDATE_CHECK)
    cleanup = _section(html, scheduled_tasks.TASK_REQUEST_CLEANUP)

    assert "Update_Checker rescheduled" in update_check
    assert "Update check failed for &lt;script&gt;x&lt;/script&gt;" in update_check
    assert "<script>x</script>" not in html
    assert "Traceback (most recent call last):" in update_check
    assert "line 1, in run" in update_check
    # Newest first, so the latest lines are in view without scrolling.
    assert update_check.index("Update check failed") < update_check.index("Update_Checker rescheduled")
    assert "Download of Blue Sky" not in html
    assert "Deleted 3 finished worker request(s)" in cleanup
    assert "Deleted 3 finished" not in update_check


def test_without_log_files_the_page_says_so(admin):
    html = admin.get(constants.TASKS).text

    assert html.count("No log lines from this task yet.") == 2


def test_the_list_partial_refreshes_itself_every_ten_seconds(admin):
    response = admin.get(TASKS_LIST, headers=HTMX)

    assert response.status_code == 200
    assert 'id="task-list"' in response.text
    assert f'hx-get="{TASKS_LIST}"' in response.text
    assert 'hx-trigger="every 10s"' in response.text
    assert "<html" not in response.text


def test_the_page_includes_the_self_refreshing_list(admin):
    html = admin.get(constants.TASKS).text

    assert "<html" in html
    assert 'hx-trigger="every 10s"' in html
    assert f'action="{UPDATE_CHECK_RUN}"' in html
    assert f'action="{CLEANUP_RUN}"' in html


# --- Run now ---------------------------------------------------------------------------


@pytest.mark.usefixtures("worker_online")
def test_run_now_for_the_update_check_queues_a_library_check(admin, db_session_factory):
    response = admin.post(UPDATE_CHECK_RUN, headers=HTMX)

    assert response.status_code == 200
    [req] = _requests(db_session_factory)
    assert (req.kind, req.scope, req.state) == (KIND_CHECK_NOW, None, STATE_PENDING)
    assert req.payload["user_id"] == admin.user.id
    assert "Library update check queued." in response.text
    assert OFFLINE_NOTICE not in response.text
    assert 'id="task-list"' in response.text
    assert 'hx-swap-oob="beforeend:#notifications"' in response.text


@pytest.mark.usefixtures("worker_online")
def test_a_second_run_now_for_the_update_check_reuses_the_queued_check(admin, db_session_factory):
    admin.post(UPDATE_CHECK_RUN, headers=HTMX)

    response = admin.post(UPDATE_CHECK_RUN, headers=HTMX)

    assert len(_requests(db_session_factory)) == 1
    assert "Library update check is already queued." in response.text


@pytest.mark.usefixtures("worker_online")
def test_run_now_for_the_update_check_shares_the_check_library_now_request(admin, db_session_factory):
    admin.post(constants.CHECK_NOW_LIBRARY, headers=HTMX)

    response = admin.post(UPDATE_CHECK_RUN, headers=HTMX)

    assert len(_requests(db_session_factory)) == 1
    assert "already queued" in response.text


@pytest.mark.usefixtures("worker_online")
def test_run_now_for_the_update_check_reports_a_running_request(admin, db_session_factory):
    admin.post(UPDATE_CHECK_RUN, headers=HTMX)
    with db_session_factory() as session:
        session.query(WorkerRequest).update({WorkerRequest.state: STATE_RUNNING})
        session.commit()

    response = admin.post(UPDATE_CHECK_RUN, headers=HTMX)

    assert len(_requests(db_session_factory)) == 1
    assert "Library update check is already running." in response.text


@pytest.mark.usefixtures("worker_online")
def test_run_now_for_the_update_check_queues_nothing_while_a_check_runs(admin, db_session_factory):
    _add_update_check_row(db_session_factory, running_since=utc_now())

    response = admin.post(UPDATE_CHECK_RUN, headers=HTMX)

    assert response.status_code == 200
    assert _requests(db_session_factory) == []
    assert CHECK_RUNNING_MESSAGE in response.text
    assert "Running now" in _section(response.text, scheduled_tasks.TASK_UPDATE_CHECK)


@pytest.mark.usefixtures("worker_online")
def test_run_now_for_the_cleanup_queues_a_run_task_request(admin, db_session_factory):
    response = admin.post(CLEANUP_RUN, headers=HTMX)

    assert response.status_code == 200
    [req] = _requests(db_session_factory)
    assert (req.kind, req.scope, req.state) == (KIND_RUN_TASK, scheduled_tasks.TASK_REQUEST_CLEANUP, STATE_PENDING)
    assert req.payload["user_id"] == admin.user.id
    assert "Worker request cleanup queued." in response.text

    admin.post(CLEANUP_RUN, headers=HTMX)
    assert len(_requests(db_session_factory)) == 1


def test_run_now_while_the_worker_is_offline_still_queues_and_says_when_it_starts(admin, db_session_factory):
    response = admin.post(CLEANUP_RUN, headers=HTMX)

    assert response.status_code == 200
    assert len(_requests(db_session_factory)) == 1
    assert OFFLINE_NOTICE in response.text


def test_run_now_for_an_unknown_task_is_404(admin, db_session_factory):
    response = admin.post(TASK_RUN.format(task_key="defragment"), headers=HTMX)

    assert response.status_code == 404
    assert _requests(db_session_factory) == []
    assert admin.post(TASK_RUN.format(task_key="defragment")).status_code == 404


def test_run_now_without_htmx_redirects_to_the_page(admin, db_session_factory):
    response = admin.post(CLEANUP_RUN, follow_redirects=False)

    assert response.status_code == 303
    assert response.headers["location"] == constants.TASKS
    assert len(_requests(db_session_factory)) == 1
