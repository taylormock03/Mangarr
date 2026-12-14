import dataclasses
import errno
import os
from pathlib import Path

import pytest

from config import paths
from config.paths import DataDirectoryError, UnsafePathError, ensure_data_dir, safe_join
from config.settings import Settings, load_settings

ALL_VARIABLES = (
    "MANGARR_DATA_DIR",
    "MANGARR_PORT",
    "MANGARR_WEB_WORKERS",
    "MANGARR_WORKER_NICE",
    "MANGARR_WORKER_IO_CLASS",
    "MANGARR_SECRET_KEY",
    "MANGARR_SECURE_COOKIES",
    "MANGARR_DEBUG",
    "MANGARR_IMPORT_MAX_UPLOAD_MB",
)


@pytest.fixture
def clean_env(monkeypatch):
    # The developer's shell may export MANGARR_* values that would mask the defaults.
    for name in ALL_VARIABLES:
        monkeypatch.delenv(name, raising=False)
    return monkeypatch


# --- environment variables -------------------------------------------------


def test_defaults_when_no_variable_is_set(clean_env):
    settings = load_settings()

    assert settings.data_dir == Path("./user-files")
    assert settings.port == 8000
    assert settings.web_workers == 2
    assert settings.worker_nice == 10
    assert settings.worker_io_class == "best-effort"
    assert settings.secret_key is None
    assert settings.secure_cookies is False
    assert settings.debug is False
    assert settings.import_max_upload_mb == 2048


def test_every_variable_can_be_overridden_from_the_process_environment(clean_env, tmp_dir):
    clean_env.setenv("MANGARR_DATA_DIR", str(tmp_dir / "data"))
    clean_env.setenv("MANGARR_PORT", "9123")
    clean_env.setenv("MANGARR_WEB_WORKERS", "5")
    clean_env.setenv("MANGARR_WORKER_NICE", "19")
    clean_env.setenv("MANGARR_WORKER_IO_CLASS", "idle")
    clean_env.setenv("MANGARR_SECRET_KEY", "k" * 64)
    clean_env.setenv("MANGARR_SECURE_COOKIES", "true")
    clean_env.setenv("MANGARR_DEBUG", "yes")
    clean_env.setenv("MANGARR_IMPORT_MAX_UPLOAD_MB", "512")

    settings = load_settings()

    assert settings.data_dir == tmp_dir / "data"
    assert settings.port == 9123
    assert settings.web_workers == 5
    assert settings.worker_nice == 19
    assert settings.worker_io_class == "idle"
    assert settings.secret_key == "k" * 64
    assert settings.secure_cookies is True
    assert settings.debug is True
    assert settings.import_max_upload_mb == 512


@pytest.mark.parametrize(
    ("variable", "value", "field", "expected"),
    [
        ("MANGARR_DATA_DIR", "/srv/mangarr", "data_dir", Path("/srv/mangarr")),
        ("MANGARR_PORT", "8080", "port", 8080),
        ("MANGARR_WEB_WORKERS", "1", "web_workers", 1),
        ("MANGARR_WORKER_NICE", "0", "worker_nice", 0),
        ("MANGARR_WORKER_IO_CLASS", "IDLE", "worker_io_class", "idle"),
        ("MANGARR_SECRET_KEY", "from-env", "secret_key", "from-env"),
        ("MANGARR_SECURE_COOKIES", "1", "secure_cookies", True),
        ("MANGARR_DEBUG", "1", "debug", True),
        ("MANGARR_IMPORT_MAX_UPLOAD_MB", "100", "import_max_upload_mb", 100),
    ],
)
def test_one_override_leaves_the_other_defaults_alone(variable, value, field, expected):
    settings = load_settings({variable: value})
    defaults = load_settings({})

    assert getattr(settings, field) == expected
    for other in dataclasses.fields(Settings):
        if other.name != field:
            assert getattr(settings, other.name) == getattr(defaults, other.name)


@pytest.mark.parametrize("variable", ALL_VARIABLES)
def test_empty_value_falls_back_to_the_default(variable):
    assert load_settings({variable: ""}) == load_settings({})
    assert load_settings({variable: "   "}) == load_settings({})


@pytest.mark.parametrize("value", ["true", "TRUE", "yes", "on", "1"])
def test_secure_cookies_accepts_true_spellings(value):
    assert load_settings({"MANGARR_SECURE_COOKIES": value}).secure_cookies is True


@pytest.mark.parametrize("value", ["false", "0", "no", "off", "maybe"])
def test_secure_cookies_is_off_for_other_values(value):
    assert load_settings({"MANGARR_SECURE_COOKIES": value}).secure_cookies is False


@pytest.mark.parametrize("value", ["1", "true", "TRUE", "yes", "Yes"])
def test_debug_accepts_true_spellings(value):
    assert load_settings({"MANGARR_DEBUG": value}).debug is True


@pytest.mark.parametrize("value", ["0", "false", "no", "on", "debug"])
def test_debug_is_off_for_other_values(value):
    assert load_settings({"MANGARR_DEBUG": value}).debug is False


@pytest.mark.parametrize(
    "variable", ["MANGARR_PORT", "MANGARR_WEB_WORKERS", "MANGARR_WORKER_NICE", "MANGARR_IMPORT_MAX_UPLOAD_MB"]
)
def test_non_integer_value_raises_an_error_naming_the_variable(variable):
    with pytest.raises(ValueError, match=variable):
        load_settings({variable: "abc"})


@pytest.mark.parametrize("value", ["1", "102400"])
def test_import_upload_limit_accepts_its_bounds(value):
    assert load_settings({"MANGARR_IMPORT_MAX_UPLOAD_MB": value}).import_max_upload_mb == int(value)


@pytest.mark.parametrize("value", ["0", "-5", "102401"])
def test_import_upload_limit_out_of_range_raises_an_error_naming_the_variable(value):
    with pytest.raises(ValueError, match="MANGARR_IMPORT_MAX_UPLOAD_MB"):
        load_settings({"MANGARR_IMPORT_MAX_UPLOAD_MB": value})


def test_settings_are_immutable_and_hide_the_secret_key():
    settings = load_settings({"MANGARR_SECRET_KEY": "super-secret-value"})

    with pytest.raises(dataclasses.FrozenInstanceError):
        settings.port = 1  # type: ignore[misc]
    assert "super-secret-value" not in repr(settings)


# --- Data_Directory --------------------------------------------------------


def test_missing_data_directory_is_created_with_its_parents(tmp_dir):
    target = tmp_dir / "a" / "b" / "data"

    result = ensure_data_dir(target)

    assert target.is_dir()
    assert result == target.resolve()


def test_existing_data_directory_is_kept_with_its_contents(tmp_dir):
    (tmp_dir / "mangarr.db").write_bytes(b"keep")

    assert ensure_data_dir(tmp_dir) == tmp_dir.resolve()
    assert (tmp_dir / "mangarr.db").read_bytes() == b"keep"


def test_write_probe_leaves_no_file_behind(tmp_dir):
    ensure_data_dir(tmp_dir)

    assert list(tmp_dir.iterdir()) == []


def test_unwritable_data_directory_stops_with_an_error_naming_the_path(tmp_dir, monkeypatch):
    target = tmp_dir / "data"
    target.mkdir()

    def refuse(*args, **kwargs):
        raise PermissionError(errno.EACCES, "Permission denied")

    # The /mnt drvfs mount and root both ignore mode bits, so simulate the refused write.
    monkeypatch.setattr(paths.tempfile, "TemporaryFile", refuse)

    with pytest.raises(DataDirectoryError) as excinfo:
        ensure_data_dir(target)

    assert excinfo.value.path == target.resolve()
    assert str(target.resolve()) in str(excinfo.value)


def test_read_only_data_directory_stops_with_an_error_naming_the_path(tmp_dir):
    target = tmp_dir / "readonly"
    target.mkdir()
    target.chmod(0o500)
    try:
        try:
            (target / "probe").touch()
        except OSError:
            pass
        else:
            pytest.skip("this filesystem does not enforce directory permissions")

        with pytest.raises(DataDirectoryError, match=str(target.resolve())):
            ensure_data_dir(target)
    finally:
        # Restore write access so the tmp_dir fixture can delete the folder.
        target.chmod(0o700)


def test_data_directory_that_cannot_be_created_stops_with_an_error_naming_the_path(tmp_dir):
    blocker = tmp_dir / "file"
    blocker.write_text("not a folder")
    target = blocker / "data"

    with pytest.raises(DataDirectoryError) as excinfo:
        ensure_data_dir(target)

    assert str(target.resolve()) in str(excinfo.value)


def test_data_directory_path_that_is_a_file_stops_with_an_error_naming_the_path(tmp_dir):
    target = tmp_dir / "file"
    target.write_text("not a folder")

    with pytest.raises(DataDirectoryError, match="not a directory") as excinfo:
        ensure_data_dir(target)

    assert str(target.resolve()) in str(excinfo.value)


@pytest.mark.parametrize(
    ("helper", "name"),
    [
        (paths.database_path, "mangarr.db"),
        (paths.backup_dir, "backups"),
        (paths.cover_cache_dir, "covers"),
        (paths.worker_lock_path, "worker.lock"),
        (paths.secret_key_path, "secret.key"),
        (paths.temp_dir, "tmp"),
    ],
)
def test_runtime_files_live_inside_the_data_directory(tmp_dir, helper, name):
    result = helper(tmp_dir)

    assert result == tmp_dir.resolve() / name
    # The helpers only compute paths; creating folders is each consumer's job.
    assert not result.exists()


# --- safe_join -------------------------------------------------------------


def test_safe_join_returns_resolved_paths_inside_the_root(tmp_dir):
    assert safe_join(tmp_dir, "Series", "Vol. 1.epub") == tmp_dir.resolve() / "Series" / "Vol. 1.epub"
    assert safe_join(tmp_dir, "a/./b/../c") == tmp_dir.resolve() / "a" / "c"
    assert safe_join(tmp_dir) == tmp_dir.resolve()


@pytest.mark.parametrize(
    "parts",
    [
        ("..",),
        ("../outside",),
        ("Series", "..", "..", "outside"),
        ("Series/../../outside",),
        ("/etc/passwd",),
    ],
)
def test_safe_join_refuses_paths_that_escape_the_root(tmp_dir, parts):
    root = tmp_dir / "library"
    root.mkdir()

    with pytest.raises(UnsafePathError):
        safe_join(root, *parts)


def test_safe_join_refuses_a_sibling_that_shares_the_root_prefix(tmp_dir):
    root = tmp_dir / "library"
    root.mkdir()

    # A plain string-prefix check would accept "library-other".
    with pytest.raises(UnsafePathError):
        safe_join(root, "../library-other/file")


def test_safe_join_refuses_a_symlink_that_points_out_of_the_root(tmp_dir):
    root = tmp_dir / "library"
    root.mkdir()
    outside = tmp_dir / "outside"
    outside.mkdir()
    try:
        os.symlink(outside, root / "link", target_is_directory=True)
    except OSError:
        pytest.skip("this filesystem does not support symlinks")

    with pytest.raises(UnsafePathError):
        safe_join(root, "link", "file")


def test_unsafe_path_error_is_a_value_error():
    assert issubclass(UnsafePathError, ValueError)
