"""A file counts as an ebook exactly when its extension, dot included, is a known ebook one."""
from hypothesis import example, given
from hypothesis import strategies as st

from services.file_registration import is_ebook_file

EBOOK_EXTENSIONS = (".epub", ".cbz", ".pdf", ".mobi", ".azw3")

# Each is one edit away from a real extension, so a loose match (no dot, prefix, substring) shows up.
NEAR_MISSES = (
    "azw3",
    "epub",
    "xazw3",
    ".xazw3",
    ".azw",
    ".az3",
    ".epu",
    ".epubx",
    ".cbr",
    ".cbz.part",
    ".pdf~",
    ".mobi ",
    ". epub",
    ".epub.txt",
    ".zip",
    ".txt",
    # Cyrillic letters that look like Latin ones must not pass a case-insensitive comparison.
    ".\u0435pub",
    ".m\u043ebi",
    "",
)

# "/" separates path parts and NUL cannot occur in a name, so neither is part of a file name.
_NAME_CHARS = st.characters(blacklist_characters="/\x00")
stems = st.text(_NAME_CHARS, max_size=20)


@st.composite
def mixed_case(draw, text):
    return "".join(c.upper() if draw(st.booleans()) else c.lower() for c in text)


file_names = st.one_of(
    st.text(_NAME_CHARS, max_size=30),
    st.builds(lambda stem, ext: stem + ext, stems, st.sampled_from(EBOOK_EXTENSIONS).flatmap(mixed_case)),
    st.builds(lambda stem, ext: stem + ext, stems, st.sampled_from(NEAR_MISSES).flatmap(mixed_case)),
)


def _extension(name):
    dot = name.rfind(".")
    return "" if dot < 0 else name[dot:]


@given(file_names)
@example(".azw3")
@example("Blue Sky Vol. 1.AZW3")
@example("report.xazw3")
@example("report.azw3.bak")
@example("azw3")
def test_ebook_recognised_by_dotted_extension_ignoring_case(name):
    assert is_ebook_file(name) == (_extension(name).lower() in EBOOK_EXTENSIONS)


@given(stems, st.sampled_from(EBOOK_EXTENSIONS).flatmap(mixed_case))
def test_every_ebook_extension_is_recognised_in_any_case(stem, extension):
    assert is_ebook_file(stem + extension)
    # The dot is part of the extension, so the letters alone, with no dot anywhere, do not count.
    assert not is_ebook_file(stem.replace(".", "") + extension[1:])
