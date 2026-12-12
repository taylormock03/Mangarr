"""Converter: Calibre command-line tools for EPUB conversion and cover embedding.

Runs only in the Background_Worker, so every Calibre process inherits its nice
value and IO priority.
"""
from __future__ import annotations

import asyncio
import logging
import os
import re
import shutil
import tempfile
from pathlib import Path
from typing import Any, Callable, Iterable

from config.paths import PathLike, temp_dir
from services.device_copy import COPY_SOURCE_FORMATS, COPY_TARGET_FORMATS
from services.errors import ConversionError, MangaDexError
from services.interfaces import CoverMeta, MangaDexClientProtocol
from services.library_common import (
    CONVERTED_FORMATS,
    NON_NUMERIC_SORT_KEY,
    UNKNOWN_VOLUME_SORT_KEY,
    volume_sort_key,
)

logger = logging.getLogger(__name__)

CONVERT_TIMEOUT_SECONDS = 30 * 60
COVER_FORMATS = frozenset({"epub", "mobi", "azw3"})
ERROR_TAIL_LINES = 20

_COVER_EXTENSIONS = frozenset({".jpg", ".jpeg", ".png", ".gif", ".webp"})
# Keeps newlines and tabs so the stored message stays readable.
_CONTROL_RE = re.compile(r"[\x00-\x08\x0b-\x1f\x7f-\x9f]")


def _error_tail(*outputs: bytes) -> str:
    # Calibre prints tracebacks to stderr, but some failures only reach stdout.
    for output in outputs:
        text = _CONTROL_RE.sub("", output.decode("utf-8", errors="replace")).strip()
        if text:
            return "\n".join(text.splitlines()[-ERROR_TAIL_LINES:])
    return ""


def _labels_match(cover_label: str | None, volume_label: str) -> bool:
    if cover_label is None or not cover_label.strip():
        return False
    left, right = cover_label.strip(), volume_label.strip()
    if left == right:
        return True
    keys = volume_sort_key(left), volume_sort_key(right)
    # "01" and "1" name the same volume; labels without a number only match verbatim.
    if any(key in (UNKNOWN_VOLUME_SORT_KEY, NON_NUMERIC_SORT_KEY) for key in keys):
        return False
    return keys[0] == keys[1]


def select_volume_cover(
    covers: Iterable[CoverMeta], volume_label: str, locale: str | None = None
) -> CoverMeta | None:
    """Return the MangaDex cover for ``volume_label``, preferring ``locale``, or None."""
    matches = [cover for cover in covers if _labels_match(cover.volume_label, volume_label)]
    if locale:
        for cover in matches:
            if cover.locale == locale:
                return cover
    return matches[0] if matches else None


class CalibreConverter:
    """Implements ConverterRunnerProtocol with ``ebook-convert`` and ``ebook-meta``."""

    def __init__(
        self,
        data_dir: PathLike,
        mangadex_client: MangaDexClientProtocol | None = None,
        timeout: float = CONVERT_TIMEOUT_SECONDS,
        ebook_convert: str = "ebook-convert",
        ebook_meta: str = "ebook-meta",
        create_subprocess_exec: Callable[..., Any] | None = None,
    ) -> None:
        self._temp_root = temp_dir(data_dir)
        self._client = mangadex_client
        self._timeout = timeout
        self._ebook_convert = ebook_convert
        self._ebook_meta = ebook_meta
        # Injected so tests never start a real Calibre process.
        self._exec = create_subprocess_exec or asyncio.create_subprocess_exec

    async def convert(self, epub_path: Path, target_format: str) -> Path:
        fmt = target_format.lower().lstrip(".")
        if fmt not in CONVERTED_FORMATS:
            raise ConversionError(f"Unsupported conversion format: {target_format}")
        # An absolute path can never be read as a Calibre option.
        source = Path(os.path.abspath(epub_path))
        if source.suffix.lower() != ".epub":
            raise ConversionError(f"Not an EPUB file: {source.name}")
        if not source.is_file():
            raise ConversionError(f"EPUB file not found: {source.name}")
        target = source.with_suffix("." + fmt)

        work = self._make_work_dir("convert-")
        try:
            argv = [self._ebook_convert, str(source), str(work / f"output.{fmt}")]
            argv += await self._cover_args(source, work)
            returncode, stdout, stderr = await self._run(argv, "ebook-convert")
            output = work / f"output.{fmt}"
            if returncode != 0:
                raise ConversionError(self._failure_message("ebook-convert", returncode, stdout, stderr))
            if not output.is_file():
                raise ConversionError("ebook-convert finished without writing an output file")
            try:
                self._install(output, target)
            except OSError as exc:
                raise ConversionError(f"Could not save converted file {target.name}: {exc}") from exc
        finally:
            shutil.rmtree(work, ignore_errors=True)

        try:
            source.unlink()
        except OSError as exc:
            # The converted file is already in place, so the conversion itself stands.
            logger.warning("Could not delete source EPUB %s: %s", source, exc)
        return target

    async def convert_copy(self, source: Path, target_format: str, output: Path) -> Path:
        """Write a copy of ``source`` in ``target_format`` to ``output``; the source is left as it is."""
        fmt = target_format.lower().lstrip(".")
        source = Path(os.path.abspath(source))
        source_format = source.suffix.lower().lstrip(".")
        if source_format not in COPY_SOURCE_FORMATS:
            raise ConversionError(f"Calibre cannot convert {source.name}")
        if fmt not in COPY_TARGET_FORMATS or fmt == source_format:
            raise ConversionError(f"Unsupported conversion format: {target_format}")
        if not source.is_file():
            raise ConversionError(f"File not found: {source.name}")
        output = Path(os.path.abspath(output))

        work = self._make_work_dir("copy-")
        try:
            result = work / f"output.{fmt}"
            argv = [self._ebook_convert, str(source), str(result)]
            argv += await self._cover_args(source, work)
            returncode, stdout, stderr = await self._run(argv, "ebook-convert")
            if returncode != 0:
                raise ConversionError(self._failure_message("ebook-convert", returncode, stdout, stderr))
            if not result.is_file():
                raise ConversionError("ebook-convert finished without writing an output file")
            try:
                output.parent.mkdir(parents=True, exist_ok=True)
                self._install(result, output)
            except OSError as exc:
                raise ConversionError(f"Could not save the copy {output.name}: {exc}") from exc
        finally:
            shutil.rmtree(work, ignore_errors=True)
        return output

    async def embed_cover(self, file_path: Path, cover_path: Path) -> None:
        file_path = Path(os.path.abspath(file_path))
        if file_path.suffix.lower().lstrip(".") not in COVER_FORMATS:
            return
        cover_path = Path(os.path.abspath(cover_path))
        # A failed cover download leaves the volume without a cover rather than failing the job.
        if not cover_path.is_file():
            logger.warning("Cover image %s is missing; %s keeps no embedded cover", cover_path, file_path.name)
            return
        argv = [self._ebook_meta, str(file_path), "--cover", str(cover_path)]
        returncode, stdout, stderr = await self._run(argv, "ebook-meta")
        if returncode != 0:
            raise ConversionError(self._failure_message("ebook-meta", returncode, stdout, stderr))

    async def embed_volume_cover(
        self,
        file_path: Path,
        mangadex_id: str,
        volume_label: str,
        main_cover: Path | None,
        locale: str | None = None,
    ) -> bool:
        """Embed the matching MangaDex volume cover, falling back to ``main_cover``.

        Returns False when neither cover is available.
        """
        if Path(file_path).suffix.lower().lstrip(".") not in COVER_FORMATS:
            return False
        work = self._make_work_dir("cover-")
        try:
            cover = await self._fetch_volume_cover(mangadex_id, volume_label, locale, work)
            if cover is None and main_cover is not None and Path(main_cover).is_file():
                cover = Path(main_cover)
            if cover is None:
                logger.warning("No cover available for %s", Path(file_path).name)
                return False
            await self.embed_cover(file_path, cover)
            return True
        finally:
            shutil.rmtree(work, ignore_errors=True)

    async def _fetch_volume_cover(
        self, mangadex_id: str, volume_label: str, locale: str | None, work: Path
    ) -> Path | None:
        if self._client is None:
            return None
        try:
            covers = await self._client.get_covers(mangadex_id)
            match = select_volume_cover(covers, volume_label, locale)
            if match is None:
                return None
            data = await self._client.fetch_cover_bytes(mangadex_id, match.file_name)
            suffix = Path(match.file_name).suffix.lower()
            path = work / ("volume-cover" + (suffix if suffix in _COVER_EXTENSIONS else ".jpg"))
            path.write_bytes(data)
            return path
        except (MangaDexError, OSError) as exc:
            logger.warning("Volume cover download failed for %s volume %s: %s", mangadex_id, volume_label, exc)
            return None

    async def _cover_args(self, source: Path, work: Path) -> list[str]:
        # Passing the extracted cover explicitly keeps it in MOBI and AZW3 output.
        cover = work / "cover.jpg"
        try:
            returncode, _, _ = await self._run(
                [self._ebook_meta, str(source), "--get-cover", str(cover)], "ebook-meta"
            )
        except ConversionError as exc:
            logger.warning("Could not read the cover of %s: %s", source.name, exc)
            return []
        if returncode == 0 and cover.is_file() and cover.stat().st_size > 0:
            return ["--cover", str(cover)]
        return []

    def _make_work_dir(self, prefix: str) -> Path:
        try:
            self._temp_root.mkdir(parents=True, exist_ok=True)
            return Path(tempfile.mkdtemp(dir=self._temp_root, prefix=prefix))
        except OSError as exc:
            raise ConversionError(f"Could not create a temporary folder: {exc}") from exc

    @staticmethod
    def _install(output: Path, target: Path) -> None:
        # The temporary folder may sit on another filesystem, so copy beside the target and rename.
        fd, part = tempfile.mkstemp(dir=target.parent, prefix=".convert-", suffix=".part")
        os.close(fd)
        try:
            shutil.copyfile(output, part)
            os.replace(part, target)
        except BaseException:
            Path(part).unlink(missing_ok=True)
            raise

    def _failure_message(self, tool: str, returncode: int | None, stdout: bytes, stderr: bytes) -> str:
        tail = _error_tail(stderr, stdout)
        message = f"{tool} failed with exit code {returncode}"
        return f"{message}: {tail}" if tail else message

    async def _run(self, argv: list[str], tool: str) -> tuple[int | None, bytes, bytes]:
        try:
            process = await self._exec(
                *argv,
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
        except OSError as exc:
            raise ConversionError(f"Could not start {tool}: {exc}") from exc
        try:
            stdout, stderr = await asyncio.wait_for(process.communicate(), self._timeout)
        except asyncio.TimeoutError:
            await self._kill(process)
            minutes = self._timeout / 60
            raise ConversionError(f"{tool} timed out after {minutes:g} minutes") from None
        except asyncio.CancelledError:
            # A cancelled job must not leave Calibre running.
            await self._kill(process)
            raise
        return process.returncode, stdout, stderr

    @staticmethod
    async def _kill(process: Any) -> None:
        try:
            process.kill()
        except ProcessLookupError:
            return
        try:
            await asyncio.wait_for(process.wait(), 5)
        except asyncio.TimeoutError:
            logger.warning("Calibre process %s did not exit after kill", process.pid)
