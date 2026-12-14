"""Settings page: Administrator-only access, field errors, the Library_Root warning and live values."""
import html
import re

import pytest

from app import constants
from app.routers.settings_routes import FORM_ID, INVALID_MESSAGE, SAVED_MESSAGE
from app.security import CSRF_FAILED_MESSAGE
from services import settings_service
from services.database_utils import read_settings_snapshot, session_scope
from services.settings_service import FIELDS, save_settings
from tests.fixtures.web import STANDARD

HTMX = {"HX-Request": "true"}
# Must match the heading of the warning box in settings/_form.html.
ROOT_WARNING = "The library folder changed."


@pytest.fixture
def library(tmp_dir):
    path = tmp_dir / "library"
    path.mkdir()
    return path


@pytest.fixture
def other_library(tmp_dir):
    path = tmp_dir / "other-library"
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


@pytest.fixture
def admin(web_client):
    return web_client()


@pytest.fixture
def saved_root(db_session_factory, form, library):
    """Store a first Library_Root, so later saves have an old root to compare against."""
    save_settings(form, db_session_factory)
    return library


def stored(session_factory):
    with session_scope(session_factory) as session:
        return read_settings_snapshot(session)


def selected(page, name):
    block = re.search(rf'<select id="setting-{name}".*?</select>', page, re.DOTALL)
    assert block, f"the page has no {name} select"
    values = re.findall(r'<option value="([^"]*)" selected>', block.group(0))
    assert len(values) == 1, f"{name} has {len(values)} selected options"
    return values[0]


def input_value(page, name):
    match = re.search(rf'<input id="setting-{name}"[^>]*\svalue="([^"]*)"', page)
    assert match, f"the page has no {name} input"
    return html.unescape(match.group(1))


def auto_download_checked(page):
    match = re.search(r'<input type="checkbox" name="auto_download"[^>]*>', page)
    assert match, "the page has no auto_download checkbox"
    return " checked" in match.group(0)


def shown_values(page):
    return {
        "default_format": selected(page, "default_format"),
        "preferred_language": selected(page, "preferred_language"),
        "title_preference": selected(page, "title_preference"),
        "library_root": input_value(page, "library_root"),
        "check_interval": input_value(page, "check_interval"),
        "auto_download": auto_download_checked(page),
        "image_quality": selected(page, "image_quality"),
    }


def field_error(page, name):
    match = re.search(rf'<p id="{name}-error"[^>]*>(.*?)</p>', page, re.DOTALL)
    return html.unescape(match.group(1)) if match else None


def invalid_fields(page):
    return {name for name in FIELDS if f'aria-describedby="{name}-error"' in page}


def post(client, data, **kwargs):
    return client.post(constants.SETTINGS, data=data, **kwargs)


# Standard_Users


@pytest.mark.parametrize("headers", [{}, HTMX], ids=["full-page", "htmx"])
def test_standard_user_gets_403_for_the_settings_page(web_client, headers):
    response = web_client(STANDARD).get(constants.SETTINGS, headers=headers)
    assert response.status_code == 403
    assert f'id="{FORM_ID}"' not in response.text


@pytest.mark.parametrize("headers", [{}, HTMX], ids=["full-page", "htmx"])
def test_standard_user_gets_403_for_a_settings_save_and_nothing_changes(
    web_client, db_session_factory, form, headers
):
    before = stored(db_session_factory)
    response = post(web_client(STANDARD), form, headers=headers)
    assert response.status_code == 403
    # The request carried a valid CSRF_Token, so the 403 comes from the role check.
    assert CSRF_FAILED_MESSAGE not in response.text
    assert stored(db_session_factory) == before


def test_administrator_sees_every_setting(admin, db_session_factory):
    response = admin.get(constants.SETTINGS)
    assert response.status_code == 200
    current = stored(db_session_factory)
    assert shown_values(response.text) == {
        "default_format": current.default_format,
        "preferred_language": current.preferred_language,
        "title_preference": current.title_preference,
        "library_root": current.library_root,
        "check_interval": str(current.check_interval),
        "auto_download": current.auto_download,
        "image_quality": current.image_quality,
    }


# Field errors


def test_invalid_fields_are_shown_with_their_reasons_and_nothing_is_saved(
    admin, db_session_factory, saved_root, form, tmp_dir
):
    before = stored(db_session_factory)
    missing = tmp_dir / "missing"
    bad = {**form, "default_format": "docx", "check_interval": "0", "library_root": str(missing)}
    response = post(admin, bad)
    assert response.status_code == 422
    page = response.text
    assert "<html" in page.lower()
    assert INVALID_MESSAGE in page
    assert invalid_fields(page) == {"default_format", "check_interval", "library_root"}
    assert field_error(page, "default_format") == "Choose a valid default format."
    assert field_error(page, "check_interval") == "Check interval must be a whole number of hours from 1 to 168."
    assert field_error(page, "library_root") == f"The folder {missing.resolve()} does not exist."
    assert stored(db_session_factory) == before


def test_rejected_form_keeps_what_was_typed(admin, saved_root, form, tmp_dir):
    missing = tmp_dir / "missing"
    response = post(admin, {**form, "check_interval": "200", "library_root": str(missing)})
    assert response.status_code == 422
    shown = shown_values(response.text)
    assert shown["check_interval"] == "200"
    assert shown["library_root"] == str(missing)
    # Valid fields keep the submitted values rather than reverting to the stored ones.
    assert shown["preferred_language"] == "ja"
    assert shown["image_quality"] == "data-saver"
    assert shown["auto_download"] is True


def test_unwritable_library_root_is_rejected_with_the_reason(
    admin, db_session_factory, form, other_library, monkeypatch
):
    def refuse(*args, **kwargs):
        raise PermissionError(13, "Permission denied")

    # Permission bits are not enforced on every mount the suite runs on, so the write probe is refused instead.
    monkeypatch.setattr(settings_service.tempfile, "TemporaryFile", refuse)
    before = stored(db_session_factory)
    response = post(admin, {**form, "library_root": str(other_library)})
    assert response.status_code == 422
    assert invalid_fields(response.text) == {"library_root"}
    assert field_error(response.text, "library_root") == (
        f"Mangarr cannot write to {other_library.resolve()}: Permission denied."
    )
    assert stored(db_session_factory) == before


def test_htmx_field_errors_replace_the_form_instead_of_the_notifications(admin, db_session_factory, form):
    before = stored(db_session_factory)
    response = post(admin, {**form, "image_quality": "huge"}, headers=HTMX)
    assert response.status_code == 422
    assert response.headers["HX-Retarget"] == f"#{FORM_ID}"
    assert response.headers["HX-Reswap"] == "outerHTML"
    page = response.text
    assert "<html" not in page.lower()
    assert f'<form id="{FORM_ID}"' in page
    assert invalid_fields(page) == {"image_quality"}
    assert field_error(page, "image_quality") == "Choose a valid image quality."
    # The error notice rides along out of band, because the form is the swap target.
    assert 'hx-swap-oob="beforeend:#notifications"' in page
    assert INVALID_MESSAGE in page
    assert stored(db_session_factory) == before


# Library_Root warning


@pytest.mark.parametrize("headers", [{}, HTMX], ids=["full-page", "htmx"])
def test_changing_the_library_root_warns_that_files_stay_in_the_old_folder(
    admin, saved_root, form, other_library, headers
):
    response = post(admin, {**form, "library_root": str(other_library)}, headers=headers)
    assert response.status_code == 200
    page = response.text
    assert SAVED_MESSAGE in page
    warning = re.search(r'<div class="[^"]*border-amber-700[^"]*" role="alert">(.*?)</div>', page, re.DOTALL)
    assert warning, "the save did not show the Library_Root warning"
    text = html.unescape(warning.group(1))
    assert ROOT_WARNING in text
    assert str(saved_root.resolve()) in text
    assert str(other_library.resolve()) in text


@pytest.mark.parametrize("spelling", ["same", "trailing-slash", "dot-segments"])
def test_resaving_the_same_library_root_shows_no_warning(admin, saved_root, form, spelling):
    submitted = {
        "same": str(saved_root),
        "trailing-slash": f"{saved_root}/",
        "dot-segments": str(saved_root / "sub" / ".."),
    }[spelling]
    response = post(admin, {**form, "library_root": submitted, "check_interval": "24"})
    assert response.status_code == 200
    assert SAVED_MESSAGE in response.text
    assert ROOT_WARNING not in response.text


def test_first_library_root_shows_no_warning(admin, db_session_factory, form):
    assert stored(db_session_factory).library_root == ""
    response = post(admin, form)
    assert response.status_code == 200
    assert SAVED_MESSAGE in response.text
    assert ROOT_WARNING not in response.text


def test_rejected_save_with_a_new_library_root_shows_no_warning(admin, db_session_factory, saved_root, form, other_library):
    response = post(admin, {**form, "library_root": str(other_library), "check_interval": "0"})
    assert response.status_code == 422
    assert ROOT_WARNING not in response.text
    assert stored(db_session_factory).library_root == str(saved_root.resolve())


# Saved values reach the next request


def test_next_request_shows_the_saved_values(admin, web_client, db_session_factory, form, library):
    before = stored(db_session_factory)
    response = post(admin, form)
    assert response.status_code == 200
    expected = {**form, "library_root": str(library.resolve()), "auto_download": True}
    assert shown_values(response.text) == expected
    assert stored(db_session_factory).revision == before.revision + 1
    # A second Administrator's client shares the app but not the first one's cookies or connection.
    for client in (admin, web_client()):
        page = client.get(constants.SETTINGS)
        assert page.status_code == 200
        assert shown_values(page.text) == expected


def test_unchecked_auto_download_is_saved_as_off_for_the_next_request(admin, db_session_factory, form):
    post(admin, form)
    assert stored(db_session_factory).auto_download is True
    without_flag = {name: value for name, value in form.items() if name != "auto_download"}
    response = post(admin, without_flag, headers=HTMX)
    assert response.status_code == 200
    assert stored(db_session_factory).auto_download is False
    assert auto_download_checked(admin.get(constants.SETTINGS).text) is False


def test_next_request_sees_values_saved_outside_this_app(admin, db_session_factory, form):
    admin.get(constants.SETTINGS)
    # Another Web_Worker writes straight to the shared database; this app must not serve a cached copy.
    save_settings({**form, "default_format": "azw3", "check_interval": "48"}, db_session_factory)
    shown = shown_values(admin.get(constants.SETTINGS).text)
    assert shown["default_format"] == "azw3"
    assert shown["check_interval"] == "48"


# Log files


def log_values(page):
    return {
        "log_level": selected(page, "log_level"),
        "log_max_size_mb": input_value(page, "log_max_size_mb"),
        "log_file_count": input_value(page, "log_file_count"),
    }


def test_administrator_sees_the_stored_log_settings(admin, db_session_factory, form):
    save_settings({**form, "log_level": "warning", "log_max_size_mb": "16", "log_file_count": "7"}, db_session_factory)

    response = admin.get(constants.SETTINGS)

    assert response.status_code == 200
    assert log_values(response.text) == {"log_level": "warning", "log_max_size_mb": "16", "log_file_count": "7"}


def test_a_new_settings_row_shows_the_default_log_settings(admin):
    assert log_values(admin.get(constants.SETTINGS).text) == {
        "log_level": "info",
        "log_max_size_mb": "4",
        "log_file_count": "5",
    }


@pytest.mark.parametrize("headers", [{}, HTMX], ids=["full-page", "htmx"])
def test_a_valid_save_stores_the_log_settings(admin, db_session_factory, form, headers):
    before = stored(db_session_factory)
    submitted = {**form, "log_level": "verbose", "log_max_size_mb": "32", "log_file_count": "10"}

    response = post(admin, submitted, headers=headers)

    assert response.status_code == 200
    assert SAVED_MESSAGE in response.text
    after = stored(db_session_factory)
    assert (after.log_level, after.log_max_size_mb, after.log_file_count) == ("verbose", 32, 10)
    assert after.revision == before.revision + 1
    assert log_values(response.text) == {"log_level": "verbose", "log_max_size_mb": "32", "log_file_count": "10"}


def test_an_invalid_number_of_log_files_is_shown_on_the_field_and_nothing_is_saved(admin, db_session_factory, form):
    before = stored(db_session_factory)

    response = post(admin, {**form, "log_level": "error", "log_file_count": "51"})

    assert response.status_code == 422
    page = response.text
    assert INVALID_MESSAGE in page
    assert 'aria-describedby="log_file_count-error"' in page
    assert field_error(page, "log_file_count") == "Number of log files must be a whole number from 1 to 50."
    # The rejected form keeps what was typed.
    assert input_value(page, "log_file_count") == "51"
    assert stored(db_session_factory) == before


def test_standard_user_gets_403_for_a_log_settings_save_and_nothing_changes(web_client, db_session_factory, form):
    before = stored(db_session_factory)

    response = post(web_client(STANDARD), {**form, "log_level": "verbose", "log_file_count": "9"})

    assert response.status_code == 403
    assert stored(db_session_factory) == before
