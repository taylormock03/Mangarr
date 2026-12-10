"""Property tests: download progress never goes back, stays within its total, and the bar stays below 100%."""
from __future__ import annotations

from hypothesis import given, settings
from hypothesis import strategies as st

from services.download_progress import ProgressTracker, RunPlan, describe_progress
from services.library_common import UNKNOWN_VOLUME_LABEL
from tests.fixtures.downloader_lines import RECORDED_3_1_4_LINES

volumes = st.sampled_from(["1", "2", "3", "10.5", UNKNOWN_VOLUME_LABEL])
generated_lines = st.one_of(
    st.builds(
        "[INFO] Downloading [Group] Volume. {} Chapter. {} page {}".format,
        volumes, st.integers(min_value=1, max_value=5), st.integers(min_value=0, max_value=60),
    ),
    st.builds("[INFO] Vol. {} has finished download, converting chapters to .epub file...".format, volumes),
    st.builds("[INFO] 'Blue Sky Vol. {}.epub' is exist and replace is False, cancelling download...".format, volumes),
    st.text(max_size=40),
)
lines = st.one_of(st.sampled_from(RECORDED_3_1_4_LINES), generated_lines)
plans = st.one_of(
    st.none(),
    st.lists(
        st.builds(RunPlan, st.dictionaries(volumes, st.integers(min_value=0, max_value=200), max_size=5)),
        min_size=1,
        max_size=4,
    ),
)


@settings(deadline=None)
@given(plans, st.data())
def test_progress_never_goes_back_and_stays_within_its_total(runs, data):
    tracker = ProgressTracker(runs)
    previous = 0
    for index in range(len(runs) if runs is not None else data.draw(st.integers(min_value=1, max_value=3))):
        tracker.start_run(index)
        for line in data.draw(st.lists(lines, max_size=30)):
            tracker.feed(line)
            snapshot = tracker.snapshot()
            assert snapshot["done"] >= previous
            if snapshot["total"] is not None:
                assert 0 <= snapshot["done"] <= snapshot["total"]
            view = describe_progress("downloading", snapshot)
            assert view is not None
            assert view.percent is None or 0 <= view.percent <= 99
            previous = snapshot["done"]
        tracker.end_run(data.draw(st.booleans()))
        assert tracker.snapshot()["done"] >= previous
        previous = tracker.snapshot()["done"]
