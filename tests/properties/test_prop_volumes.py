from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal

from hypothesis import given
from hypothesis import strategies as st

from services.interfaces import ChapterMeta
from services.library_common import UNKNOWN_VOLUME_LABEL, group_chapters

# MangaDex sends null for chapters outside any volume; blank strings mean the same.
_NO_VOLUME = st.sampled_from([None, "", " ", "\t"])

_INTEGER_LABEL = st.integers(min_value=0, max_value=300).map(str)
_DECIMAL_LABEL = st.builds(
    lambda whole, frac: f"{whole}.{frac}",
    st.integers(min_value=0, max_value=300),
    st.text(alphabet="0123456789", min_size=1, max_size=2),
)
# Leading zeros check that the label is kept as text rather than re-rendered from a number.
_PADDED_LABEL = st.integers(min_value=0, max_value=99).map(lambda n: f"0{n}")
_NUMBERED = st.one_of(_INTEGER_LABEL, _DECIMAL_LABEL, _PADDED_LABEL)
_UNNUMBERED = st.sampled_from(["Special", "Extra", "1-2"])

_BASE_DATE = datetime(2020, 1, 1, tzinfo=timezone.utc)


def _is_numbered(label: str | None) -> bool:
    return (
        label is not None
        and label.strip() != ""
        and label not in {UNKNOWN_VOLUME_LABEL, "Special", "Extra", "1-2"}
    )


def _is_unlabelled(label: str | None) -> bool:
    return label is None or label.strip() == ""


@st.composite
def chapter_lists(draw, labels=st.one_of(_NO_VOLUME, _NUMBERED, _UNNUMBERED)):
    reported = draw(st.lists(labels, max_size=40))
    chapters = []
    for index, label in enumerate(reported):
        day = draw(st.none() | st.integers(min_value=0, max_value=2000))
        chapters.append(
            ChapterMeta(
                id=f"chapter-{index}",
                chapter_number=str(index + 1),
                volume_label=label,
                title=None,
                language="en",
                publish_date=None if day is None else _BASE_DATE + timedelta(days=day),
            )
        )
    return chapters


@given(chapter_lists())
def test_chapters_without_a_volume_go_to_the_unknown_volume(chapters):
    volumes = group_chapters(chapters)
    by_label = {v.volume_label: v for v in volumes}
    unlabelled = {c.id for c in chapters if _is_unlabelled(c.volume_label)}

    if unlabelled:
        unknown = by_label[UNKNOWN_VOLUME_LABEL]
        assert {c.id for c in unknown.chapters} == unlabelled
        assert unknown.chapter_count == len(unlabelled)
    else:
        assert UNKNOWN_VOLUME_LABEL not in by_label


@given(chapter_lists())
def test_reported_volume_labels_are_kept_verbatim(chapters):
    volumes = group_chapters(chapters)
    labels = [v.volume_label for v in volumes]
    assert len(labels) == len(set(labels))

    expected = {c.volume_label for c in chapters if not _is_unlabelled(c.volume_label)}
    if any(_is_unlabelled(c.volume_label) for c in chapters):
        expected.add(UNKNOWN_VOLUME_LABEL)
    assert set(labels) == expected

    for volume in volumes:
        assert volume.chapter_count == len(volume.chapters)
        if volume.volume_label != UNKNOWN_VOLUME_LABEL:
            assert all(c.volume_label == volume.volume_label for c in volume.chapters)

    grouped_ids = sorted(c.id for v in volumes for c in v.chapters)
    assert grouped_ids == sorted(c.id for c in chapters)


@given(chapter_lists())
def test_unknown_volume_sorts_after_every_numbered_volume(chapters):
    volumes = group_chapters(chapters)
    labels = [v.volume_label for v in volumes]
    numbered_positions = [i for i, label in enumerate(labels) if _is_numbered(label)]

    if UNKNOWN_VOLUME_LABEL in labels:
        unknown_position = labels.index(UNKNOWN_VOLUME_LABEL)
        assert all(i < unknown_position for i in numbered_positions)
        assert volumes[unknown_position].sort_key > max(
            (volumes[i].sort_key for i in numbered_positions), default=float("-inf")
        )


@given(chapter_lists(labels=st.one_of(_NO_VOLUME, _NUMBERED)))
def test_numbered_volumes_are_in_numeric_order(chapters):
    volumes = group_chapters(chapters)
    numbered = [v for v in volumes if v.volume_label != UNKNOWN_VOLUME_LABEL]

    # Decimal avoids float rounding deciding the expected order of labels like "10.5".
    values = [Decimal(v.volume_label) for v in numbered]
    assert values == sorted(values)
    assert all(v.sort_key == float(v.volume_label) for v in numbered)
    if len(numbered) < len(volumes):
        assert volumes[-1].volume_label == UNKNOWN_VOLUME_LABEL
