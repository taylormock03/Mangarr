"""Manual-import entries, name guessing, the volume choice, uploads and page-image packing."""
import io
import os
import time
import zipfile

import pytest

from app.validators import ValidationError
from config.paths import import_dir, import_upload_dir
from models.models import DownloadJob, Manga, Volume
from services import manual_import
from services.errors import NotFoundError
from services.library_common import UNKNOWN_VOLUME_LABEL, volume_sort_key
from services.manual_import import (
    KIND_EBOOK,
    KIND_IMAGES,
    ORIGIN_FOLDER,
    ORIGIN_UPLOAD,
    UploadError,
    find_conflicts,
    guess_title,
    list_entries,
    pack_images,
    parse_volume_spec,
    resolve_entry,
    save_upload,
    sweep_uploads,
)

TOKEN = "0123456789abcdef"
MB = 1024 * 1024


@pytest.fixture
def data_dir(tmp_dir):
    return tmp_dir


@pytest.fixture
def folder(data_dir):
    path = import_dir(data_dir)
    path.mkdir(parents=True)
    return path


def _write(path, data=b"book"):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return path


def _sources(data_dir):
    return [entry.source for entry in list_entries(data_dir)]


def _volumes(*labels):
    return [(label, volume_sort_key(label)) for label in labels]


# --- Listing ----------------------------------------------------------------


def test_an_ebook_at_the_top_of_the_import_folder_is_one_entry(data_dir, folder):
    _write(folder / "Blue Sky v01.epub", b"12345")

    [entry] = list_entries(data_dir)

    assert entry.source == "folder:Blue Sky v01.epub"
    assert (entry.origin, entry.kind, entry.size) == (ORIGIN_FOLDER, KIND_EBOOK, 5)
    assert entry.folder is None
    assert entry.suffix == ".epub"


def test_every_ebook_in_a_folder_is_its_own_entry(data_dir, folder):
    _write(folder / "Blue Sky" / "v02.cbz")
    _write(folder / "Blue Sky" / "v01.epub")
    _write(folder / "Blue Sky" / "cover.jpg")

    entries = list_entries(data_dir)

    assert [entry.source for entry in entries] == ["folder:Blue Sky/v01.epub", "folder:Blue Sky/v02.cbz"]
    assert {entry.folder for entry in entries} == {"Blue Sky"}


def test_a_folder_of_page_images_without_ebooks_is_one_entry(data_dir, folder):
    for name in ("10.jpg", "2.png", "1.webp", "notes.txt"):
        _write(folder / "Blue Sky v01" / name, b"img")

    [entry] = list_entries(data_dir)

    assert entry.source == "folder:Blue Sky v01"
    assert entry.kind == KIND_IMAGES
    assert entry.suffix == ".cbz"
    assert [image.name for image in entry.images] == ["1.webp", "2.png", "10.jpg"]
    assert entry.size == 9


def test_hidden_names_and_other_suffixes_are_not_listed(data_dir, folder):
    _write(folder / ".hidden.epub")
    _write(folder / "readme.txt")
    _write(folder / ".partial" / "v01.epub")
    _write(folder / "Blue Sky" / ".DS_Store")
    _write(folder / "Blue Sky" / "Deeper" / "v01.epub")

    assert list_entries(data_dir) == []


def test_a_link_out_of_the_import_folder_is_not_listed(data_dir, folder, tmp_dir):
    outside = _write(tmp_dir / "outside" / "secret.epub")
    try:
        (folder / "linked.epub").symlink_to(outside)
        (folder / "Linked folder").symlink_to(outside.parent, target_is_directory=True)
    except OSError as exc:
        pytest.skip(f"symlinks are not available here: {exc}")

    assert list_entries(data_dir) == []


def test_upload_folders_are_roots_with_the_same_rules(data_dir, folder):
    _write(folder / "Red Sea.pdf")
    _write(import_upload_dir(data_dir) / TOKEN / "Blue Sky" / "v01.epub")
    _write(import_upload_dir(data_dir) / TOKEN / "Pages" / "001.jpg")
    _write(import_upload_dir(data_dir) / "not-a-token" / "v01.epub")

    entries = list_entries(data_dir)

    assert [entry.source for entry in entries] == [
        "folder:Red Sea.pdf",
        f"upload:{TOKEN}/Blue Sky/v01.epub",
        f"upload:{TOKEN}/Pages",
    ]
    assert entries[1].origin == ORIGIN_UPLOAD
    assert entries[1].root == (import_upload_dir(data_dir) / TOKEN).resolve()


def test_nothing_is_listed_before_the_folders_exist(data_dir):
    assert list_entries(data_dir) == []


# --- Resolving a source -----------------------------------------------------


def test_resolve_entry_finds_a_listed_entry(data_dir, folder):
    _write(folder / "Blue Sky" / "v01.epub")

    entry = resolve_entry(data_dir, "folder:Blue Sky/v01.epub")

    assert entry.path == (folder / "Blue Sky" / "v01.epub").resolve()


@pytest.mark.parametrize(
    "source",
    [
        "folder:../mangarr.db",
        "folder:Blue Sky/../../mangarr.db",
        "folder:/etc/passwd",
        "folder:",
        "folder:Blue Sky/Deeper/v01.epub",
        "elsewhere:Blue Sky/v01.epub",
        "upload:../import/Blue Sky/v01.epub",
        f"upload:{TOKEN}/../../mangarr.db",
        "upload:ABCDEF0123456789/v01.epub",
        "folder:missing.epub",
        "",
    ],
)
def test_resolve_entry_refuses_anything_the_page_did_not_list(data_dir, folder, source):
    _write(folder / "Blue Sky" / "v01.epub")
    _write(data_dir / "mangarr.db", b"database")

    with pytest.raises(NotFoundError):
        resolve_entry(data_dir, source)


# --- Guessing the title -----------------------------------------------------


@pytest.mark.parametrize(
    ("name", "expected"),
    [
        ("[Group] Blue Sky v03 (2019).epub", "Blue Sky"),
        ("Blue_Sky_Vol._03.cbz", "Blue Sky"),
        ("Blue Sky Volume 03 {Digital}.pdf", "Blue Sky"),
        ("Blue Sky - 03.epub", "Blue Sky"),
        ("Blue Sky c012.cbz", "Blue Sky"),
        ("Blue Sky #3.epub", "Blue Sky"),
        ("Blue.Sky.v01.epub", "Blue Sky"),
        ("v01.epub", "v01"),
    ],
)
def test_guess_title_strips_groups_years_and_volume_markers(data_dir, folder, name, expected):
    _write(folder / name)

    [entry] = list_entries(data_dir)

    assert guess_title(entry) == expected


def test_guess_title_of_a_file_in_a_folder_uses_the_folder_name(data_dir, folder):
    _write(folder / "Blue Sky" / "Something else v01.epub")

    [entry] = list_entries(data_dir)

    assert guess_title(entry) == "Blue Sky"


def test_guess_title_of_page_images_uses_the_folder_name(data_dir, folder):
    _write(folder / "[Scans] Blue Sky Vol. 2" / "001.jpg")

    [entry] = list_entries(data_dir)

    assert guess_title(entry) == "Blue Sky"


# --- The volume choice ------------------------------------------------------

VOLUMES = _volumes("1", "2", "3", "4", "Special", UNKNOWN_VOLUME_LABEL)


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("2", ["2"]),
        (" 3 , 1 ", ["1", "3"]),
        ("1-3", ["1", "2", "3"]),
        ("2 - 4, 1", ["1", "2", "3", "4"]),
        ("02", ["2"]),
        ("2.0", ["2"]),
        ("1, 1, 1-2", ["1", "2"]),
        ("Special", ["Special"]),
        ("unknown", [UNKNOWN_VOLUME_LABEL]),
        ("None", [UNKNOWN_VOLUME_LABEL]),
        ("1,,2", ["1", "2"]),
    ],
)
def test_parse_volume_spec_reads_volumes_ranges_and_lists(text, expected):
    assert parse_volume_spec(text, False, VOLUMES) == expected


def test_parse_volume_spec_of_the_whole_manga_takes_every_volume_including_unknown():
    assert parse_volume_spec("", True, VOLUMES) == ["1", "2", "3", "4", "Special", UNKNOWN_VOLUME_LABEL]


def test_parse_volume_spec_ignores_the_text_when_the_whole_manga_is_chosen():
    assert parse_volume_spec("99", True, _volumes("1", "2")) == ["1", "2"]


def test_a_numeric_label_matches_the_stored_label_with_the_same_number():
    assert parse_volume_spec("1", False, _volumes("01", "02")) == ["01"]


@pytest.mark.parametrize(
    ("text", "message"),
    [
        ("", manual_import.VOLUMES_EMPTY_MESSAGE),
        (" , ", manual_import.VOLUMES_EMPTY_MESSAGE),
        ("9", "This manga has no volume 9."),
        ("Extra", "This manga has no volume Extra."),
        ("3-1", manual_import.VOLUMES_RANGE_MESSAGE),
        ("7-9", manual_import.VOLUMES_RANGE_MESSAGE),
        ("1" * 201, manual_import.VOLUMES_TOO_LONG_MESSAGE),
    ],
)
def test_parse_volume_spec_errors_name_the_volumes_field(text, message):
    with pytest.raises(ValidationError) as caught:
        parse_volume_spec(text, False, VOLUMES)

    assert caught.value.field == "volumes"
    assert caught.value.message == message


def test_unknown_is_refused_when_the_manga_has_no_unknown_volume():
    with pytest.raises(ValidationError, match="no volume unknown"):
        parse_volume_spec("unknown", False, _volumes("1", "2"))


# --- Conflicts --------------------------------------------------------------


def test_find_conflicts_reports_busy_volumes_and_existing_files(db_session_factory):
    with db_session_factory.begin() as session:
        manga = Manga(mangadex_id="0aea9f43-d4a9-4bf7-bebc-550a512f9b95", title="Blue Sky", titles={"en": "Blue Sky"})
        manga.volumes = [
            Volume(volume_label="1", sort_key=1, file_state="downloaded", file_path="Blue Sky/Blue Sky Vol. 1.epub"),
            Volume(volume_label="2", sort_key=2, file_state="queued"),
            Volume(volume_label="3", sort_key=3, file_state="file-not-found", file_path="Blue Sky/gone.epub"),
        ]
        session.add(manga)
        session.flush()
        session.add(DownloadJob(manga_id=manga.id, scope="one", state="downloading", volume_labels=["2"]))
        session.add(DownloadJob(manga_id=manga.id, scope="one", state="completed", volume_labels=["3"]))
        manga_id = manga.id

    with db_session_factory() as session:
        conflicts = find_conflicts(session, manga_id, ["1", "2", "3"])

    assert conflicts.busy == ("2",)
    assert conflicts.existing == (("1", "Blue Sky Vol. 1.epub"),)


def test_conflict_messages_name_the_volumes():
    assert manual_import.busy_message(["2"]).startswith("Volume 2 is queued or downloading.")
    assert manual_import.busy_message(["1", "2"]).startswith("Volumes 1 and 2 are queued or downloading.")
    assert manual_import.existing_message(["2"]) == "Volume 2 already has a file, so nothing was imported."
    assert manual_import.existing_message(["1", "2", UNKNOWN_VOLUME_LABEL]) == (
        "Volumes 1, 2 and Unknown already have files, so nothing was imported."
    )


# --- Uploads ----------------------------------------------------------------


def _parts(*items):
    return [(name, io.BytesIO(data)) for name, data in items]


def _upload_roots(data_dir):
    base = import_upload_dir(data_dir)
    return sorted(p.name for p in base.iterdir()) if base.exists() else []


def test_save_upload_keeps_folder_paths_and_skips_other_files(data_dir):
    token = save_upload(
        data_dir,
        _parts(
            ("Blue Sky/v01.epub", b"one"),
            ("Blue Sky\\v02.epub", b"two"),
            ("Blue Sky/notes.txt", b"skip"),
            ("Blue Sky/.DS_Store", b"skip"),
            ("", b""),
            ("Pages/001.JPG", b"img"),
        ),
        MB,
    )

    root = import_upload_dir(data_dir) / token
    assert sorted(p.relative_to(root).as_posix() for p in root.rglob("*") if p.is_file()) == [
        "Blue Sky/v01.epub",
        "Blue Sky/v02.epub",
        "Pages/001.JPG",
    ]
    assert (root / "Blue Sky" / "v02.epub").read_bytes() == b"two"
    assert _upload_roots(data_dir) == [token]


@pytest.mark.parametrize(
    "name", ["../x.epub", "Blue Sky/../../x.epub", "./x.epub", "a//x.epub", ".hidden/x.epub", "/x.epub"]
)
def test_save_upload_refuses_names_that_could_leave_the_upload_folder(data_dir, name):
    with pytest.raises(UploadError) as caught:
        save_upload(data_dir, _parts(("ok.epub", b"ok"), (name, b"bad")), MB)

    assert caught.value.status_code == 400
    assert _upload_roots(data_dir) == []


def test_save_upload_refuses_files_in_deeper_folders(data_dir):
    with pytest.raises(UploadError, match="one folder inside it"):
        save_upload(data_dir, _parts(("Series/Vol 1/001.jpg", b"img")), MB)


def test_save_upload_without_an_ebook_or_image_is_refused(data_dir):
    with pytest.raises(UploadError) as caught:
        save_upload(data_dir, _parts(("notes.txt", b"x"), ("", b"")), MB)

    assert caught.value.message == manual_import.NO_USABLE_FILE_MESSAGE
    assert _upload_roots(data_dir) == []


def test_save_upload_over_the_limit_keeps_nothing(data_dir):
    with pytest.raises(UploadError) as caught:
        save_upload(data_dir, _parts(("a.epub", b"x" * 600), ("b.epub", b"x" * 600)), 1000)

    assert caught.value.status_code == 413
    assert _upload_roots(data_dir) == []


def test_save_upload_refuses_two_files_with_the_same_name(data_dir):
    with pytest.raises(UploadError, match="same name"):
        save_upload(data_dir, _parts(("a.epub", b"1"), ("a.epub", b"2")), MB)

    assert _upload_roots(data_dir) == []


def test_sweep_uploads_removes_only_old_upload_folders(data_dir):
    old = _write(import_upload_dir(data_dir) / TOKEN / "v01.epub").parent
    fresh = _write(import_upload_dir(data_dir) / "fedcba9876543210" / "v01.epub").parent
    partial = import_upload_dir(data_dir) / ".aaaaaaaaaaaaaaaa.part"
    partial.mkdir()
    other = _write(import_upload_dir(data_dir) / "keep-me" / "v01.epub").parent
    now = time.time()
    eight_days_ago = now - 8 * 86400
    for path in (old, partial, other):
        os.utime(path, (eight_days_ago, eight_days_ago))

    assert sweep_uploads(data_dir, now, 7) == 2

    assert not old.exists()
    assert not partial.exists()
    assert fresh.exists()
    assert other.exists()


# --- Page images ------------------------------------------------------------


def test_pack_images_stores_the_pages_in_natural_order_with_numbered_names(tmp_dir):
    pages = tmp_dir / "pages"
    files = [_write(pages / name, name.encode()) for name in ("page10.JPG", "page2.png", "page1.jpg")]
    target = tmp_dir / "out" / "volume.cbz"

    assert pack_images(files, target) == 3

    with zipfile.ZipFile(target) as archive:
        infos = archive.infolist()
        assert [info.filename for info in infos] == ["0001.jpg", "0002.png", "0003.jpg"]
        assert [archive.read(info) for info in infos] == [b"page1.jpg", b"page2.png", b"page10.JPG"]
        assert {info.compress_type for info in infos} == {zipfile.ZIP_STORED}
