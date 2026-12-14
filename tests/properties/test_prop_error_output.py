"""Property tests: a failed download stores only the last lines of Downloader error output, without control characters."""
from __future__ import annotations

import asyncio
import unicodedata
import uuid
from types import SimpleNamespace

import pytest
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from models.models import AppSettings, DownloadJob, Manga, Volume
from services.download_manager import DownloadManager
from services.downloader_runner import ERROR_TAIL_LINES, DownloaderRunner, sanitize_error_output
from tests.fakes import FakeFileRegistrar, SubprocessRecorder

MAX_LINES = 20
# Newline is the only control character allowed, as the separator between stored lines.
LINE_SEPARATOR = "\n"

# Escape, carriage return and line feed are left out: they start ANSI sequences or end lines.
control_noise = st.characters(categories=["Cc"]).filter(lambda ch: ch not in "\x1b\r\n\t")
ansi_noise = st.sampled_from(
    ["\x1b[31m", "\x1b[0m", "\x1b[2K", "\x1b[1;32;40m", "\x1b[?25l", "\x1b]0;mangadex-downloader\x07", "\x1bM"]
)
content = st.text(
    alphabet=st.characters(exclude_categories=["Cc", "Cs", "Zl", "Zp"]), min_size=1, max_size=30
)
separators = st.sampled_from(["\n", "\r\n", "\r"])


@st.composite
def noisy_output(draw):
    """Return (raw Downloader output, the cleaned lines it should give)."""
    raw, expected = [], []
    for _ in range(draw(st.integers(min_value=0, max_value=60))):
        segments = draw(st.lists(st.one_of(content, control_noise, ansi_noise), max_size=6))
        raw.append("".join(segments) + draw(separators))
        cleaned = "".join(s for s in segments if not _is_noise(s)).strip()
        if cleaned:
            expected.append(cleaned)
    # The last line may lack a terminator, as when the Downloader dies mid-write.
    if raw and draw(st.booleans()):
        raw[-1] = raw[-1].rstrip("\r\n")
    return "".join(raw), expected


def _is_noise(segment):
    return segment.startswith("\x1b") or all(unicodedata.category(ch) == "Cc" for ch in segment)


def _assert_clean_and_bounded(message):
    assert len(message.split(LINE_SEPARATOR)) <= MAX_LINES
    assert not any(unicodedata.category(ch) == "Cc" for ch in message if ch != LINE_SEPARATOR)


reuse_fixture = settings(suppress_health_check=[HealthCheck.function_scoped_fixture], deadline=None)


@given(noisy_output())
def test_sanitised_output_is_the_clean_tail(output):
    raw, expected = output
    message = sanitize_error_output(raw)
    _assert_clean_and_bounded(message)
    assert message == LINE_SEPARATOR.join(expected[-MAX_LINES:])


@given(st.text(max_size=3000))
def test_any_text_sanitises_to_a_clean_bounded_message(raw):
    _assert_clean_and_bounded(sanitize_error_output(raw))


def _run_downloader(recorder, runner, manga, snapshot):
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(asyncio, "create_subprocess_exec", recorder.create_subprocess_exec)
        patch.setattr(asyncio.subprocess, "create_subprocess_exec", recorder.create_subprocess_exec)
        return asyncio.run(runner.run(manga, snapshot))


@given(
    stderr=st.binary(max_size=3000),
    returncode=st.integers(min_value=1, max_value=255),
    hang=st.booleans(),
)
def test_runner_error_output_is_clean_and_bounded_for_any_bytes(stderr, returncode, hang):
    manga = Manga(mangadex_id=str(uuid.uuid4()), title="Blue Sky", titles={"en": "Blue Sky"})
    recorder = SubprocessRecorder()
    recorder.queue(returncode=returncode, stderr=stderr, hang=hang)
    # A zero timeout makes a hanging process hit the timeout path at once.
    runner = DownloaderRunner(program="mangadex-downloader", timeout=0 if hang else 60, terminate_grace=1)
    snapshot = SimpleNamespace(
        library_root="/library", default_format="epub", preferred_language="en",
        title_preference="english", image_quality="original", log_level="info",
    )

    result = _run_downloader(recorder, runner, manga, snapshot)

    assert result.returncode != 0
    assert result.timed_out is hang
    _assert_clean_and_bounded(result.error_output)


@pytest.fixture
def stored_setup(db_session_factory, tmp_dir):
    library = tmp_dir / "library"
    library.mkdir()
    with db_session_factory() as session:
        session.add(AppSettings(id=1, library_root=str(library.resolve())))
        manga = Manga(mangadex_id=str(uuid.uuid4()), title="Blue Sky", titles={"en": "Blue Sky"})
        session.add(manga)
        session.flush()
        session.add(Volume(manga_id=manga.id, volume_label="1", sort_key=1.0, file_state="queued"))
        session.commit()
        manga_id = manga.id
    return db_session_factory, manga_id


@reuse_fixture
@given(output=noisy_output(), returncode=st.integers(min_value=1, max_value=255))
def test_failed_job_stores_the_clean_tail_of_the_error_output(stored_setup, output, returncode):
    factory, manga_id = stored_setup
    raw, expected = output
    with factory() as session:
        job = DownloadJob(manga_id=manga_id, scope="all", volume_labels=["1"], state="downloading")
        session.add(job)
        session.commit()
        job_id = job.id

    recorder = SubprocessRecorder()
    recorder.queue(returncode=returncode, stderr=raw.encode("utf-8"))
    ctx = SimpleNamespace(
        downloader=DownloaderRunner(program="mangadex-downloader"), file_registrar=FakeFileRegistrar(), clock=None
    )
    manager = DownloadManager(factory, cancel_poll_seconds=0.01)
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(asyncio, "create_subprocess_exec", recorder.create_subprocess_exec)
        patch.setattr(asyncio.subprocess, "create_subprocess_exec", recorder.create_subprocess_exec)
        state = asyncio.run(manager.run_job(SimpleNamespace(id=job_id), ctx))

    with factory() as session:
        stored = session.get(DownloadJob, job_id).error_message
    assert state == "failed"
    assert len(recorder.processes) == 1
    _assert_clean_and_bounded(stored)
    if expected:
        assert stored == LINE_SEPARATOR.join(expected[-MAX_LINES:])


def test_tail_length_matches_the_stored_limit():
    assert ERROR_TAIL_LINES == MAX_LINES
