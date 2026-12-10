"""Test doubles for the service protocols in ``services.interfaces``."""
from tests.fakes.clock import FakeClock
from tests.fakes.downloads import (
    FakeConverterRunner,
    FakeDownloaderRunner,
    FakeDownloadQueue,
    FakeFileRegistrar,
)
from tests.fakes.mangadex import FakeCoverCache, FakeMangaDexClient
from tests.fakes.mangadex_http import MangaDexMock, mangadex_collection, mangadex_entity, mangadex_error
from tests.fakes.processes import FakeProcess, ProcessScript, SubprocessRecorder
from tests.fakes.scheduler import FakeScheduler
from tests.fakes.settings import make_settings

__all__ = [
    "FakeClock",
    "FakeConverterRunner",
    "FakeCoverCache",
    "FakeDownloadQueue",
    "FakeDownloaderRunner",
    "FakeFileRegistrar",
    "FakeMangaDexClient",
    "FakeProcess",
    "FakeScheduler",
    "MangaDexMock",
    "ProcessScript",
    "SubprocessRecorder",
    "make_settings",
    "mangadex_collection",
    "mangadex_entity",
    "mangadex_error",
]
