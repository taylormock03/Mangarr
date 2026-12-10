"""The launcher that runs mangadex-downloader with external chapters left out of its chapter feed."""
import inspect

import pytest
from mangadex_downloader import chapter as downloader_chapter
from mangadex_downloader import cli as downloader_cli

from services import downloader_launcher
from services.downloader_launcher import FALLBACK_WARNING
from tests.fixtures.mangadex_feeds import (
    EXTERNAL_1_1,
    EXTERNAL_2_2,
    HOSTED_2_2,
    HOSTED_GROUP_ID,
    MANGA_UP_MANGA_ID,
)


@pytest.fixture
def feed(monkeypatch):
    """Stand in for the Downloader's paged feed request with the items a test puts in the list."""
    items = []
    calls = []

    def iter_chapters_feed(manga_id, lang=None):
        calls.append((manga_id, lang))
        yield from items

    monkeypatch.setattr(downloader_chapter, "iter_chapters_feed", iter_chapters_feed)
    return items, calls


def _first_copy_per_chapter(items):
    # The Downloader keeps the first copy of each volume:chapter it sees and skips the rest.
    kept = {}
    for item in items:
        attributes = item["attributes"]
        kept.setdefault(f"{attributes['volume']}:{attributes['chapter']}", item["id"])
    return kept


def test_the_installed_downloader_still_has_the_chapter_feed_function():
    parameters = list(inspect.signature(downloader_chapter.iter_chapters_feed).parameters)

    assert parameters[:2] == ["manga_id", "lang"]


def test_the_hosted_copy_wins_when_a_newer_external_copy_of_the_chapter_exists(feed):
    items, calls = feed
    # The Downloader asks for the newest copy first, so the external one comes first.
    items.extend([EXTERNAL_2_2, HOSTED_2_2])

    assert downloader_launcher.install() is True
    served = list(downloader_chapter.iter_chapters_feed(MANGA_UP_MANGA_ID, "en"))

    assert served == [HOSTED_2_2]
    assert calls == [(MANGA_UP_MANGA_ID, "en")]
    assert _first_copy_per_chapter(served) == {"1:2.2": HOSTED_2_2["id"]}


def test_hosted_chapters_of_a_group_with_external_ones_are_kept(feed):
    items, _ = feed
    external = {
        **EXTERNAL_1_1,
        "relationships": [{"id": HOSTED_GROUP_ID, "type": "scanlation_group"}],
    }
    items.extend([external, HOSTED_2_2])

    downloader_launcher.install()

    assert list(downloader_chapter.iter_chapters_feed(MANGA_UP_MANGA_ID, "en")) == [HOSTED_2_2]


def test_the_downloader_runs_unchanged_and_warns_when_the_feed_function_is_missing(monkeypatch, capsys):
    monkeypatch.delattr(downloader_chapter, "iter_chapters_feed")
    received = []
    monkeypatch.setattr(downloader_cli, "main", received.append)

    downloader_launcher.main(["x"])

    assert received == [["x"]]
    assert not hasattr(downloader_chapter, "iter_chapters_feed")
    assert FALLBACK_WARNING in capsys.readouterr().err


def test_the_launcher_hands_its_arguments_to_the_downloader_cli(feed, monkeypatch):
    received = []
    monkeypatch.setattr(downloader_cli, "main", received.append)
    argv = [f"https://mangadex.org/title/{MANGA_UP_MANGA_ID}", "--language", "en"]

    downloader_launcher.main(argv)

    assert received == [argv]
