"""Property tests for the search query length rule of the input validator."""
import pytest
from hypothesis import given
from hypothesis import strategies as st

from app.validators import SEARCH_QUERY_MAX, ValidationError, validate_search_query

# Mixes ASCII and Unicode whitespace because str.strip() trims both.
WHITESPACE = " \t\n\r\x0b\x0c\x1c\x1d\x1e\x1f\x85\xa0\u1680\u2003\u2028\u2029\u202f\u3000"

whitespace_runs = st.text(alphabet=WHITESPACE, max_size=8)
visible_chars = st.characters(blacklist_categories=("Cs",)).filter(lambda c: not c.isspace())


@st.composite
def padded_queries(draw):
    """A core of chosen length that strip() leaves intact, wrapped in whitespace padding."""
    # Lengths cluster near the bounds, where an off-by-one would show.
    length = draw(
        st.one_of(
            st.integers(min_value=0, max_value=3),
            st.integers(min_value=SEARCH_QUERY_MAX - 3, max_value=SEARCH_QUERY_MAX + 3),
            st.integers(min_value=0, max_value=SEARCH_QUERY_MAX + 40),
        )
    )
    if length == 0:
        core = ""
    elif length == 1:
        core = draw(visible_chars)
    else:
        middle = draw(
            st.text(
                alphabet=st.one_of(visible_chars, st.sampled_from(WHITESPACE)),
                min_size=length - 2,
                max_size=length - 2,
            )
        )
        core = draw(visible_chars) + middle + draw(visible_chars)
    return draw(whitespace_runs) + core + draw(whitespace_runs)


any_queries = st.one_of(
    st.text(max_size=SEARCH_QUERY_MAX + 40),
    st.text(alphabet=WHITESPACE, max_size=20),
    padded_queries(),
)


def _assert_follows_length_rule(raw: str) -> None:
    trimmed = raw.strip()
    if 1 <= len(trimmed) <= SEARCH_QUERY_MAX:
        assert validate_search_query(raw) == trimmed
    else:
        with pytest.raises(ValidationError) as excinfo:
            validate_search_query(raw)
        assert excinfo.value.field == "query"
        # The rejection must tell the user the rule, not just that the query is bad.
        assert f"1 to {SEARCH_QUERY_MAX}" in excinfo.value.message


@given(any_queries)
def test_query_accepted_only_when_trimmed_length_is_within_bounds(raw):
    _assert_follows_length_rule(raw)


@given(padded_queries())
def test_padding_does_not_count_toward_query_length(raw):
    _assert_follows_length_rule(raw)


@given(whitespace_runs, whitespace_runs)
def test_queries_at_the_length_bounds(left, right):
    for length, accepted in ((1, True), (SEARCH_QUERY_MAX, True), (SEARCH_QUERY_MAX + 1, False)):
        raw = left + "a" * length + right
        if accepted:
            assert validate_search_query(raw) == "a" * length
        else:
            with pytest.raises(ValidationError):
                validate_search_query(raw)
