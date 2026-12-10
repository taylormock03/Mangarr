"""Every successful settings save adds exactly 1 to the revision; every failed save adds 0."""
import pytest
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from services import settings_service
from services.database_utils import read_settings_snapshot, session_scope
from services.settings_service import (
    DEFAULT_FORMATS,
    FIELDS,
    IMAGE_QUALITIES,
    LANGUAGES,
    TITLE_PREFERENCES,
    SettingsValidationError,
    save_settings,
)

LIBRARY = "library"
NOT_A_FOLDER = "not-a-folder.txt"
MISSING = "missing"


class InjectedWriteError(RuntimeError):
    """Raised after the UPDATE has run, so only a rollback can keep the revision unchanged."""


def _case_variants(values):
    return st.sampled_from(values).flatmap(
        lambda value: st.sampled_from([value, value.upper(), f" {value} "])
    )


# Library_Root values are names inside the example's folder, resolved when the save runs.
VALID_VALUES = {
    "default_format": _case_variants(DEFAULT_FORMATS),
    "preferred_language": st.sampled_from(sorted(LANGUAGES)),
    "title_preference": _case_variants(TITLE_PREFERENCES),
    "library_root": st.just(LIBRARY),
    "check_interval": st.integers(min_value=1, max_value=168)
    | st.integers(min_value=1, max_value=168).map(str),
    "auto_download": st.booleans() | st.sampled_from(["on", "off", "true", "false", "1", "0"]),
    "image_quality": _case_variants(IMAGE_QUALITIES),
}

INVALID_VALUES = {
    "default_format": st.sampled_from(["docx", "", "epub3", None, 1]),
    "preferred_language": st.sampled_from(["xx", "", "english", "EN-", None]),
    "title_preference": st.sampled_from(["native", "", None, "en"]),
    "library_root": st.sampled_from([MISSING, NOT_A_FOLDER, "", "   ", "bad\x01name", None]),
    "check_interval": st.integers(max_value=0)
    | st.integers(min_value=169)
    | st.sampled_from(["0", "169", "1.5", "six", "", None, True, 2.0]),
    "auto_download": st.sampled_from(["maybe", "2", 2, 1.0]),
    "image_quality": st.sampled_from(["data_saver", "low", "", None]),
}


@st.composite
def valid_form(draw):
    return {name: draw(VALID_VALUES[name]) for name in FIELDS}


@st.composite
def invalid_form(draw):
    form = draw(valid_form())
    broken = draw(st.lists(st.sampled_from(FIELDS), min_size=1, max_size=len(FIELDS), unique=True))
    for name in broken:
        form[name] = draw(INVALID_VALUES[name])
    return form


save_step = st.one_of(
    valid_form().map(lambda form: ("valid", form)),
    invalid_form().map(lambda form: ("invalid", form)),
    valid_form().map(lambda form: ("write_error", form)),
)


@pytest.fixture
def library_folder(tmp_dir):
    (tmp_dir / LIBRARY).mkdir()
    (tmp_dir / NOT_A_FOLDER).write_text("a file, not a folder")
    return tmp_dir


def _resolve(form, folder):
    root = form["library_root"]
    if isinstance(root, str) and root in (LIBRARY, NOT_A_FOLDER, MISSING):
        return {**form, "library_root": str(folder / root)}
    return form


def _stored_revision(factory):
    with session_scope(factory) as session:
        return read_settings_snapshot(session).revision


# The database is shared by every example, so each one measures the change from where it starts.
@settings(deadline=None, suppress_health_check=[HealthCheck.function_scoped_fixture])
@given(steps=st.lists(save_step, min_size=1, max_size=5))
def test_each_save_adds_one_to_the_revision_only_when_it_succeeds(
    db_session_factory, library_folder, monkeypatch, steps
):
    expected = _stored_revision(db_session_factory)
    for kind, form in steps:
        form = _resolve(form, library_folder)
        if kind == "valid":
            snapshot = save_settings(form, db_session_factory)
            expected += 1
            assert snapshot.revision == expected
        elif kind == "invalid":
            with pytest.raises(SettingsValidationError):
                save_settings(form, db_session_factory)
        else:
            def fail(_session):
                raise InjectedWriteError

            with monkeypatch.context() as patch:
                patch.setattr(settings_service, "read_settings_snapshot", fail)
                with pytest.raises(InjectedWriteError):
                    save_settings(form, db_session_factory)
        assert _stored_revision(db_session_factory) == expected
