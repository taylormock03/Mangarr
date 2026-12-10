"""Download progress: reads the Downloader's log lines, plans page totals and builds the bar the pages show.
Imported by the Web_App as well, so it must not import the worker or the Downloader runner.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Literal, Sequence

from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from models.models import Chapter
from services.library_common import (
    NO_VOLUME_FILE_LABEL,
    NON_NUMERIC_SORT_KEY,
    UNKNOWN_VOLUME_LABEL,
    UNKNOWN_VOLUME_SORT_KEY,
    volume_sort_key,
)

PHASE_DOWNLOADING = "downloading"
PHASE_CONVERTING = "converting"
PAUSED_LABEL = "Paused by a MangaDex rate limit"

# Messages of mangadex-downloader 3.1.4, after the runner strips colours and control characters.
_PAGE_RE = re.compile(r"^\[INFO\] Downloading (?P<chapter>.+) page (?P<page>\d+)$")
_VOLUME_DONE_RE = re.compile(
    r"^\[INFO\] (?:Vol\. (?P<volume>.+?)|No Volume) has finished download, converting chapters to "
)
_VOLUME_KEPT_RE = re.compile(
    r"^\[INFO\] (?P<q>['\"])(?P<file>.+)(?P=q) is "
    r"(?:exist and replace is False, cancelling download\.\.\.|verified and no need to re-download)$"
)
# The last " Vol. " wins, since the folder name in front of it may contain one too.
_FILE_VOLUME_RE = re.compile(r"^.*Vol\. (?P<volume>.+)\.[A-Za-z0-9]+$")
_RATE_LIMITED_RE = re.compile(r"^\[INFO\] We being rate limited, sleeping for [\d.]+")


@dataclass(frozen=True)
class ProgressEvent:
    kind: Literal["page", "volume_done", "rate_limited"]
    chapter: str | None = None
    page: int | None = None
    volume: str | None = None


def _volume_label(volume: str | None) -> str:
    if volume is None or volume == NO_VOLUME_FILE_LABEL:
        return UNKNOWN_VOLUME_LABEL
    return volume


def parse_line(line: str) -> ProgressEvent | None:
    """Return the progress event a Downloader log line reports, or None for any other line."""
    match = _PAGE_RE.match(line)
    if match:
        return ProgressEvent("page", chapter=match["chapter"], page=int(match["page"]))
    match = _VOLUME_DONE_RE.match(line)
    if match:
        return ProgressEvent("volume_done", volume=_volume_label(match["volume"]))
    match = _VOLUME_KEPT_RE.match(line)
    if match:
        file_match = _FILE_VOLUME_RE.match(match["file"])
        if file_match:
            return ProgressEvent("volume_done", volume=_volume_label(file_match["volume"]))
        return None
    if _RATE_LIMITED_RE.match(line):
        return ProgressEvent("rate_limited")
    return None


# --- planned pages -------------------------------------------------------------


@dataclass(frozen=True)
class RunPlan:
    """Pages one Downloader run is expected to fetch, by Volume_Label."""

    volumes: dict[str, int]

    @property
    def total(self) -> int:
        return sum(self.volumes.values())


def _bound(label: str) -> float | None:
    key = volume_sort_key(label)
    if key in (UNKNOWN_VOLUME_SORT_KEY, NON_NUMERIC_SORT_KEY, 0):
        return None
    return key


def _in_run(sort_key: float, volume_range: tuple[str, str] | None) -> bool:
    # Same filter as the Downloader gets: only numbered volumes above 0 are filtered, the rest always pass.
    if volume_range is None or not 0 < sort_key < NON_NUMERIC_SORT_KEY:
        return True
    start, end = (_bound(label) for label in volume_range)
    if start is None and end is None:
        return False
    return (start is None or sort_key >= start) and (end is None or sort_key <= end)


def plan_runs(
    session: Session,
    manga_id: int,
    language: str,
    volume_ranges: Sequence[tuple[str, str] | None],
) -> list[RunPlan] | None:
    """Plan the pages of each Downloader run of a job; None when no page count is known."""
    # External chapters are never stored, and groups with only external chapters have none, so the
    # Downloader's external filter and group blacklist need no rule here.
    rows = session.execute(
        select(Chapter.volume_label, Chapter.chapter_number, Chapter.publish_date, Chapter.pages)
        .where(
            Chapter.manga_id == manga_id,
            or_(Chapter.language == language, Chapter.language.is_(None)),
        )
        .order_by(Chapter.id)
    ).all()
    # The Downloader keeps one copy per volume and chapter number, the newest one.
    copies: dict[tuple[str, str | None], tuple[datetime, int | None]] = {}
    for label, number, published, pages in rows:
        key = ((label or "").strip() or UNKNOWN_VOLUME_LABEL, number)
        published = published or datetime.min
        if key not in copies or published > copies[key][0]:
            copies[key] = (published, pages)
    known = [pages for _, pages in copies.values() if pages is not None]
    if not known:
        return None
    positive = [pages for pages in known if pages > 0]
    estimate = round(sum(positive) / len(positive)) if positive else 0
    by_volume: dict[str, int] = {}
    for (label, _), (_, pages) in copies.items():
        pages = estimate if pages is None else pages
        # The Downloader skips chapters without pages.
        if pages > 0:
            by_volume[label] = by_volume.get(label, 0) + pages
    return [
        RunPlan({label: pages for label, pages in by_volume.items() if _in_run(volume_sort_key(label), bounds)})
        for bounds in volume_ranges
    ]


# --- tracking --------------------------------------------------------------------


class ProgressTracker:
    """Turns the log lines of a job's Downloader runs into a progress snapshot that never goes back."""

    def __init__(self, runs: list[RunPlan] | None) -> None:
        self._runs = runs
        self._total = sum(run.total for run in runs) if runs is not None else None
        self._matched = False
        self._paused = False
        self._completed = 0
        self._done = 0
        self._plan: RunPlan | None = None
        self._reset_run()

    def _reset_run(self) -> None:
        # A re-fetch after a network error starts a chapter's pages again, so keep the highest page.
        self._chapter_max: dict[str, int] = {}
        self._finished: set[str] = set()
        self._finished_plan = 0
        self._pages_at_finish = 0

    def start_run(self, index: int) -> None:
        self._reset_run()
        runs = self._runs
        self._plan = runs[index] if runs is not None and 0 <= index < len(runs) else None

    def _run_done(self) -> int:
        pages = sum(self._chapter_max.values())
        done = self._finished_plan + max(0, pages - self._pages_at_finish)
        if self._plan is not None:
            done = min(done, self._plan.total)
        return done

    def _update_done(self, run_done: int) -> None:
        self._done = max(self._done, self._completed + run_done)

    def feed(self, line: str) -> tuple[bool, bool]:
        """Read one log line; returns whether the snapshot changed and whether it must be written now."""
        event = parse_line(line)
        if event is None:
            return False, False
        before = self.snapshot()
        was_paused = self._paused
        if event.kind == "rate_limited":
            self._paused = True
        elif event.kind == "page":
            self._matched = True
            self._paused = False
            self._chapter_max[event.chapter] = max(self._chapter_max.get(event.chapter, 0), event.page)
        else:
            self._matched = True
            if event.volume not in self._finished:
                self._finished.add(event.volume)
                pages = sum(self._chapter_max.values())
                planned = self._plan.volumes.get(event.volume, 0) if self._plan is not None else 0
                # A volume missing from the plan keeps the pages counted for it.
                self._finished_plan += max(planned, pages - self._pages_at_finish)
                self._pages_at_finish = pages
        self._update_done(self._run_done())
        return self.snapshot() != before, self._paused != was_paused

    def end_run(self, success: bool) -> None:
        # Without a matched line the run's output is unreadable, so its plan is not claimed as done.
        if success and self._plan is not None and self._matched:
            self._completed += self._plan.total
        else:
            self._completed += self._run_done()
        self._paused = False
        self._update_done(0)
        self._reset_run()
        self._plan = None

    def snapshot(self) -> dict[str, Any]:
        total = self._total if self._matched else None
        done = min(self._done, total) if total is not None else self._done
        return {"phase": PHASE_DOWNLOADING, "done": done, "total": total, "paused": self._paused}


def converting_snapshot(current: int, total: int) -> dict[str, Any]:
    return {"phase": PHASE_CONVERTING, "done": current - 1, "total": total, "current": current}


# --- web view --------------------------------------------------------------------


@dataclass(frozen=True)
class ProgressView:
    # None draws an indeterminate bar.
    percent: int | None
    label: str
    stopped: bool = False


_SHOWN_STATES = frozenset({"downloading", "converting", "failed", "cancelled"})
_STOPPED_STATES = frozenset({"failed", "cancelled"})


def _count(value: Any) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        return None
    return value


def _percent(done: int, total: int | None) -> int | None:
    if not total:
        return None
    return min(99, done * 100 // total)


def describe_progress(state: Any, progress: Any) -> ProgressView | None:
    """Return the bar for a job, or None when it has none; stored values are checked, not trusted."""
    if state not in _SHOWN_STATES or not isinstance(progress, dict):
        return None
    stopped = state in _STOPPED_STATES
    done = _count(progress.get("done"))
    if done is None:
        return None
    phase = progress.get("phase")
    if phase == PHASE_CONVERTING:
        total = _count(progress.get("total"))
        current = _count(progress.get("current"))
        if not total or not current or current > total:
            return None
        percent = _percent(done, total)
        if stopped:
            return ProgressView(percent, f"Stopped while converting volume {current} of {total}", stopped=True)
        return ProgressView(percent, f"Converting volume {current} of {total}")
    if phase != PHASE_DOWNLOADING:
        return None
    raw_total = progress.get("total")
    total = _count(raw_total)
    if raw_total is not None and total is None:
        return None
    paused = progress.get("paused", False)
    if not isinstance(paused, bool):
        return None
    percent = _percent(done, total)
    if stopped:
        if done == 0:
            return None
        if percent is None:
            return ProgressView(None, f"Stopped after {done} pages", stopped=True)
        return ProgressView(percent, f"Stopped at {percent}% ({done} of {total} pages)", stopped=True)
    if done == 0:
        label = "Starting download"
    elif total is not None:
        label = f"{done} of {total} pages"
    else:
        label = f"{done} pages"
    if paused:
        label += f" · {PAUSED_LABEL}"
    return ProgressView(percent, label)
