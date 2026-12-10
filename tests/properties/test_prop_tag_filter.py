"""Every manga returned by a tag-filtered title search carries all of the selected tags."""
import asyncio

import httpx
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from services.mangadex_client import MangaDexClient
from services.search_service import SearchService
from tests.fakes import FakeClock, MangaDexMock, mangadex_collection

QUERY = "Moon"


def _tag_json(tag_id):
    return {
        "id": tag_id,
        "type": "tag",
        "attributes": {"name": {"en": f"Tag {tag_id[:8]}"}, "group": "genre"},
    }


def _manga_json(manga_id, title, tag_ids):
    return {
        "id": manga_id,
        "type": "manga",
        "attributes": {
            "title": {"en": title},
            "altTitles": [],
            "description": {},
            "originalLanguage": "ja",
            "status": "ongoing",
            "year": None,
            "tags": [_tag_json(tag_id) for tag_id in tag_ids],
        },
        "relationships": [],
    }


def _manga_route(catalogue):
    """Answers /manga the way MangaDex does, so the filter result depends on what the client sends."""

    def handle(request):
        params = request.url.params
        wanted = set(params.get_list("includedTags[]"))
        # MangaDex treats an omitted mode as AND.
        mode = params.get("includedTagsMode", "AND")
        needle = params.get("title", "").casefold()
        matches = []
        for manga_id, title, tag_ids in catalogue:
            carried = set(tag_ids)
            if wanted and not (wanted <= carried if mode == "AND" else wanted & carried):
                continue
            if needle in title.casefold():
                matches.append(_manga_json(manga_id, title, tag_ids))
        offset = int(params["offset"])
        limit = int(params["limit"])
        body = mangadex_collection(
            matches[offset:offset + limit], total=len(matches), offset=offset, limit=limit
        )
        return httpx.Response(200, json=body)

    return handle


@st.composite
def catalogues_and_selections(draw):
    tag_pool = draw(st.lists(st.uuids().map(str), min_size=1, max_size=8, unique=True))
    # Enough manga for some searches to span more than one page.
    manga_ids = draw(st.lists(st.uuids().map(str), max_size=45, unique=True))
    catalogue = [
        (manga_id, f"Moon {index}", draw(st.lists(st.sampled_from(tag_pool), max_size=len(tag_pool), unique=True)))
        for index, manga_id in enumerate(manga_ids)
    ]
    selected = draw(st.lists(st.sampled_from(tag_pool), min_size=1, max_size=len(tag_pool), unique=True))
    return tag_pool, catalogue, selected


async def _all_pages(service, selected):
    items = []
    page = 1
    while True:
        results = await service.search_title(QUERY, page, tags=selected)
        items.extend(results.items)
        if not results.has_next:
            return items
        page += 1


async def _search(tag_pool, catalogue, selected, session_factory):
    mock = MangaDexMock(
        {
            ("GET", "/manga/tag"): mangadex_collection([_tag_json(tag_id) for tag_id in tag_pool]),
            ("GET", "/manga"): _manga_route(catalogue),
        }
    )
    client = MangaDexClient("web", transport=mock.transport, clock=FakeClock())
    try:
        return await _all_pages(SearchService(client, session_factory), selected)
    finally:
        await client.aclose()


# One database per test: creating a file per example is slow on this mount.
@settings(suppress_health_check=[HealthCheck.function_scoped_fixture], deadline=None)
@given(case=catalogues_and_selections())
def test_tag_filtered_search_returns_only_manga_with_every_selected_tag(db_session_factory, case):
    tag_pool, catalogue, selected = case

    items = asyncio.run(_search(tag_pool, catalogue, selected, db_session_factory))

    for item in items:
        assert set(selected) <= {tag.id for tag in item.meta.tags}
    # Guards against a search that passes by returning nothing.
    expected = {manga_id for manga_id, _, tag_ids in catalogue if set(selected) <= set(tag_ids)}
    assert [item.meta.id for item in items] == [
        manga_id for manga_id, _, _ in catalogue if manga_id in expected
    ]
