"""Unit tests for the username, MangaDex reference, custom title and worker setting validators."""
import pytest

from app.validators import (
    ValidationError,
    validate_custom_title,
    validate_mangadex_ref,
    validate_username,
    validate_web_workers,
    validate_worker_nice,
)

UUID = "a1c7c817-4e59-43b7-9365-09675a149a6f"


@pytest.mark.parametrize("length", [3, 32])
def test_username_at_length_limits_is_accepted(length):
    name = "a" * length
    assert validate_username(name) == name


@pytest.mark.parametrize("length", [2, 33])
def test_username_outside_length_limits_is_rejected(length):
    with pytest.raises(ValidationError) as exc:
        validate_username("a" * length)
    assert exc.value.field == "username"


def test_username_with_every_allowed_character_class_is_accepted():
    assert validate_username("Ab9_.-z") == "Ab9_.-z"


@pytest.mark.parametrize(
    "name",
    [
        "bad name",
        "user@x",
        "user/x",
        "user!",
        "user\n",
        " user",
        "usér",  # non-ASCII letters are not in the allowed set
        "user٣",  # nor are non-ASCII digits
        "",
    ],
)
def test_username_with_disallowed_characters_is_rejected(name):
    with pytest.raises(ValidationError) as exc:
        validate_username(name)
    assert exc.value.field == "username"


def test_bare_uuid_is_accepted():
    assert validate_mangadex_ref(UUID) == UUID


def test_bare_uuid_is_returned_lower_case_and_trimmed():
    assert validate_mangadex_ref(f"  {UUID.upper()}  ") == UUID


@pytest.mark.parametrize(
    "url",
    [
        f"https://mangadex.org/title/{UUID}",
        f"https://mangadex.org/title/{UUID}/some-manga-slug",
        f"http://mangadex.org/title/{UUID}/slug",
        f"https://mangadex.org/title/{UUID.upper()}/slug",
    ],
)
def test_mangadex_url_returns_its_uuid(url):
    assert validate_mangadex_ref(url) == UUID


@pytest.mark.parametrize(
    "url",
    [
        f"https://example.com/title/{UUID}",
        f"https://mangadex.org.evil.com/title/{UUID}",
        f"https://mangadex.org@evil.com/title/{UUID}",
        f"https://evil.com/mangadex.org/title/{UUID}",
        f"ftp://mangadex.org/title/{UUID}",
        f"mangadex.org/title/{UUID}",
    ],
)
def test_url_on_wrong_host_or_scheme_is_rejected(url):
    with pytest.raises(ValidationError) as exc:
        validate_mangadex_ref(url)
    assert exc.value.field == "ref"


@pytest.mark.parametrize(
    "ref",
    [
        "https://mangadex.org/title/",
        "https://mangadex.org/title/not-a-uuid/slug",
        f"https://mangadex.org/title/{UUID[:-1]}",
        f"https://mangadex.org/title/x{UUID}",
        "https://[::1/title",
        "",
        "   ",
        UUID.replace("-", ""),
        f"{UUID}\nextra",
    ],
)
def test_reference_without_a_valid_uuid_is_rejected(ref):
    with pytest.raises(ValidationError) as exc:
        validate_mangadex_ref(ref)
    assert exc.value.field == "ref"


@pytest.mark.parametrize("length", [1, 200])
def test_custom_title_at_length_limits_is_accepted(length):
    title = "t" * length
    assert validate_custom_title(title) == title


def test_custom_title_is_trimmed_before_the_length_check():
    title = "t" * 200
    assert validate_custom_title(f"  {title}  ") == title


@pytest.mark.parametrize("raw", ["", "   ", "t" * 201])
def test_custom_title_outside_length_limits_is_rejected(raw):
    with pytest.raises(ValidationError) as exc:
        validate_custom_title(raw)
    assert exc.value.field == "custom_title"


@pytest.mark.parametrize("raw, expected", [("1", 1), ("2", 2), ("8", 8), (" 4 ", 4)])
def test_web_workers_within_range_is_accepted(raw, expected):
    assert validate_web_workers(raw) == expected


@pytest.mark.parametrize("raw", ["0", "9", "-1", "+3", "4.0", "", "two", "٣"])
def test_web_workers_outside_range_or_not_whole_is_rejected(raw):
    with pytest.raises(ValidationError) as exc:
        validate_web_workers(raw)
    # The supervisor's exit message must name the variable and the allowed range.
    assert exc.value.field == "MANGARR_WEB_WORKERS"
    assert "MANGARR_WEB_WORKERS" in exc.value.message
    assert "1 to 8" in exc.value.message


@pytest.mark.parametrize("raw, expected", [("0", 0), ("10", 10), ("19", 19), (" 5 ", 5)])
def test_worker_nice_within_range_is_accepted(raw, expected):
    assert validate_worker_nice(raw) == expected


@pytest.mark.parametrize("raw", ["-1", "20", "+5", "5.5", "", "ten", "١٠"])
def test_worker_nice_outside_range_or_not_whole_is_rejected(raw):
    with pytest.raises(ValidationError) as exc:
        validate_worker_nice(raw)
    assert exc.value.field == "MANGARR_WORKER_NICE"
    assert "MANGARR_WORKER_NICE" in exc.value.message
    assert "0 to 19" in exc.value.message
