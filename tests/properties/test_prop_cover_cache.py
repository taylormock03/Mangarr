"""Property tests: a cached cover's final path only ever holds a completely written file."""
import asyncio
import errno
import os
import tempfile
from pathlib import Path
from unittest import mock

from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from config.paths import cover_cache_dir
from services import cover_cache
from services.cover_cache import CoverCache
from tests.fakes import FakeMangaDexClient

manga_ids = st.uuids().map(str)
file_names = st.from_regex(r"[A-Za-z0-9][A-Za-z0-9_-]{0,30}\.(jpg|png|webp)", fullmatch=True)
payloads = st.binary(min_size=1, max_size=16 * 1024)
sizes = st.sampled_from([256, 512])
chunk_counts = st.integers(min_value=1, max_value=6)

# Each example gets its own Data_Directory under the fixture's folder, so sharing it is safe.
# The cache lives on the repository's filesystem, which can be slow under WSL, so no deadline.
example_settings = settings(suppress_health_check=[HealthCheck.function_scoped_fixture], deadline=None)


class YieldingMangaDexClient(FakeMangaDexClient):
    async def fetch_cover_bytes(self, manga_id, file_name, size=None):
        # Hands control to the other workers so their requests overlap like separate processes would.
        await asyncio.sleep(0)
        return await super().fetch_cover_bytes(manga_id, file_name, size)


class WriteObserver:
    """Snapshots the cache folder at every step of a cover write, as a concurrent reader would see it."""

    def __init__(self, cache_root, chunks, fail_before_chunk=None, fail_replace=False):
        self.cache_root = cache_root
        self.chunks = chunks
        self.fail_before_chunk = fail_before_chunk
        self.fail_replace = fail_replace
        self.snapshots = []
        self.replaces = []
        self.chunks_written = 0

    def snapshot(self):
        files = {}
        if self.cache_root.exists():
            for path in self.cache_root.rglob("*"):
                if path.is_file():
                    files[path] = path.read_bytes()
        self.snapshots.append(files)
        return files

    def split(self, data):
        view = memoryview(data)
        count = min(self.chunks, len(view))
        bounds = [len(view) * i // count for i in range(count + 1)]
        return [view[bounds[i]:bounds[i + 1]] for i in range(count)]

    def before_chunk(self):
        if self.fail_before_chunk is not None and self.chunks_written == self.fail_before_chunk:
            raise OSError(errno.ENOSPC, "No space left on device")

    def before_replace(self, src, dst):
        self.replaces.append((src, dst, self.snapshot().get(src)))
        if self.fail_replace:
            raise OSError(errno.EACCES, "Permission denied")


class ChunkedHandle:
    """Writes in pieces and flushes each one, so a partial file is visible on disk between pieces."""

    def __init__(self, handle, observer):
        self._handle = handle
        self._observer = observer

    def write(self, data):
        for piece in self._observer.split(data):
            self._observer.before_chunk()
            self._handle.write(piece)
            self._handle.flush()
            self._observer.chunks_written += 1
            self._observer.snapshot()
        return len(data)

    def __enter__(self):
        return self

    def __exit__(self, *exc_info):
        return self._handle.__exit__(*exc_info)

    def __getattr__(self, name):
        return getattr(self._handle, name)


class ObservedOs:
    """Stands in for the cache module's ``os`` so every write and rename passes through the observer."""

    def __init__(self, observer):
        self._observer = observer

    def __getattr__(self, name):
        return getattr(os, name)

    def fdopen(self, fd, *args, **kwargs):
        handle = ChunkedHandle(os.fdopen(fd, *args, **kwargs), self._observer)
        self._observer.snapshot()
        return handle

    def replace(self, src, dst):
        self._observer.before_replace(Path(src), Path(dst))
        os.replace(src, dst)
        self._observer.snapshot()


def _fresh_data_dir(tmp_dir):
    return Path(tempfile.mkdtemp(dir=tmp_dir))


def _client(manga_id, file_name, payload):
    client = YieldingMangaDexClient()
    client.add_cover_bytes(manga_id, file_name, payload)
    return client


async def _fetch_all(caches, manga_id, file_name):
    return await asyncio.gather(*(cache.get_thumbnail(manga_id, file_name) for cache in caches))


@example_settings
@given(
    manga_id=manga_ids,
    file_name=file_names,
    payload=payloads,
    size=sizes,
    chunks=chunk_counts,
    workers=st.integers(min_value=1, max_value=3),
)
def test_cached_cover_path_only_ever_holds_the_complete_payload(
    tmp_dir, manga_id, file_name, payload, size, chunks, workers
):
    data_dir = _fresh_data_dir(tmp_dir)
    cache_root = cover_cache_dir(data_dir)
    client = _client(manga_id, file_name, payload)
    # One cache per Web_Worker, all sharing the Data_Directory.
    caches = [CoverCache(client, data_dir, size=size) for _ in range(workers)]
    observer = WriteObserver(cache_root, chunks)

    with mock.patch.object(cover_cache, "os", ObservedOs(observer)):
        results = asyncio.run(_fetch_all(caches, manga_id, file_name))

    final = results[0]
    assert final is not None
    assert all(result == final for result in results)
    assert final.read_bytes() == payload
    # Fails loudly if the cache stops writing through the observed calls, instead of silently checking nothing.
    assert observer.chunks_written > 0
    assert observer.replaces

    for files in observer.snapshots:
        if final in files:
            assert files[final] == payload

    for src, dst, written in observer.replaces:
        assert dst == final
        assert src != final
        # Same filesystem as the final path, so the rename cannot degrade into a copy.
        assert src.is_relative_to(cache_root)
        assert written == payload

    files_left = {path for path in cache_root.rglob("*") if path.is_file()}
    assert files_left == {final}


@st.composite
def failures(draw):
    chunks = draw(chunk_counts)
    payload = draw(payloads)
    written = min(chunks, len(payload))
    fail_before_chunk = draw(st.one_of(st.none(), st.integers(min_value=0, max_value=written - 1)))
    return payload, chunks, fail_before_chunk, fail_before_chunk is None


@example_settings
@given(manga_id=manga_ids, file_name=file_names, size=sizes, failure=failures())
def test_failed_cover_write_leaves_no_cover_or_temporary_file(tmp_dir, manga_id, file_name, size, failure):
    payload, chunks, fail_before_chunk, fail_replace = failure
    data_dir = _fresh_data_dir(tmp_dir)
    cache_root = cover_cache_dir(data_dir)
    client = _client(manga_id, file_name, payload)
    observer = WriteObserver(cache_root, chunks, fail_before_chunk=fail_before_chunk, fail_replace=fail_replace)

    with mock.patch.object(cover_cache, "os", ObservedOs(observer)):
        failed = asyncio.run(CoverCache(client, data_dir, size=size).get_thumbnail(manga_id, file_name))

    assert failed is None
    assert not [path for path in cache_root.rglob("*") if path.is_file()]

    # A later request learns the final path, which the failed write must never have produced.
    final = asyncio.run(CoverCache(client, data_dir, size=size).get_thumbnail(manga_id, file_name))
    assert final is not None
    assert final.read_bytes() == payload
    assert len(client.calls_to("fetch_cover_bytes")) == 2
    assert observer.snapshots
    assert all(final not in files for files in observer.snapshots)
