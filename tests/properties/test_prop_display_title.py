"""Property test: which title a Manga_Record displays."""
from __future__ import annotations

import uuid

from hypothesis import given
from hypothesis import strategies as st

from models.models import Manga
from services.library_common import display_title
from tests.fakes.settings import make_settings

# Includes a regional original ("zh-hk") whose romanization is keyed by the base language.
LANGUAGE_CODES = ["en", "ja", "ja-ro", "zh", "zh-hk", "zh-ro", "ko", "ko-ro", "fr"]
ORIGINAL_LANGUAGES = ["ja", "zh", "zh-hk", "ko", "en", "fr"]
PREFERENCES = ["original", "english", "romanized"]
STALE_CACHED_TITLE = "\x00stale cached title"

nonblank_text = st.text(min_size=1, max_size=40).filter(lambda s: s.strip())
# Blank strings stand in for titles MangaDex sends empty; they must never be chosen.
blank_text = st.sampled_from(["", " ", "\t", "  \n"])


def _nonblank(value):
    return isinstance(value, str) and bool(value.strip())


@st.composite
def title_maps(draw):
    """Language code -> title, with the main MangaDex title as the first entry."""
    codes = draw(st.permutations(LANGUAGE_CODES))
    count = draw(st.integers(min_value=1, max_value=len(codes)))
    # Tagging each title with its code keeps values distinct, so equality shows which entry was picked.
    titles = {codes[0]: f"{draw(nonblank_text)} [{codes[0]}]"}
    for code in codes[1:count]:
        titles[code] = draw(st.one_of(nonblank_text.map(lambda s, c=code: f"{s} [{c}]"), blank_text))
    return titles


custom_titles = st.one_of(st.none(), blank_text, st.text(min_size=1, max_size=200).filter(lambda s: s.strip()))


def _romanized(titles, original_language):
    if original_language:
        value = titles.get(f"{original_language.split('-')[0]}-ro")
        if _nonblank(value):
            return value
    return next((v for code, v in titles.items() if code.endswith("-ro") and _nonblank(v)), None)


def _expected(custom_title, titles, original_language, preference):
    if _nonblank(custom_title):
        return custom_title

    def lookup(code):
        value = titles.get(code) if code else None
        return value if _nonblank(value) else None

    preferred = {
        "english": lookup("en"),
        "original": lookup(original_language),
        "romanized": _romanized(titles, original_language),
    }[preference]
    return preferred or _romanized(titles, original_language) or next(iter(titles.values()))


@given(
    titles=title_maps(),
    original_language=st.one_of(st.none(), st.sampled_from(ORIGINAL_LANGUAGES)),
    custom_title=custom_titles,
    preference=st.sampled_from(PREFERENCES),
)
def test_display_title_follows_custom_then_preference_then_romanized_then_main(
    titles, original_language, custom_title, preference
):
    manga = Manga(
        mangadex_id=str(uuid.uuid4()),
        # The cached title may hold an old Custom_Title, so it must not resurface.
        title=STALE_CACHED_TITLE,
        titles=dict(titles),
        original_language=original_language,
        custom_title=custom_title,
    )

    result = display_title(manga, make_settings(title_preference=preference))

    assert result == _expected(custom_title, titles, original_language, preference)
    assert result != STALE_CACHED_TITLE
