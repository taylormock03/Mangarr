"""Copies of Library files in a user's preferred format: the plan, the cache and the worker handler."""
from __future__ import annotations

import asyncio
import os
from pathlib import Path
from types import SimpleNamespace

import pytest

from config.paths import device_copy_dir
from models.models import AppSettings, Manga, Volume, utc_now
from services import device_copy, worker_requests
from services.database_utils import session_scope
from services.errors import ConversionError
from services.worker.handlers import device_copy as handler
from tests.fakes import FakeClock, FakeConverterRunner

FILE_PATH = "Blue Sky/Blue Sky Vol. 1.epub"
SOURCE_BYTES = b"epub bytes"
DAY = 24 * 60 * 60


@pytest.fixture
def library(tmp_dir) -> Path:
    root = tmp_dir / "library"
    (root / "Blue Sky").mkdir(parents=True)
    (root / FILE_PATH).write_bytes(SOURCE_BYTES)
    return root


@pytest.fixture
def data_dir(tmp_dir) -> Path:
    path = tmp_dir / "data"
    path.mkdir()
    return path


@pytest.fixture
def volumes(db_session_factory, library) -> dict[str, int]:
    """Volume "1" with its EPUB in the Library and volume "2" without a file."""
    with session_scope() as session:
        session.merge(AppSettings(id=1, library_root=str(library)))
        manga = Manga(mangadex_id="5f2c7a1e-3b4d-4c6e-8f90-1a2b3c4d5e6f", title="Blue Sky", folder_name="Blue Sky")
        manga.volumes = [
            Volume(volume_label="1", sort_key=1.0, file_path=FILE_PATH, file_format="epub", file_state="downloaded"),
            Volume(volume_label="2", sort_key=2.0),
        ]
        session.add(manga)
        session.flush()
        return {volume.volume_label: volume.id for volume in manga.volumes}


@pytest.fixture
def converter() -> FakeConverterRunner:
    return FakeConverterRunner()


@pytest.fixture
def ctx(data_dir, converter):
    return SimpleNamespace(config=SimpleNamespace(data_dir=data_dir), converter=converter, clock=FakeClock())


def current_fingerprint(library: Path) -> str:
    return device_copy.fingerprint(FILE_PATH, (library / FILE_PATH).stat())


def write_copy(data_dir: Path, volume_id: int, name: str, age_days: float = 0) -> Path:
    folder = device_copy.volume_dir(data_dir, volume_id)
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / name
    path.write_bytes(b"copy")
    if age_days:
        stamp = path.stat().st_mtime - age_days * DAY
        os.utime(path, (stamp, stamp))
    return path


def claimed(volume_id: int, fmt: str, fingerprint: str):
    worker_requests.create(
        worker_requests.KIND_DEVICE_COPY,
        device_copy.request_scope(volume_id, fmt, fingerprint),
        {"volume_id": volume_id, "format": fmt, "fingerprint": fingerprint},
        user_id=1,
    )
    return worker_requests.claim_next(utc_now())


def stored_request(req_id: int):
    with session_scope() as session:
        from models.models import WorkerRequest

        return session.get(WorkerRequest, req_id)


async def finish_runs() -> None:
    await asyncio.gather(*list(handler._runs), return_exceptions=True)


# The plan


@pytest.mark.parametrize(
    ("stored", "preferred", "kind", "target"),
    [
        ("epub", None, device_copy.PLAN_STORED, "epub"),
        ("epub", "", device_copy.PLAN_STORED, "epub"),
        ("epub", "epub", device_copy.PLAN_STORED, "epub"),
        ("epub", "mobi", device_copy.PLAN_CONVERT, "mobi"),
        ("cbz", "epub", device_copy.PLAN_CONVERT, "epub"),
        ("pdf", "azw3", device_copy.PLAN_CONVERT, "azw3"),
    ],
)
def test_the_plan_converts_only_when_the_preference_differs(stored, preferred, kind, target):
    plan = device_copy.plan(stored, preferred)

    assert (plan.kind, plan.target, plan.reason) == (kind, target, None)


def test_a_cbz_preference_serves_the_library_file_and_says_why():
    plan = device_copy.plan("epub", "cbz")

    assert (plan.kind, plan.target) == (device_copy.PLAN_UNAVAILABLE, "epub")
    assert plan.reason == "Calibre cannot create CBZ files, so you get the EPUB file from the Library."


def test_a_cbz_preference_for_a_cbz_file_serves_it_as_it_is():
    assert device_copy.plan("cbz", "cbz").kind == device_copy.PLAN_STORED


# Fingerprints and paths


def test_the_fingerprint_changes_with_the_size_the_modification_time_and_the_path(library):
    path = library / FILE_PATH
    first = device_copy.fingerprint(FILE_PATH, path.stat())

    assert device_copy.fingerprint(FILE_PATH, path.stat()) == first
    assert device_copy.fingerprint("Blue Sky/Renamed.epub", path.stat()) != first
    stat = path.stat()
    os.utime(path, ns=(stat.st_atime_ns, stat.st_mtime_ns + 1_000_000_000))
    touched = device_copy.fingerprint(FILE_PATH, path.stat())
    assert touched != first
    path.write_bytes(SOURCE_BYTES + b" and more")
    os.utime(path, ns=(stat.st_atime_ns, stat.st_mtime_ns + 1_000_000_000))
    assert device_copy.fingerprint(FILE_PATH, path.stat()) not in (first, touched)


def test_copies_are_kept_under_the_data_directory(data_dir):
    path = device_copy.copy_path(data_dir, 7, "0123456789abcdef", "mobi")

    assert path == device_copy_dir(data_dir) / "7" / "0123456789abcdef.mobi"
    assert path.resolve().is_relative_to(data_dir.resolve())


@pytest.mark.parametrize(("fingerprint", "fmt"), [("../../secret", "mobi"), ("0123456789abcdef", "cbz")])
def test_a_copy_path_is_refused_for_values_mangarr_does_not_produce(data_dir, fingerprint, fmt):
    with pytest.raises(ValueError):
        device_copy.copy_path(data_dir, 7, fingerprint, fmt)


# Cleanup


def test_discarding_stale_copies_keeps_only_the_current_file_version(data_dir):
    keep = "0123456789abcdef"
    kept = [write_copy(data_dir, 3, f"{keep}.mobi"), write_copy(data_dir, 3, f"{keep}.pdf")]
    stale = [write_copy(data_dir, 3, "fedcba9876543210.mobi"), write_copy(data_dir, 3, ".convert-x.part")]
    other_volume = write_copy(data_dir, 4, "fedcba9876543210.mobi")

    removed = device_copy.discard_stale(data_dir, 3, keep=keep)

    assert removed == 2
    assert all(path.exists() for path in kept + [other_volume])
    assert not any(path.exists() for path in stale)


def test_the_sweep_removes_old_stale_orphaned_and_partial_copies(data_dir, library, volumes):
    current = current_fingerprint(library)
    kept = write_copy(data_dir, volumes["1"], f"{current}.mobi", age_days=6)
    removed = [
        write_copy(data_dir, volumes["1"], f"{current}.pdf", age_days=8),
        write_copy(data_dir, volumes["1"], "fedcba9876543210.mobi"),
        write_copy(data_dir, volumes["1"], ".convert-abc.part"),
        write_copy(data_dir, volumes["2"], f"{current}.mobi"),
        write_copy(data_dir, 99999, f"{current}.mobi"),
    ]

    count = device_copy.sweep(data_dir)

    assert count == len(removed)
    assert kept.read_bytes() == b"copy"
    assert not any(path.exists() for path in removed)
    assert sorted(entry.name for entry in device_copy_dir(data_dir).iterdir()) == [str(volumes["1"])]


def test_the_sweep_removes_every_copy_once_the_library_file_is_gone(data_dir, library, volumes):
    copy = write_copy(data_dir, volumes["1"], f"{current_fingerprint(library)}.mobi")
    (library / FILE_PATH).unlink()

    device_copy.sweep(data_dir)

    assert not copy.exists()


def test_the_worker_sweeps_the_copies_at_startup(data_dir, volumes, ctx):
    orphan = write_copy(data_dir, 99999, "0123456789abcdef.mobi")

    handler.sweep_on_startup(ctx)

    assert not orphan.exists()


# The worker handler


async def test_the_worker_makes_the_copy_and_completes_the_request(data_dir, library, volumes, ctx, converter):
    fingerprint = current_fingerprint(library)
    req = claimed(volumes["1"], "mobi", fingerprint)

    handler.handle_device_copy(req, ctx)
    await finish_runs()

    output = device_copy.copy_path(data_dir, volumes["1"], fingerprint, "mobi")
    assert output.read_bytes() == b"fake copy mobi"
    [call] = converter.calls_to("convert_copy")
    assert (call["source"], call["target_format"], call["output"]) == ((library / FILE_PATH).resolve(), "mobi", output)
    row = stored_request(req.id)
    assert (row.state, row.result_message) == ("completed", "The MOBI copy is ready.")
    assert (library / FILE_PATH).read_bytes() == SOURCE_BYTES


async def test_an_existing_copy_is_reused_without_converting(data_dir, library, volumes, ctx, converter):
    fingerprint = current_fingerprint(library)
    existing = write_copy(data_dir, volumes["1"], f"{fingerprint}.mobi")
    req = claimed(volumes["1"], "mobi", fingerprint)

    handler.handle_device_copy(req, ctx)
    await finish_runs()

    assert converter.calls_to("convert_copy") == []
    assert existing.read_bytes() == b"copy"
    assert stored_request(req.id).state == "completed"


async def test_a_new_copy_replaces_the_copies_of_the_older_file_version(data_dir, library, volumes, ctx):
    old = write_copy(data_dir, volumes["1"], "fedcba9876543210.mobi")
    req = claimed(volumes["1"], "mobi", current_fingerprint(library))

    handler.handle_device_copy(req, ctx)
    await finish_runs()

    assert not old.exists()


async def test_a_failed_conversion_fails_the_request_and_leaves_no_copy(data_dir, library, volumes, ctx, converter):
    converter.fail("convert_copy", ConversionError("ebook-convert failed with exit code 1: bad input"))
    fingerprint = current_fingerprint(library)
    req = claimed(volumes["1"], "mobi", fingerprint)

    handler.handle_device_copy(req, ctx)
    await finish_runs()

    row = stored_request(req.id)
    assert row.state == "failed"
    assert row.result_message == "The MOBI copy could not be made: ebook-convert failed with exit code 1: bad input"
    assert not device_copy.copy_path(data_dir, volumes["1"], fingerprint, "mobi").exists()


async def test_a_volume_without_its_library_file_fails_the_request(library, volumes, ctx, converter):
    fingerprint = current_fingerprint(library)
    (library / FILE_PATH).unlink()
    req = claimed(volumes["1"], "mobi", fingerprint)

    handler.handle_device_copy(req, ctx)
    await finish_runs()

    row = stored_request(req.id)
    assert (row.state, row.result_message) == ("failed", handler.NO_FILE_MESSAGE)
    assert converter.calls_to("convert_copy") == []


class GatedConverter(FakeConverterRunner):
    """Holds every conversion until the test lets it finish, and records how many ran at once."""

    def __init__(self) -> None:
        super().__init__()
        self.gate = asyncio.Event()
        self.active = 0
        self.most_active = 0
        self.started = 0

    async def convert_copy(self, source, target_format, output):
        self.active += 1
        self.started += 1
        self.most_active = max(self.most_active, self.active)
        try:
            await self.gate.wait()
            return await super().convert_copy(source, target_format, output)
        finally:
            self.active -= 1


async def test_conversions_run_one_after_the_other(library, volumes, ctx):
    ctx.converter = GatedConverter()
    fingerprint = current_fingerprint(library)
    first = claimed(volumes["1"], "mobi", fingerprint)
    second = claimed(volumes["1"], "pdf", fingerprint)

    handler.handle_device_copy(first, ctx)
    handler.handle_device_copy(second, ctx)
    for _ in range(20):
        await asyncio.sleep(0)
    assert ctx.converter.started == 1
    ctx.converter.gate.set()
    await finish_runs()

    assert ctx.converter.started == 2
    assert ctx.converter.most_active == 1
    assert [stored_request(req.id).state for req in (first, second)] == ["completed", "completed"]


async def test_stopping_the_worker_cancels_the_conversion_and_leaves_the_request_running(library, volumes, ctx):
    ctx.converter = GatedConverter()
    req = claimed(volumes["1"], "mobi", current_fingerprint(library))
    handler.handle_device_copy(req, ctx)
    for _ in range(20):
        await asyncio.sleep(0)
    assert ctx.converter.active == 1

    handler.stop(ctx)
    await finish_runs()

    assert ctx.converter.active == 0
    assert stored_request(req.id).state == "running"
    assert handler._runs == set()


# Worker_Requests for copies


def test_two_asks_for_the_same_copy_share_one_request(db_session_factory):
    scope = device_copy.request_scope(5, "mobi", "0123456789abcdef")

    first = worker_requests.create(worker_requests.KIND_DEVICE_COPY, scope, {"volume_id": 5}, user_id=1)
    second = worker_requests.create(worker_requests.KIND_DEVICE_COPY, scope, {"volume_id": 5}, user_id=2)
    other = worker_requests.create(
        worker_requests.KIND_DEVICE_COPY, device_copy.request_scope(5, "pdf", "0123456789abcdef"), {}, user_id=1
    )

    assert first.id == second.id
    assert other.id != first.id


def test_the_latest_request_is_found_in_any_state(db_session_factory):
    scope = device_copy.request_scope(5, "mobi", "0123456789abcdef")
    assert worker_requests.find_latest(worker_requests.KIND_DEVICE_COPY, scope) is None
    req = worker_requests.create(worker_requests.KIND_DEVICE_COPY, scope, {}, user_id=1)
    worker_requests.finish(req, worker_requests.STATE_FAILED, "The MOBI copy could not be made: bad")

    latest = worker_requests.find_latest(worker_requests.KIND_DEVICE_COPY, scope)
    assert (latest.id, latest.state) == (req.id, "failed")
    assert latest.result_message == "The MOBI copy could not be made: bad"

    again = worker_requests.create(worker_requests.KIND_DEVICE_COPY, scope, {}, user_id=1)
    assert again.id != req.id
    assert worker_requests.find_latest(worker_requests.KIND_DEVICE_COPY, scope).id == again.id
