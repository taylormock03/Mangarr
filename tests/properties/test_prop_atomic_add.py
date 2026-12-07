"""A manga add that fails at any step leaves the Database exactly as it was before."""
import asyncio
import shutil
import sqlite3
from datetime import datetime, timedelta

import pytest
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st
from sqlalchemy import delete, event, select
from sqlalchemy.exc import OperationalError

from models.models import Base, DownloadJob, User
from services.database_utils import run_write
from services.errors import DatabaseBusyError, MangaDexTimeoutError, MangaDexUnavailableError
from services.interfaces import ChapterMeta, MangaMeta, Tag
from services.library_add import add_manga
from services.library_common import UNKNOWN_VOLUME_LABEL
from tests.fakes import FakeMangaDexClient, make_settings

LANGUAGE = "en"


class InjectedFault(Exception):
    """The failure a test injects, so it can tell it apart from a genuine bug."""


_text = st.text(st.characters(blacklist_categories=("Cs", "Cc")), max_size=20)
_languages = st.sampled_from(["en", "ja", "ja-ro", "ko"])
_volume_labels = st.one_of(st.none(), st.sampled_from(["1", "2", "02", "10.5", "Special"]))
_BASE_DATE = datetime(2020, 1, 1)

# Where the failure is injected, in the order add_manga reaches them.
STEPS = [
    "lookup",          # the duplicate pre-check reads the Database
    "get_manga",
    "get_chapters",
    "cover",           # an error the cover save does not treat as "no cover"
    "first_insert",    # the first row of the new records is written
    "after_flush",     # every row is written but not yet committed
    "commit",
    "enqueue",         # queueing a volume after the records were committed
]


def _metadata(mangadex_id, cover_file_name):
    return st.builds(
        MangaMeta,
        id=st.just(mangadex_id),
        title=_text,
        titles=st.dictionaries(_languages, _text, max_size=3),
        original_language=st.none() | _languages,
        description=_text,
        status=st.sampled_from([None, "ongoing", "completed"]),
        year=st.none() | st.integers(min_value=1950, max_value=2030),
        authors=st.lists(_text, max_size=2),
        artists=st.lists(_text, max_size=2),
        tags=st.lists(st.builds(Tag, id=st.uuids().map(str), name=_text, group=st.just("genre")), max_size=2),
        cover_file_name=cover_file_name,
    )


def _chapters(min_size):
    return st.lists(
        st.builds(
            ChapterMeta,
            id=st.uuids().map(str),
            chapter_number=st.integers(min_value=1, max_value=200).map(str),
            volume_label=_volume_labels,
            title=st.none() | _text,
            language=st.just(LANGUAGE),
            publish_date=st.integers(min_value=0, max_value=900).map(lambda d: _BASE_DATE + timedelta(days=d)),
        ),
        min_size=min_size,
        max_size=8,
    )


@st.composite
def _scenarios(draw):
    ids = draw(st.lists(st.uuids().map(str), min_size=1, max_size=4, unique=True))
    target_id, existing_ids = ids[0], ids[1:]
    step = draw(st.sampled_from(STEPS))
    # Some steps are only reached with a cover to fetch or volumes to queue.
    cover_name = st.just("main.jpg") if step == "cover" else st.sampled_from([None, "main.jpg"])
    chapters = draw(_chapters(min_size=1 if step == "enqueue" else 0))
    error = InjectedFault(step)
    if step in ("get_manga", "get_chapters"):
        error = draw(st.sampled_from([InjectedFault(step), MangaDexUnavailableError(step), MangaDexTimeoutError(step)]))
    return {
        "existing": [(mangadex_id, draw(_metadata(mangadex_id, cover_name)), draw(_chapters(0))) for mangadex_id in existing_ids],
        "target": (target_id, draw(_metadata(target_id, cover_name)), chapters),
        "step": step,
        "error": error,
        # A Database that stays locked is a write failure the add sees as DatabaseBusyError.
        "busy": step == "first_insert" and draw(st.booleans()),
        "fail_at_volume": draw(st.integers(min_value=0, max_value=len(chapters))),
        "auto_download": step == "enqueue" or draw(st.booleans()),
        "user_is_set": draw(st.booleans()),
    }


class _JobQueue:
    """Queues jobs as Download_Job rows, as the real queue does, and can fail on the n-th volume."""

    def __init__(self, factory, fail_at=None, error=None):
        self.factory = factory
        self.fail_at = fail_at
        self.error = error
        self.calls = 0

    async def enqueue(self, manga_id, scope, volume_label=None):
        call, self.calls = self.calls, self.calls + 1
        if call == self.fail_at:
            raise self.error

        def write(session):
            job = DownloadJob(manga_id=manga_id, scope=scope, volume_labels=[volume_label])
            session.add(job)
            session.flush()
            return job.id

        return run_write(write, self.factory)

    async def cancel(self, job_id):
        return "cancelled"

    async def retry(self, job_id):
        return None


class _DatabaseFault:
    """Raises from inside SQLAlchemy at one point of the add's Database work."""

    def __init__(self, factory, step, error, busy):
        self.factory = factory
        self.step = step
        self.error = error
        self.busy = busy
        self.inserted = False
        self.fired = False
        self._listeners = []

    def _fire(self, statement=None, parameters=None):
        self.fired = True
        if self.busy:
            # Hooks run outside SQLAlchemy's driver-error wrapping, so wrap it as the driver call would be.
            raise OperationalError(statement, parameters, sqlite3.OperationalError("database is locked"))
        raise self.error

    def _before_cursor_execute(self, conn, cursor, statement, parameters, context, executemany):
        verb = statement.lstrip().split(None, 1)[0].upper()
        if verb == "INSERT":
            self.inserted = True
        # A held lock fails every attempt, so a retried write keeps failing too.
        if (self.step == "lookup" and verb == "SELECT" and not self.fired) or (
            self.step == "first_insert" and verb == "INSERT" and (self.busy or not self.fired)
        ):
            self._fire(statement, parameters)

    def _commit(self, conn):
        # Only the insert's commit; the pre-check's read transaction commits too.
        if self.step == "commit" and self.inserted and not self.fired:
            self._fire()

    def _after_flush(self, session, flush_context):
        if self.step == "after_flush" and not self.fired:
            self._fire()

    def __enter__(self):
        engine = self.factory.kw["bind"]
        self._listeners = [
            (engine, "before_cursor_execute", self._before_cursor_execute),
            (engine, "commit", self._commit),
            (self.factory, "after_flush", self._after_flush),
        ]
        for target, name, fn in self._listeners:
            event.listen(target, name, fn)
        return self

    def __exit__(self, *exc_info):
        for target, name, fn in self._listeners:
            event.remove(target, name, fn)


def _reset(factory):
    with factory.begin() as session:
        for table in reversed(Base.metadata.sorted_tables):
            session.execute(delete(table))
        user = User(username="adder", email="adder@example.com", password_hash="x")
        session.add(user)
        session.flush()
        return user.id


def _all_rows(factory):
    with factory() as session:
        return {
            table.name: session.execute(select(table).order_by(*table.primary_key.columns)).all()
            for table in Base.metadata.sorted_tables
        }


def _serve(client, meta, chapters):
    client.add_manga(meta, chapters)
    if meta.cover_file_name:
        client.add_cover_bytes(meta.id, meta.cover_file_name, b"cover")


def _caused_by(exc, expected):
    # SQLAlchemy may wrap an error raised inside one of its hooks.
    while exc is not None:
        if exc is expected:
            return True
        exc = exc.__cause__ or exc.__context__
    return False


# One database per test, emptied per example: creating a file per example is slow on this mount.
@settings(suppress_health_check=[HealthCheck.function_scoped_fixture], deadline=None)
@given(scenario=_scenarios())
def test_failed_add_leaves_database_unchanged(db_session_factory, tmp_dir, scenario):
    user_id = _reset(db_session_factory)
    # Folders from earlier examples belong to no record once the database is emptied, and adds avoid those.
    shutil.rmtree(tmp_dir / "library", ignore_errors=True)
    if not scenario["user_is_set"]:
        user_id = None
    snapshot = make_settings(
        library_root=str(tmp_dir / "library"),
        preferred_language=LANGUAGE,
        auto_download=scenario["auto_download"],
    )
    client = FakeMangaDexClient()

    # Other manga and their queued jobs must survive the failed add as they were.
    for mangadex_id, meta, chapters in scenario["existing"]:
        _serve(client, meta, chapters)
        asyncio.run(add_manga(mangadex_id, user_id, client, snapshot, _JobQueue(db_session_factory),
                              session_factory=db_session_factory))

    target_id, meta, chapters = scenario["target"]
    _serve(client, meta, chapters)
    step, error = scenario["step"], scenario["error"]
    if step in ("get_manga", "get_chapters"):
        client.fail(step, error)
    elif step == "cover":
        client.fail("fetch_cover_bytes", error)
    volume_count = len({chapter.volume_label or UNKNOWN_VOLUME_LABEL for chapter in chapters})
    fail_at = scenario["fail_at_volume"] % volume_count if step == "enqueue" else None
    queue = _JobQueue(db_session_factory, fail_at, error)
    before = _all_rows(db_session_factory)

    with _DatabaseFault(db_session_factory, step, error, scenario["busy"]) as fault:
        with pytest.raises(Exception) as raised:
            asyncio.run(add_manga(target_id, user_id, client, snapshot, queue,
                                  session_factory=db_session_factory))

    if scenario["busy"]:
        assert raised.type is DatabaseBusyError
    else:
        assert _caused_by(raised.value, error), f"unexpected failure: {raised.value!r}"
    assert fault.fired or step not in ("lookup", "first_insert", "after_flush", "commit")
    if step == "enqueue":
        # Volumes queued before the failure were really written, so undoing them is part of the check.
        assert queue.calls == fail_at + 1
    assert _all_rows(db_session_factory) == before
