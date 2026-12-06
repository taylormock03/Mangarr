"""Folder resolution shared by downloads, file scans and the Update_Checker."""
from types import SimpleNamespace

import pytest

from services.library_common import default_folder_name, manga_folder

SETTINGS = SimpleNamespace(title_preference="english")


def _manga(**fields):
    values = {
        "mangadex_id": "11111111-1111-1111-1111-111111111111",
        "title": "Cached",
        "titles": {"en": "Blue Sky"},
        "original_language": "ja",
        "custom_title": None,
        "folder_name": None,
    }
    values.update(fields)
    return SimpleNamespace(**values)


def test_default_folder_name_is_the_safe_display_title():
    assert default_folder_name(_manga(titles={"en": "Blue: Sky?"}), SETTINGS) == "Blue Sky"


def test_default_folder_name_falls_back_to_the_mangadex_id():
    manga = _manga(titles={"en": "???"})
    assert default_folder_name(manga, SETTINGS) == manga.mangadex_id


def test_manga_folder_uses_the_stored_folder_name(tmp_dir):
    manga = _manga(folder_name="Blue Sky (11111111)")
    assert manga_folder(tmp_dir, manga, SETTINGS) == tmp_dir.resolve() / "Blue Sky (11111111)"


@pytest.mark.parametrize("stored", [None, "", "   "])
def test_manga_folder_derives_the_name_when_none_is_stored(tmp_dir, stored):
    assert manga_folder(tmp_dir, _manga(folder_name=stored), SETTINGS) == tmp_dir.resolve() / "Blue Sky"


def test_manga_folder_accepts_records_without_a_folder_name_attribute(tmp_dir):
    manga = _manga()
    del manga.folder_name
    assert manga_folder(tmp_dir, manga, SETTINGS) == tmp_dir.resolve() / "Blue Sky"


def test_manga_folder_refuses_a_stored_name_outside_the_library_root(tmp_dir):
    with pytest.raises(ValueError):
        manga_folder(tmp_dir, _manga(folder_name="../elsewhere"), SETTINGS)
