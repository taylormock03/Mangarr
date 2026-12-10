"""Download progress: reading Downloader log lines, planning page totals and the bar the pages show."""
from datetime import datetime

import pytest

from models.models import Chapter, Manga
from services.database_utils import session_scope
from services.download_progress import (
    ProgressEvent,
    ProgressTracker,
    ProgressView,
    RunPlan,
    converting_snapshot,
    describe_progress,
    parse_line,
    plan_runs,
)
from services.library_common import UNKNOWN_VOLUME_LABEL
from tests.fixtures.downloader_lines import (
    CHAPTER_1,
    FETCHING_CHAPTERS,
    GETTING_IMAGES,
    NETWORK_FAILING,
    NO_VOLUME_DONE,
    NO_VOLUME_VERIFIED,
    ODD_GROUP_CHAPTER,
    ODD_GROUP_PAGE,
    PAGE_1,
    PAGE_2,
    PAGE_3,
    RATE_LIMITED,
    RECORDED_3_1_4_LINES,
    VOLUME_1_DONE,
    VOLUME_2_KEPT,
)

MANGA_ID = "0f6a2c3e-1b2d-4c5e-8f90-a1b2c3d4e5f6"


def _page(chapter, page):
    return f"[INFO] Downloading {chapter} page {page}"


def _feed(tracker, lines):
    return [tracker.feed(line) for line in lines]


# --- reading log lines ---------------------------------------------------------


@pytest.mark.parametrize(
    ("line", "event"),
    [
        (FETCHING_CHAPTERS, None),
        (GETTING_IMAGES, None),
        (PAGE_1, ProgressEvent("page", chapter=CHAPTER_1, page=1)),
        (PAGE_3, ProgressEvent("page", chapter=CHAPTER_1, page=3)),
        (NETWORK_FAILING, None),
        (RATE_LIMITED, ProgressEvent("rate_limited")),
        (VOLUME_1_DONE, ProgressEvent("volume_done", volume="1")),
        (VOLUME_2_KEPT, ProgressEvent("volume_done", volume="2")),
        (NO_VOLUME_VERIFIED, ProgressEvent("volume_done", volume=UNKNOWN_VOLUME_LABEL)),
        (NO_VOLUME_DONE, ProgressEvent("volume_done", volume=UNKNOWN_VOLUME_LABEL)),
        (ODD_GROUP_PAGE, ProgressEvent("page", chapter=ODD_GROUP_CHAPTER, page=7)),
    ],
)
def test_every_recorded_downloader_line_is_read(line, event):
    assert parse_line(line) == event


def test_the_recorded_lines_cover_every_case_read():
    assert {parse_line(line).kind for line in RECORDED_3_1_4_LINES if parse_line(line)} == {
        "page", "volume_done", "rate_limited"
    }


def test_the_volume_of_a_kept_file_is_the_last_one_in_its_name():
    line = "[INFO] 'Vol. 3 Collection Vol. 10.5.epub' is exist and replace is False, cancelling download..."
    assert parse_line(line) == ProgressEvent("volume_done", volume="10.5")


@pytest.mark.parametrize(
    "line",
    [
        "[DEBUG] Downloading [Group A] Chapter. 1 page 1",
        "[INFO] Downloading [Group A] Chapter. 1 page one",
        "Downloading [Group A] Chapter. 1 page 1",
        "[INFO] 'Blue Sky.epub' is exist and replace is False, cancelling download...",
        "",
    ],
)
def test_other_lines_are_not_progress(line):
    assert parse_line(line) is None


# --- tracking ------------------------------------------------------------------


def test_a_network_re_fetch_does_not_count_pages_twice():
    tracker = ProgressTracker([RunPlan({"1": 10})])
    tracker.start_run(0)
    _feed(tracker, [PAGE_1, PAGE_2, PAGE_3, NETWORK_FAILING, PAGE_1, PAGE_2, PAGE_3])
    assert tracker.snapshot() == {"phase": "downloading", "done": 3, "total": 10, "paused": False}


def test_done_never_goes_back():
    tracker = ProgressTracker([RunPlan({"1": 10})])
    tracker.start_run(0)
    seen = []
    for line in [PAGE_1, PAGE_2, PAGE_3, NETWORK_FAILING, PAGE_1, VOLUME_1_DONE, PAGE_1]:
        tracker.feed(line)
        seen.append(tracker.snapshot()["done"])
    assert seen == sorted(seen)


def test_a_finished_volume_lifts_the_count_to_its_plan():
    tracker = ProgressTracker([RunPlan({"1": 10, "2": 6})])
    tracker.start_run(0)
    _feed(tracker, [PAGE_1, PAGE_2, PAGE_3, VOLUME_1_DONE])
    assert tracker.snapshot()["done"] == 10
    tracker.feed(_page("[Group A] Volume. 2 Chapter. 5", 2))
    assert tracker.snapshot()["done"] == 12


def test_kept_volumes_count_as_done():
    tracker = ProgressTracker([RunPlan({"2": 6, UNKNOWN_VOLUME_LABEL: 4, "3": 5})])
    tracker.start_run(0)
    _feed(tracker, [VOLUME_2_KEPT, NO_VOLUME_VERIFIED])
    assert tracker.snapshot() == {"phase": "downloading", "done": 10, "total": 15, "paused": False}


def test_a_volume_finished_twice_is_counted_once():
    tracker = ProgressTracker([RunPlan({UNKNOWN_VOLUME_LABEL: 4, "3": 5})])
    tracker.start_run(0)
    _feed(tracker, [NO_VOLUME_VERIFIED, NO_VOLUME_DONE])
    assert tracker.snapshot()["done"] == 4


def test_a_rate_limit_pauses_until_the_next_page():
    tracker = ProgressTracker([RunPlan({"1": 10})])
    tracker.start_run(0)
    assert tracker.feed(PAGE_1) == (True, False)
    assert tracker.feed(RATE_LIMITED) == (True, True)
    assert tracker.snapshot()["paused"] is True
    assert tracker.feed(RATE_LIMITED) == (False, False)
    assert tracker.feed(PAGE_2) == (True, True)
    assert tracker.snapshot()["paused"] is False


def test_progress_adds_up_across_runs():
    tracker = ProgressTracker([RunPlan({"1": 10}), RunPlan({"3": 8})])
    tracker.start_run(0)
    _feed(tracker, [PAGE_1, PAGE_2])
    assert tracker.snapshot() == {"phase": "downloading", "done": 2, "total": 18, "paused": False}
    tracker.end_run(success=True)
    assert tracker.snapshot()["done"] == 10
    tracker.start_run(1)
    _feed(tracker, [_page("[Group A] Volume. 3 Chapter. 9", 1), _page("[Group A] Volume. 3 Chapter. 9", 2)])
    assert tracker.snapshot()["done"] == 12
    tracker.end_run(success=False)
    assert tracker.snapshot()["done"] == 12


def test_a_failed_run_keeps_only_the_pages_it_fetched():
    tracker = ProgressTracker([RunPlan({"1": 10}), RunPlan({"3": 8})])
    tracker.start_run(0)
    _feed(tracker, [PAGE_1, PAGE_2])
    tracker.end_run(success=False)
    tracker.start_run(1)
    tracker.feed(_page("[Group A] Volume. 3 Chapter. 9", 1))
    assert tracker.snapshot()["done"] == 3


def test_pages_beyond_the_plan_do_not_pass_the_total():
    tracker = ProgressTracker([RunPlan({"1": 2})])
    tracker.start_run(0)
    _feed(tracker, [PAGE_1, PAGE_2, PAGE_3])
    assert tracker.snapshot()["done"] == 2


def test_unrecognised_output_leaves_the_bar_indeterminate():
    tracker = ProgressTracker([RunPlan({"1": 10})])
    tracker.start_run(0)
    changes = _feed(tracker, [FETCHING_CHAPTERS, GETTING_IMAGES, NETWORK_FAILING, "[INFO] Something new"])
    tracker.end_run(success=True)
    assert changes == [(False, False)] * 4
    assert tracker.snapshot() == {"phase": "downloading", "done": 0, "total": None, "paused": False}


def test_without_a_plan_pages_are_counted_without_a_total():
    tracker = ProgressTracker(None)
    tracker.start_run(0)
    _feed(tracker, [PAGE_1, PAGE_2, VOLUME_1_DONE, ODD_GROUP_PAGE])
    tracker.end_run(success=True)
    assert tracker.snapshot() == {"phase": "downloading", "done": 9, "total": None, "paused": False}


def test_the_converting_snapshot_counts_finished_volumes():
    assert converting_snapshot(2, 3) == {"phase": "converting", "done": 1, "total": 3, "current": 2}


# --- planned pages ---------------------------------------------------------------


@pytest.fixture
def manga_id(db_session_factory):
    with session_scope(db_session_factory) as session:
        manga = Manga(mangadex_id=MANGA_ID, title="Blue Sky")
        session.add(manga)
        session.flush()
        return manga.id


def _seed(factory, manga_id, *chapters):
    """Store chapters as ``(volume_label, chapter_number, pages)`` or with a fourth ``(language, day)``."""
    with session_scope(factory) as session:
        for index, (label, number, pages, *rest) in enumerate(chapters):
            language, day = rest[0] if rest else ("en", 1)
            session.add(
                Chapter(
                    manga_id=manga_id,
                    mangadex_chapter_id=f"chapter-{index}",
                    volume_label=label,
                    chapter_number=number,
                    pages=pages,
                    language=language,
                    publish_date=datetime(2024, 1, day) if day else None,
                )
            )


def _plan(factory, manga_id, ranges, language="en"):
    with session_scope(factory) as session:
        return plan_runs(session, manga_id, language, ranges)


def test_the_plan_follows_each_run_s_volume_range(db_session_factory, manga_id):
    _seed(db_session_factory, manga_id, ("1", "1", 10), ("2", "2", 12), ("3", "3", 14), ("4", "4", 16))
    plans = _plan(db_session_factory, manga_id, [("1", "2"), ("4", "4")])
    assert [plan.volumes for plan in plans] == [{"1": 10, "2": 12}, {"4": 16}]
    assert [plan.total for plan in plans] == [22, 16]


def test_a_plan_without_a_range_takes_every_volume(db_session_factory, manga_id):
    _seed(db_session_factory, manga_id, ("1", "1", 10), (UNKNOWN_VOLUME_LABEL, "9", 5))
    (plan,) = _plan(db_session_factory, manga_id, [None])
    assert plan.volumes == {"1": 10, UNKNOWN_VOLUME_LABEL: 5}


def test_unnumbered_volumes_are_counted_in_every_run(db_session_factory, manga_id):
    _seed(
        db_session_factory, manga_id,
        ("1", "1", 10), ("3", "3", 14), (UNKNOWN_VOLUME_LABEL, "9", 5), ("0", "0", 3), ("Special", "s", 2),
    )
    plans = _plan(db_session_factory, manga_id, [("1", "1"), ("3", "3"), (UNKNOWN_VOLUME_LABEL, UNKNOWN_VOLUME_LABEL)])
    extra = {UNKNOWN_VOLUME_LABEL: 5, "0": 3, "Special": 2}
    assert [plan.volumes for plan in plans] == [{"1": 10, **extra}, {"3": 14, **extra}, extra]


def test_a_range_with_an_open_end_takes_the_volumes_from_its_start(db_session_factory, manga_id):
    _seed(db_session_factory, manga_id, ("1", "1", 10), ("2", "2", 12), (UNKNOWN_VOLUME_LABEL, "9", 5))
    (plan,) = _plan(db_session_factory, manga_id, [("2", UNKNOWN_VOLUME_LABEL)])
    assert plan.volumes == {"2": 12, UNKNOWN_VOLUME_LABEL: 5}


def test_only_the_newest_copy_of_a_chapter_is_counted(db_session_factory, manga_id):
    _seed(
        db_session_factory, manga_id,
        ("1", "1", 10, ("en", 3)), ("1", "1", 30, ("en", 5)), ("1", "1", 50, ("en", None)), ("1", "2", 7),
    )
    (plan,) = _plan(db_session_factory, manga_id, [None])
    assert plan.volumes == {"1": 37}


def test_chapters_without_pages_are_left_out(db_session_factory, manga_id):
    _seed(db_session_factory, manga_id, ("1", "1", 10), ("1", "2", 0), ("2", "3", 0))
    (plan,) = _plan(db_session_factory, manga_id, [None])
    assert plan.volumes == {"1": 10}


def test_unknown_page_counts_use_the_mean_of_the_known_ones(db_session_factory, manga_id):
    _seed(db_session_factory, manga_id, ("1", "1", 10), ("1", "2", 15), ("2", "3", None), ("2", "4", 0))
    (plan,) = _plan(db_session_factory, manga_id, [None])
    assert plan.volumes == {"1": 25, "2": 12}


def test_no_plan_when_no_page_count_is_known(db_session_factory, manga_id):
    _seed(db_session_factory, manga_id, ("1", "1", None), ("2", "2", None))
    assert _plan(db_session_factory, manga_id, [None]) is None


def test_chapters_in_other_languages_are_not_planned(db_session_factory, manga_id):
    _seed(db_session_factory, manga_id, ("1", "1", 10), ("1", "2", 20, ("fr", 1)), ("1", "3", 5, (None, 1)))
    (plan,) = _plan(db_session_factory, manga_id, [None])
    assert plan.volumes == {"1": 15}


# --- the bar the pages show ------------------------------------------------------


def _downloading(done, total, paused=False):
    return {"phase": "downloading", "done": done, "total": total, "paused": paused}


@pytest.mark.parametrize(
    ("state", "progress", "view"),
    [
        ("downloading", _downloading(312, 840), ProgressView(37, "312 of 840 pages")),
        ("downloading", _downloading(0, 840), ProgressView(0, "Starting download")),
        ("downloading", _downloading(0, None), ProgressView(None, "Starting download")),
        ("downloading", _downloading(12, None), ProgressView(None, "12 pages")),
        ("downloading", _downloading(840, 840), ProgressView(99, "840 of 840 pages")),
        (
            "downloading",
            _downloading(10, 40, paused=True),
            ProgressView(25, "10 of 40 pages · Paused by a MangaDex rate limit"),
        ),
        ("converting", converting_snapshot(2, 3), ProgressView(33, "Converting volume 2 of 3")),
        ("converting", converting_snapshot(1, 1), ProgressView(0, "Converting volume 1 of 1")),
        ("failed", _downloading(521, 840), ProgressView(62, "Stopped at 62% (521 of 840 pages)", stopped=True)),
        ("cancelled", _downloading(30, None), ProgressView(None, "Stopped after 30 pages", stopped=True)),
        (
            "failed",
            converting_snapshot(3, 4),
            ProgressView(50, "Stopped while converting volume 3 of 4", stopped=True),
        ),
        ("cancelled", _downloading(0, 840), None),
        ("queued", _downloading(10, 40), None),
        ("completed", _downloading(40, 40), None),
        ("downloading", None, None),
    ],
)
def test_the_bar_for_each_state_and_phase(state, progress, view):
    assert describe_progress(state, progress) == view


@pytest.mark.parametrize(
    "progress",
    [
        "50%",
        [],
        {},
        {"phase": "downloading", "done": "3", "total": 10},
        {"phase": "downloading", "done": True, "total": 10},
        {"phase": "downloading", "done": -1, "total": 10},
        {"phase": "downloading", "done": 3, "total": "10"},
        {"phase": "downloading", "done": 3, "total": 10, "paused": "no"},
        {"phase": "converting", "done": 0, "total": 2},
        {"phase": "converting", "done": 0, "total": 0, "current": 1},
        {"phase": "converting", "done": 2, "total": 2, "current": 3},
        {"phase": "uploading", "done": 3, "total": 10},
    ],
)
def test_malformed_progress_shows_no_bar(progress):
    assert describe_progress("downloading", progress) is None
