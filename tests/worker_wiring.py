"""Production wiring for the end-to-end tests.

A migrated temporary Data_Directory, the Web_App from ``main.create_web_app()`` and
the WorkerContext from ``services.worker.bootstrap.build_context()``, with MangaDex
behind a mocked transport and the Downloader and Converter replaced by fakes.
"""
from __future__ import annotations

import asyncio
import os
import pkgutil
import re
import sys
from datetime import datetime, timedelta
from functools import partial
from pathlib import Path
from typing import Any, Callable, Optional

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

import main
from app.constants import CSRF_HEADER_NAME, SESSION_COOKIE_NAME
from config.paths import database_path
from config.settings import load_settings
from models.models import Chapter, DownloadJob, Manga, Volume, WorkerHeartbeat, WorkerRequest, utc_now
from services import database_utils, mangadex_client, migration_runner
from services.database_utils import read_settings_snapshot, session_scope
from services.library_common import is_converted_format, manga_folder, target_format, volume_sort_key
from services.settings_service import ensure_library_root
from services.worker import bootstrap, handlers, registry
from services.worker import runner as runner_module
from tests.fakes import (
    FakeClock,
    FakeConverterRunner,
    FakeDownloaderRunner,
    MangaDexMock,
    mangadex_collection,
    mangadex_entity,
)
from tests.fixtures.web import ADMIN, create_signed_in_user

MANGA_ID = "5f2c7a1e-3b4d-4c6e-8f90-1a2b3c4d5e6f"
TITLE = "Blue Sky"
COVER_FILE = "blue-sky.jpg"
COVER_BYTES = b"\xff\xd8\xff fake cover"
HTMX = {"HX-Request": "true"}
POLL_SECONDS = runner_module.POLL_INTERVAL_SECONDS

_REAL_CLIENT = mangadex_client.MangaDexClient
_HANDLER_MODULES = [
    *(f"{handlers.__name__}.{module.name}" for module in pkgutil.iter_modules(handlers.__path__)),
    bootstrap.SETTINGS_RELOAD_MODULE,
]
_PAGE_CSRF_RE = re.compile(re.escape(f'"{CSRF_HEADER_NAME}": "') + r'([^"]+)"')


class SteppedClock(FakeClock):
    """Sleepers wake only when the test moves time past their deadline, as they would in real time."""

    def __init__(self, start: datetime) -> None:
        super().__init__(start)
        self._sleepers: list[tuple[datetime, asyncio.Future]] = []

    async def asleep(self, duration: Any) -> None:
        seconds = duration.total_seconds() if isinstance(duration, timedelta) else float(duration)
        waiter = asyncio.get_running_loop().create_future()
        self._sleepers.append((self.now() + timedelta(seconds=seconds), waiter))
        await waiter

    def advance(self, duration: Any) -> None:
        super().advance(duration)
        for entry in [entry for entry in self._sleepers if entry[0] <= self.now()]:
            self._sleepers.remove(entry)
            if not entry[1].done():
                entry[1].set_result(None)


class MangaDexCatalog:
    """One MangaDex manga whose chapter feed a test can change between requests."""

    def __init__(self) -> None:
        # (chapter number, volume label)
        self.chapters: list[tuple[str, Optional[str]]] = [("1", "1"), ("2", "1"), ("3", "2")]
        self.mock = MangaDexMock(
            {
                ("GET", f"/manga/{MANGA_ID}"): lambda request: httpx.Response(
                    200, json=mangadex_entity(self.manga_data())
                ),
                ("GET", f"/manga/{MANGA_ID}/feed"): self._feed,
                ("GET", "/manga"): self._search,
                ("GET", "/manga/tag"): mangadex_collection([]),
                ("GET", f"/covers/{MANGA_ID}/{COVER_FILE}"): httpx.Response(200, content=COVER_BYTES),
            }
        )

    def client_factory(self) -> Callable[..., Any]:
        # A clock that advances on sleep keeps the rate limiter from waiting in real time.
        return partial(_REAL_CLIENT, transport=self.mock.transport, clock=FakeClock())

    def manga_data(self) -> dict:
        return {
            "id": MANGA_ID,
            "type": "manga",
            "attributes": {
                "title": {"en": TITLE},
                "altTitles": [{"ja-ro": "Aoi Sora"}],
                "originalLanguage": "ja",
                "description": {"en": "A story about the sky."},
                "status": "ongoing",
                "year": 2020,
                "tags": [],
            },
            "relationships": [
                {"id": "a1", "type": "author", "attributes": {"name": "Aki Sato"}},
                {"id": "c1", "type": "cover_art", "attributes": {"fileName": COVER_FILE}},
            ],
        }

    def feed_requests(self) -> list[httpx.Request]:
        return self.mock.requests_to(f"/manga/{MANGA_ID}/feed")

    def hosted_feed_requests(self) -> list[httpx.Request]:
        # Each check also asks for the external chapters, which is a separate feed request.
        return [request for request in self.feed_requests() if request.url.params.get("includeExternalUrl") == "0"]

    def _feed(self, request: httpx.Request) -> httpx.Response:
        data = [
            {
                "id": f"chapter-{number}",
                "type": "chapter",
                "attributes": {
                    "chapter": number,
                    "volume": volume,
                    "title": f"Chapter {number}",
                    "translatedLanguage": "en",
                    "publishAt": f"2021-01-{int(number):02d}T00:00:00+00:00",
                },
            }
            for number, volume in self.chapters
        ]
        return httpx.Response(200, json=mangadex_collection(data, limit=500))

    def _search(self, request: httpx.Request) -> httpx.Response:
        params = request.url.params
        query = params.get("title", "").casefold()
        data = [self.manga_data()] if query and query in TITLE.casefold() else []
        body = mangadex_collection(data, offset=int(params.get("offset", 0)), limit=int(params.get("limit", 20)))
        return httpx.Response(200, json=body)


def write_volume_files(manga: Any, settings: Any, volume_range: Optional[tuple[str, str]], limit: Optional[int] = None):
    """Write the files the Downloader would write for ``volume_range`` (None means every volume)."""
    folder = manga_folder(settings.library_root, manga, settings)
    folder.mkdir(parents=True, exist_ok=True)
    with session_scope() as session:
        volumes = list(session.scalars(select(Volume).where(Volume.manga_id == manga.id)))
    if volume_range is not None:
        low, high = (volume_sort_key(label) for label in volume_range)
        volumes = [volume for volume in volumes if low <= volume.sort_key <= high]
    fmt = target_format(manga, settings)
    # The Downloader writes EPUB when the Converter has to produce the Target_Format.
    extension = "epub" if is_converted_format(fmt) else fmt
    for volume in sorted(volumes, key=lambda v: v.sort_key)[:limit]:
        (folder / f"{manga.title} Vol. {volume.volume_label}.{extension}").write_bytes(b"volume file")


def seed_manga(catalog: MangaDexCatalog) -> int:
    """Store the catalog's manga as an add with auto-download off leaves it: chapters, volumes, an empty folder."""
    settings = read_settings_snapshot()
    with session_scope() as session:
        manga = Manga(
            mangadex_id=MANGA_ID,
            title=TITLE,
            titles={"en": TITLE, "ja-ro": "Aoi Sora"},
            original_language="ja",
            folder_name=TITLE,
            monitored=True,
        )
        session.add(manga)
        session.flush()
        counts: dict[str, int] = {}
        for number, label in catalog.chapters:
            session.add(
                Chapter(
                    manga_id=manga.id,
                    mangadex_chapter_id=f"chapter-{number}",
                    chapter_number=number,
                    title=f"Chapter {number}",
                    volume_label=label,
                    language="en",
                    publish_date=datetime(2021, 1, int(number)),
                )
            )
            counts[label] = counts.get(label, 0) + 1
        for label, count in counts.items():
            session.add(
                Volume(
                    manga_id=manga.id,
                    volume_label=label,
                    sort_key=volume_sort_key(label),
                    chapter_count=count,
                    file_state="missing",
                )
            )
        manga_id = manga.id
    (Path(settings.library_root) / TITLE).mkdir(parents=True, exist_ok=True)
    return manga_id


def page_csrf_token(response: httpx.Response) -> str:
    """The Session's CSRF_Token as a signed-in page hands it to htmx."""
    match = _PAGE_CSRF_RE.search(response.text)
    assert match, "the page carries no CSRF token for htmx"
    return match.group(1)


def job_rows() -> list[DownloadJob]:
    with session_scope() as session:
        return list(session.scalars(select(DownloadJob).order_by(DownloadJob.id)))


def job_row(job_id: int) -> DownloadJob:
    with session_scope() as session:
        return session.get(DownloadJob, job_id)


def request_rows() -> list[WorkerRequest]:
    with session_scope() as session:
        return list(session.scalars(select(WorkerRequest).order_by(WorkerRequest.id)))


def heartbeat_row() -> Optional[WorkerHeartbeat]:
    with session_scope() as session:
        return session.get(WorkerHeartbeat, 1)


def volume_rows(manga_id: int) -> dict[str, Volume]:
    with session_scope() as session:
        return {v.volume_label: v for v in session.scalars(select(Volume).where(Volume.manga_id == manga_id))}


async def until(predicate: Callable[[], bool], rounds: int = 2000) -> None:
    """Let background tasks run until ``predicate`` holds; they only ever wait on the database or the stepped clock."""
    for _ in range(rounds):
        if predicate():
            return
        await asyncio.sleep(0)
    raise AssertionError("the background work did not reach the expected state")


class WorkerDriver:
    """Runs the Background_Worker's startup, poll iterations and shutdown one call at a time."""

    def __init__(self, ctx: Any) -> None:
        self.ctx = ctx
        self.clock: SteppedClock = ctx.clock
        self.runner = runner_module.WorkerRunner(ctx)

    async def start(self) -> None:
        # The runner's own startup: requeue interrupted work, run the recovery hooks, start the Scheduler.
        await self.runner._startup()

    async def step(self) -> None:
        await self.runner.poller.step(self.clock.now())
        # One turn of the loop lets a job or check started by this iteration begin.
        await asyncio.sleep(0)

    async def poll_after(self, seconds: float = POLL_SECONDS) -> None:
        """Advance the clock by one poll interval and run the next iteration, as the runner's loop does."""
        self.clock.advance(seconds)
        await self.step()

    async def shutdown(self) -> None:
        await self.runner._shutdown()
        # The worker closes its client last, once the stop is complete.
        await bootstrap.close_mangadex_client(self.ctx)


@pytest.fixture
def data_dir(tmp_dir, monkeypatch):
    """A Data_Directory under tmp/ migrated by the migrate step, as the Supervisor runs it first."""
    for name in list(os.environ):
        if name.startswith("MANGARR_"):
            monkeypatch.delenv(name)
    monkeypatch.setenv("MANGARR_DATA_DIR", str(tmp_dir))
    monkeypatch.setattr(database_utils, "_default_session_factory", None)
    assert migration_runner.run() == 0
    database_utils.init_db(database_path(tmp_dir))
    # Both process startups store the default Library_Root, so a test without the Web_App gets it too.
    ensure_library_root(None, tmp_dir)
    yield tmp_dir
    factory = database_utils._default_session_factory
    if factory is not None:
        factory.kw["bind"].dispose()


@pytest.fixture
def catalog() -> MangaDexCatalog:
    return MangaDexCatalog()


@pytest.fixture
def manga_id(data_dir, catalog) -> int:
    return seed_manga(catalog)


@pytest.fixture
def web_app(data_dir, catalog, monkeypatch):
    monkeypatch.setattr(mangadex_client, "MangaDexClient", catalog.client_factory())
    return main.create_web_app()


@pytest.fixture
def browser(web_app):
    """An anonymous browser; the context manager runs the app's startup and shutdown."""
    with TestClient(web_app) as client:
        yield client


@pytest.fixture
def admin(web_app):
    """A browser signed in as an Administrator."""
    user, token, csrf_token = create_signed_in_user(database_utils.get_session_factory(), ADMIN)
    with TestClient(web_app) as client:
        client.cookies.set(SESSION_COOKIE_NAME, token)
        client.headers[CSRF_HEADER_NAME] = csrf_token
        client.user = user
        yield client


@pytest.fixture
def worker_registry(monkeypatch):
    """Fresh registrations from a fresh import of every handler module, as the worker process gets them."""
    for name, empty in (
        ("_request_handlers", {}),
        ("_before_next_job", []),
        ("_poll_hooks", []),
        ("_startup_recovery", []),
        ("_shutdown_hooks", []),
        ("_settings_listeners", []),
    ):
        monkeypatch.setattr(registry, name, empty)
    monkeypatch.setattr(registry, "_job_handler", None)
    for module_name in _HANDLER_MODULES:
        # Recorded first so the modules other tests imported come back afterwards.
        monkeypatch.setitem(sys.modules, module_name, sys.modules.get(module_name))
        sys.modules.pop(module_name)
        package, _, child = module_name.rpartition(".")
        parent = sys.modules[package]
        monkeypatch.setattr(parent, child, getattr(parent, child, None), raising=False)
        delattr(parent, child)
    bootstrap.import_handlers()
    return registry


@pytest.fixture
def worker_clock() -> SteppedClock:
    # Starts at the real time because the Web_App judges heartbeats and job ages by the real clock.
    return SteppedClock(utc_now())


@pytest.fixture
def downloader() -> FakeDownloaderRunner:
    return FakeDownloaderRunner(on_run=write_volume_files)


@pytest.fixture
def converter() -> FakeConverterRunner:
    return FakeConverterRunner()


@pytest.fixture
def worker_context(data_dir, worker_registry, catalog, worker_clock, downloader, converter, monkeypatch):
    monkeypatch.setattr(bootstrap, "MangaDexClient", catalog.client_factory())
    monkeypatch.setattr(bootstrap, "DownloaderRunner", lambda: downloader)
    monkeypatch.setattr(bootstrap, "CalibreConverter", lambda data_dir, mangadex_client: converter)
    ctx = bootstrap.build_context(load_settings())
    ctx.clock = worker_clock
    return ctx


@pytest.fixture
async def worker(worker_context):
    driver = WorkerDriver(worker_context)
    await driver.start()
    yield driver
    await driver.shutdown()
