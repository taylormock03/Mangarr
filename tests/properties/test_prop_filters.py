import pytest
from hypothesis import given
from hypothesis import strategies as st

from app.validators import ValidationError, validate_status, validate_tags

# Written out here rather than imported, so the test checks the documented list.
OFFERED_STATUSES = ("ongoing", "completed", "hiatus", "cancelled")

tag_ids = st.uuids().map(str)


def _near_misses(valid):
    # Values a lenient check (case folding, trimming) would wrongly accept.
    return st.sampled_from(valid).flatmap(
        lambda v: st.sampled_from([v.upper(), v.title(), f" {v}", f"{v} ", f"{v}\n", v[:-1]])
    )


@st.composite
def tag_filters_with_one_unknown(draw):
    offered = draw(st.sets(tag_ids, max_size=20))
    known = draw(st.lists(st.sampled_from(sorted(offered)), max_size=5)) if offered else []
    candidates = st.text(max_size=40) | tag_ids
    if offered:
        candidates |= _near_misses(sorted(offered))
    unknown = draw(candidates.filter(lambda v: v not in offered))
    position = draw(st.integers(0, len(known)))
    return offered, known[:position] + [unknown] + known[position:], unknown


@st.composite
def status_filters_with_one_unknown(draw):
    known = draw(st.lists(st.sampled_from(OFFERED_STATUSES), max_size=4))
    unknown = draw(
        (st.text(max_size=40) | _near_misses(OFFERED_STATUSES)).filter(
            lambda v: v not in OFFERED_STATUSES
        )
    )
    position = draw(st.integers(0, len(known)))
    return known[:position] + [unknown] + known[position:], unknown


def _names_value(message, value):
    # A bare substring check would pass for short values like "a" that occur in the fixed wording.
    return message.endswith(f": {value}")


@given(tag_filters_with_one_unknown())
def test_tag_absent_from_offered_list_is_rejected_and_named(case):
    offered, submitted, unknown = case
    with pytest.raises(ValidationError) as caught:
        validate_tags(submitted, offered)
    assert caught.value.field == "tags"
    assert _names_value(caught.value.message, unknown)


@given(status_filters_with_one_unknown())
def test_status_absent_from_offered_list_is_rejected_and_named(case):
    submitted, unknown = case
    with pytest.raises(ValidationError) as caught:
        validate_status(submitted)
    assert caught.value.field == "status"
    assert _names_value(caught.value.message, unknown)


# Guards against a validator that passes the rejection tests by refusing everything.
@given(st.sets(tag_ids, min_size=1, max_size=20).flatmap(
    lambda offered: st.tuples(st.just(offered), st.lists(st.sampled_from(sorted(offered)), max_size=5))
))
def test_tags_from_offered_list_are_accepted(case):
    offered, submitted = case
    assert validate_tags(submitted, offered) == submitted


@given(st.lists(st.sampled_from(OFFERED_STATUSES), max_size=4))
def test_statuses_from_offered_list_are_accepted(submitted):
    assert validate_status(submitted) == submitted
