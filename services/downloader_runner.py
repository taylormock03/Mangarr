"""Downloader runner: starts mangadex-downloader for one Download_Job.

Runs only in the Background_Worker, so the Downloader inherits that process's
nice value and IO priority.
"""
from __future__ import annotations

import asyncio
import logging
import os
import re
import sys
import unicodedata
from collections import deque
from pathlib import Path
from typing import TYPE_CHECKING, Callable, Sequence

from app.validators import is_uuid
from services import downloader_launcher
from services.errors import DownloadError
from services.interfaces import DownloaderResult, SettingsSnapshot
from services.library_common import (
    NATIVE_FORMATS,
    NON_NUMERIC_SORT_KEY,
    UNKNOWN_VOLUME_SORT_KEY,
    is_converted_format,
    manga_folder,
    target_format,
    volume_sort_key,
)

if TYPE_CHECKING:
    from models.models import Manga

logger = logging.getLogger(__name__)

DOWNLOAD_TIMEOUT_SECONDS = 120 * 60
ERROR_TAIL_LINES = 20
# SIGTERM first so the Downloader can close its files; SIGKILL if it ignores that.
TERMINATE_GRACE_SECONDS = 5.0
# A pipe still held open by a grandchild must not keep the job waiting.
OUTPUT_DRAIN_SECONDS = 5.0
_READ_CHUNK = 64 * 1024
# Progress bars redraw with "\r" and never end the line, so cap what one line can hold.
_MAX_PENDING_BYTES = 4096

# A start volume no numbered volume reaches; unnumbered and volume-0 chapters still pass the filter.
NO_NUMBERED_VOLUMES = "inf"

_ANSI_RE = re.compile(r"\x1b(?:\[[0-?]*[ -/]*[@-~]|\][^\x07\x1b]*(?:\x07|\x1b\\)?|[@-Z\\-_])")
_LINE_BREAK_RE = re.compile(r"\r\n|\r|\n")


LAUNCHER_PATH = Path(downloader_launcher.__file__).resolve()
# Printed by the launcher when it could not filter external chapters out of the Downloader's feed.
LAUNCHER_WARNING_MARKER = "Mangarr launcher:"
GROUP_BLACKLIST_ENV = "MANGADEXDL_GROUP_BLACKLIST"


def _default_command() -> list[str]:
    # The worker's own interpreter has the Downloader installed, with or without an activated venv.
    return [sys.executable, str(LAUNCHER_PATH)]


def _clean_line(line: str) -> str:
    line = _ANSI_RE.sub("", line).replace("\t", " ")
    return "".join(ch for ch in line if unicodedata.category(ch) != "Cc").strip()


def sanitize_error_output(text: str, max_lines: int = ERROR_TAIL_LINES) -> str:
    """Keep the last ``max_lines`` non-blank lines, with control characters removed."""
    lines = [cleaned for part in _LINE_BREAK_RE.split(text) if (cleaned := _clean_line(part))]
    # Newline is kept only as the separator between the stored lines.
    return "\n".join(lines[-max_lines:]) if max_lines > 0 else ""


def _escape_placeholders(value: str) -> str:
    # The Downloader runs --path and --filename-* through str.format, so title braces must be literal.
    return value.replace("{", "{{").replace("}", "}}")


def _volume_bound(label: str) -> str | None:
    """Return a label the Downloader can filter on, or None for an open bound."""
    key = volume_sort_key(label)
    # The Downloader filters only numbered volumes and always includes the rest; it reads a bound of 0 as unset.
    if key in (UNKNOWN_VOLUME_SORT_KEY, NON_NUMERIC_SORT_KEY, 0):
        return None
    return label.strip()


class _ErrorTail:
    """Bounded tail of the Downloader's error output, collected while it runs."""

    def __init__(
        self, max_lines: int = ERROR_TAIL_LINES, on_line: Callable[[str], None] | None = None
    ) -> None:
        self._lines: deque[str] = deque(maxlen=max_lines)
        self._pending = b""
        self._on_line = on_line
        self._on_line_failed = False

    def feed(self, chunk: bytes) -> None:
        data = self._pending + chunk
        parts = re.split(rb"\r\n|\r|\n", data)
        self._pending = parts.pop()[-_MAX_PENDING_BYTES:]
        for part in parts:
            self._add(part)

    def close(self) -> None:
        self._add(self._pending)
        self._pending = b""

    def _add(self, raw: bytes) -> None:
        cleaned = _clean_line(raw.decode("utf-8", errors="replace"))
        if cleaned:
            self._lines.append(cleaned)
            if self._on_line is not None and not self._on_line_failed:
                # Watching the output must never stop the download.
                try:
                    self._on_line(cleaned)
                except Exception:
                    self._on_line_failed = True
                    logger.exception("Could not process a line of Downloader output")

    def text(self, max_lines: int = ERROR_TAIL_LINES) -> str:
        lines = list(self._lines)
        return "\n".join(lines[-max_lines:]) if max_lines > 0 else ""


class DownloaderRunner:
    """Implements DownloaderRunnerProtocol by running mangadex-downloader with no shell."""

    def __init__(
        self,
        program: str | None = None,
        timeout: float = DOWNLOAD_TIMEOUT_SECONDS,
        terminate_grace: float = TERMINATE_GRACE_SECONDS,
    ) -> None:
        # An explicit program replaces the launcher, e.g. a stand-in Downloader in tests.
        self._command = [program] if program else _default_command()
        self._timeout = timeout
        self._grace = terminate_grace
        self._process: asyncio.subprocess.Process | None = None
        self._stop: asyncio.Event | None = None
        self._terminate_requested = False

    def build_downloader_argv(
        self,
        manga: Manga,
        settings: SettingsSnapshot,
        vol_range: tuple[str, str] | None = None,
    ) -> list[str]:
        mangadex_id = getattr(manga, "mangadex_id", None)
        if not is_uuid(mangadex_id):
            raise DownloadError("The stored MangaDex ID is not a valid UUID.")
        try:
            out_dir = manga_folder(settings.library_root, manga, settings)
        except ValueError as exc:
            raise DownloadError(f"No usable download folder: {exc}") from exc

        fmt = target_format(manga, settings)
        native = "epub" if is_converted_format(fmt) else fmt
        if native not in NATIVE_FORMATS:
            raise DownloadError(f"Unsupported download format: {fmt}")

        name = _escape_placeholders(out_dir.name)
        original = settings.image_quality != "data-saver"
        argv = [
            *self._command,
            f"https://mangadex.org/title/{mangadex_id}",
            "--path", _escape_placeholders(str(out_dir)),
            # The volume formats write one file per volume.
            "--save-as", f"{native}-volume",
            "--language", settings.preferred_language,
            "--filename-volume", f"{name} Vol. " + "{volume}{file_ext}",
            # All chapters without a volume go into one file, which the Downloader names "Vol. None".
            "--create-no-volume",
            "--cover", "original" if original else "512px",
            # Progress is read from the log lines, which a user's Downloader config must not silence or bury
            # in bar redraws; the stacked layout would silence them.
            "--progress-bar-layout", "none",
            # DEBUG still prints the INFO lines that progress is read from.
            "--log-level", "DEBUG" if settings.log_level == "verbose" else "INFO",
        ]
        if not original:
            argv.append("--use-compressed-image")
        if not vol_range:
            return argv + ["--replace"]
        start, end = (_volume_bound(label) for label in vol_range)
        if start is None and end is None:
            # Without this every numbered volume would pass the filter, and with a converted target their
            # EPUBs are gone, so all of them would be fetched again.
            argv += ["--start-volume", NO_NUMBERED_VOLUMES]
            # Complete files are kept; the Downloader still refetches files with new or missing chapters.
            return argv
        if start is not None:
            argv += ["--start-volume", start]
        if end is not None:
            argv += ["--end-volume", end]
        argv.append("--replace")
        return argv

    async def run(
        self,
        manga: Manga,
        settings: SettingsSnapshot,
        volume_range: tuple[str, str] | None = None,
        group_blacklist: Sequence[str] = (),
        on_line: Callable[[str], None] | None = None,
    ) -> DownloaderResult:
        argv = self.build_downloader_argv(manga, settings, volume_range)
        groups = list(dict.fromkeys(group for group in group_blacklist if is_uuid(group)))
        extra: dict[str, dict[str, str]] = {}
        if groups:
            # Set for this process only, so one manga's blacklist never reaches another manga's run.
            extra["env"] = {**os.environ, GROUP_BLACKLIST_ENV: ",".join(groups)}
        self._terminate_requested = False
        self._stop = asyncio.Event()
        try:
            # Looked up at call time so tests can patch asyncio.create_subprocess_exec.
            process = await asyncio.create_subprocess_exec(
                *argv,
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.PIPE,
                **extra,
            )
        except OSError as exc:
            self._stop = None
            raise DownloadError(f"The Downloader could not be started: {exc}") from exc

        self._process = process
        tail = _ErrorTail(on_line=self._line_watcher(manga.mangadex_id, on_line))
        reader = asyncio.create_task(self._collect(process.stderr, tail))
        timed_out = False
        try:
            timed_out = not await self._wait(process, self._stop)
            if timed_out or self._terminate_requested:
                await self._shut_down(process)
        except BaseException:
            # A cancelled run (e.g. worker shutdown) must not leave the Downloader behind.
            self._kill(process)
            reader.cancel()
            raise
        finally:
            self._process = None
            self._stop = None

        try:
            await asyncio.wait_for(reader, OUTPUT_DRAIN_SECONDS)
        except asyncio.TimeoutError:
            pass
        tail.close()

        returncode = process.returncode
        if timed_out:
            minutes = self._timeout / 60
            message = f"The Downloader timed out after {minutes:g} minutes and was stopped."
            output = tail.text(ERROR_TAIL_LINES - 1)
            return DownloaderResult(
                returncode=returncode,
                error_output=message + ("\n" + output if output else ""),
                timed_out=True,
            )
        if self._terminate_requested:
            return DownloaderResult(returncode=returncode, error_output=tail.text(), terminated=True)
        if returncode != 0:
            logger.warning("Downloader exited with status %s for manga %s", returncode, manga.mangadex_id)
            return DownloaderResult(returncode=returncode, error_output=tail.text())
        return DownloaderResult(returncode=0)

    @staticmethod
    def _line_watcher(mangadex_id: str, on_line: Callable[[str], None] | None) -> Callable[[str], None]:
        warned = False

        def check(line: str) -> None:
            nonlocal warned
            if not warned and LAUNCHER_WARNING_MARKER in line:
                warned = True
                logger.warning("mangadex-downloader %s: external chapters are not filtered out", mangadex_id)
            # Only written out at the Verbose log level.
            logger.debug("mangadex-downloader %s: %s", mangadex_id, line)
            if on_line is not None:
                on_line(line)

        return check

    def terminate(self) -> None:
        """Ask the running Downloader to stop; run() escalates to SIGKILL after the grace period."""
        self._terminate_requested = True
        if self._stop is not None:
            self._stop.set()
        if self._process is not None:
            self._signal_terminate(self._process)

    async def _wait(self, process: asyncio.subprocess.Process, stop: asyncio.Event) -> bool:
        """Wait for exit, a terminate() call or the timeout; False means the timeout hit."""
        exited = asyncio.ensure_future(process.wait())
        stopped = asyncio.ensure_future(stop.wait())
        try:
            done, _ = await asyncio.wait(
                {exited, stopped}, timeout=self._timeout, return_when=asyncio.FIRST_COMPLETED
            )
        finally:
            for task in (exited, stopped):
                if not task.done():
                    task.cancel()
        return bool(done)

    async def _shut_down(self, process: asyncio.subprocess.Process) -> None:
        self._signal_terminate(process)
        try:
            await asyncio.wait_for(process.wait(), self._grace)
        except asyncio.TimeoutError:
            logger.warning("Downloader ignored SIGTERM; killing it")
            self._kill(process)
            await process.wait()

    @staticmethod
    def _signal_terminate(process: asyncio.subprocess.Process) -> None:
        if process.returncode is not None:
            return
        try:
            process.terminate()
        except ProcessLookupError:
            pass

    @staticmethod
    def _kill(process: asyncio.subprocess.Process) -> None:
        if process.returncode is not None:
            return
        try:
            process.kill()
        except ProcessLookupError:
            pass

    @staticmethod
    async def _collect(stream: asyncio.StreamReader | None, tail: _ErrorTail) -> None:
        if stream is None:
            return
        while True:
            chunk = await stream.read(_READ_CHUNK)
            if not chunk:
                return
            tail.feed(chunk)
