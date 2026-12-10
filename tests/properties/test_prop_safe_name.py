"""Property tests: Safe_Name strips hostile characters and paths built from it stay inside their root."""
import unicodedata

import pytest
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from app.validators import safe_name
from config.paths import COVER_CACHE_DIR, safe_join

MAX_LENGTH = 150
SEPARATORS = "/\\"
RESERVED = ':*?"<>|'

hostile_fragments = st.one_of(
    st.sampled_from(list(SEPARATORS + RESERVED)),
    st.sampled_from(["..", "../", "..\\", "/..", ".", " ", "...", " . ", "../../etc/passwd", "C:\\Windows"]),
    st.characters(categories=["Cc"]),
    st.text(max_size=12),
    # Long runs push the result past the length limit so truncation is exercised.
    st.text(alphabet=st.sampled_from("ab. "), min_size=140, max_size=220),
)
hostile_titles = st.lists(hostile_fragments, max_size=30).map("".join)

# The root fixture is only read, so sharing it across examples is safe.
fixture_settings = settings(suppress_health_check=[HealthCheck.function_scoped_fixture])


@pytest.fixture
def roots(tmp_dir):
    library_root = tmp_dir / "library"
    data_dir = tmp_dir / "data"
    library_root.mkdir()
    data_dir.mkdir()
    return library_root.resolve(), data_dir.resolve()


@given(hostile_titles)
def test_safe_name_drops_unsafe_characters_and_respects_length(title):
    name = safe_name(title)

    assert len(name) <= MAX_LENGTH
    assert not any(ch in SEPARATORS + RESERVED for ch in name)
    assert not any(unicodedata.category(ch) == "Cc" for ch in name)
    assert name == name.strip(". ")


@fixture_settings
@given(title=hostile_titles, volume=st.integers(min_value=0, max_value=9999))
def test_paths_built_from_safe_name_stay_inside_their_root(roots, title, volume):
    name = safe_name(title)

    for root in roots:
        folder = safe_join(root, name)
        assert folder.is_relative_to(root)
        # An empty name addresses the root itself, which callers replace with a fallback name.
        if name:
            # One component directly under the root means no traversal or nested path slipped through.
            assert folder.parent == root

        volume_file = safe_join(root, name, f"{name} Vol. {volume}.epub")
        assert volume_file.parent == folder
        assert volume_file.is_relative_to(root)

    cover = safe_join(roots[1], COVER_CACHE_DIR, f"{name}.jpg")
    assert cover.parent == roots[1] / COVER_CACHE_DIR
