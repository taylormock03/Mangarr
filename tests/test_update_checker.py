"""Update_Checker against a real SQLite database and the in-memory MangaDex client."""
import logging
from dataclasses import replace
from datetime import datetime

import pytest
from sqlalchemy import event

from models.models import AppSettings, Chapter, Manga, Volume
from services.database_utils import session_scope
from services.errors import MangaDexUnavailableError
from services.interfaces import ChapterMeta, MangaMeta, Tag
from services.library_common import UNKNOWN_VOLUME_LABEL, volume_sort_key
from services.mangadex_client import MangaDexClient
from services.update_checker import UpdateChecker
from tests.fakes import FakeDownloadQueue, FakeMangaDexClient, MangaDexMock, mangadex_entity
from tests.fixtures.mangadex_feeds import MANGA_UP_FEED, MANGA_UP_FIRST_URL, MANGA_UP_MANGA_ID, feed_route

MD_A = "aaaaaaaa-0000-0000-0000-000000000001"
MD_B = "bbbbbbbb-0000-0000-0000-000000000002"
MD_C = "cccccccc-0000-0000-0000-000000000003"
EARLIER = datetime(2023, 6, 1)


def _meta(mangadex_id, **fields):
    values = {
        "id": mangadex_id,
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


def _chapter(chapter_id, volume, number="1", language="en", day=1):
    return ChapterMeta(
        id=chapter_id,
        chapter_number=number,
        volume_label=volume,
        title=None,
        language=language,
        publish_date=datetime(2024, 1, day),
    )


def _seed_settings(factory, **fields):
    values = {"id": 1, "library_root": "", "auto_download": True, "preferred_language": "en"}
    values.update(fields)
    with session_scope(factory) as session:
        session.add(AppSettings(**values))


def _seed_manga(factory, mangadex_id, chapters=(), volumes=(), **fields):
    """Store a manga with already known chapters ``(id, label)`` and volumes ``(label, count, state)``."""
    values = {
        "mangadex_id": mangadex_id,
        "title": "Blue Sky",
        "titles": {"en": "Blue Sky"},
        "original_language": "ja",
        "description": "A story.",
        "status": "ongoing",
        "authors": ["Author"],
        "artists": ["Artist"],
        "tags": ["Action"],
        "mangadex_url": f"https://mangadex.org/title/{mangadex_id}",
        "monitored": True,
        "latest_new_volume_at": EARLIER,
    }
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
        for label, count, state in volumes:
            session.add(
                Volume(
                    manga_id=manga.id,
                    volume_label=label,
                    sort_key=volume_sort_key(label),
                    chapter_count=count,
                    file_state=state,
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


def _track_write_transactions(factory):
    """Collect, per committed transaction that wrote rows, the manga ids it touched."""
    transactions = []

    def after_flush(session, _context):
        touched = session.info.setdefault("touched_manga", set())
        for obj in list(session.new) + list(session.dirty):
            if isinstance(obj, Manga):
                touched.add(obj.id)
            elif isinstance(obj, (Chapter, Volume)):
                touched.add(obj.manga_id)

    def after_commit(session):
        touched = session.info.pop("touched_manga", None)
        if touched:
            transactions.append(touched)

    event.listen(factory, "after_flush", after_flush)
    event.listen(factory, "after_commit", after_commit)
    return transactions


class FailingClient(FakeMangaDexClient):
    """Raises ``errors[mangadex_id]`` from get_chapters for the listed manga only."""

    def __init__(self, errors):
        super().__init__()
        self.failures = errors

    async def get_chapters(self, manga_id, language):
        if manga_id in self.failures:
            raise self.failures[manga_id]
        return await super().get_chapters(manga_id, language)


class TransactionWatchingClient(FakeMangaDexClient):
    """Records how many pooled connections are checked out whenever MangaDex is called."""

    def __init__(self, engine):
        super().__init__()
        self.engine = engine
        self.checked_out = []

    def _record(self, method, **args):
        self.checked_out.append((method, self.engine.pool.checkedout()))
        super()._record(method, **args)


@pytest.fixture
def client():
    return FakeMangaDexClient()


@pytest.fixture
def queue():
    return FakeDownloadQueue()


def _checker(client, queue, factory, clock):
    return UpdateChecker(client, queue, factory, clock)


# --- New volume detection ------------------------------------------------------


async def test_new_volume_is_added_as_missing_and_stamps_the_latest_new_volume_time(
    db_session_factory, client, queue, fake_clock
):
    _seed_settings(db_session_factory, auto_download=False)
    manga_id = _seed_manga(
        db_session_factory, MD_A, chapters=[("c1", "1")], volumes=[("1", 1, "downloaded")]
    )
    client.add_manga(_meta(MD_A), [_chapter("c1", "1"), _chapter("c2", "2", number="2", day=5)])

    summary = await _checker(client, queue, db_session_factory, fake_clock).run()

    volumes = _volumes(db_session_factory, manga_id)
    assert set(volumes) == {"1", "2"}
    assert volumes["2"].file_state == "missing"
    assert volumes["2"].chapter_count == 1
    assert volumes["2"].sort_key == 2.0
    assert volumes["2"].latest_chapter_at == datetime(2024, 1, 5)
    assert volumes["1"].file_state == "downloaded"
    assert _chapter_ids(db_session_factory, manga_id) == {"c1": "1", "c2": "2"}
    assert _manga(db_session_factory, manga_id).latest_new_volume_at == fake_clock.now()
    assert summary.checked == 1
    assert summary.new_volumes == 1


async def test_chapters_without_a_volume_form_the_unknown_volume(
    db_session_factory, client, queue, fake_clock
):
    _seed_settings(db_session_factory, auto_download=False)
    manga_id = _seed_manga(db_session_factory, MD_A)
    client.add_manga(_meta(MD_A), [_chapter("c1", None), _chapter("c2", "  ", number="2")])

    await _checker(client, queue, db_session_factory, fake_clock).run()

    volumes = _volumes(db_session_factory, manga_id)
    assert set(volumes) == {UNKNOWN_VOLUME_LABEL}
    assert volumes[UNKNOWN_VOLUME_LABEL].chapter_count == 2
    assert volumes[UNKNOWN_VOLUME_LABEL].file_state == "missing"
    assert set(_chapter_ids(db_session_factory, manga_id).values()) == {UNKNOWN_VOLUME_LABEL}


async def test_new_chapter_in_a_known_volume_updates_the_count_without_a_new_volume(
    db_session_factory, client, queue, fake_clock
):
    _seed_settings(db_session_factory)
    manga_id = _seed_manga(
        db_session_factory, MD_A, chapters=[("c1", "1")], volumes=[("1", 1, "downloaded")]
    )
    client.add_manga(_meta(MD_A), [_chapter("c1", "1"), _chapter("c2", "1", number="2")])

    summary = await _checker(client, queue, db_session_factory, fake_clock).run()

    volumes = _volumes(db_session_factory, manga_id)
    assert set(volumes) == {"1"}
    assert volumes["1"].chapter_count == 2
    assert volumes["1"].file_state == "downloaded"
    assert _manga(db_session_factory, manga_id).latest_new_volume_at == EARLIER
    assert summary.new_volumes == 0
    assert queue.calls_to("enqueue") == []


async def test_chapter_assigned_to_a_volume_later_creates_that_volume(
    db_session_factory, client, queue, fake_clock
):
    _seed_settings(db_session_factory, auto_download=False)
    manga_id = _seed_manga(
        db_session_factory,
        MD_A,
        chapters=[("c1", UNKNOWN_VOLUME_LABEL)],
        volumes=[(UNKNOWN_VOLUME_LABEL, 1, "downloaded")],
    )
    client.add_manga(_meta(MD_A), [_chapter("c1", "3")])

    await _checker(client, queue, db_session_factory, fake_clock).run()

    volumes = _volumes(db_session_factory, manga_id)
    assert volumes["3"].file_state == "missing"
    assert volumes["3"].chapter_count == 1
    # Kept with no chapters because its file may still be on disk.
    assert volumes[UNKNOWN_VOLUME_LABEL].chapter_count == 0
    assert _chapter_ids(db_session_factory, manga_id) == {"c1": "3"}


async def test_chapters_are_fetched_in_the_preferred_language(
    db_session_factory, client, queue, fake_clock
):
    _seed_settings(db_session_factory, preferred_language="fr", auto_download=False)
    manga_id = _seed_manga(db_session_factory, MD_A)
    client.add_manga(
        _meta(MD_A),
        [_chapter("c-en", "1", language="en"), _chapter("c-fr", "2", language="fr")],
    )

    await _checker(client, queue, db_session_factory, fake_clock).run()

    assert client.calls_to("get_chapters") == [{"manga_id": MD_A, "language": "fr"}]
    assert _chapter_ids(db_session_factory, manga_id) == {"c-fr": "2"}
    assert set(_volumes(db_session_factory, manga_id)) == {"2"}


async def test_a_second_run_with_no_changes_adds_nothing(db_session_factory, client, queue, fake_clock):
    _seed_settings(db_session_factory)
    manga_id = _seed_manga(db_session_factory, MD_A)
    client.add_manga(_meta(MD_A), [_chapter("c1", "1")])
    checker = _checker(client, queue, db_session_factory, fake_clock)
    await checker.run()
    stamped = _manga(db_session_factory, manga_id).latest_new_volume_at
    fake_clock.advance(3600)

    summary = await checker.run()

    assert summary.new_volumes == 0
    assert summary.queued == 0
    assert len(queue.calls_to("enqueue")) == 1
    assert _manga(db_session_factory, manga_id).latest_new_volume_at == stamped


# --- Status and metadata -------------------------------------------------------


async def test_new_status_and_metadata_are_written_to_the_manga(
    db_session_factory, client, queue, fake_clock
):
    _seed_settings(db_session_factory)
    manga_id = _seed_manga(db_session_factory, MD_A)
    client.add_manga(
        _meta(
            MD_A,
            status="completed",
            description="Updated story.",
            authors=["Author", "Co-Author"],
            artists=["New Artist"],
            tags=[Tag(id="t1", name="Action", group="genre"), Tag(id="t2", name="Drama", group="genre")],
        ),
        [],
    )

    result = await _checker(client, queue, db_session_factory, fake_clock).check_manga(
        _manga(db_session_factory, manga_id)
    )

    manga = _manga(db_session_factory, manga_id)
    assert result.metadata_changed
    assert manga.status == "completed"
    assert manga.description == "Updated story."
    assert manga.authors == ["Author", "Co-Author"]
    assert manga.artists == ["New Artist"]
    assert manga.tags == ["Action", "Drama"]


async def test_unchanged_metadata_is_reported_as_unchanged(db_session_factory, client, queue, fake_clock):
    _seed_settings(db_session_factory)
    manga_id = _seed_manga(db_session_factory, MD_A)
    client.add_manga(_meta(MD_A), [])

    result = await _checker(client, queue, db_session_factory, fake_clock).check_manga(
        _manga(db_session_factory, manga_id)
    )

    assert not result.metadata_changed


async def test_missing_status_from_mangadex_keeps_the_stored_status(
    db_session_factory, client, queue, fake_clock
):
    _seed_settings(db_session_factory)
    manga_id = _seed_manga(db_session_factory, MD_A, status="hiatus")
    client.add_manga(_meta(MD_A, status=None), [])

    await _checker(client, queue, db_session_factory, fake_clock).run()

    assert _manga(db_session_factory, manga_id).status == "hiatus"


# --- Scope and per-manga failures ----------------------------------------------


async def test_library_run_checks_only_monitored_manga(db_session_factory, client, queue, fake_clock):
    _seed_settings(db_session_factory, auto_download=False)
    monitored = _seed_manga(db_session_factory, MD_A)
    unmonitored = _seed_manga(db_session_factory, MD_B, monitored=False)
    client.add_manga(_meta(MD_A), [_chapter("a1", "1")])
    client.add_manga(_meta(MD_B), [_chapter("b1", "1")])

    summary = await _checker(client, queue, db_session_factory, fake_clock).run()

    assert [call["manga_id"] for call in client.calls_to("get_manga")] == [MD_A]
    assert summary.checked == 1
    assert set(_volumes(db_session_factory, monitored)) == {"1"}
    assert _volumes(db_session_factory, unmonitored) == {}


async def test_single_manga_run_checks_that_manga_even_when_not_monitored(
    db_session_factory, client, queue, fake_clock
):
    _seed_settings(db_session_factory, auto_download=False)
    _seed_manga(db_session_factory, MD_A)
    target = _seed_manga(db_session_factory, MD_B, monitored=False)
    client.add_manga(_meta(MD_A), [_chapter("a1", "1")])
    client.add_manga(_meta(MD_B), [_chapter("b1", "1")])

    summary = await _checker(client, queue, db_session_factory, fake_clock).run(scope=target)

    assert [call["manga_id"] for call in client.calls_to("get_manga")] == [MD_B]
    assert summary.checked == 1
    assert set(_volumes(db_session_factory, target)) == {"1"}


@pytest.mark.parametrize(
    "error",
    [MangaDexUnavailableError("MangaDex is down"), RuntimeError("unexpected")],
    ids=["mangadex-error", "other-error"],
)
async def test_failure_of_one_manga_is_logged_with_its_id_and_the_rest_are_checked(
    db_session_factory, queue, fake_clock, caplog, error
):
    _seed_settings(db_session_factory, auto_download=False)
    first = _seed_manga(db_session_factory, MD_A)
    failing = _seed_manga(db_session_factory, MD_B)
    last = _seed_manga(db_session_factory, MD_C)
    client = FailingClient({MD_B: error})
    for mangadex_id, chapter_id in [(MD_A, "a1"), (MD_B, "b1"), (MD_C, "c1")]:
        client.add_manga(_meta(mangadex_id, status="completed"), [_chapter(chapter_id, "1")])

    with caplog.at_level(logging.ERROR, logger="services.update_checker"):
        summary = await _checker(client, queue, db_session_factory, fake_clock).run()

    assert summary.failed == [MD_B]
    assert summary.checked == 2
    assert set(_volumes(db_session_factory, first)) == {"1"}
    assert set(_volumes(db_session_factory, last)) == {"1"}
    assert _volumes(db_session_factory, failing) == {}
    assert _manga(db_session_factory, failing).status == "ongoing"
    errors = [record for record in caplog.records if record.levelno == logging.ERROR]
    assert len(errors) == 1
    assert MD_B in errors[0].getMessage()


async def test_manga_missing_on_mangadex_fails_alone(db_session_factory, client, queue, fake_clock, caplog):
    _seed_settings(db_session_factory, auto_download=False)
    _seed_manga(db_session_factory, MD_A)
    present = _seed_manga(db_session_factory, MD_B)
    client.add_manga(_meta(MD_B), [_chapter("b1", "1")])

    with caplog.at_level(logging.ERROR, logger="services.update_checker"):
        summary = await _checker(client, queue, db_session_factory, fake_clock).run()

    assert summary.failed == [MD_A]
    assert set(_volumes(db_session_factory, present)) == {"1"}
    assert any(MD_A in record.getMessage() for record in caplog.records)


# --- Automatic download --------------------------------------------------------


async def test_auto_download_queues_one_job_per_new_volume_and_the_unknown_volume(
    db_session_factory, client, queue, fake_clock
):
    _seed_settings(db_session_factory, auto_download=True)
    manga_id = _seed_manga(
        db_session_factory, MD_A, chapters=[("c1", "1")], volumes=[("1", 1, "downloaded")]
    )
    client.add_manga(
        _meta(MD_A),
        [_chapter("c1", "1"), _chapter("c2", "2"), _chapter("c3", "3"), _chapter("c4", None)],
    )

    summary = await _checker(client, queue, db_session_factory, fake_clock).run()

    assert queue.calls_to("enqueue") == [
        {"manga_id": manga_id, "scope": "one", "volume_label": "2"},
        {"manga_id": manga_id, "scope": "one", "volume_label": "3"},
        {"manga_id": manga_id, "scope": "one", "volume_label": UNKNOWN_VOLUME_LABEL},
    ]
    assert summary.queued == 3


async def test_new_chapters_in_an_existing_unknown_volume_queue_that_volume(
    db_session_factory, client, queue, fake_clock
):
    _seed_settings(db_session_factory, auto_download=True)
    manga_id = _seed_manga(
        db_session_factory,
        MD_A,
        chapters=[("c1", UNKNOWN_VOLUME_LABEL)],
        volumes=[(UNKNOWN_VOLUME_LABEL, 1, "downloaded")],
    )
    client.add_manga(_meta(MD_A), [_chapter("c1", None), _chapter("c2", None, number="2")])

    result = await _checker(client, queue, db_session_factory, fake_clock).check_manga(
        _manga(db_session_factory, manga_id)
    )

    assert result.new_volumes == []
    assert queue.calls_to("enqueue") == [
        {"manga_id": manga_id, "scope": "one", "volume_label": UNKNOWN_VOLUME_LABEL}
    ]
    assert result.queued_volumes == [UNKNOWN_VOLUME_LABEL]
    assert _volumes(db_session_factory, manga_id)[UNKNOWN_VOLUME_LABEL].chapter_count == 2


async def test_auto_download_off_records_new_volumes_without_queuing(
    db_session_factory, client, queue, fake_clock
):
    _seed_settings(db_session_factory, auto_download=False)
    manga_id = _seed_manga(db_session_factory, MD_A)
    client.add_manga(_meta(MD_A), [_chapter("c1", "1"), _chapter("c2", None)])

    summary = await _checker(client, queue, db_session_factory, fake_clock).run()

    assert queue.calls_to("enqueue") == []
    assert summary.queued == 0
    assert summary.new_volumes == 2
    assert set(_volumes(db_session_factory, manga_id)) == {"1", UNKNOWN_VOLUME_LABEL}


async def test_volume_already_queued_is_not_counted_as_queued(db_session_factory, client, queue, fake_clock):
    _seed_settings(db_session_factory, auto_download=True)
    manga_id = _seed_manga(db_session_factory, MD_A)
    client.add_manga(_meta(MD_A), [_chapter("c1", "1")])
    queue.already_queued = True

    result = await _checker(client, queue, db_session_factory, fake_clock).check_manga(
        _manga(db_session_factory, manga_id)
    )

    assert len(queue.calls_to("enqueue")) == 1
    assert result.new_volumes == ["1"]
    assert result.queued_volumes == []


async def test_queue_failure_fails_only_that_manga_and_keeps_its_new_volumes(
    db_session_factory, client, queue, fake_clock
):
    _seed_settings(db_session_factory, auto_download=True)
    manga_id = _seed_manga(db_session_factory, MD_A)
    client.add_manga(_meta(MD_A), [_chapter("c1", "1")])
    queue.fail("enqueue", RuntimeError("queue unavailable"))

    summary = await _checker(client, queue, db_session_factory, fake_clock).run()

    assert summary.failed == [MD_A]
    assert _volumes(db_session_factory, manga_id)["1"].file_state == "missing"


# --- Cover retry ---------------------------------------------------------------


async def test_pending_cover_is_saved_into_the_manga_folder_and_the_flag_cleared(
    db_session_factory, client, queue, fake_clock, tmp_dir
):
    _seed_settings(db_session_factory, library_root=str(tmp_dir), auto_download=False)
    manga_id = _seed_manga(
        db_session_factory, MD_A, cover_retry_pending=True, folder_name="Blue Sky (aaaaaaaa)"
    )
    client.add_manga(_meta(MD_A, cover_file_name="main.png"), [_chapter("c1", "1")])
    client.add_cover_bytes(MD_A, "main.png", b"image")

    result = await _checker(client, queue, db_session_factory, fake_clock).check_manga(
        _manga(db_session_factory, manga_id)
    )

    manga = _manga(db_session_factory, manga_id)
    assert result.cover_saved
    assert (tmp_dir / "Blue Sky (aaaaaaaa)" / "cover.png").read_bytes() == b"image"
    assert manga.cover_path == "Blue Sky (aaaaaaaa)/cover.png"
    assert manga.cover_retry_pending is False
    assert set(_volumes(db_session_factory, manga_id)) == {"1"}


async def test_failed_cover_retry_keeps_the_flag_and_still_records_chapters(
    db_session_factory, client, queue, fake_clock, tmp_dir
):
    _seed_settings(db_session_factory, library_root=str(tmp_dir), auto_download=False)
    manga_id = _seed_manga(db_session_factory, MD_A, cover_retry_pending=True)
    # No cover bytes registered, so the cover download fails.
    client.add_manga(_meta(MD_A), [_chapter("c1", "1")])

    summary = await _checker(client, queue, db_session_factory, fake_clock).run()

    manga = _manga(db_session_factory, manga_id)
    assert summary.failed == []
    assert manga.cover_retry_pending is True
    assert manga.cover_path is None
    assert len(client.calls_to("fetch_cover_bytes")) == 1
    assert set(_volumes(db_session_factory, manga_id)) == {"1"}


async def test_cover_retry_is_skipped_without_a_library_root(db_session_factory, client, queue, fake_clock):
    _seed_settings(db_session_factory, library_root="", auto_download=False)
    manga_id = _seed_manga(db_session_factory, MD_A, cover_retry_pending=True)
    client.add_manga(_meta(MD_A), [_chapter("c1", "1")])
    client.add_cover_bytes(MD_A, "main.jpg", b"image")

    summary = await _checker(client, queue, db_session_factory, fake_clock).run()

    assert summary.failed == []
    assert client.calls_to("fetch_cover_bytes") == []
    assert _manga(db_session_factory, manga_id).cover_retry_pending is True


async def test_cover_is_not_fetched_when_no_retry_is_pending(
    db_session_factory, client, queue, fake_clock, tmp_dir
):
    _seed_settings(db_session_factory, library_root=str(tmp_dir), auto_download=False)
    manga_id = _seed_manga(db_session_factory, MD_A, cover_path="Blue Sky/cover.jpg")
    client.add_manga(_meta(MD_A), [])
    client.add_cover_bytes(MD_A, "main.jpg", b"image")

    await _checker(client, queue, db_session_factory, fake_clock).run()

    assert client.calls_to("fetch_cover_bytes") == []
    assert _manga(db_session_factory, manga_id).cover_path == "Blue Sky/cover.jpg"


# --- Transactions --------------------------------------------------------------


async def test_each_manga_is_written_in_its_own_transaction(db_session_factory, client, queue, fake_clock):
    _seed_settings(db_session_factory, auto_download=False)
    first = _seed_manga(db_session_factory, MD_A)
    second = _seed_manga(db_session_factory, MD_B)
    client.add_manga(_meta(MD_A, status="completed"), [_chapter("a1", "1"), _chapter("a2", "2")])
    client.add_manga(_meta(MD_B, status="completed"), [_chapter("b1", "1")])
    transactions = _track_write_transactions(db_session_factory)

    await _checker(client, queue, db_session_factory, fake_clock).run()

    assert transactions == [{first}, {second}]


async def test_no_transaction_is_open_during_mangadex_calls(
    db_session_factory, db_engine, queue, fake_clock, tmp_dir
):
    _seed_settings(db_session_factory, library_root=str(tmp_dir), auto_download=False)
    _seed_manga(db_session_factory, MD_A, cover_retry_pending=True)
    _seed_manga(db_session_factory, MD_B)
    client = TransactionWatchingClient(db_engine)
    client.add_manga(_meta(MD_A), [_chapter("a1", "1")])
    client.add_manga(_meta(MD_B), [_chapter("b1", "1")])
    client.add_cover_bytes(MD_A, "main.jpg", b"image")

    summary = await _checker(client, queue, db_session_factory, fake_clock).run()

    assert summary.failed == []
    assert [method for method, _ in client.checked_out] == [
        "get_manga",
        "get_chapters",
        "get_external_chapters",
        "fetch_cover_bytes",
        "get_manga",
        "get_chapters",
        "get_external_chapters",
    ]
    assert all(count == 0 for _, count in client.checked_out)


# --- External chapters ---------------------------------------------------------


def _manga_up_client(fake_clock):
    entity = mangadex_entity(
        {
            "id": MANGA_UP_MANGA_ID,
            "type": "manga",
            "attributes": {"title": {"en": "Blue Sky"}, "originalLanguage": "ja", "tags": []},
            "relationships": [],
        }
    )
    mock = MangaDexMock(
        {
            ("GET", f"/manga/{MANGA_UP_MANGA_ID}"): entity,
            ("GET", f"/manga/{MANGA_UP_MANGA_ID}/feed"): feed_route(MANGA_UP_FEED),
        }
    )
    return MangaDexClient("worker", transport=mock.transport, clock=fake_clock)


async def test_a_check_drops_stored_external_chapters_and_queues_nothing(db_session_factory, queue, fake_clock):
    _seed_settings(db_session_factory, auto_download=True)
    # As stored by an add made before external chapters were left out.
    manga_id = _seed_manga(
        db_session_factory,
        MANGA_UP_MANGA_ID,
        chapters=[(item["id"], "1") for item in MANGA_UP_FEED],
        volumes=[("1", 3, "downloaded")],
    )
    client = _manga_up_client(fake_clock)
    try:
        summary = await _checker(client, queue, db_session_factory, fake_clock).run()
    finally:
        await client.aclose()

    assert summary.failed == []
    assert _chapter_ids(db_session_factory, manga_id) == {}
    volumes = _volumes(db_session_factory, manga_id)
    assert list(volumes) == ["1"]
    assert volumes["1"].chapter_count == 0
    assert volumes["1"].file_state == "downloaded"
    assert queue.calls_to("enqueue") == []
    assert _manga(db_session_factory, manga_id).external_chapters_url == MANGA_UP_FIRST_URL


async def test_a_check_keeps_stored_chapters_when_the_external_lookup_fails(
    db_session_factory, client, queue, fake_clock
):
    _seed_settings(db_session_factory, auto_download=False)
    manga_id = _seed_manga(
        db_session_factory, MD_A, chapters=[("a1", "1"), ("ext-1", "1")], volumes=[("1", 2, "missing")]
    )
    external = replace(_chapter("ext-1", "1"), external_url="https://publisher.example/1")
    client.add_manga(_meta(MD_A), [_chapter("a1", "1"), external])
    client.fail("get_external_chapters", MangaDexUnavailableError("MangaDex is down"))

    summary = await _checker(client, queue, db_session_factory, fake_clock).run()

    assert summary.failed == []
    assert _chapter_ids(db_session_factory, manga_id) == {"a1": "1", "ext-1": "1"}
    assert _volumes(db_session_factory, manga_id)["1"].chapter_count == 2


async def test_a_hosted_chapter_is_kept_next_to_an_external_copy(db_session_factory, client, queue, fake_clock):
    _seed_settings(db_session_factory, auto_download=False)
    manga_id = _seed_manga(db_session_factory, MD_A, chapters=[("ext-2", "1")], volumes=[("1", 1, "missing")])
    hosted = _chapter("hosted-2", "1", number="2")
    external = replace(_chapter("ext-2", "1", number="2"), external_url="https://publisher.example/2")
    client.add_manga(_meta(MD_A), [hosted, external])

    await _checker(client, queue, db_session_factory, fake_clock).run()

    assert _chapter_ids(db_session_factory, manga_id) == {"hosted-2": "1"}
    assert _volumes(db_session_factory, manga_id)["1"].chapter_count == 1
    assert _manga(db_session_factory, manga_id).external_chapters_url == "https://publisher.example/2"


async def test_a_check_fills_in_page_counts_of_stored_chapters(db_session_factory, client, queue, fake_clock):
    _seed_settings(db_session_factory, auto_download=True)
    manga_id = _seed_manga(
        db_session_factory, MD_A, chapters=[("c1", "1"), ("c2", "1")], volumes=[("1", 2, "missing")]
    )
    # A count MangaDex stops reporting is kept rather than cleared.
    with session_scope(db_session_factory) as session:
        session.query(Chapter).filter(Chapter.mangadex_chapter_id == "c2").update({"pages": 9})
    client.add_manga(_meta(MD_A), [replace(_chapter("c1", "1"), pages=14), _chapter("c2", "1")])

    summary = await _checker(client, queue, db_session_factory, fake_clock).run()

    with session_scope(db_session_factory) as session:
        pages = {row.mangadex_chapter_id: row.pages for row in session.query(Chapter)}
    assert pages == {"c1": 14, "c2": 9}
    assert summary.failed == []
    assert summary.new_volumes == 0
    assert summary.queued == 0
    assert queue.calls_to("enqueue") == []
    assert _volumes(db_session_factory, manga_id)["1"].chapter_count == 2
