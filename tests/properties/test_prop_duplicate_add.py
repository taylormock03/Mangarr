"""Adding a manga that is already in the Library leaves the one existing record untouched."""
import asyncio
import shutil
from datetime import datetime, timedelta

from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st
from sqlalchemy import delete, func, select

from models.models import Base, Chapter, Manga, User, Volume
from services.interfaces import ChapterMeta, MangaMeta, Tag
from services.library_add import OUTCOME_ALREADY_IN_LIBRARY, add_manga
from services.library_common import UNKNOWN_VOLUME_LABEL
from tests.fakes import FakeDownloadQueue, FakeMangaDexClient, make_settings

LANGUAGE = "en"

_text = st.text(st.characters(blacklist_categories=("Cs", "Cc")), max_size=30)
_languages = st.sampled_from(["en", "ja", "ja-ro", "ko", "zh"])
_tags = st.lists(
    st.builds(Tag, id=st.uuids().map(str), name=_text, group=st.sampled_from(["genre", "theme"])),
    max_size=3,
)
_volume_labels = st.one_of(st.none(), st.sampled_from(["1", "2", "02", "10.5", "Special"]))
_BASE_DATE = datetime(2020, 1, 1)


def _metadata(mangadex_id):
    return st.builds(
        MangaMeta,
        id=st.just(mangadex_id),
        title=_text,
        titles=st.dictionaries(_languages, _text, max_size=3),
        original_language=st.none() | _languages,
        description=_text,
        status=st.sampled_from([None, "ongoing", "completed", "hiatus", "cancelled"]),
        year=st.none() | st.integers(min_value=1950, max_value=2030),
        authors=st.lists(_text, max_size=2),
        artists=st.lists(_text, max_size=2),
        tags=_tags,
        cover_file_name=st.sampled_from([None, "main.jpg", "main.png"]),
    )


@st.composite
def _chapters(draw):
    labels = draw(st.lists(_volume_labels, max_size=8))
    return [
        ChapterMeta(
            id=draw(st.uuids().map(str)),
            chapter_number=str(index + 1),
            volume_label=label,
            title=draw(st.none() | _text),
            language=draw(st.sampled_from([LANGUAGE, LANGUAGE, "fr"])),
            publish_date=_BASE_DATE + timedelta(days=draw(st.integers(min_value=0, max_value=900))),
        )
        for index, label in enumerate(labels)
    ]


def _refs(mangadex_id):
    # Every accepted spelling of the same manga must hit the same record.
    return st.sampled_from(
        [
            mangadex_id,
            mangadex_id.upper(),
            f"  {mangadex_id}\n",
            f"https://mangadex.org/title/{mangadex_id}",
            f"https://mangadex.org/title/{mangadex_id}/some-title-slug",
        ]
    )


@st.composite
def _scenarios(draw):
    mangadex_id = str(draw(st.uuids()))
    return {
        "mangadex_id": mangadex_id,
        "first_ref": draw(_refs(mangadex_id)),
        "second_ref": draw(_refs(mangadex_id)),
        "first_meta": draw(_metadata(mangadex_id)),
        # MangaDex may have changed by the second add; the stored record must not follow it.
        "second_meta": draw(_metadata(mangadex_id)),
        "first_chapters": draw(_chapters()),
        "second_chapters": draw(_chapters()),
        "has_cover": draw(st.booleans()),
        "auto_download": draw(st.booleans()),
        "second_user": draw(st.sampled_from(["same", "other", "none"])),
        "concurrent": draw(st.booleans()),
    }


class _InterleavingClient(FakeMangaDexClient):
    async def get_manga(self, manga_id):
        # Lets a second add pass its duplicate pre-check before the first one has inserted.
        await asyncio.sleep(0)
        return await super().get_manga(manga_id)


def _reset(factory):
    with factory.begin() as session:
        for table in reversed(Base.metadata.sorted_tables):
            session.execute(delete(table))
        first = User(username="first", email="first@example.com", password_hash="x")
        other = User(username="other", email="other@example.com", password_hash="x")
        session.add_all([first, other])
        session.flush()
        return first.id, other.id


def _library_rows(factory):
    with factory() as session:
        return {
            table.name: session.execute(select(table).order_by(*table.primary_key.columns)).all()
            for table in (Manga.__table__, Volume.__table__, Chapter.__table__)
        }


def _record_count(factory, mangadex_id):
    with factory() as session:
        return session.scalar(select(func.count()).select_from(Manga).where(Manga.mangadex_id == mangadex_id))


def _serve(client, meta, chapters, has_cover):
    client.add_manga(meta, chapters)
    if has_cover and meta.cover_file_name:
        client.add_cover_bytes(meta.id, meta.cover_file_name, b"cover")


# One database per test, emptied per example: creating a file per example is slow on this mount.
@settings(suppress_health_check=[HealthCheck.function_scoped_fixture], deadline=None)
@given(scenario=_scenarios())
def test_second_add_reports_existing_record_and_changes_nothing(db_session_factory, tmp_dir, scenario):
    first_user, other_user = _reset(db_session_factory)
    # Folders from earlier examples belong to no record once the database is emptied, and adds avoid those.
    shutil.rmtree(tmp_dir / "library", ignore_errors=True)
    second_user = {"same": first_user, "other": other_user, "none": None}[scenario["second_user"]]
    snapshot = make_settings(
        library_root=str(tmp_dir / "library"),
        preferred_language=LANGUAGE,
        auto_download=scenario["auto_download"],
    )
    mangadex_id = scenario["mangadex_id"]
    queue = FakeDownloadQueue()

    if scenario["concurrent"]:
        client = _InterleavingClient()
        _serve(client, scenario["first_meta"], scenario["first_chapters"], scenario["has_cover"])

        async def both():
            return await asyncio.gather(
                add_manga(scenario["first_ref"], first_user, client, snapshot, queue,
                          session_factory=db_session_factory),
                add_manga(scenario["second_ref"], second_user, client, snapshot, queue,
                          session_factory=db_session_factory),
            )

        results = asyncio.run(both())
        added = [result for result in results if result.added]
        duplicates = [result for result in results if result.outcome == OUTCOME_ALREADY_IN_LIBRARY]
        assert len(added) == 1 and len(duplicates) == 1, [result.outcome for result in results]
        first, second = added[0], duplicates[0]
        winner_user = first_user if results[0].added else second_user
        enqueued_before_second = None
    else:
        client = FakeMangaDexClient()
        _serve(client, scenario["first_meta"], scenario["first_chapters"], scenario["has_cover"])
        first = asyncio.run(add_manga(scenario["first_ref"], first_user, client, snapshot, queue,
                                      session_factory=db_session_factory))
        assert first.added
        winner_user = first_user
        rows_after_first = _library_rows(db_session_factory)
        enqueued_before_second = len(queue.calls_to("enqueue"))

        client = FakeMangaDexClient()
        _serve(client, scenario["second_meta"], scenario["second_chapters"], scenario["has_cover"])
        second = asyncio.run(add_manga(scenario["second_ref"], second_user, client, snapshot, queue,
                                       session_factory=db_session_factory))
        assert _library_rows(db_session_factory) == rows_after_first

    assert second.outcome == OUTCOME_ALREADY_IN_LIBRARY
    assert not second.added
    assert second.mangadex_id == mangadex_id
    assert second.manga_id == first.manga_id
    assert _record_count(db_session_factory, mangadex_id) == 1
    # Counts as one add's worth: a losing concurrent insert must have left nothing behind.
    labels = {
        chapter.volume_label or UNKNOWN_VOLUME_LABEL
        for chapter in scenario["first_chapters"]
        if chapter.language == LANGUAGE
    }
    rows = _library_rows(db_session_factory)
    assert len(rows["volumes"]) == len(labels)
    assert len(rows["chapters"]) == sum(c.language == LANGUAGE for c in scenario["first_chapters"])
    assert [row.user_id for row in rows["manga"]] == [winner_user]
    enqueued = queue.calls_to("enqueue")
    assert {call["manga_id"] for call in enqueued} <= {first.manga_id}
    if enqueued_before_second is not None:
        assert len(enqueued) == enqueued_before_second
