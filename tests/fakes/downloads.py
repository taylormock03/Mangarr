"""Fakes for the download queue, the Downloader and Converter runners and the file registrar."""
from __future__ import annotations

import asyncio
import inspect
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable, Sequence

from services.interfaces import CancelOutcome, DownloaderResult, DownloadScope, SettingsSnapshot
from tests.fakes._recorder import Recorder

if TYPE_CHECKING:
    from models.models import DownloadJob, Manga


class FakeDownloadQueue(Recorder):
    def __init__(self) -> None:
        super().__init__()
        self._next_id = 1
        # Set True to answer as if every requested volume were already queued or running.
        self.already_queued = False
        self.cancel_outcome: CancelOutcome = "cancelled"

    async def enqueue(
        self, manga_id: int, scope: DownloadScope, volume_label: str | None = None
    ) -> int | None:
        self._record("enqueue", manga_id=manga_id, scope=scope, volume_label=volume_label)
        if self.already_queued:
            return None
        job_id = self._next_id
        self._next_id += 1
        return job_id

    async def cancel(self, job_id: int) -> CancelOutcome:
        self._record("cancel", job_id=job_id)
        return self.cancel_outcome

    async def retry(self, job_id: int) -> None:
        self._record("retry", job_id=job_id)


class FakeDownloaderRunner(Recorder):
    """Returns ``result`` at once, or with ``block`` set waits until ``terminate()`` is called."""

    def __init__(
        self,
        result: DownloaderResult | None = None,
        block: bool = False,
        on_run: Callable[..., Any] | None = None,
        lines: list[str] | None = None,
    ) -> None:
        super().__init__()
        self.result = result or DownloaderResult(returncode=0)
        self.block = block
        # Called with (manga, settings, volume_range), e.g. to write the files a real download would.
        self.on_run = on_run
        # Handed to the run's on_line callback, as the real runner does with each cleaned output line.
        self.lines = lines
        self.terminate_count = 0
        self._terminated = False
        self._release: asyncio.Event | None = None

    async def run(
        self,
        manga: Manga,
        settings: SettingsSnapshot,
        volume_range: tuple[str, str] | None = None,
        group_blacklist: Sequence[str] = (),
        on_line: Callable[[str], None] | None = None,
    ) -> DownloaderResult:
        self._terminated = False
        self._record(
            "run",
            manga=manga,
            settings=settings,
            volume_range=volume_range,
            group_blacklist=group_blacklist,
            has_on_line=on_line is not None,
        )
        if self.on_run is not None:
            outcome = self.on_run(manga, settings, volume_range)
            if inspect.isawaitable(outcome):
                await outcome
        if self.lines is not None and on_line is not None:
            for line in self.lines:
                on_line(line)
        if self.block and not self._terminated:
            self._release = asyncio.Event()
            await self._release.wait()
        if self._terminated:
            return DownloaderResult(returncode=None, terminated=True)
        return self.result

    def terminate(self) -> None:
        self.terminate_count += 1
        self._terminated = True
        if self._release is not None:
            self._release.set()


class FakeConverterRunner(Recorder):
    """Returns the EPUB path with the target suffix and writes a placeholder file there."""

    def __init__(self, write_output: bool = True) -> None:
        super().__init__()
        self.write_output = write_output

    async def convert(self, epub_path: Path, target_format: str) -> Path:
        self._record("convert", epub_path=epub_path, target_format=target_format)
        output = epub_path.with_suffix("." + target_format.lower())
        if self.write_output and output != epub_path:
            output.write_bytes(b"fake " + target_format.encode())
        return output

    async def convert_copy(self, source: Path, target_format: str, output: Path) -> Path:
        self._record("convert_copy", source=source, target_format=target_format, output=output)
        output.parent.mkdir(parents=True, exist_ok=True)
        output.write_bytes(b"fake copy " + target_format.lower().encode())
        return output

    async def embed_cover(self, file_path: Path, cover_path: Path) -> None:
        self._record("embed_cover", file_path=file_path, cover_path=cover_path)


class FakeFileRegistrar(Recorder):
    def __init__(self, registered: list[Path] | None = None) -> None:
        super().__init__()
        # Returned by every register_files call, standing in for the newly linked files.
        self.registered = list(registered or [])

    def register_files(self, manga: Manga, job: DownloadJob | None = None) -> list[Path]:
        self._record("register_files", manga=manga, job=job)
        return list(self.registered)

    def refresh_file_states(self, manga: Manga) -> None:
        self._record("refresh_file_states", manga=manga)
