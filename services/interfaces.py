"""Shared data shapes and service contracts.

Each feature track implements or consumes these, so tracks can be built and
tested against fakes without importing each other's modules.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable, Literal, Protocol, Sequence, runtime_checkable

if TYPE_CHECKING:
    # Type-only so this module never pulls SQLAlchemy models into a process that does not need them.
    from models.models import DownloadJob, Manga


# --- MangaDex data -----------------------------------------------------------


@dataclass(frozen=True)
class Tag:
    id: str
    name: str
    group: str


@dataclass(frozen=True)
class MangaMeta:
    id: str
    title: str
    # Language code -> title, covering the main title and the alternative titles.
    titles: dict[str, str]
    original_language: str | None
    description: str
    status: str | None
    year: int | None
    authors: list[str] = field(default_factory=list)
    artists: list[str] = field(default_factory=list)
    tags: list[Tag] = field(default_factory=list)
    cover_file_name: str | None = None
    # Languages MangaDex has chapters in, hosted or external; None when MangaDex did not say.
    available_languages: tuple[str, ...] | None = None

    @property
    def mangadex_url(self) -> str:
        return f"https://mangadex.org/title/{self.id}"


@dataclass(frozen=True)
class ChapterMeta:
    id: str
    chapter_number: str | None
    # None when MangaDex reports no volume; grouping assigns those to the Unknown_Volume.
    volume_label: str | None
    title: str | None
    language: str
    publish_date: datetime | None
    # Set when the chapter is published on the publisher's site, which the Downloader cannot fetch.
    external_url: str | None = None
    group_ids: tuple[str, ...] = ()
    pages: int | None = None


@dataclass(frozen=True)
class CoverMeta:
    id: str
    manga_id: str
    file_name: str
    volume_label: str | None
    locale: str | None


@dataclass(frozen=True)
class SearchPage:
    items: list[MangaMeta]
    total: int
    offset: int
    limit: int


# --- Local state -------------------------------------------------------------


@dataclass(frozen=True)
class SettingsSnapshot:
    """Read-only copy of the App_Settings row, safe to hold outside a DB session."""

    default_format: str
    preferred_language: str
    title_preference: str
    library_root: str
    check_interval: int
    auto_download: bool
    image_quality: str
    revision: int
    # Defaults keep snapshots built before these settings existed valid.
    log_level: str = "info"
    log_max_size_mb: int = 4
    log_file_count: int = 5


@dataclass(frozen=True)
class WorkerStatus:
    online: bool
    last_seen_at: datetime | None
    current_activity: str | None


@dataclass(frozen=True)
class DownloaderResult:
    # None when the process was killed before it reported an exit status.
    returncode: int | None
    # Last lines of error output with control characters removed.
    error_output: str = ""
    timed_out: bool = False
    terminated: bool = False


DownloadScope = Literal["one", "missing", "all", "convert"]
CancelOutcome = Literal["cancelled", "cancel_requested"]


# --- Service contracts -------------------------------------------------------


@runtime_checkable
class MangaDexClientProtocol(Protocol):
    async def search_title(
        self,
        query: str,
        offset: int,
        limit: int,
        tags: list[str] | None = None,
        statuses: list[str] | None = None,
    ) -> SearchPage: ...

    async def search_author(self, query: str, offset: int, limit: int) -> SearchPage: ...

    async def get_manga(self, manga_id: str) -> MangaMeta: ...

    async def get_chapters(self, manga_id: str, language: str) -> list[ChapterMeta]: ...

    async def get_external_chapters(self, manga_id: str, language: str) -> list[ChapterMeta]: ...

    async def count_hosted_chapters(self, manga_id: str, language: str) -> int: ...

    async def get_covers(self, manga_id: str) -> list[CoverMeta]: ...

    # size None fetches the original image; 256 or 512 fetches that MangaDex thumbnail.
    async def fetch_cover_bytes(
        self, manga_id: str, file_name: str, size: int | None = None
    ) -> bytes: ...

    async def list_tags(self) -> list[Tag]: ...


@runtime_checkable
class CoverCacheProtocol(Protocol):
    # Returns the cached file, or None so the caller can serve the placeholder.
    async def get_thumbnail(self, manga_id: str, file_name: str) -> Path | None: ...


@runtime_checkable
class DownloadQueueProtocol(Protocol):
    # Returns the new job id, or None when every requested volume is already queued or running.
    async def enqueue(
        self, manga_id: int, scope: DownloadScope, volume_label: str | None = None
    ) -> int | None: ...

    async def cancel(self, job_id: int) -> CancelOutcome: ...

    async def retry(self, job_id: int) -> None: ...


@runtime_checkable
class DownloaderRunnerProtocol(Protocol):
    async def run(
        self,
        manga: Manga,
        settings: SettingsSnapshot,
        volume_range: tuple[str, str] | None = None,
        # Scanlation group ids the Downloader skips for this run only.
        group_blacklist: Sequence[str] = (),
        # Called with each cleaned line of Downloader output, e.g. to track progress.
        on_line: Callable[[str], None] | None = None,
    ) -> DownloaderResult: ...

    def terminate(self) -> None: ...


@runtime_checkable
class ConverterRunnerProtocol(Protocol):
    # Returns the converted file; raises ConversionError and keeps the EPUB on failure.
    async def convert(self, epub_path: Path, target_format: str) -> Path: ...

    # Writes a converted copy to output and keeps the source; raises ConversionError on failure.
    async def convert_copy(self, source: Path, target_format: str, output: Path) -> Path: ...

    async def embed_cover(self, file_path: Path, cover_path: Path) -> None: ...


@runtime_checkable
class FileRegistrarProtocol(Protocol):
    # Returns the files linked by this call so the caller can convert them.
    def register_files(self, manga: Manga, job: DownloadJob | None = None) -> list[Path]: ...

    def refresh_file_states(self, manga: Manga) -> None: ...


@runtime_checkable
class SchedulerProtocol(Protocol):
    def start(self, interval_hours: int) -> None: ...

    def reschedule(self, hours: int) -> None: ...

    # scope is a local manga id, or None for every Monitored manga.
    async def run_now(self, scope: int | None = None) -> None: ...

    def shutdown(self) -> None: ...


# --- Containers --------------------------------------------------------------


@dataclass
class AppServices:
    """Everything create_app() needs; holds only web-safe services."""

    mangadex_client: MangaDexClientProtocol
    cover_cache: CoverCacheProtocol
    download_queue: DownloadQueueProtocol
    # The services.worker_requests module, or a stand-in with the same functions.
    worker_requests: Any


@dataclass
class WorkerContext:
    """Everything the Background_Worker runner needs, built once at worker start."""

    config: Any
    mangadex_client: MangaDexClientProtocol
    # Worker side of the Download_Manager (claim, run, recover).
    download_manager: Any
    downloader: DownloaderRunnerProtocol
    converter: ConverterRunnerProtocol
    file_registrar: FileRegistrarProtocol
    update_checker: Any
    scheduler: SchedulerProtocol
    # Injected so tests can drive the poll loop without real sleeps.
    clock: Any = None
