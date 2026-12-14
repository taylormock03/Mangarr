"""Adding one manga: the records it creates, and the outcomes the add page reports."""
import asyncio
import logging
from dataclasses import replace
from datetime import datetime
from pathlib import Path

import pytest
from sqlalchemy import func, select

from models.models import Chapter, DownloadJob, Manga, User, Volume
from services import library_add, library_manage
from services.errors import MangaDexNotFoundError, MangaDexUnavailableError
from services.interfaces import ChapterMeta, MangaMeta, Tag
from services.library_common import UNKNOWN_VOLUME_LABEL
from services.mangadex_client import MangaDexClient
from tests.fakes import FakeDownloadQueue, FakeMangaDexClient, MangaDexMock, make_settings, mangadex_entity
from tests.fixtures.mangadex_feeds import MANGA_UP_FEED, MANGA_UP_FIRST_URL, MANGA_UP_MANGA_ID, feed_route

MANGA_ID = "0f6a2c3e-1b2d-4c5e-8f90-a1b2c3d4e5f6"
OTHER_ID = "9e8d7c6b-5a49-4382-a1b0-c9d8e7f6a5b4"
COVER_FILE = "c0ffee00-1111-2222-3333-444455556666.png"
COVER_BYTES = b"\x89PNG fake cover"


def _meta(manga_id=MANGA_ID, cover_file_name=COVER_FILE):
    return MangaMeta(
        id=manga_id,
        title="Aoi Sora",
        titles={"ja-ro": "Aoi Sora", "en": "Blue Sky", "ja": "青い空"},
        original_language="ja",
        description="Two friends chase the horizon.",
        status="ongoing",
        year=2020,
        authors=["Author A"],
        artists=["Artist B"],
        tags=[Tag(id="tag-1", name="Adventure", group="genre"), Tag(id="tag-2", name="Drama", group="genre")],
        cover_file_name=cover_file_name,
    )


def _chapter(chapter_id, number, volume, language="en", day=1):
    return ChapterMeta(
        id=chapter_id,
        chapter_number=number,
        volume_label=volume,
        title=f"Chapter {number}",
        language=language,
        publish_date=datetime(2024, 1, day),
    )


CHAPTERS = [
    _chapter("ch-1", "1", "1", day=1),
    _chapter("ch-2", "2", "1", day=3),
    _chapter("ch-3", "3", "2", day=5),
    _chapter("ch-4", "4", None, day=7),
    # Another language must not reach the Library.
    _chapter("ch-fr", "1", "1", language="fr", day=2),
]


@pytest.fixture
def settings(tmp_dir):
    return make_settings(library_root=str(tmp_dir / "library"))


@pytest.fixture
def client():
    fake = FakeMangaDexClient()
    fake.add_manga(_meta(), CHAPTERS)
    fake.add_cover_bytes(MANGA_ID, COVER_FILE, COVER_BYTES)
    return fake


@pytest.fixture
def queue():
    return FakeDownloadQueue()


@pytest.fixture
def user(db_session_factory):
    with db_session_factory() as session:
        account = User(username="reader", email="reader@example.com", password_hash="x")
        session.add(account)
        session.commit()
        session.refresh(account)
        session.expunge(account)
        return account


async def _add(ref, user, client, settings, queue, factory):
    return await library_add.add_manga(ref, user, client, settings, queue, session_factory=factory)


def _manga_count(factory):
    with factory() as session:
        return session.scalar(select(func.count()).select_from(Manga))


def _load(factory, manga_id):
    with factory() as session:
        manga = session.get(Manga, manga_id)
        volumes = session.scalars(
            select(Volume).where(Volume.manga_id == manga_id).order_by(Volume.sort_key)
        ).all()
        chapters = session.scalars(
            select(Chapter).where(Chapter.manga_id == manga_id).order_by(Chapter.mangadex_chapter_id)
        ).all()
        session.expunge_all()
        return manga, volumes, chapters


def test_add_manga_is_a_coroutine_rather_than_a_generator():
    # The legacy ingest_manga was a generator nobody iterated, so calling it did nothing.
    assert asyncio.iscoroutinefunction(library_add.add_manga)


async def test_add_creates_the_manga_record_with_its_metadata(db_session_factory, user, client, settings, queue):
    result = await _add(MANGA_ID, user, client, settings, queue, db_session_factory)

    assert result.outcome == library_add.OUTCOME_ADDED
    assert result.added
    assert result.message == "Added to the Library."
    assert result.title == "Blue Sky"

    manga, _, _ = _load(db_session_factory, result.manga_id)
    assert manga is not None
    assert manga.mangadex_id == MANGA_ID
    assert manga.mangadex_url == f"https://mangadex.org/title/{MANGA_ID}"
    assert manga.title == "Blue Sky"
    assert manga.titles == {"ja-ro": "Aoi Sora", "en": "Blue Sky", "ja": "青い空"}
    assert manga.original_language == "ja"
    assert manga.authors == ["Author A"]
    assert manga.artists == ["Artist B"]
    assert manga.tags == ["Adventure", "Drama"]
    assert manga.status == "ongoing"
    assert manga.description == "Two friends chase the horizon."
    assert manga.user_id == user.id
    assert manga.monitored is True
    assert manga.folder_name == "Blue Sky"


async def test_add_creates_volume_and_chapter_records_in_the_preferred_language(
    db_session_factory, user, client, settings, queue
):
    result = await _add(MANGA_ID, user, client, settings, queue, db_session_factory)

    _, volumes, chapters = _load(db_session_factory, result.manga_id)
    assert client.calls_to("get_chapters") == [{"manga_id": MANGA_ID, "language": "en"}]
    assert [(v.volume_label, v.chapter_count, v.file_state) for v in volumes] == [
        ("1", 2, "missing"),
        ("2", 1, "missing"),
        (UNKNOWN_VOLUME_LABEL, 1, "missing"),
    ]
    assert volumes[0].earliest_chapter_at == datetime(2024, 1, 1)
    assert volumes[0].latest_chapter_at == datetime(2024, 1, 3)
    assert [(c.mangadex_chapter_id, c.chapter_number, c.volume_label, c.language) for c in chapters] == [
        ("ch-1", "1", "1", "en"),
        ("ch-2", "2", "1", "en"),
        ("ch-3", "3", "2", "en"),
        ("ch-4", "4", UNKNOWN_VOLUME_LABEL, "en"),
    ]


async def test_add_accepts_a_mangadex_link(db_session_factory, user, client, settings, queue):
    ref = f"https://mangadex.org/title/{MANGA_ID.upper()}/blue-sky"

    result = await _add(ref, user, client, settings, queue, db_session_factory)

    assert result.outcome == library_add.OUTCOME_ADDED
    assert result.mangadex_id == MANGA_ID
    assert _manga_count(db_session_factory) == 1


async def test_duplicate_add_keeps_the_existing_record_unchanged(db_session_factory, user, client, settings, queue):
    first = await _add(MANGA_ID, user, client, settings, queue, db_session_factory)
    before, volumes_before, chapters_before = _load(db_session_factory, first.manga_id)
    client.calls.clear()
    queue.calls.clear()
    # Changed metadata must not leak into the existing record.
    client.add_manga(_meta(), [_chapter("ch-9", "9", "3")])

    second = await _add(f"https://mangadex.org/title/{MANGA_ID}", None, client, settings, queue, db_session_factory)

    assert second.outcome == library_add.OUTCOME_ALREADY_IN_LIBRARY
    assert not second.added
    assert second.manga_id == first.manga_id
    assert second.message == "This manga is already in the Library."
    assert client.calls == []
    assert queue.calls == []
    assert _manga_count(db_session_factory) == 1

    after, volumes_after, chapters_after = _load(db_session_factory, first.manga_id)
    assert (after.user_id, after.updated_at, after.cover_path) == (before.user_id, before.updated_at, before.cover_path)
    assert [v.volume_label for v in volumes_after] == [v.volume_label for v in volumes_before]
    assert [c.mangadex_chapter_id for c in chapters_after] == [c.mangadex_chapter_id for c in chapters_before]


async def test_add_racing_another_add_of_the_same_manga_reports_the_existing_record(
    db_session_factory, user, settings, queue
):
    class RacingClient(FakeMangaDexClient):
        async def get_chapters(self, manga_id, language):
            # The other add commits after this one's duplicate check.
            with db_session_factory() as session:
                rival = Manga(mangadex_id=manga_id, title="Rival")
                session.add(rival)
                session.commit()
                self.rival_id = rival.id
            return await super().get_chapters(manga_id, language)

    client = RacingClient()
    client.add_manga(_meta(), CHAPTERS)
    client.add_cover_bytes(MANGA_ID, COVER_FILE, COVER_BYTES)

    result = await _add(MANGA_ID, user, client, settings, queue, db_session_factory)

    assert result.outcome == library_add.OUTCOME_ALREADY_IN_LIBRARY
    assert result.manga_id == client.rival_id
    assert _manga_count(db_session_factory) == 1
    assert queue.calls == []


async def test_add_of_a_manga_missing_on_mangadex_is_rejected(db_session_factory, user, client, settings, queue):
    result = await _add(OTHER_ID, user, client, settings, queue, db_session_factory)

    assert result.outcome == library_add.OUTCOME_NOT_FOUND
    assert not result.added
    assert result.manga_id is None
    assert result.message == "Manga not found on MangaDex."
    assert _manga_count(db_session_factory) == 0
    assert queue.calls == []
    assert not Path(settings.library_root).exists()


async def test_add_with_no_chapters_in_the_preferred_language_creates_the_record_with_a_notice(
    db_session_factory, user, client, settings, queue
):
    client.add_manga(_meta(), [_chapter("ch-fr", "1", "1", language="fr")])

    result = await _add(MANGA_ID, user, client, settings, queue, db_session_factory)

    assert result.outcome == library_add.OUTCOME_ADDED_NO_CHAPTERS
    assert result.added
    assert result.message == (
        "Added to the Library. No chapters are available yet in the preferred language (en)."
    )
    manga, volumes, chapters = _load(db_session_factory, result.manga_id)
    assert manga.mangadex_id == MANGA_ID
    assert volumes == []
    assert chapters == []
    # Nothing to download, even with automatic download on.
    assert queue.calls == []


async def test_add_saves_the_main_cover_into_the_manga_folder(db_session_factory, user, client, settings, queue):
    result = await _add(MANGA_ID, user, client, settings, queue, db_session_factory)

    manga, _, _ = _load(db_session_factory, result.manga_id)
    assert manga.cover_path == "Blue Sky/cover.png"
    assert manga.cover_retry_pending is False
    assert (Path(settings.library_root) / "Blue Sky" / "cover.png").read_bytes() == COVER_BYTES


async def test_a_second_manga_with_the_same_safe_name_gets_its_own_folder(
    db_session_factory, user, client, settings, queue
):
    client.add_manga(_meta(OTHER_ID), CHAPTERS)
    client.add_cover_bytes(OTHER_ID, COVER_FILE, b"other cover")

    first = await _add(MANGA_ID, user, client, settings, queue, db_session_factory)
    second = await _add(OTHER_ID, user, client, settings, queue, db_session_factory)

    first_manga, _, _ = _load(db_session_factory, first.manga_id)
    second_manga, _, _ = _load(db_session_factory, second.manga_id)
    suffixed = f"Blue Sky ({OTHER_ID[:8]})"
    assert first_manga.folder_name == "Blue Sky"
    assert second_manga.folder_name == suffixed
    assert second_manga.cover_path == f"{suffixed}/cover.png"
    root = Path(settings.library_root)
    assert (root / "Blue Sky" / "cover.png").read_bytes() == COVER_BYTES
    assert (root / suffixed / "cover.png").read_bytes() == b"other cover"


async def test_a_same_named_manga_committed_during_the_add_still_gets_a_separate_folder(
    db_session_factory, user, settings, queue
):
    class RacingClient(FakeMangaDexClient):
        async def get_chapters(self, manga_id, language):
            # The other add commits after this one's duplicate check but before its insert.
            with db_session_factory() as session:
                session.add(Manga(mangadex_id=OTHER_ID, title="Blue Sky", folder_name="Blue Sky"))
                session.commit()
            return await super().get_chapters(manga_id, language)

    client = RacingClient()
    client.add_manga(_meta(), CHAPTERS)
    client.add_cover_bytes(MANGA_ID, COVER_FILE, COVER_BYTES)

    result = await _add(MANGA_ID, user, client, settings, queue, db_session_factory)

    manga, _, _ = _load(db_session_factory, result.manga_id)
    suffixed = f"Blue Sky ({MANGA_ID[:8]})"
    assert manga.folder_name == suffixed
    assert manga.cover_path == f"{suffixed}/cover.png"
    assert manga.cover_retry_pending is False


async def test_concurrent_same_named_adds_never_overwrite_each_others_cover(
    db_session_factory, user, settings, queue
):
    covers = {MANGA_ID: COVER_BYTES, OTHER_ID: b"other cover"}

    class RacingClient(FakeMangaDexClient):
        racing = True

        async def fetch_cover_bytes(self, manga_id, file_name, size=None):
            if self.racing:
                # The other same-named add runs to completion while this add fetches its cover.
                self.racing = False
                await _add(OTHER_ID, user, self, settings, queue, db_session_factory)
            return await super().fetch_cover_bytes(manga_id, file_name, size)

    client = RacingClient()
    for mangadex_id, data in covers.items():
        client.add_manga(_meta(mangadex_id), CHAPTERS)
        client.add_cover_bytes(mangadex_id, COVER_FILE, data)

    await _add(MANGA_ID, user, client, settings, queue, db_session_factory)

    with db_session_factory() as session:
        records = session.execute(select(Manga.mangadex_id, Manga.folder_name, Manga.cover_path)).all()
    assert len({folder for _, folder, _ in records}) == 2
    root = Path(settings.library_root)
    for mangadex_id, _, cover_path in records:
        assert cover_path is not None
        assert (root / cover_path).read_bytes() == covers[mangadex_id]


async def test_an_add_cancelled_during_the_cover_fetch_is_undone(db_session_factory, user, settings, queue):
    fetching = asyncio.Event()

    class StallingClient(FakeMangaDexClient):
        async def fetch_cover_bytes(self, manga_id, file_name, size=None):
            fetching.set()
            # Stands in for a cover fetch still running when the Background_Worker stops.
            await asyncio.Event().wait()

    client = StallingClient()
    client.add_manga(_meta(), CHAPTERS)
    task = asyncio.create_task(_add(MANGA_ID, user, client, settings, queue, db_session_factory))
    await fetching.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert _manga_count(db_session_factory) == 0
    with db_session_factory() as session:
        assert session.scalar(select(func.count()).select_from(Volume)) == 0
        assert session.scalar(select(func.count()).select_from(DownloadJob)) == 0
    assert queue.calls_to("enqueue") == []


async def test_add_avoids_a_folder_on_disk_that_no_manga_owns(db_session_factory, user, client, settings, queue):
    stray = Path(settings.library_root) / "Blue Sky"
    stray.mkdir(parents=True)
    (stray / "notes.txt").write_text("not Mangarr's")

    result = await _add(MANGA_ID, user, client, settings, queue, db_session_factory)

    manga, _, _ = _load(db_session_factory, result.manga_id)
    suffixed = f"Blue Sky ({MANGA_ID[:8]})"
    assert manga.folder_name == suffixed
    assert manga.cover_path == f"{suffixed}/cover.png"
    assert sorted(path.name for path in stray.iterdir()) == ["notes.txt"]


async def test_add_takes_a_numbered_folder_when_the_suffixed_name_is_on_disk_too(
    db_session_factory, user, client, settings, queue
):
    suffixed = f"Blue Sky ({MANGA_ID[:8]})"
    for name in ("Blue Sky", suffixed, f"{suffixed} (2)"):
        (Path(settings.library_root) / name).mkdir(parents=True)

    result = await _add(MANGA_ID, user, client, settings, queue, db_session_factory)

    assert result.outcome == library_add.OUTCOME_ADDED
    manga, _, _ = _load(db_session_factory, result.manga_id)
    assert manga.folder_name == f"{suffixed} (3)"
    assert manga.cover_path == f"{suffixed} (3)/cover.png"


async def test_re_adding_a_manga_deleted_without_its_files_gets_a_new_folder(
    db_session_factory, user, client, settings, queue
):
    first = await _add(MANGA_ID, user, client, settings, queue, db_session_factory)
    library_manage.delete_manga(first.manga_id, delete_files=False, session_factory=db_session_factory)

    second = await _add(MANGA_ID, user, client, settings, queue, db_session_factory)

    manga, _, _ = _load(db_session_factory, second.manga_id)
    assert manga.folder_name == f"Blue Sky ({MANGA_ID[:8]})"


async def test_failed_cover_download_keeps_the_add_and_flags_a_retry(
    db_session_factory, user, client, settings, queue, caplog
):
    client.fail("fetch_cover_bytes", MangaDexNotFoundError("cover gone"))

    with caplog.at_level(logging.WARNING):
        result = await _add(MANGA_ID, user, client, settings, queue, db_session_factory)

    assert result.outcome == library_add.OUTCOME_ADDED
    manga, volumes, _ = _load(db_session_factory, result.manga_id)
    assert manga.cover_path is None
    assert manga.cover_retry_pending is True
    assert len(volumes) == 3
    assert len(queue.calls_to("enqueue")) == 3
    assert any(
        record.levelno == logging.WARNING and MANGA_ID in record.getMessage() for record in caplog.records
    )
    assert not (Path(settings.library_root) / "Blue Sky" / "cover.png").exists()


async def test_manga_without_a_listed_cover_is_flagged_for_a_retry(db_session_factory, user, client, settings, queue):
    client.add_manga(_meta(cover_file_name=None), CHAPTERS)

    result = await _add(MANGA_ID, user, client, settings, queue, db_session_factory)

    manga, _, _ = _load(db_session_factory, result.manga_id)
    assert manga.cover_path is None
    assert manga.cover_retry_pending is True
    assert client.calls_to("fetch_cover_bytes") == []


async def test_automatic_download_queues_every_available_volume(db_session_factory, user, client, settings, queue):
    result = await _add(MANGA_ID, user, client, settings, queue, db_session_factory)

    assert queue.calls_to("enqueue") == [
        {"manga_id": result.manga_id, "scope": "one", "volume_label": "1"},
        {"manga_id": result.manga_id, "scope": "one", "volume_label": "2"},
        {"manga_id": result.manga_id, "scope": "one", "volume_label": UNKNOWN_VOLUME_LABEL},
    ]


async def test_no_volumes_are_queued_when_automatic_download_is_off(db_session_factory, user, client, tmp_dir, queue):
    settings = make_settings(library_root=str(tmp_dir / "library"), auto_download=False)

    result = await _add(MANGA_ID, user, client, settings, queue, db_session_factory)

    assert result.outcome == library_add.OUTCOME_ADDED
    assert queue.calls == []
    _, volumes, _ = _load(db_session_factory, result.manga_id)
    assert len(volumes) == 3


async def test_an_add_that_does_not_queue_downloads_queues_no_volume(db_session_factory, user, client, settings, queue):
    result = await library_add.add_manga(
        MANGA_ID, user, client, settings, queue, queue_downloads=False, session_factory=db_session_factory
    )

    assert result.outcome == library_add.OUTCOME_ADDED
    assert queue.calls == []
    _, volumes, _ = _load(db_session_factory, result.manga_id)
    assert [volume.file_state for volume in volumes] == ["missing", "missing", "missing"]


async def test_failed_queueing_undoes_the_add(db_session_factory, user, client, settings, queue):
    queue.fail("enqueue", RuntimeError("queue unavailable"))

    with pytest.raises(RuntimeError, match="queue unavailable"):
        await _add(MANGA_ID, user, client, settings, queue, db_session_factory)

    assert _manga_count(db_session_factory) == 0
    with db_session_factory() as session:
        assert session.scalar(select(func.count()).select_from(Volume)) == 0
        assert session.scalar(select(func.count()).select_from(Chapter)) == 0
    # A leftover folder would push a retried add onto a suffixed name.
    assert not (Path(settings.library_root) / "Blue Sky").exists()


# --- External chapters -----------------------------------------------------------


def _manga_up_entity():
    return mangadex_entity(
        {
            "id": MANGA_UP_MANGA_ID,
            "type": "manga",
            "attributes": {"title": {"en": "The Apothecary Diaries"}, "originalLanguage": "ja", "tags": []},
            "relationships": [],
        }
    )


async def test_adding_a_manga_whose_chapters_are_all_external_creates_no_volumes(
    db_session_factory, user, settings, queue, fake_clock
):
    mock = MangaDexMock(
        {
            ("GET", f"/manga/{MANGA_UP_MANGA_ID}"): _manga_up_entity(),
            ("GET", f"/manga/{MANGA_UP_MANGA_ID}/feed"): feed_route(MANGA_UP_FEED),
        }
    )
    client = MangaDexClient("worker", transport=mock.transport, clock=fake_clock)
    try:
        result = await _add(MANGA_UP_MANGA_ID, user, client, settings, queue, db_session_factory)
    finally:
        await client.aclose()

    assert result.outcome == library_add.OUTCOME_ADDED_NO_CHAPTERS
    manga, volumes, chapters = _load(db_session_factory, result.manga_id)
    assert volumes == []
    assert chapters == []
    assert queue.calls_to("enqueue") == []
    assert manga.external_chapters_url == MANGA_UP_FIRST_URL


async def test_the_publisher_link_is_the_earliest_external_chapter(db_session_factory, user, client, settings, queue):
    later = replace(_chapter("ext-2", "2", "1"), external_url="https://publisher.example/2")
    earlier = replace(_chapter("ext-1", "1", "1"), external_url="https://publisher.example/1")
    client.add_manga(_meta(), [*CHAPTERS, later, earlier])

    result = await _add(MANGA_ID, user, client, settings, queue, db_session_factory)

    manga, _, chapters = _load(db_session_factory, result.manga_id)
    assert result.outcome == library_add.OUTCOME_ADDED
    assert "ext-1" not in {chapter.mangadex_chapter_id for chapter in chapters}
    assert manga.external_chapters_url == "https://publisher.example/1"


async def test_an_add_keeps_working_when_the_external_chapter_lookup_fails(
    db_session_factory, user, client, settings, queue
):
    client.fail("get_external_chapters", MangaDexUnavailableError("MangaDex is down"))

    result = await _add(MANGA_ID, user, client, settings, queue, db_session_factory)

    assert result.outcome == library_add.OUTCOME_ADDED
    manga, _, _ = _load(db_session_factory, result.manga_id)
    assert manga.external_chapters_url is None


async def test_add_stores_chapter_page_counts(db_session_factory, user, settings, queue):
    fake = FakeMangaDexClient()
    fake.add_manga(_meta(), [replace(_chapter("ch-1", "1", "1"), pages=14), _chapter("ch-2", "2", "1")])
    result = await _add(MANGA_ID, user, fake, settings, queue, db_session_factory)
    _, _, chapters = _load(db_session_factory, result.manga_id)
    assert [(c.mangadex_chapter_id, c.pages) for c in chapters] == [("ch-1", 14), ("ch-2", None)]
