"""Unit tests for the Search_Service against an in-memory MangaDex_Client."""
import json
import uuid

import pytest
from sqlalchemy import select

from app.validators import ValidationError
from models.models import Manga, User, UserMangaSearch
from services.errors import MangaDexUnavailableError
from services.interfaces import MangaMeta, Tag
from services.search_service import (
    NARROW_SEARCH_MESSAGE,
    NO_MATCHING_AUTHOR_MESSAGE,
    PAGE_SIZE,
    RESULT_WINDOW,
    SearchService,
)
from tests.fakes import FakeMangaDexClient


def make_meta(title, alt_titles=None, authors=(), artists=(), tags=(), status="ongoing"):
    return MangaMeta(
        id=str(uuid.uuid4()),
        title=title,
        titles={"en": title, **(alt_titles or {})},
        original_language="ja",
        description=f"About {title}",
        status=status,
        year=2020,
        authors=list(authors),
        artists=list(artists),
        tags=list(tags),
    )


@pytest.fixture
def client():
    return FakeMangaDexClient()


@pytest.fixture
def service(client, db_session_factory):
    return SearchService(client, db_session_factory)


@pytest.fixture
def user_id(db_session):
    user = User(username="reader", email="reader@example.test", password_hash="x")
    db_session.add(user)
    db_session.commit()
    return user.id


def history_rows(db_session):
    db_session.expire_all()
    return db_session.scalars(select(UserMangaSearch).order_by(UserMangaSearch.id)).all()


class TestTitleSearch:
    async def test_matches_main_and_alternative_titles(self, client, service):
        main = client.add_manga(make_meta("Blue Sky"))
        alternative = client.add_manga(make_meta("Aoi Sora", alt_titles={"ja-ro": "Blue Sky Days"}))
        client.add_manga(make_meta("Red Earth"))

        results = await service.search_title("blue sky")

        assert results.mode == "title"
        assert {item.meta.id for item in results.items} == {main.id, alternative.id}
        assert results.total == 2
        assert results.message is None

    async def test_trims_the_query_and_asks_for_one_page(self, client, service):
        client.add_manga(make_meta("Blue Sky"))

        results = await service.search_title("  Blue  ")

        assert results.query == "Blue"
        assert client.calls_to("search_title") == [
            {"query": "Blue", "offset": 0, "limit": PAGE_SIZE, "tags": None, "statuses": None}
        ]

    async def test_passes_valid_filters_to_the_client(self, client, service):
        client.tags = [Tag(id="tag-action", name="Action", group="genre")]
        wanted = client.add_manga(
            make_meta("Blue Sky", tags=[client.tags[0]], status="completed")
        )
        client.add_manga(make_meta("Blue Sea", status="completed"))

        results = await service.search_title("blue", tags=["tag-action"], statuses=["completed"])

        assert [item.meta.id for item in results.items] == [wanted.id]
        assert client.calls_to("search_title")[0]["tags"] == ["tag-action"]
        assert client.calls_to("search_title")[0]["statuses"] == ["completed"]

    @pytest.mark.parametrize("query", ["", "   ", "x" * 201])
    async def test_rejects_queries_outside_the_length_rule(self, client, service, query):
        with pytest.raises(ValidationError) as caught:
            await service.search_title(query)

        assert caught.value.field == "query"
        assert client.calls_to("search_title") == []

    async def test_marks_results_already_in_the_library(self, client, service, db_session):
        owned = client.add_manga(make_meta("Blue Sky"))
        other = client.add_manga(make_meta("Blue Sea"))
        record = Manga(mangadex_id=owned.id, title=owned.title)
        db_session.add(record)
        db_session.commit()

        results = await service.search_title("blue")

        by_id = {item.meta.id: item for item in results.items}
        assert by_id[owned.id].in_library
        assert by_id[owned.id].library_id == record.id
        assert not by_id[other.id].in_library


class TestAuthorSearch:
    async def test_matches_authors_and_artists(self, client, service):
        written = client.add_manga(make_meta("Blue Sky", authors=["Kana Mori"]))
        drawn = client.add_manga(make_meta("Red Earth", artists=["Kana Mori"]))
        client.add_manga(make_meta("Green Field", authors=["Someone Else"]))

        results = await service.search_author("kana mori")

        assert results.mode == "author"
        assert {item.meta.id for item in results.items} == {written.id, drawn.id}
        assert results.message is None
        assert client.calls_to("search_author") == [
            {"query": "kana mori", "offset": 0, "limit": PAGE_SIZE}
        ]
        assert client.calls_to("search_title") == []

    async def test_no_matching_author_returns_an_empty_list_with_a_message(self, client, service):
        client.add_manga(make_meta("Blue Sky", authors=["Kana Mori"]))

        results = await service.search_author("Nobody Known")

        assert results.items == []
        assert results.total == 0
        assert results.message == NO_MATCHING_AUTHOR_MESSAGE

    async def test_an_empty_title_search_has_no_author_message(self, client, service):
        results = await service.search_title("Nothing Here")

        assert results.items == []
        assert results.message is None

    async def test_rejects_an_empty_query(self, client, service):
        with pytest.raises(ValidationError):
            await service.search_author("  ")

        assert client.calls_to("search_author") == []


class TestPaging:
    @pytest.fixture
    def many(self, client):
        return [client.add_manga(make_meta(f"Series {n:02d}")) for n in range(45)]

    async def test_first_page_holds_twenty_results(self, service, many):
        results = await service.search_title("series")

        assert len(results.items) == PAGE_SIZE
        assert (results.page, results.offset, results.limit, results.total) == (1, 0, PAGE_SIZE, 45)
        assert not results.has_previous
        assert results.has_next

    async def test_later_pages_use_the_matching_offset(self, client, service, many):
        second = await service.search_title("series", page=2)
        third = await service.search_title("series", page=3)

        assert [call["offset"] for call in client.calls_to("search_title")] == [20, 40]
        assert [item.meta.id for item in second.items] == [meta.id for meta in many[20:40]]
        assert [item.meta.id for item in third.items] == [meta.id for meta in many[40:]]
        assert second.has_previous and second.has_next
        assert third.has_previous and not third.has_next

    async def test_author_search_pages_the_same_way(self, client, service):
        for n in range(25):
            client.add_manga(make_meta(f"Work {n}", authors=["Kana Mori"]))

        results = await service.search_author("Kana Mori", page=2)

        assert client.calls_to("search_author")[0]["offset"] == PAGE_SIZE
        assert len(results.items) == 5

    async def test_last_page_inside_the_window_reaches_mangadex(self, client, service, many):
        last_page = RESULT_WINDOW // PAGE_SIZE

        results = await service.search_title("series", page=last_page)

        assert client.calls_to("search_title")[0]["offset"] + PAGE_SIZE == RESULT_WINDOW
        assert results.message is None
        assert not results.has_next

    async def test_page_past_the_window_is_empty_with_a_narrow_message(self, client, service, many):
        results = await service.search_title("series", page=RESULT_WINDOW // PAGE_SIZE + 1)

        assert results.items == []
        assert results.message == NARROW_SEARCH_MESSAGE
        assert not results.has_next
        assert client.calls_to("search_title") == []

    @pytest.mark.parametrize("page", [0, -1])
    async def test_rejects_pages_below_one(self, client, service, page):
        with pytest.raises(ValidationError) as caught:
            await service.search_title("series", page=page)

        assert caught.value.field == "page"


class TestHistory:
    async def test_title_search_records_query_filters_and_count(
        self, client, service, user_id, db_session
    ):
        client.tags = [Tag(id="tag-action", name="Action", group="genre")]
        client.add_manga(make_meta("Blue Sky", tags=[client.tags[0]]))
        client.add_manga(make_meta("Blue Sea", tags=[client.tags[0]]))

        await service.search_title(
            " Blue ", tags=["tag-action"], statuses=["ongoing"], user_id=user_id
        )

        [row] = history_rows(db_session)
        assert row.user_id == user_id
        assert row.search_query == "Blue"
        assert json.loads(row.filters_applied) == {
            "mode": "title",
            "tags": ["tag-action"],
            "statuses": ["ongoing"],
        }
        assert row.results_count == 2
        assert row.created_at is not None

    async def test_author_search_records_its_mode(self, client, service, user_id, db_session):
        client.add_manga(make_meta("Blue Sky", authors=["Kana Mori"]))

        await service.search_author("Kana Mori", user_id=user_id)

        [row] = history_rows(db_session)
        assert json.loads(row.filters_applied)["mode"] == "author"
        assert row.results_count == 1

    async def test_empty_author_result_is_recorded_with_zero(self, service, user_id, db_session):
        await service.search_author("Nobody Known", user_id=user_id)

        [row] = history_rows(db_session)
        assert row.results_count == 0

    async def test_count_is_the_total_not_the_page_size(self, client, service, user_id, db_session):
        for n in range(30):
            client.add_manga(make_meta(f"Series {n}"))

        await service.search_title("series", page=2, user_id=user_id)

        [row] = history_rows(db_session)
        assert row.results_count == 30

    async def test_nothing_is_recorded_without_a_user(self, client, service, db_session):
        client.add_manga(make_meta("Blue Sky"))

        await service.search_title("Blue")

        assert history_rows(db_session) == []

    async def test_failed_search_is_not_recorded(self, client, service, user_id, db_session):
        client.fail("search_title", MangaDexUnavailableError("down"))

        with pytest.raises(MangaDexUnavailableError):
            await service.search_title("Blue", user_id=user_id)

        assert history_rows(db_session) == []

    async def test_rejected_query_is_not_recorded(self, service, user_id, db_session):
        with pytest.raises(ValidationError):
            await service.search_title("", user_id=user_id)

        assert history_rows(db_session) == []

    async def test_page_past_the_window_is_not_recorded(self, service, user_id, db_session):
        await service.search_title("Blue", page=RESULT_WINDOW // PAGE_SIZE + 1, user_id=user_id)

        assert history_rows(db_session) == []
