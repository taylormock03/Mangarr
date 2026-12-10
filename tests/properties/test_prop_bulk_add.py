"""A bulk add creates one pending request per selected manga, and one failing item fails only its own request."""
import asyncio
import importlib
import sqlite3
from datetime import datetime, timedelta

import pytest
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st
from sqlalchemy import delete, event, func, select
from sqlalchemy.exc import OperationalError

from app.validators import ValidationError
from models.models import AppSettings, Base, Manga, User, WorkerRequest
from services import worker_requests
from services.errors import DatabaseBusyError, MangaDexTimeoutError, MangaDexUnavailableError
from services.interfaces import ChapterMeta, MangaMeta, WorkerContext
from services.library_add import (
    BULK_ADD_LIMIT,
    OUTCOME_ADDED,
    OUTCOME_ADDED_NO_CHAPTERS,
    OUTCOME_ALREADY_IN_LIBRARY,
    OUTCOME_NOT_FOUND,
    add_manga,
    bulk_add_status,
    enqueue_bulk_add,
)
from services.library_common import UNKNOWN_VOLUME_LABEL
from services.worker import registry
from tests.fakes import FakeClock, FakeMangaDexClient, make_settings

LANGUAGE = "en"
_BASE_DATE = datetime(2020, 1, 1)


class InjectedFault(Exception):
    """The failure a test injects, so it can tell it apart from a genuine bug."""


@pytest.fixture
def bulk_add_handler():
    module = importlib.import_module("services.worker.handlers.bulk_add")
    # Registration happens on import; another test may have cleared the process-wide registry since.
    if registry.get_request_handler(worker_requests.KIND_BULK_ADD) is None:
        module = importlib.reload(module)
    handler = registry.get_request_handler(worker_requests.KIND_BULK_ADD)
    assert handler is module.handle_bulk_add
    return module


# The first 8 hex digits name the folder of a same-titled manga, so they stay distinct.
def _mangadex_ids(min_size, max_size):
    return st.lists(
        st.uuids().map(str), min_size=min_size, max_size=max_size, unique_by=lambda value: value[:8]
    )


def _ref_forms(mangadex_id):
    return st.sampled_from([
        mangadex_id,
        mangadex_id.upper(),
        f"  {mangadex_id} ",
        f"https://mangadex.org/title/{mangadex_id}",
        f"https://mangadex.org/title/{mangadex_id}/some-title",
    ])


def _chapters(min_size, languages=(LANGUAGE, LANGUAGE, "ja")):
    return st.lists(
        st.builds(
            ChapterMeta,
            id=st.uuids().map(str),
            chapter_number=st.integers(min_value=1, max_value=200).map(str),
            volume_label=st.none() | st.sampled_from(["1", "2", "10.5", "Special"]),
            title=st.none(),
            # Chapters in another language must not count as available ones.
            language=st.sampled_from(languages),
            publish_date=st.integers(min_value=0, max_value=900).map(lambda d: _BASE_DATE + timedelta(days=d)),
        ),
        min_size=min_size,
        max_size=4,
    )


# How the one failing item fails, and the reason its request must carry.
FAILURES = [
    "not_found",          # MangaDex does not know the manga
    "get_manga",
    "get_chapters",
    "unexpected",         # a bug-like error while fetching
    "insert_busy",        # the Database stays locked while the records are written
    "enqueue",            # queueing a volume after the records were committed
]


@st.composite
def _scenarios(draw):
    ids = draw(_mangadex_ids(1, BULK_ADD_LIMIT))
    fail_index = draw(st.integers(min_value=0, max_value=len(ids) - 1))
    # Items already in the Library short-circuit before any fetch, so the failing item is never one.
    existing = {
        index for index in range(len(ids))
        if index != fail_index and draw(st.booleans())
    }
    failure = draw(st.sampled_from(FAILURES))
    if failure in ("get_manga", "get_chapters"):
        error = draw(st.sampled_from([MangaDexUnavailableError(failure), MangaDexTimeoutError(failure)]))
    elif failure == "enqueue":
        error = draw(st.sampled_from([InjectedFault(failure), DatabaseBusyError(failure)]))
    else:
        error = InjectedFault(failure)
    chapters = [
        # The enqueue failure needs at least one available chapter to queue.
        draw(_chapters(1, (LANGUAGE,))) if index == fail_index and failure == "enqueue" else draw(_chapters(0))
        for index in range(len(ids))
    ]
    return {
        "ids": ids,
        "refs": [draw(_ref_forms(mangadex_id)) for mangadex_id in ids],
        "chapters": chapters,
        "existing": existing,
        "fail_index": fail_index,
        "failure": failure,
        "error": error,
        "auto_download": failure == "enqueue" or draw(st.booleans()),
    }


class _FaultyClient(FakeMangaDexClient):
    """Fails one method for one manga only, so the rest of the batch is served normally."""

    def __init__(self):
        super().__init__()
        self.fault = None

    async def get_manga(self, manga_id):
        self._raise_for("get_manga", manga_id)
        return await super().get_manga(manga_id)

    async def get_chapters(self, manga_id, language):
        self._raise_for("get_chapters", manga_id)
        return await super().get_chapters(manga_id, language)

    def _raise_for(self, method, manga_id):
        if self.fault and self.fault[:2] == (method, manga_id):
            raise self.fault[2]


class _Queue:
    """Records the volumes queued per MangaDex_ID and fails for one manga when told to."""

    def __init__(self, factory):
        self.factory = factory
        self.fail_for = None
        self.error = None
        self.queued = {}

    async def enqueue(self, manga_id, scope, volume_label=None):
        with self.factory() as session:
            mangadex_id = session.scalar(select(Manga.mangadex_id).where(Manga.id == manga_id))
        if mangadex_id == self.fail_for:
            raise self.error
        self.queued.setdefault(mangadex_id, []).append((scope, volume_label))
        return len(self.queued[mangadex_id])

    async def cancel(self, job_id):
        return "cancelled"

    async def retry(self, job_id):
        return None


class _LockedInserts:
    """Makes every INSERT fail as a locked Database while armed."""

    def __init__(self, factory):
        self.engine = factory.kw["bind"]
        self.armed = False
        self.fired = False

    def _before_cursor_execute(self, conn, cursor, statement, parameters, context, executemany):
        if self.armed and statement.lstrip().upper().startswith("INSERT"):
            self.fired = True
            # Hooks run outside SQLAlchemy's driver-error wrapping, so wrap it as the driver call would be.
            raise OperationalError(statement, parameters, sqlite3.OperationalError("database is locked"))

    def __enter__(self):
        event.listen(self.engine, "before_cursor_execute", self._before_cursor_execute)
        return self

    def __exit__(self, *exc_info):
        event.remove(self.engine, "before_cursor_execute", self._before_cursor_execute)


def _reset(factory, library_root, auto_download):
    with factory.begin() as session:
        for table in reversed(Base.metadata.sorted_tables):
            session.execute(delete(table))
        # The handler reads App_Settings itself, so they live in the Database rather than in a snapshot.
        session.add(AppSettings(id=1, library_root=library_root, preferred_language=LANGUAGE,
                                auto_download=auto_download))
        submitter = User(username="submitter", email=None, password_hash="x")
        earlier = User(username="earlier", email=None, password_hash="x")
        session.add_all([submitter, earlier])
        session.flush()
        return submitter.id, earlier.id


def _meta(index, mangadex_id):
    # Same-titled items are allowed; the folder suffix keeps them apart.
    return MangaMeta(id=mangadex_id, title=f"Manga {index % 3}", titles={}, original_language="ja",
                     description="", status="ongoing", year=None, authors=[], artists=[], tags=[],
                     cover_file_name=None)


def _requests(factory):
    with factory() as session:
        return session.scalars(select(WorkerRequest).order_by(WorkerRequest.id)).all()


def _manga_row(factory, mangadex_id):
    with factory() as session:
        return session.execute(
            select(Manga.id, Manga.user_id, Manga.monitored, Manga.folder_name)
            .where(Manga.mangadex_id == mangadex_id)
        ).one_or_none()


def _volumes(chapters):
    return {chapter.volume_label or UNKNOWN_VOLUME_LABEL for chapter in chapters if chapter.language == LANGUAGE}


def _caused_by(exc, expected):
    # SQLAlchemy may wrap an error raised inside one of its hooks.
    while exc is not None:
        if exc is expected:
            return True
        exc = exc.__cause__ or exc.__context__
    return False


async def _process_all(handler, ctx, factory, before_each):
    """Claim and handle requests in order, as the poll loop does, until none is pending."""
    scopes = []
    while (req := worker_requests.claim_next(ctx.clock.now(), session_factory=factory)) is not None:
        scopes.append(req.scope)
        before_each(req)
        await handler(req, ctx)
        ctx.clock.advance(3)
    return scopes


# One database per test, emptied per example: creating a file per example is slow on this mount.
@settings(suppress_health_check=[HealthCheck.function_scoped_fixture, HealthCheck.too_slow],
          deadline=None)
@given(scenario=_scenarios())
def test_one_failing_item_fails_only_its_own_request(db_session_factory, tmp_dir, bulk_add_handler, scenario):
    ids, fail_index, failure = scenario["ids"], scenario["fail_index"], scenario["failure"]
    failing_id = ids[fail_index]
    submitter_id, earlier_id = _reset(db_session_factory, str(tmp_dir / "library"), scenario["auto_download"])

    client = _FaultyClient()
    for index, mangadex_id in enumerate(ids):
        if not (index == fail_index and failure == "not_found"):
            client.add_manga(_meta(index, mangadex_id), scenario["chapters"][index])
    queue = _Queue(db_session_factory)
    snapshot = make_settings(library_root=str(tmp_dir / "library"), preferred_language=LANGUAGE,
                             auto_download=scenario["auto_download"])
    for index in sorted(scenario["existing"]):
        asyncio.run(add_manga(ids[index], earlier_id, client, snapshot, queue,
                              session_factory=db_session_factory))
    existing_rows = {
        ids[index]: _manga_row(db_session_factory, ids[index]) for index in scenario["existing"]
    }
    queue.queued.clear()

    batch_id = enqueue_bulk_add(scenario["refs"], submitter_id, session_factory=db_session_factory)

    requests = _requests(db_session_factory)
    assert [req.scope for req in requests] == ids
    assert all(req.kind == worker_requests.KIND_BULK_ADD and req.state == worker_requests.STATE_PENDING
               for req in requests)
    assert all(req.payload["batch_id"] == batch_id and req.payload["user_id"] == submitter_id
               for req in requests)

    error = scenario["error"]
    if failure in ("get_manga", "get_chapters", "unexpected"):
        client.fault = ("get_chapters" if failure == "get_chapters" else "get_manga", failing_id, error)
    elif failure == "enqueue":
        queue.fail_for, queue.error = failing_id, error
    ctx = WorkerContext(config=None, mangadex_client=client, download_manager=queue, downloader=None,
                        converter=None, file_registrar=None, update_checker=None, scheduler=None,
                        clock=FakeClock())
    handler = registry.get_request_handler(worker_requests.KIND_BULK_ADD)
    with _LockedInserts(db_session_factory) as locked:
        def arm(req):
            locked.armed = failure == "insert_busy" and req.scope == failing_id

        scopes = asyncio.run(_process_all(handler, ctx, db_session_factory, arm))
    assert scopes == ids
    assert locked.fired == (failure == "insert_busy")

    expected_reason = {
        "not_found": OUTCOME_NOT_FOUND,
        "get_manga": bulk_add_handler.MANGADEX_UNAVAILABLE_REASON,
        "get_chapters": bulk_add_handler.MANGADEX_UNAVAILABLE_REASON,
        "unexpected": bulk_add_handler.ADD_FAILED_REASON,
        "insert_busy": bulk_add_handler.DATABASE_BUSY_REASON,
        "enqueue": (bulk_add_handler.DATABASE_BUSY_REASON if isinstance(error, DatabaseBusyError)
                    else bulk_add_handler.ADD_FAILED_REASON),
    }[failure]
    status = {item.mangadex_id: item for item in bulk_add_status(batch_id, session_factory=db_session_factory).items}
    assert not bulk_add_status(batch_id, session_factory=db_session_factory).active

    for index, req in enumerate(_requests(db_session_factory)):
        mangadex_id = ids[index]
        row = _manga_row(db_session_factory, mangadex_id)
        if index == fail_index:
            assert (req.state, req.result_message) == (worker_requests.STATE_FAILED, expected_reason)
            assert status[mangadex_id].state == "failed" and status[mangadex_id].message
            # The failed add left nothing behind.
            assert row is None
            assert mangadex_id not in queue.queued
        elif index in scenario["existing"]:
            assert (req.state, req.result_message) == (worker_requests.STATE_COMPLETED, OUTCOME_ALREADY_IN_LIBRARY)
            assert status[mangadex_id].state == "already_in_library"
            assert row == existing_rows[mangadex_id]
            assert mangadex_id not in queue.queued
        else:
            volumes = _volumes(scenario["chapters"][index])
            outcome = OUTCOME_ADDED if volumes else OUTCOME_ADDED_NO_CHAPTERS
            assert (req.state, req.result_message) == (worker_requests.STATE_COMPLETED, outcome)
            assert status[mangadex_id].state == "added"
            assert row is not None and row.user_id == submitter_id and row.monitored
            queued = queue.queued.get(mangadex_id, [])
            expected = sorted(("one", label) for label in volumes) if scenario["auto_download"] else []
            assert sorted(queued) == expected


def _request_count(factory):
    with factory() as session:
        return session.scalar(select(func.count()).select_from(WorkerRequest))


@settings(suppress_health_check=[HealthCheck.function_scoped_fixture], deadline=None)
@given(ids=_mangadex_ids(BULK_ADD_LIMIT + 1, BULK_ADD_LIMIT + 20), data=st.data())
def test_a_selection_over_the_limit_creates_no_request(db_session_factory, tmp_dir, ids, data):
    submitter_id, _ = _reset(db_session_factory, str(tmp_dir / "library"), True)
    refs = [data.draw(_ref_forms(mangadex_id)) for mangadex_id in ids]

    with pytest.raises(ValidationError) as raised:
        enqueue_bulk_add(refs, submitter_id, session_factory=db_session_factory)

    assert str(BULK_ADD_LIMIT) in raised.value.message
    assert _request_count(db_session_factory) == 0


@settings(suppress_health_check=[HealthCheck.function_scoped_fixture], deadline=None)
@given(ids=_mangadex_ids(1, BULK_ADD_LIMIT), data=st.data())
def test_a_selection_is_created_in_one_transaction(db_session_factory, tmp_dir, ids, data):
    submitter_id, _ = _reset(db_session_factory, str(tmp_dir / "library"), True)
    refs = [data.draw(_ref_forms(mangadex_id)) for mangadex_id in ids]
    fail_at = data.draw(st.integers(min_value=0, max_value=len(ids) - 1))
    fault = InjectedFault("insert")
    inserts = []

    def fail_one_insert(conn, cursor, statement, parameters, context, executemany):
        if statement.lstrip().upper().startswith("INSERT INTO WORKER_REQUESTS"):
            inserts.append(statement)
            if len(inserts) == fail_at + 1:
                raise fault

    engine = db_session_factory.kw["bind"]
    event.listen(engine, "before_cursor_execute", fail_one_insert)
    try:
        with pytest.raises(Exception) as raised:
            enqueue_bulk_add(refs, submitter_id, session_factory=db_session_factory)
    finally:
        event.remove(engine, "before_cursor_execute", fail_one_insert)

    assert _caused_by(raised.value, fault), f"unexpected failure: {raised.value!r}"
    # Requests inserted before the failure were rolled back with it.
    assert _request_count(db_session_factory) == 0
