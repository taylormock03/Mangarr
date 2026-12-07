"""Search pages are served only while offset plus page size stays inside the MangaDex result window."""
import asyncio
import uuid

import pytest
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from services.interfaces import MangaMeta
from services.search_service import (
    NARROW_SEARCH_MESSAGE,
    PAGE_SIZE,
    RESULT_WINDOW,
    SearchService,
    within_window,
)
from tests.fakes import FakeMangaDexClient

QUERY = "Moon"
LAST_PAGE_IN_WINDOW = RESULT_WINDOW // PAGE_SIZE

# More matches than the window holds, so an empty page past the ceiling cannot come from running out of data.
CATALOGUE = {
    meta.id: meta
    for meta in (
        MangaMeta(
            id=str(uuid.UUID(int=index + 1)),
            title=f"Moon {index:05d}",
            titles={"en": f"Moon {index:05d}"},
            original_language="ja",
            description="",
            status="ongoing",
            year=None,
            authors=["Moon Writer"],
        )
        for index in range(RESULT_WINDOW + 2 * PAGE_SIZE)
    )
}
CATALOGUE_ORDER = list(CATALOGUE.values())

# Clustered around the last page inside the window, where an off-by-one would show.
pages = st.one_of(
    st.integers(min_value=1, max_value=5),
    st.integers(min_value=LAST_PAGE_IN_WINDOW - 5, max_value=LAST_PAGE_IN_WINDOW + 5),
    st.integers(min_value=1, max_value=2 * LAST_PAGE_IN_WINDOW),
    st.integers(min_value=1, max_value=10**9),
)


@given(
    offset=st.one_of(
        st.integers(min_value=RESULT_WINDOW - 250, max_value=RESULT_WINDOW + 50),
        st.integers(min_value=0, max_value=5 * RESULT_WINDOW),
    ),
    size=st.integers(min_value=1, max_value=200),
)
def test_window_admits_a_page_only_when_offset_plus_size_fits(offset, size):
    assert within_window(offset, size) == (offset + size <= RESULT_WINDOW)


def _client():
    client = FakeMangaDexClient()
    client.manga = CATALOGUE
    return client


async def _search(service, mode, page):
    if mode == "title":
        return await service.search_title(QUERY, page)
    return await service.search_author(QUERY, page)


# One database per test: creating a file per example is slow on this mount.
@pytest.mark.parametrize("mode", ["title", "author"])
@settings(suppress_health_check=[HealthCheck.function_scoped_fixture], deadline=None)
@given(page=pages)
def test_page_served_only_inside_window_and_empty_beyond(db_session_factory, mode, page):
    client = _client()
    service = SearchService(client, db_session_factory)

    results = asyncio.run(_search(service, mode, page))

    offset = (page - 1) * PAGE_SIZE
    calls = client.calls_to(f"search_{mode}")
    assert results.page == page
    if offset + PAGE_SIZE <= RESULT_WINDOW:
        assert [(call["offset"], call["limit"]) for call in calls] == [(offset, PAGE_SIZE)]
        assert [item.meta for item in results.items] == CATALOGUE_ORDER[offset:offset + PAGE_SIZE]
        assert len(results.items) == PAGE_SIZE
        assert results.message is None
    else:
        # MangaDex rejects such requests, so none may be sent.
        assert calls == []
        assert results.items == []
        assert results.message == NARROW_SEARCH_MESSAGE
        assert not results.has_next
    # A next-page link must never lead past the ceiling.
    if results.has_next:
        assert results.offset + 2 * results.limit <= RESULT_WINDOW
