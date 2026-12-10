"""Linking downloaded files to volumes, and noticing when linked files disappear."""
import logging
import shutil

import pytest
from sqlalchemy import select

from models.models import AppSettings, Manga, Volume
from services.file_registration import (
    FILE_STATE_DOWNLOADED,
    FILE_STATE_NOT_FOUND,
    is_ebook_file,
    refresh_file_states,
    register_files,
)
from services.library_common import UNKNOWN_VOLUME_LABEL, volume_sort_key

MANGADEX_ID = "11111111-1111-1111-1111-111111111111"
FOLDER = "Blue Sky"
LOGGER = "services.file_registration"


@pytest.fixture
def library_root(tmp_dir):
    root = tmp_dir / "library"
    root.mkdir()
    return root


@pytest.fixture
def add_manga(db_session_factory, library_root):
    def add(labels=("1", "2", UNKNOWN_VOLUME_LABEL), **fields):
        with db_session_factory() as session:
            session.add(AppSettings(id=1, library_root=str(library_root)))
            manga = Manga(
                mangadex_id=MANGADEX_ID,
                title=FOLDER,
                titles={"en": FOLDER},
                original_language="ja",
                folder_name=FOLDER,
                **fields,
            )
            session.add(manga)
            session.flush()
            for label in labels:
                session.add(Volume(manga_id=manga.id, volume_label=label, sort_key=volume_sort_key(label)))
            session.commit()
            return manga

    return add


def _write(folder, *names):
    folder.mkdir(parents=True, exist_ok=True)
    for name in names:
        (folder / name).write_bytes(b"ebook")


def _volumes(session_factory, manga):
    with session_factory() as session:
        rows = session.scalars(select(Volume).where(Volume.manga_id == manga.id))
        return {volume.volume_label: volume for volume in rows}


def _set_library_root(session_factory, root):
    with session_factory() as session:
        session.get(AppSettings, 1).library_root = str(root)
        session.commit()


@pytest.mark.parametrize("name", ["Blue Sky Vol. 1.azw3", "Blue Sky Vol. 1.AZW3", "Blue Sky Vol. 1.Azw3"])
def test_azw3_files_are_ebooks_in_any_case(name):
    assert is_ebook_file(name)


# The old check compared against "azw3" without the dot, so these slipped through.
@pytest.mark.parametrize("name", ["Blue Sky Vol. 1azw3", "azw3", "Blue Sky Vol. 1.azw", "Blue Sky Vol. 1.azw3.part"])
def test_names_that_only_resemble_azw3_are_not_ebooks(name):
    assert not is_ebook_file(name)


def test_azw3_file_is_registered(db_session_factory, library_root, add_manga):
    manga = add_manga()
    _write(library_root / FOLDER, "Blue Sky Vol. 1.AZW3")

    linked = register_files(manga, session_factory=db_session_factory)

    assert linked == [library_root.resolve() / FOLDER / "Blue Sky Vol. 1.AZW3"]
    volume = _volumes(db_session_factory, manga)["1"]
    assert volume.file_format == "azw3"
    assert volume.file_state == FILE_STATE_DOWNLOADED


def test_vol_unknown_file_links_to_the_unknown_volume(db_session_factory, library_root, add_manga):
    manga = add_manga()
    _write(library_root / FOLDER, "Blue Sky Vol. Unknown.epub")

    register_files(manga, session_factory=db_session_factory)

    volumes = _volumes(db_session_factory, manga)
    assert volumes[UNKNOWN_VOLUME_LABEL].file_path == "Blue Sky/Blue Sky Vol. Unknown.epub"
    assert volumes[UNKNOWN_VOLUME_LABEL].file_state == FILE_STATE_DOWNLOADED
    assert volumes["1"].file_path is None


# --create-no-volume makes the Downloader write the chapters without a volume as "Vol. None".
def test_no_volume_file_from_the_downloader_links_to_the_unknown_volume(db_session_factory, library_root, add_manga):
    manga = add_manga()
    _write(library_root / FOLDER, "Blue Sky Vol. None.epub", "Blue Sky Vol. 1.epub")

    register_files(manga, session_factory=db_session_factory)

    volumes = _volumes(db_session_factory, manga)
    assert volumes[UNKNOWN_VOLUME_LABEL].file_path == "Blue Sky/Blue Sky Vol. None.epub"
    assert volumes[UNKNOWN_VOLUME_LABEL].file_state == FILE_STATE_DOWNLOADED
    assert volumes["1"].file_path == "Blue Sky/Blue Sky Vol. 1.epub"


def test_no_volume_file_is_unmatched_when_the_manga_has_no_unknown_volume(
    db_session_factory, library_root, add_manga, caplog
):
    manga = add_manga(labels=("1",))
    _write(library_root / FOLDER, "Blue Sky Vol. None.epub")

    with caplog.at_level(logging.WARNING, logger=LOGGER):
        linked = register_files(manga, session_factory=db_session_factory)

    assert linked == []
    assert "Blue Sky Vol. None.epub" in caplog.text


@pytest.mark.parametrize("name", ["Blue Sky Vol. 7.epub", "Blue Sky Vol. Special.cbz", "notes.pdf"])
def test_unmatched_file_is_logged_and_left_unlinked(db_session_factory, library_root, add_manga, caplog, name):
    manga = add_manga()
    _write(library_root / FOLDER, name, "Blue Sky Vol. 1.epub")

    with caplog.at_level(logging.WARNING, logger=LOGGER):
        linked = register_files(manga, session_factory=db_session_factory)

    assert linked == [library_root.resolve() / FOLDER / "Blue Sky Vol. 1.epub"]
    warnings = [record for record in caplog.records if record.name == LOGGER and record.levelno == logging.WARNING]
    assert len(warnings) == 1
    assert name in warnings[0].getMessage()
    volumes = _volumes(db_session_factory, manga)
    assert all(volume.file_path != f"{FOLDER}/{name}" for volume in volumes.values())
    assert volumes["2"].file_path is None


def test_non_ebook_files_are_ignored_without_a_warning(db_session_factory, library_root, add_manga, caplog):
    manga = add_manga()
    _write(library_root / FOLDER, "cover.jpg", "Blue Sky Vol. 2.txt")

    with caplog.at_level(logging.WARNING, logger=LOGGER):
        linked = register_files(manga, session_factory=db_session_factory)

    assert linked == []
    assert [record for record in caplog.records if record.name == LOGGER] == []


def test_paths_are_stored_relative_to_the_library_root(db_session_factory, library_root, add_manga):
    manga = add_manga()
    _write(library_root / FOLDER, "Blue Sky Vol. 1.epub", "Blue Sky Vol. 2.cbz")

    register_files(manga, session_factory=db_session_factory)

    volumes = _volumes(db_session_factory, manga)
    assert volumes["1"].file_path == "Blue Sky/Blue Sky Vol. 1.epub"
    assert volumes["2"].file_path == "Blue Sky/Blue Sky Vol. 2.cbz"
    assert volumes["2"].file_format == "cbz"


def test_relative_path_follows_the_stored_folder_name(db_session_factory, library_root, add_manga):
    manga = add_manga()
    with db_session_factory() as session:
        session.get(Manga, manga.id).folder_name = "Blue Sky (11111111)"
        session.commit()
    manga.folder_name = "Blue Sky (11111111)"
    _write(library_root / "Blue Sky (11111111)", "Blue Sky (11111111) Vol. 1.epub")

    register_files(manga, session_factory=db_session_factory)

    assert _volumes(db_session_factory, manga)["1"].file_path == "Blue Sky (11111111)/Blue Sky (11111111) Vol. 1.epub"


# An unnormalised Library_Root must not leak "..", or the stored path would only work from one spelling.
def test_relative_path_ignores_how_the_library_root_is_spelled(db_session_factory, library_root, add_manga):
    manga = add_manga()
    _set_library_root(db_session_factory, library_root / ".." / library_root.name)
    _write(library_root / FOLDER, "Blue Sky Vol. 1.epub")

    register_files(manga, session_factory=db_session_factory)

    assert _volumes(db_session_factory, manga)["1"].file_path == "Blue Sky/Blue Sky Vol. 1.epub"


def test_moving_the_library_root_keeps_linked_files_found(db_session_factory, library_root, add_manga, tmp_dir):
    manga = add_manga()
    _write(library_root / FOLDER, "Blue Sky Vol. 1.epub")
    register_files(manga, session_factory=db_session_factory)
    moved = tmp_dir / "moved"
    shutil.move(library_root, moved)
    _set_library_root(db_session_factory, moved)

    refresh_file_states(manga, session_factory=db_session_factory)

    assert _volumes(db_session_factory, manga)["1"].file_state == FILE_STATE_DOWNLOADED


def test_refresh_marks_a_deleted_file_as_not_found(db_session_factory, library_root, add_manga):
    manga = add_manga()
    _write(library_root / FOLDER, "Blue Sky Vol. 1.epub", "Blue Sky Vol. 2.epub")
    register_files(manga, session_factory=db_session_factory)
    (library_root / FOLDER / "Blue Sky Vol. 1.epub").unlink()

    refresh_file_states(manga, session_factory=db_session_factory)

    volumes = _volumes(db_session_factory, manga)
    assert volumes["1"].file_state == FILE_STATE_NOT_FOUND
    # The link is kept so the page can still name the file that went missing.
    assert volumes["1"].file_path == "Blue Sky/Blue Sky Vol. 1.epub"
    assert volumes["2"].file_state == FILE_STATE_DOWNLOADED


def test_refresh_leaves_volumes_without_a_downloaded_file_alone(db_session_factory, add_manga):
    manga = add_manga()
    with db_session_factory() as session:
        queued = session.scalars(select(Volume).where(Volume.volume_label == "1")).one()
        queued.file_state = "queued"
        queued.file_path = "Blue Sky/Blue Sky Vol. 1.epub"
        session.commit()

    refresh_file_states(manga, session_factory=db_session_factory)

    volumes = _volumes(db_session_factory, manga)
    assert volumes["1"].file_state == "queued"
    assert volumes["2"].file_state == "missing"


def test_refresh_marks_a_stored_path_outside_the_library_root_as_not_found(
    db_session_factory, library_root, add_manga, tmp_dir
):
    manga = add_manga()
    (tmp_dir / "outside.epub").write_bytes(b"ebook")
    with db_session_factory() as session:
        volume = session.scalars(select(Volume).where(Volume.volume_label == "1")).one()
        volume.file_state = FILE_STATE_DOWNLOADED
        volume.file_path = "../outside.epub"
        session.commit()

    refresh_file_states(manga, session_factory=db_session_factory)

    assert _volumes(db_session_factory, manga)["1"].file_state == FILE_STATE_NOT_FOUND


def test_registering_again_restores_a_file_that_came_back(db_session_factory, library_root, add_manga):
    manga = add_manga()
    path = library_root / FOLDER / "Blue Sky Vol. 1.epub"
    _write(path.parent, path.name)
    register_files(manga, session_factory=db_session_factory)
    path.unlink()
    refresh_file_states(manga, session_factory=db_session_factory)
    _write(path.parent, path.name)

    register_files(manga, session_factory=db_session_factory)

    assert _volumes(db_session_factory, manga)["1"].file_state == FILE_STATE_DOWNLOADED
