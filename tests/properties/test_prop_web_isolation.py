"""Property test: the Web_App runs no background machinery and keeps working while the worker is offline."""
import ast
import json
import os
import subprocess
import sys
import textwrap
from datetime import timedelta

import pytest
from apscheduler.schedulers.base import BaseScheduler
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st
from sqlalchemy import delete, select, update

from app.constants import (
    ACTIVITY,
    BACKUPS,
    CHECK_NOW_LIBRARY,
    CHECK_NOW_MANGA,
    DOWNLOAD_CANCEL,
    DOWNLOAD_ENQUEUE,
    HEALTH,
    IMPORT,
    LIBRARY_BULK_ADD,
    MANGA_DETAIL,
    PROFILE,
    SEARCH,
    SETTINGS,
    TASKS,
    USERS,
)
from app.routers.checks import OFFLINE_NOTICE
from app.routers.downloads import DOWNLOAD_OFFLINE_NOTICE
from config.settings import load_settings
from models.models import DownloadJob, Manga, Volume, WorkerHeartbeat, WorkerRequest, utc_now
from services import migration_runner, worker_requests
from services.database_utils import session_scope
from services.download_manager import DownloadManager
from services.interfaces import AppServices
from tests.conftest import REPO_ROOT
from tests.fakes import FakeCoverCache, FakeMangaDexClient

APP_DIR = REPO_ROOT / "app"
# The modules that make up the Background_Worker's machinery.
BACKGROUND_MODULES = ("services.scheduler", "services.update_checker", "services.converter", "services.worker")
# Loading APScheduler at all would mean something in the Web_Process could build a Scheduler.
RUNTIME_FORBIDDEN = (*BACKGROUND_MODULES, "apscheduler")
OFFLINE_THRESHOLD_SECONDS = 60
OFFLINE_BANNER = "Background worker offline"
MANGADEX_ID = "7c1f8e2a-4b3d-4e5f-9a6b-0c1d2e3f4a5b"
VOLUME_LABELS = ("1", "2", "3")

reuse_fixtures = settings(suppress_health_check=[HealthCheck.function_scoped_fixture], deadline=None)

PAGES = (
    "/",
    SEARCH,
    ACTIVITY,
    "detail",
    SETTINGS,
    USERS,
    PROFILE,
    HEALTH,
    IMPORT,
    BACKUPS,
    TASKS,
)
actions = st.lists(
    st.one_of(
        st.tuples(st.just("page"), st.sampled_from(PAGES)),
        st.tuples(st.just("enqueue"), st.sampled_from(["one:1", "one:2", "missing", "all"])),
        st.tuples(st.just("cancel"), st.integers(min_value=0, max_value=5)),
        st.tuples(st.just("check_now"), st.sampled_from(["library", "manga"])),
        st.tuples(st.just("bulk_add"), st.uuids().map(str)),
    ),
    min_size=1,
    max_size=6,
)
# None is a worker that never wrote a heartbeat; a number is the age of its last one in seconds.
heartbeats = st.one_of(st.none(), st.integers(min_value=OFFLINE_THRESHOLD_SECONDS + 1, max_value=30 * 24 * 3600))


def _is_background(name: str, forbidden=BACKGROUND_MODULES) -> bool:
    return any(name == module or name.startswith(module + ".") for module in forbidden)


def _imports(path):
    """Every module name an app/ source file imports, including ``from package import module`` targets."""
    package = ".".join(path.relative_to(REPO_ROOT).with_suffix("").parts[:-1])
    names = set()
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        if isinstance(node, ast.Import):
            names.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            base = node.module or ""
            if node.level:
                parent = package.rsplit(".", node.level - 1)[0] if node.level > 1 else package
                base = f"{parent}.{base}" if base else parent
            names.add(base)
            names.update(f"{base}.{alias.name}" for alias in node.names)
    return names


def test_no_module_under_app_imports_the_background_machinery():
    sources = sorted(APP_DIR.rglob("*.py"))
    imported = {path.relative_to(REPO_ROOT).as_posix(): _imports(path) for path in sources}

    offenders = {path: sorted(n for n in names if _is_background(n)) for path, names in imported.items()}

    # The scan must see the web's own row and status modules, which share the "services.worker" prefix.
    assert "services.worker_status" in imported["app/routers/health.py"]
    assert "services.worker_requests" in imported["app/routers/checks.py"]
    assert {path: names for path, names in offenders.items() if names} == {}


def test_the_production_web_app_loads_no_background_module(tmp_dir):
    environ = {name: value for name, value in os.environ.items() if not name.startswith("MANGARR_")}
    environ["MANGARR_DATA_DIR"] = str(tmp_dir)
    # The migrate step runs in its own process before the Web_Process, so it runs here and not in the child.
    assert migration_runner.run(load_settings(environ)) == 0
    script = textwrap.dedent(
        """
        import importlib, json, pkgutil, sys
        from fastapi.testclient import TestClient
        import app, main
        for module in pkgutil.walk_packages(app.__path__, "app."):
            importlib.import_module(module.name)
        with TestClient(main.create_web_app()) as client:
            pages = {path: client.get(path, follow_redirects=False).status_code for path in ("/health", "/setup")}
        print(json.dumps({"pages": pages, "modules": sorted(sys.modules)}))
        """
    )

    result = subprocess.run(
        [sys.executable, "-c", script], cwd=REPO_ROOT, env=environ, capture_output=True, text=True, timeout=120
    )

    assert result.returncode == 0, result.stderr
    report = json.loads(result.stdout.strip().splitlines()[-1])
    assert report["pages"] == {"/health": 200, "/setup": 200}
    assert [name for name in report["modules"] if _is_background(name, RUNTIME_FORBIDDEN)] == []


@pytest.fixture
def web_services():
    # The real web side of the Download_Manager, so submissions land in the Database as in production.
    return AppServices(
        mangadex_client=FakeMangaDexClient(),
        cover_cache=FakeCoverCache(),
        download_queue=DownloadManager(),
        worker_requests=worker_requests,
    )


@pytest.fixture
def background_starts(monkeypatch, subprocess_recorder):
    """Records any Scheduler start or subprocess spawn; installed before the app is built."""
    starts = []

    def record_scheduler_start(self, *args, **kwargs):
        starts.append(("scheduler", type(self).__name__))

    class RecordingPopen:
        def __init__(self, args, *rest, **kwargs):
            starts.append(("subprocess", args))
            raise OSError("the Web_App must not start subprocesses")

    monkeypatch.setattr(BaseScheduler, "start", record_scheduler_start)
    monkeypatch.setattr(subprocess, "Popen", RecordingPopen)
    # The recorder logs asyncio subprocess starts into the same list.
    original = subprocess_recorder.create_subprocess_exec

    async def record_async_start(program, *args, **kwargs):
        starts.append(("async subprocess", [program, *args]))
        return await original(program, *args, **kwargs)

    monkeypatch.setattr(subprocess_recorder, "create_subprocess_exec", record_async_start)
    return starts


@pytest.fixture
def admin(background_starts, web_client):
    client = web_client()
    # Entering the client runs the app's startup, where a background service would be started.
    with client:
        yield client


@pytest.fixture
def manga_id(db_session_factory):
    with session_scope() as session:
        manga = Manga(mangadex_id=MANGADEX_ID, title="Blue Sky", titles={"en": "Blue Sky"}, folder_name="Blue Sky")
        session.add(manga)
        session.flush()
        session.add_all(
            Volume(manga_id=manga.id, volume_label=label, sort_key=float(label), chapter_count=1, file_state="missing")
            for label in VOLUME_LABELS
        )
        return manga.id


def _reset(heartbeat_age):
    with session_scope() as session:
        for model in (DownloadJob, WorkerRequest, WorkerHeartbeat):
            session.execute(delete(model))
        session.execute(update(Volume).values(file_state="missing"))
        if heartbeat_age is not None:
            last_seen = utc_now() - timedelta(seconds=heartbeat_age)
            session.add(WorkerHeartbeat(id=1, last_seen_at=last_seen, worker_pid=4321, current_activity="idle"))


def _jobs():
    with session_scope() as session:
        return list(session.scalars(select(DownloadJob).order_by(DownloadJob.id)))


def _requests():
    with session_scope() as session:
        return list(session.scalars(select(WorkerRequest).order_by(WorkerRequest.id)))


def _visit(client, manga_id, page):
    path = MANGA_DETAIL.format(manga_id=manga_id) if page == "detail" else page
    response = client.get(path)
    assert response.status_code == 200, path
    if page == HEALTH:
        assert response.json()["worker"] == "offline"
    else:
        assert OFFLINE_BANNER in response.text, path


def _enqueue(client, manga_id, choice):
    scope, _, label = choice.partition(":")
    before = len(_jobs())
    data = {"scope": scope, "volume_label": label} if label else {"scope": scope}
    response = client.post(DOWNLOAD_ENQUEUE.format(manga_id=manga_id), data=data, headers={"HX-Request": "true"})
    assert response.status_code == 200
    jobs = _jobs()
    created = len(jobs) > before
    # A new job is stored and reported as waiting for the worker; otherwise every volume was already queued.
    assert created == (DOWNLOAD_OFFLINE_NOTICE in response.text)
    if created:
        assert jobs[-1].state == "queued"


def _cancel(client, index):
    jobs = _jobs()
    if not jobs:
        return
    job = jobs[index % len(jobs)]
    response = client.post(DOWNLOAD_CANCEL.format(job_id=job.id), headers={"HX-Request": "true"})
    assert response.status_code == 200
    assert "Download cancelled." in response.text
    assert next(j for j in _jobs() if j.id == job.id).state == "cancelled"


def _check_now(client, manga_id, scope):
    path = CHECK_NOW_LIBRARY if scope == "library" else CHECK_NOW_MANGA.format(manga_id=manga_id)
    response = client.post(path, headers={"HX-Request": "true"})
    assert response.status_code == 200
    assert OFFLINE_NOTICE in response.text
    stored_scope = None if scope == "library" else str(manga_id)
    active = worker_requests.find_active(worker_requests.KIND_CHECK_NOW, stored_scope)
    assert active is not None and active.state == "pending"


def _bulk_add(client, mangadex_id):
    response = client.post(LIBRARY_BULK_ADD, data={"refs": [mangadex_id]}, follow_redirects=False)
    assert response.status_code == 303
    assert client.get(response.headers["location"]).status_code == 200
    assert any(r.kind == worker_requests.KIND_BULK_ADD and r.scope == mangadex_id for r in _requests())


@reuse_fixtures
@given(steps=actions, heartbeat_age=heartbeats)
def test_pages_and_submissions_work_while_the_worker_is_offline_and_nothing_runs_them(
    admin, manga_id, background_starts, steps, heartbeat_age
):
    _reset(heartbeat_age)

    for action, arg in steps:
        if action == "page":
            _visit(admin, manga_id, arg)
        elif action == "enqueue":
            _enqueue(admin, manga_id, arg)
        elif action == "cancel":
            _cancel(admin, arg)
        elif action == "check_now":
            _check_now(admin, manga_id, arg)
        else:
            _bulk_add(admin, arg)

    # Nothing in the Web_Process picked the work up: it waits in the Database for the worker.
    assert {job.state for job in _jobs()} <= {"queued", "cancelled"}
    assert {req.state for req in _requests()} <= {"pending"}
    assert background_starts == []
