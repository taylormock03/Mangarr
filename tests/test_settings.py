"""Settings validation, the all-or-nothing save and the default Library_Root."""
import json
from pathlib import Path

import pytest

from config.log_settings import LOG_LEVELS
from services import settings_service
from services.database_utils import get_or_create_app_settings, read_settings_snapshot, session_scope
from services.settings_service import (
    DEFAULT_FORMATS,
    FIELDS,
    IMAGE_QUALITIES,
    LANGUAGES,
    LOG_FIELDS,
    TITLE_PREFERENCES,
    SettingsValidationError,
    default_library_root,
    ensure_library_root,
    save_settings,
    validate_settings,
)

LANGUAGES_FILE = Path(__file__).resolve().parents[1] / "config" / "mangadex_languages.json"


@pytest.fixture
def library(tmp_dir):
    path = tmp_dir / "library"
    path.mkdir()
    return path


@pytest.fixture
def form(library):
    return {
        "default_format": "cbz",
        "preferred_language": "ja",
        "title_preference": "romanized",
        "library_root": str(library),
        "check_interval": "12",
        "auto_download": "on",
        "image_quality": "data-saver",
    }


def _errors(values):
    with pytest.raises(SettingsValidationError) as raised:
        validate_settings(values)
    return raised.value.errors


def _cleaned(form, name, value):
    return validate_settings({**form, name: value})[name]


def _stored(factory):
    with session_scope(factory) as session:
        return read_settings_snapshot(session)


# Defaults


def test_a_new_settings_row_has_the_documented_defaults(db_session_factory):
    stored = _stored(db_session_factory)

    assert stored.check_interval == 6
    assert stored.preferred_language == "en"
    assert stored.image_quality == "original"
    assert stored.revision == 0


def test_a_new_settings_row_has_the_default_log_settings(db_session_factory):
    stored = _stored(db_session_factory)

    assert (stored.log_level, stored.log_max_size_mb, stored.log_file_count) == ("info", 4, 5)


# Default_Format


@pytest.mark.parametrize("value", DEFAULT_FORMATS)
def test_every_default_format_is_accepted(form, value):
    assert _cleaned(form, "default_format", value) == value


def test_default_format_ignores_case_and_surrounding_spaces(form):
    assert _cleaned(form, "default_format", " AZW3 ") == "azw3"


def test_the_offered_default_formats_are_exactly_the_five_targets():
    assert set(DEFAULT_FORMATS) == {"epub", "cbz", "pdf", "mobi", "azw3"}


@pytest.mark.parametrize("value", ["docx", "epub3", "", None, 1])
def test_an_unknown_default_format_is_rejected(form, value):
    assert set(_errors({**form, "default_format": value})) == {"default_format"}


# Preferred_Language


def test_the_language_list_is_the_shipped_mangadex_file():
    assert LANGUAGES == json.loads(LANGUAGES_FILE.read_text(encoding="utf-8"))


@pytest.mark.parametrize("value", sorted(json.loads(LANGUAGES_FILE.read_text(encoding="utf-8"))))
def test_every_shipped_language_code_is_accepted(form, value):
    assert _cleaned(form, "preferred_language", value) == value


@pytest.mark.parametrize("value", ["xx", "english", "en_", "", None])
def test_a_language_code_outside_the_shipped_list_is_rejected(form, value):
    assert set(_errors({**form, "preferred_language": value})) == {"preferred_language"}


# Title_Preference


@pytest.mark.parametrize("value", TITLE_PREFERENCES)
def test_every_title_preference_is_accepted(form, value):
    assert _cleaned(form, "title_preference", value) == value


def test_the_offered_title_preferences_are_original_english_and_romanized():
    assert set(TITLE_PREFERENCES) == {"original", "english", "romanized"}


@pytest.mark.parametrize("value", ["native", "en", "", None])
def test_an_unknown_title_preference_is_rejected(form, value):
    assert set(_errors({**form, "title_preference": value})) == {"title_preference"}


# Library_Root


def test_an_existing_writable_library_root_is_stored_as_an_absolute_path(form, library):
    assert _cleaned(form, "library_root", f"  {library}  ") == str(library.resolve())


def test_a_relative_library_root_resolves_against_the_working_directory(form, library, monkeypatch):
    monkeypatch.chdir(library.parent)

    assert _cleaned(form, "library_root", "library") == str(library.resolve())


def test_a_missing_library_root_is_rejected_with_the_reason(form, tmp_dir):
    missing = tmp_dir / "missing"

    errors = _errors({**form, "library_root": str(missing)})

    assert set(errors) == {"library_root"}
    assert "does not exist" in errors["library_root"]
    assert str(missing.resolve()) in errors["library_root"]


def test_a_library_root_that_is_a_file_is_rejected_with_the_reason(form, tmp_dir):
    file = tmp_dir / "file.txt"
    file.write_text("not a folder")

    errors = _errors({**form, "library_root": str(file)})

    assert set(errors) == {"library_root"}
    assert "is not a folder" in errors["library_root"]


def test_an_unwritable_library_root_is_rejected_with_the_reason(form, monkeypatch):
    # Patched because the test folder sits on a mount that may not enforce permissions.
    def refuse(*args, **kwargs):
        raise PermissionError(13, "Permission denied")

    monkeypatch.setattr(settings_service.tempfile, "TemporaryFile", refuse)

    errors = _errors(form)

    assert set(errors) == {"library_root"}
    assert "cannot write" in errors["library_root"]
    assert "Permission denied" in errors["library_root"]


@pytest.mark.parametrize("value", ["", "   ", None])
def test_a_blank_library_root_is_rejected(form, value):
    assert set(_errors({**form, "library_root": value})) == {"library_root"}


def test_a_library_root_with_control_characters_is_rejected(form, library):
    errors = _errors({**form, "library_root": f"{library}\nother"})

    assert set(errors) == {"library_root"}
    assert "control characters" in errors["library_root"]


# Check_Interval


@pytest.mark.parametrize(("value", "expected"), [(1, 1), (168, 168), ("6", 6), (" 24 ", 24)])
def test_a_whole_number_of_hours_from_1_to_168_is_accepted(form, value, expected):
    assert _cleaned(form, "check_interval", value) == expected


@pytest.mark.parametrize("value", [0, 169, -1, "0", "169", "-1", "1.5", 1.5, "six", "", None, True])
def test_a_check_interval_outside_1_to_168_hours_or_not_whole_is_rejected(form, value):
    assert set(_errors({**form, "check_interval": value})) == {"check_interval"}


# Automatic download flag


@pytest.mark.parametrize("value", [True, "on", "true", "1", "yes", " ON "])
def test_an_on_value_turns_automatic_download_on(form, value):
    assert _cleaned(form, "auto_download", value) is True


@pytest.mark.parametrize("value", [False, "off", "false", "0", "no", ""])
def test_an_off_value_turns_automatic_download_off(form, value):
    assert _cleaned(form, "auto_download", value) is False


def test_a_missing_automatic_download_value_means_off(form):
    # An unchecked checkbox is left out of the submitted form.
    del form["auto_download"]

    assert validate_settings(form)["auto_download"] is False


@pytest.mark.parametrize("value", ["maybe", "2", 2, 1.0])
def test_any_other_automatic_download_value_is_rejected(form, value):
    assert set(_errors({**form, "auto_download": value})) == {"auto_download"}


# Image quality


@pytest.mark.parametrize("value", IMAGE_QUALITIES)
def test_every_image_quality_is_accepted(form, value):
    assert _cleaned(form, "image_quality", value) == value


def test_the_offered_image_qualities_are_original_and_data_saver():
    assert set(IMAGE_QUALITIES) == {"original", "data-saver"}


@pytest.mark.parametrize("value", ["data_saver", "low", "", None])
def test_an_unknown_image_quality_is_rejected(form, value):
    assert set(_errors({**form, "image_quality": value})) == {"image_quality"}


# Log files


def test_the_offered_log_levels_are_errors_warnings_info_and_verbose():
    assert LOG_LEVELS == ("error", "warning", "info", "verbose")


@pytest.mark.parametrize("value", LOG_LEVELS)
def test_every_log_level_is_accepted(form, value):
    assert _cleaned(form, "log_level", value) == value


def test_the_log_level_ignores_case_and_surrounding_spaces(form):
    assert _cleaned(form, "log_level", " Verbose ") == "verbose"


@pytest.mark.parametrize("value", ["debug", "critical", "", 1])
def test_an_unknown_log_level_is_rejected(form, value):
    errors = _errors({**form, "log_level": value})

    assert errors == {"log_level": "Choose a valid log level."}


@pytest.mark.parametrize(("value", "expected"), [(1, 1), (1024, 1024), ("4", 4), (" 16 ", 16)])
def test_a_log_file_size_from_1_to_1024_mb_is_accepted(form, value, expected):
    assert _cleaned(form, "log_max_size_mb", value) == expected


@pytest.mark.parametrize("value", [0, 1025, "0", "1025", "4.5", 4.5, "-1", "four", "", True])
def test_a_log_file_size_outside_1_to_1024_mb_or_not_whole_is_rejected(form, value):
    errors = _errors({**form, "log_max_size_mb": value})

    assert errors == {"log_max_size_mb": "Log file size must be a whole number of MB from 1 to 1024."}


@pytest.mark.parametrize(("value", "expected"), [(1, 1), (50, 50), ("5", 5), (" 10 ", 10)])
def test_a_number_of_log_files_from_1_to_50_is_accepted(form, value, expected):
    assert _cleaned(form, "log_file_count", value) == expected


@pytest.mark.parametrize("value", [0, 51, "0", "51", "4.5", "-1", "five", "", True])
def test_a_number_of_log_files_outside_1_to_50_or_not_whole_is_rejected(form, value):
    errors = _errors({**form, "log_file_count": value})

    assert errors == {"log_file_count": "Number of log files must be a whole number from 1 to 50."}


def test_absent_log_fields_are_left_out_of_the_cleaned_settings(form):
    assert set(validate_settings(form)) == set(FIELDS)


def test_present_log_fields_are_part_of_the_cleaned_settings(form):
    cleaned = validate_settings({**form, "log_level": "warning", "log_max_size_mb": "8", "log_file_count": "3"})

    assert {name: cleaned[name] for name in LOG_FIELDS} == {
        "log_level": "warning",
        "log_max_size_mb": 8,
        "log_file_count": 3,
    }


# Validation as a whole


def test_every_invalid_field_is_reported_at_once(form, tmp_dir):
    errors = _errors(
        {
            **form,
            "default_format": "docx",
            "library_root": str(tmp_dir / "missing"),
            "check_interval": "0",
        }
    )

    assert set(errors) == {"default_format", "library_root", "check_interval"}
    assert all(errors.values())


def test_an_empty_form_reports_every_field_except_the_automatic_download_flag():
    assert set(_errors({})) == set(FIELDS) - {"auto_download"}


# Saving


def test_a_valid_save_stores_every_field_and_adds_one_to_the_revision(db_session_factory, form, library):
    before = _stored(db_session_factory)

    returned = save_settings(form, db_session_factory)

    stored = _stored(db_session_factory)
    assert returned == stored
    assert stored.default_format == "cbz"
    assert stored.preferred_language == "ja"
    assert stored.title_preference == "romanized"
    assert stored.library_root == str(library.resolve())
    assert stored.check_interval == 12
    assert stored.auto_download is True
    assert stored.image_quality == "data-saver"
    assert stored.revision == before.revision + 1


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("default_format", "docx"),
        ("preferred_language", "xx"),
        ("title_preference", "native"),
        ("library_root", ""),
        ("check_interval", "169"),
        ("auto_download", "maybe"),
        ("image_quality", "low"),
    ],
)
def test_one_invalid_field_leaves_every_stored_value_and_the_revision_unchanged(
    db_session_factory, form, name, value
):
    save_settings(form, db_session_factory)
    before = _stored(db_session_factory)
    changed = {
        **form,
        "default_format": "pdf",
        "preferred_language": "fr",
        "title_preference": "original",
        "check_interval": "48",
        "auto_download": "off",
        "image_quality": "original",
        name: value,
    }

    with pytest.raises(SettingsValidationError) as raised:
        save_settings(changed, db_session_factory)

    assert set(raised.value.errors) == {name}
    assert _stored(db_session_factory) == before


def test_a_failure_while_writing_rolls_back_every_field_and_the_revision(
    db_session_factory, form, monkeypatch
):
    before = _stored(db_session_factory)

    def fail(_session):
        raise RuntimeError("write failed")

    with monkeypatch.context() as patch:
        patch.setattr(settings_service, "read_settings_snapshot", fail)
        with pytest.raises(RuntimeError, match="write failed"):
            save_settings(form, db_session_factory)

    assert _stored(db_session_factory) == before


def test_a_save_without_log_fields_keeps_the_stored_log_settings_and_adds_one_to_the_revision(
    db_session_factory, form
):
    save_settings({**form, "log_level": "error", "log_max_size_mb": "2", "log_file_count": "9"}, db_session_factory)
    before = _stored(db_session_factory)

    save_settings({**form, "check_interval": "24"}, db_session_factory)

    stored = _stored(db_session_factory)
    assert (stored.log_level, stored.log_max_size_mb, stored.log_file_count) == ("error", 2, 9)
    assert stored.check_interval == 24
    assert stored.revision == before.revision + 1


def test_a_save_with_log_fields_stores_them_and_adds_one_to_the_revision(db_session_factory, form):
    before = _stored(db_session_factory)

    returned = save_settings(
        {**form, "log_level": "verbose", "log_max_size_mb": "64", "log_file_count": "12"}, db_session_factory
    )

    stored = _stored(db_session_factory)
    assert returned == stored
    assert (stored.log_level, stored.log_max_size_mb, stored.log_file_count) == ("verbose", 64, 12)
    assert stored.revision == before.revision + 1


def test_an_invalid_log_field_leaves_every_stored_value_and_the_revision_unchanged(db_session_factory, form):
    save_settings(form, db_session_factory)
    before = _stored(db_session_factory)

    with pytest.raises(SettingsValidationError) as raised:
        save_settings({**form, "check_interval": "48", "log_level": "verbose", "log_file_count": "51"},
                      db_session_factory)

    assert set(raised.value.errors) == {"log_file_count"}
    assert _stored(db_session_factory) == before


# Default Library_Root


def test_the_default_library_root_is_a_library_folder_inside_the_data_directory(tmp_dir):
    assert default_library_root(tmp_dir / "data") == (tmp_dir / "data").resolve() / "library"


def test_the_default_library_root_uses_the_configured_data_directory(tmp_dir, monkeypatch):
    monkeypatch.setenv("MANGARR_DATA_DIR", str(tmp_dir / "configured"))

    assert default_library_root() == (tmp_dir / "configured").resolve() / "library"


def test_an_unset_library_root_gets_the_default_folder_created_and_stored(db_session_factory, tmp_dir):
    data_dir = tmp_dir / "data"
    before = _stored(db_session_factory)
    assert before.library_root == ""

    returned = ensure_library_root(db_session_factory, data_dir)

    expected = data_dir.resolve() / "library"
    assert expected.is_dir()
    assert returned == _stored(db_session_factory)
    assert returned.library_root == str(expected)
    assert returned.revision == before.revision + 1


def test_storing_the_default_library_root_happens_only_once(db_session_factory, tmp_dir):
    first = ensure_library_root(db_session_factory, tmp_dir / "data")

    second = ensure_library_root(db_session_factory, tmp_dir / "data")

    assert second == first


def test_a_blank_stored_library_root_counts_as_unset(db_session_factory, tmp_dir):
    with session_scope(db_session_factory) as session:
        get_or_create_app_settings(session).library_root = "   "

    returned = ensure_library_root(db_session_factory, tmp_dir / "data")

    assert returned.library_root == str((tmp_dir / "data").resolve() / "library")


def test_a_stored_library_root_is_kept_and_no_default_folder_is_created(
    db_session_factory, form, library, tmp_dir
):
    saved = save_settings(form, db_session_factory)

    returned = ensure_library_root(db_session_factory, tmp_dir / "data")

    assert returned == saved
    assert not (tmp_dir / "data").exists()
