"""Cover thumbnail cache in the Data_Directory, shared by every Web_Worker."""
from __future__ import annotations

import logging
import os
import tempfile
from pathlib import Path

from app.validators import is_uuid
from config.paths import PathLike, cover_cache_dir, safe_join
from services.errors import MangaDexError
from services.interfaces import MangaDexClientProtocol

logger = logging.getLogger(__name__)

THUMBNAIL_SIZE = 256


class CoverCache:
    """Serves cached MangaDex cover thumbnails, downloading each one on first request."""

    def __init__(
        self,
        client: MangaDexClientProtocol,
        data_dir: PathLike,
        size: int = THUMBNAIL_SIZE,
    ) -> None:
        self._client = client
        self._root = cover_cache_dir(data_dir)
        self._size = size

    def _target(self, manga_id: str, file_name: str) -> Path:
        # Both values arrive from a URL, so reject anything that could add path segments.
        if not is_uuid(manga_id):
            raise ValueError(f"invalid manga id {manga_id!r}")
        if not file_name or file_name != Path(file_name).name or file_name.startswith("."):
            raise ValueError(f"invalid cover file name {file_name!r}")
        # MangaDex serves every thumbnail as JPEG whatever the original format.
        return safe_join(self._root, manga_id, f"{file_name}.{self._size}.jpg")

    async def get_thumbnail(self, manga_id: str, file_name: str) -> Path | None:
        try:
            target = self._target(manga_id, file_name)
            if target.is_file():
                return target
            data = await self._client.fetch_cover_bytes(manga_id, file_name, self._size)
            if not data:
                raise ValueError("empty cover payload")
            target.parent.mkdir(parents=True, exist_ok=True)
            # Other Web_Workers may read the final name at any moment, so it must only ever hold a complete file.
            fd, tmp_name = tempfile.mkstemp(dir=target.parent, prefix=".cover-", suffix=".part")
            try:
                with os.fdopen(fd, "wb") as handle:
                    handle.write(data)
                os.replace(tmp_name, target)
            except BaseException:
                Path(tmp_name).unlink(missing_ok=True)
                raise
            return target
        except (MangaDexError, OSError, ValueError) as exc:
            logger.warning("Cover thumbnail fetch failed for manga %s file %r: %s", manga_id, file_name, exc)
            return None
