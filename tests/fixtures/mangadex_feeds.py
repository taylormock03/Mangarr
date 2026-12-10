"""Chapter feed items recorded from the MangaDex API, and a mock feed route that serves them.

The Manga UP! items are external chapters: MangaDex lists them with a link to the
publisher's site and either no pages or a one-page "EXTERNAL CHAPTER" placeholder.
"""
from __future__ import annotations

import copy
from typing import Any, Callable

import httpx

from tests.fakes.mangadex_http import mangadex_collection

MANGA_UP_MANGA_ID = "e18fe8c6-f6dc-4f05-8462-7b2083ff9a6c"
MANGA_UP_GROUP_ID = "32908541-c7ec-40d4-b129-d4f0ce85884b"
MANGA_UP_USER_ID = "74d95af1-7492-4fca-bc44-10c9142703e8"
MANGA_UP_FIRST_URL = "https://global.manga-up.com/manga/164/14826"

ONE_PIECE_MANGA_ID = "a1c7c817-4e59-43b7-9365-09675a149a6f"
HOSTED_GROUP_ID = "ed113659-6eca-4006-aeb5-34e5623e2ddb"
HOSTED_USER_ID = "3a4b1060-febe-47a9-9e02-166aeb9fb123"


def _manga_up_relationships() -> list[dict[str, str]]:
    return [
        {"id": MANGA_UP_GROUP_ID, "type": "scanlation_group"},
        {"id": MANGA_UP_MANGA_ID, "type": "manga"},
        {"id": MANGA_UP_USER_ID, "type": "user"},
    ]


EXTERNAL_1_1 = {
    "id": "0409b1fd-d76d-4114-9294-e1ac934fce05",
    "type": "chapter",
    "attributes": {
        "volume": "1",
        "chapter": "1.1",
        "title": "The Curse of the Inner Court",
        "translatedLanguage": "en",
        "externalUrl": MANGA_UP_FIRST_URL,
        "isUnavailable": False,
        "publishAt": "2026-09-08T01:52:37+00:00",
        "readableAt": "2026-09-08T01:52:37+00:00",
        "createdAt": "2026-09-08T01:52:37+00:00",
        "updatedAt": "2026-09-08T01:52:38+00:00",
        "version": 2,
        "pages": 0,
    },
    "relationships": _manga_up_relationships(),
}

EXTERNAL_1_2 = {
    "id": "ec5ff5b5-328b-4adb-b0c9-bbe30cdc4686",
    "type": "chapter",
    "attributes": {
        "volume": "1",
        "chapter": "1.2",
        "title": "The Curse of the Inner Court",
        "translatedLanguage": "en",
        "externalUrl": "https://global.manga-up.com/manga/164/14827",
        "isUnavailable": False,
        "publishAt": "2026-09-08T01:57:27+00:00",
        "readableAt": "2026-09-08T01:52:37+00:00",
        "createdAt": "2026-09-08T01:52:37+00:00",
        "updatedAt": "2026-09-08T01:52:38+00:00",
        "version": 2,
        "pages": 0,
    },
    "relationships": _manga_up_relationships(),
}

# The one-page placeholder the Downloader used to save as a chapter.
EXTERNAL_2_2 = {
    "id": "2841c3a9-d7ee-4a05-9dbc-dffadd146d87",
    "type": "chapter",
    "attributes": {
        "volume": "1",
        "chapter": "2.2",
        "title": "The Mad Scientist",
        "translatedLanguage": "en",
        "externalUrl": "https://global.manga-up.com/manga/164/14831",
        "isUnavailable": False,
        "publishAt": "2026-09-08T02:16:12+00:00",
        "readableAt": "2026-09-08T02:16:12+00:00",
        "createdAt": "2026-09-08T02:16:11+00:00",
        "updatedAt": "2026-09-10T06:50:34+00:00",
        "version": 3,
        "pages": 1,
    },
    "relationships": _manga_up_relationships(),
}

MANGA_UP_FEED = [EXTERNAL_1_1, EXTERNAL_1_2, EXTERNAL_2_2]

HOSTED_ONE_PIECE = {
    "id": "391c1555-36ee-423f-a65d-cb5f8abd5286",
    "type": "chapter",
    "attributes": {
        "volume": None,
        "chapter": "1191",
        "title": "Loki Is Here",
        "translatedLanguage": "en",
        "externalUrl": None,
        "isUnavailable": False,
        "publishAt": "2026-08-25T23:14:12+00:00",
        "readableAt": "2026-08-25T23:14:12+00:00",
        "createdAt": "2026-08-25T15:48:31+00:00",
        "updatedAt": "2026-08-25T23:14:12+00:00",
        "version": 3,
        "pages": 14,
    },
    "relationships": [
        {"id": HOSTED_GROUP_ID, "type": "scanlation_group"},
        {"id": ONE_PIECE_MANGA_ID, "type": "manga"},
        {"id": HOSTED_USER_ID, "type": "user"},
    ],
}


def _hosted_copy_of_2_2() -> dict[str, Any]:
    item = copy.deepcopy(HOSTED_ONE_PIECE)
    item["id"] = "7d2f5a64-1b0e-4c2a-9e43-5f6a8b9c0d11"
    item["attributes"].update(
        {
            "volume": "1",
            "chapter": "2.2",
            "title": "The Mad Scientist",
            "pages": 18,
            # Older than the external copy, so the Downloader's newest-first order puts it second.
            "publishAt": "2026-08-01T10:00:00+00:00",
            "readableAt": "2026-08-01T10:00:00+00:00",
        }
    )
    item["relationships"][1]["id"] = MANGA_UP_MANGA_ID
    return item


# A hosted copy of the same chapter as EXTERNAL_2_2, from a scanlation group.
HOSTED_2_2 = _hosted_copy_of_2_2()


def _is_external(item: dict[str, Any]) -> bool:
    return bool(item["attributes"].get("externalUrl"))


def feed_route(items: list[dict[str, Any]]) -> Callable[[httpx.Request], httpx.Response]:
    """Serve ``items`` as a chapter feed, filtered by includeExternalUrl the way MangaDex does."""
    def handle(request: httpx.Request) -> httpx.Response:
        params = request.url.params
        include = params.get("includeExternalUrl")
        if include == "0":
            selected = [item for item in items if not _is_external(item)]
        elif include == "1":
            selected = [item for item in items if _is_external(item)]
        else:
            selected = list(items)
        offset = int(params.get("offset", 0))
        limit = int(params.get("limit", 100))
        page = selected[offset:offset + limit]
        body = mangadex_collection(page, total=len(selected), offset=offset, limit=limit)
        return httpx.Response(200, json=body)
    return handle
