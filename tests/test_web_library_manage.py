"""Management endpoints through the real app: delete confirmations, "also delete files", title and format forms."""
import html
import re

import pytest
from sqlalchemy import select

from app import constants
from app.routers.library_manage import (
    DELETE_REFUSED_MESSAGE,
    LIBRARY_ROOT_MISSING_MESSAGE,
    MANGA_CHANGED_EVENT,
    MANGA_NOT_FOUND_MESSAGE,
    VOLUME_NOT_FOUND_MESSAGE,
)
from models.models import AppSettings, DownloadJob, Manga, Volume, WorkerRequest
from services import library_manage
from services.library_manage import JOB_RUNNING_MESSAGE
from services.worker_requests import KIND_RENAME, STATE_PENDING
from tests import stand_in_gate

HTMX = {"HX-Request": "true"}
MANGADEX_ID = "abcdef12-3456-7890-abcd-ef1234567890"
OTHER_MANGADEX_ID = "99999999-0000-0000-0000-000000000000"
RED_SEA_TREE = ["Red Sea", "Red Sea/Red Sea Vol. 1.epub", "Red Sea/Red Sea Vol. 2.epub", "Red Sea/cover.jpg"]

# Must match the level styles in partials/notification.html.
LEVEL_STYLES = {
    "success": "border-emerald-700 bg-emerald-950 text-emerald-100",
    "warning": "border-amber-700 bg-amber-950 text-amber-100",
    "error": "border-red-700 bg-red-950 text-red-100",
    "info": "border-slate-700 bg-slate-900 text-slate-100",
}


@pytest.fixture(autouse=True)
def signed_in_state(web_app, db_session_factory):
    stand_in_gate.install(web_app, db_session_factory)


@pytest.fixture
def client(web_client):
    return web_client()


@pytest.fixture
def library_root(tmp_dir, db_session_factory):
    root = tmp_dir / "library"
    root.mkdir()
    with db_session_factory.begin() as session:
        session.add(AppSettings(id=1, library_root=str(root), title_preference="english"))
    return root.resolve()


@pytest.fixture
def factory(db_session_factory, library_root):
    return db_session_factory


# --- Helpers ----------------------------------------------------------------


def add_manga(factory, root, title="Blue Sky", mangadex_id=MANGADEX_ID, labels=("1", "2"), folder_name=None):
    """Store a manga whose folder, cover and volume files exist on disk, as a download left them."""
    folder_name = folder_name or title
    folder = root / folder_name
    folder.mkdir(parents=True, exist_ok=True)
    volumes = []
    for label in labels:
        file_label = "None" if label == "Unknown" else label
        relative = f"{folder_name}/{folder_name} Vol. {file_label}.epub"
        (root / relative).write_bytes(f"volume {label}".encode())
        volumes.append(
            Volume(
                volume_label=label,
                sort_key=float("inf") if label == "Unknown" else float(label),
                file_path=relative,
                file_format="epub",
                file_state="downloaded",
            )
        )
    (folder / "cover.jpg").write_bytes(b"cover")
    with factory.begin() as session:
        manga = Manga(
            mangadex_id=mangadex_id,
            title=title,
            titles={"en": title},
            original_language="ja",
            folder_name=folder_name,
            cover_path=f"{folder_name}/cover.jpg",
            volumes=volumes,
        )
        session.add(manga)
        session.flush()
        return manga.id


def add_job(factory, manga_id, state):
    with factory.begin() as session:
        session.add(DownloadJob(manga_id=manga_id, scope="missing", state=state))


def manga_row(factory, manga_id):
    with factory() as session:
        manga = session.get(Manga, manga_id)
        if manga is None:
            return None
        return {
            "title": manga.title,
            "custom_title": manga.custom_title,
            "format_override": manga.format_override,
            "folder_name": manga.folder_name,
            "files": {v.volume_label: v.file_path for v in manga.volumes},
        }


def volume_id(factory, manga_id, label):
    with factory() as session:
        return session.scalar(select(Volume.id).where(Volume.manga_id == manga_id, Volume.volume_label == label))


def volume_row(factory, vid):
    with factory() as session:
        volume = session.get(Volume, vid)
        return volume.file_path, volume.file_format, volume.file_state


def job_states(factory):
    with factory() as session:
        return session.scalars(select(DownloadJob.state).order_by(DownloadJob.id)).all()


def rename_requests(factory, manga_id):
    with factory() as session:
        query = select(WorkerRequest.state).where(
            WorkerRequest.kind == KIND_RENAME, WorkerRequest.scope == str(manga_id)
        )
        return session.scalars(query).all()


def tree(root):
    return sorted(p.relative_to(root).as_posix() for p in root.rglob("*"))


def text(response):
    # Jinja escapes quotes and apostrophes in notices, so compare against the decoded markup.
    return html.unescape(response.text)


def notice_level(markup):
    match = re.search(r'class="notification-enter[^"]*"', markup)
    assert match, "the response carries no notification"
    levels = [level for level, style in LEVEL_STYLES.items() if style in match.group(0)]
    assert len(levels) == 1
    return levels[0]


def is_full_page(markup):
    return "<html" in markup.lower()


def delete_manga_url(manga_id):
    return constants.MANAGE_DELETE_MANGA.format(manga_id=manga_id)


def delete_volume_url(vid):
    return constants.MANAGE_DELETE_VOLUME_FILE.format(volume_id=vid)


def custom_title_url(manga_id):
    return constants.MANAGE_CUSTOM_TITLE.format(manga_id=manga_id)


def format_url(manga_id):
    return constants.MANAGE_FORMAT_OVERRIDE.format(manga_id=manga_id)


def detail_url(manga_id):
    return constants.MANGA_DETAIL.format(manga_id=manga_id)


def checkbox(markup):
    match = re.search(r'<input[^>]*name="delete_files"[^>]*>', markup)
    assert match, "the dialog has no 'also delete files' checkbox"
    return match.group(0)


def selected_option(markup):
    selected = re.findall(r'<option value="([^"]*)" selected>', markup)
    assert len(selected) == 1
    return selected[0]


# --- Deleting a manga: confirmation step ------------------------------------


@pytest.mark.parametrize("headers", [HTMX, {}], ids=["htmx", "full-page"])
def test_delete_dialog_names_the_manga_and_offers_the_files_option_unticked(client, factory, library_root, headers):
    manga_id = add_manga(factory, library_root)

    response = client.get(delete_manga_url(manga_id), headers=headers)

    assert response.status_code == 200
    markup = text(response)
    assert "Delete Blue Sky?" in markup
    assert "Also delete files" in markup
    assert "checked" not in checkbox(markup)
    assert f'action="{delete_manga_url(manga_id)}"' in markup
    assert '<input type="hidden" name="confirm" value="yes">' in markup
    assert is_full_page(markup) == (headers == {})
    assert manga_row(factory, manga_id) is not None


@pytest.mark.parametrize("headers", [HTMX, {}], ids=["htmx", "full-page"])
def test_delete_post_without_confirmation_shows_the_dialog_and_deletes_nothing(client, factory, library_root, headers):
    manga_id = add_manga(factory, library_root)
    add_job(factory, manga_id, "queued")
    before = tree(library_root)

    response = client.post(delete_manga_url(manga_id), data={"delete_files": "yes"}, headers=headers)

    assert response.status_code == 200
    markup = text(response)
    assert "Delete Blue Sky?" in markup
    # The choice made before the confirmation is kept.
    assert "checked" in checkbox(markup)
    assert "HX-Trigger" not in response.headers
    assert manga_row(factory, manga_id) is not None
    assert job_states(factory) == ["queued"]
    assert tree(library_root) == before


def test_confirmed_delete_keeps_the_files_when_the_option_is_not_selected(client, factory, library_root):
    manga_id = add_manga(factory, library_root)
    before = tree(library_root)

    response = client.post(delete_manga_url(manga_id), data={"confirm": "yes"}, headers=HTMX)

    assert response.status_code == 200
    assert manga_row(factory, manga_id) is None
    assert tree(library_root) == before
    markup = text(response)
    assert "Blue Sky was deleted" in markup
    assert "Deleted Blue Sky. Its files were kept." in markup
    assert 'hx-swap-oob="beforeend:#notifications"' in markup
    assert notice_level(markup) == "success"
    assert response.headers["HX-Trigger"] == MANGA_CHANGED_EVENT


def test_confirmed_delete_with_the_option_removes_the_folder_and_every_file(client, factory, library_root):
    manga_id = add_manga(factory, library_root)
    other_id = add_manga(factory, library_root, "Red Sea", OTHER_MANGADEX_ID)
    (library_root / "Blue Sky" / "extra.txt").write_text("left by the user")

    response = client.post(delete_manga_url(manga_id), data={"confirm": "yes", "delete_files": "yes"}, headers=HTMX)

    assert response.status_code == 200
    assert manga_row(factory, manga_id) is None
    assert not (library_root / "Blue Sky").exists()
    assert manga_row(factory, other_id) is not None
    assert tree(library_root) == RED_SEA_TREE
    assert "Deleted Blue Sky and its files." in text(response)


def test_confirmed_delete_cancels_queued_jobs_and_reports_them(client, factory, library_root):
    manga_id = add_manga(factory, library_root)
    add_job(factory, manga_id, "queued")
    add_job(factory, manga_id, "queued")

    response = client.post(delete_manga_url(manga_id), data={"confirm": "yes"}, headers=HTMX)

    assert response.status_code == 200
    assert "Cancelled 2 queued downloads." in text(response)


def test_full_page_confirmed_delete_redirects_to_the_library(client, factory, library_root):
    manga_id = add_manga(factory, library_root)

    response = client.post(
        delete_manga_url(manga_id), data={"confirm": "yes", "delete_files": "yes"}, follow_redirects=False
    )

    assert response.status_code == 303
    assert response.headers["location"] == "/"
    assert manga_row(factory, manga_id) is None
    assert not (library_root / "Blue Sky").exists()


@pytest.mark.parametrize("state", ["downloading", "converting"])
def test_delete_is_refused_while_a_job_runs(client, factory, library_root, state):
    manga_id = add_manga(factory, library_root)
    add_job(factory, manga_id, state)
    before = tree(library_root)

    response = client.post(delete_manga_url(manga_id), data={"confirm": "yes", "delete_files": "yes"}, headers=HTMX)

    assert response.status_code == 409
    markup = text(response)
    assert JOB_RUNNING_MESSAGE in markup
    assert notice_level(markup) == "error"
    assert manga_row(factory, manga_id) is not None
    assert tree(library_root) == before


def test_full_page_refused_delete_redisplays_the_dialog_with_the_choice_kept(client, factory, library_root):
    manga_id = add_manga(factory, library_root)
    add_job(factory, manga_id, "downloading")

    response = client.post(delete_manga_url(manga_id), data={"confirm": "yes", "delete_files": "yes"})

    assert response.status_code == 409
    markup = text(response)
    assert is_full_page(markup)
    assert "Delete Blue Sky?" in markup
    assert JOB_RUNNING_MESSAGE in markup
    assert "checked" in checkbox(markup)
    assert manga_row(factory, manga_id) is not None


def test_delete_files_outside_the_library_root_is_refused(client, factory, library_root, caplog):
    manga_id = add_manga(factory, library_root)
    with factory.begin() as session:
        session.get(Manga, manga_id).folder_name = "../elsewhere"
    outside = library_root.parent / "elsewhere"
    outside.mkdir()
    (outside / "keep.txt").write_text("not Mangarr's")

    with caplog.at_level("WARNING", logger="services.library_manage"):
        response = client.post(
            delete_manga_url(manga_id), data={"confirm": "yes", "delete_files": "yes"}, headers=HTMX
        )

    assert response.status_code == 409
    assert DELETE_REFUSED_MESSAGE in text(response)
    assert (outside / "keep.txt").exists()
    assert manga_row(factory, manga_id) is not None
    assert "elsewhere" in caplog.text


def test_delete_files_without_a_library_root_is_refused(client, db_session_factory, tmp_dir):
    with db_session_factory.begin() as session:
        session.add(Manga(mangadex_id=MANGADEX_ID, title="Blue Sky", titles={"en": "Blue Sky"}, folder_name="Blue Sky"))
    with db_session_factory() as session:
        manga_id = session.scalar(select(Manga.id))

    response = client.post(delete_manga_url(manga_id), data={"confirm": "yes", "delete_files": "yes"}, headers=HTMX)

    assert response.status_code == 409
    assert LIBRARY_ROOT_MISSING_MESSAGE in text(response)
    assert manga_row(db_session_factory, manga_id) is not None


@pytest.mark.parametrize("method", ["get", "post"])
def test_delete_of_an_unknown_manga_is_404(client, factory, method):
    response = getattr(client, method)(delete_manga_url(999), headers=HTMX)

    assert response.status_code == 404
    assert MANGA_NOT_FOUND_MESSAGE in text(response)


@pytest.mark.parametrize("field", ["confirm", "delete_files"])
def test_delete_rejects_a_confirmation_value_other_than_yes(client, factory, library_root, field):
    manga_id = add_manga(factory, library_root)
    data = {"confirm": "yes", field: "true"}

    response = client.post(delete_manga_url(manga_id), data=data, headers=HTMX)

    assert response.status_code == 422
    assert manga_row(factory, manga_id) is not None


# --- Deleting a volume file -------------------------------------------------


@pytest.mark.parametrize("headers", [HTMX, {}], ids=["htmx", "full-page"])
def test_volume_dialog_names_the_manga_the_volume_and_the_file(client, factory, library_root, headers):
    manga_id = add_manga(factory, library_root)
    vid = volume_id(factory, manga_id, "2")

    response = client.get(delete_volume_url(vid), headers=headers)

    assert response.status_code == 200
    markup = text(response)
    assert "Delete the file of Blue Sky Volume 2?" in markup
    assert "Blue Sky Vol. 2.epub" in markup
    assert '<input type="hidden" name="confirm" value="yes">' in markup
    assert is_full_page(markup) == (headers == {})


def test_volume_dialog_names_the_unknown_volume(client, factory, library_root):
    manga_id = add_manga(factory, library_root, labels=("Unknown",))

    response = client.get(delete_volume_url(volume_id(factory, manga_id, "Unknown")), headers=HTMX)

    markup = text(response)
    assert "Delete the file of Blue Sky Unknown volume?" in markup
    assert "Blue Sky Vol. None.epub" in markup


def share_one_file(factory, manga_id, labels, relative):
    """Link several volumes to one file, as an import of a multi-volume file does."""
    with factory.begin() as session:
        for volume in session.scalars(select(Volume).where(Volume.manga_id == manga_id)):
            if volume.volume_label in labels:
                volume.file_path = relative


def test_volume_dialog_names_the_other_volumes_that_hold_the_same_file(client, factory, library_root):
    manga_id = add_manga(factory, library_root, labels=("1", "2", "3"))
    shared = "Blue Sky/Blue Sky Vol. 1-3.epub"
    (library_root / shared).write_bytes(b"three volumes")
    share_one_file(factory, manga_id, ("1", "2", "3"), shared)

    response = client.get(delete_volume_url(volume_id(factory, manga_id, "2")), headers=HTMX)

    markup = text(response)
    assert "Blue Sky Vol. 1-3.epub" in markup
    assert "This file also holds volumes 1 and 3; they lose it too." in markup


def test_volume_dialog_names_a_single_other_volume_that_holds_the_same_file(client, factory, library_root):
    manga_id = add_manga(factory, library_root, labels=("1", "2"))
    shared = "Blue Sky/Blue Sky Complete.epub"
    (library_root / shared).write_bytes(b"both volumes")
    share_one_file(factory, manga_id, ("1", "2"), shared)

    response = client.get(delete_volume_url(volume_id(factory, manga_id, "1")), headers=HTMX)

    assert "This file also holds volume 2, which loses it too." in text(response)


def test_volume_dialog_of_a_file_of_its_own_names_no_other_volume(client, factory, library_root):
    manga_id = add_manga(factory, library_root)

    response = client.get(delete_volume_url(volume_id(factory, manga_id, "1")), headers=HTMX)

    assert "This file also holds" not in text(response)


def test_confirmed_delete_of_a_shared_file_marks_every_volume_holding_it_missing(client, factory, library_root):
    manga_id = add_manga(factory, library_root, labels=("1", "2", "3"))
    shared = "Blue Sky/Blue Sky Vol. 1-2.epub"
    (library_root / shared).write_bytes(b"two volumes")
    share_one_file(factory, manga_id, ("1", "2"), shared)

    response = client.post(
        delete_volume_url(volume_id(factory, manga_id, "1")), data={"confirm": "yes"}, headers=HTMX
    )

    assert response.status_code == 200
    assert "Every volume it held is now missing." in text(response)
    assert not (library_root / shared).exists()
    assert volume_row(factory, volume_id(factory, manga_id, "2")) == (None, None, "missing")
    assert volume_row(factory, volume_id(factory, manga_id, "3")) == (
        "Blue Sky/Blue Sky Vol. 3.epub",
        "epub",
        "downloaded",
    )


def test_volume_post_without_confirmation_shows_the_dialog_and_keeps_the_file(client, factory, library_root):
    manga_id = add_manga(factory, library_root)
    vid = volume_id(factory, manga_id, "1")

    response = client.post(delete_volume_url(vid), headers=HTMX)

    assert response.status_code == 200
    assert "Delete the file of Blue Sky Volume 1?" in text(response)
    assert (library_root / "Blue Sky" / "Blue Sky Vol. 1.epub").exists()
    assert volume_row(factory, vid) == ("Blue Sky/Blue Sky Vol. 1.epub", "epub", "downloaded")


def test_confirmed_volume_delete_removes_the_file_and_marks_it_missing(client, factory, library_root):
    manga_id = add_manga(factory, library_root)
    vid = volume_id(factory, manga_id, "1")

    response = client.post(delete_volume_url(vid), data={"confirm": "yes"}, headers=HTMX)

    assert response.status_code == 200
    assert not (library_root / "Blue Sky" / "Blue Sky Vol. 1.epub").exists()
    assert (library_root / "Blue Sky" / "Blue Sky Vol. 2.epub").exists()
    assert volume_row(factory, vid) == (None, None, "missing")
    markup = text(response)
    assert "Deleted the file of Blue Sky Volume 1. The volume is now missing." in markup
    assert notice_level(markup) == "success"
    assert response.headers["HX-Trigger"] == MANGA_CHANGED_EVENT


def test_full_page_confirmed_volume_delete_redirects_to_the_detail_page(client, factory, library_root):
    manga_id = add_manga(factory, library_root)
    vid = volume_id(factory, manga_id, "1")

    response = client.post(delete_volume_url(vid), data={"confirm": "yes"}, follow_redirects=False)

    assert response.status_code == 303
    assert response.headers["location"] == detail_url(manga_id)
    assert volume_row(factory, vid) == (None, None, "missing")


def test_volume_delete_is_refused_while_a_job_runs(client, factory, library_root):
    manga_id = add_manga(factory, library_root)
    add_job(factory, manga_id, "converting")
    vid = volume_id(factory, manga_id, "1")

    response = client.post(delete_volume_url(vid), data={"confirm": "yes"}, headers=HTMX)

    assert response.status_code == 409
    assert JOB_RUNNING_MESSAGE in text(response)
    assert (library_root / "Blue Sky" / "Blue Sky Vol. 1.epub").exists()
    assert volume_row(factory, vid)[2] == "downloaded"


@pytest.mark.parametrize("method", ["get", "post"])
def test_delete_of_an_unknown_volume_is_404(client, factory, method):
    response = getattr(client, method)(delete_volume_url(999), headers=HTMX)

    assert response.status_code == 404
    assert VOLUME_NOT_FOUND_MESSAGE in text(response)


# --- Custom_Title form ------------------------------------------------------


def test_custom_title_form_shows_the_current_title_without_a_clear_button(client, factory, library_root):
    manga_id = add_manga(factory, library_root)

    response = client.get(custom_title_url(manga_id), headers=HTMX)

    assert response.status_code == 200
    markup = text(response)
    assert 'name="custom_title" value=""' in markup
    assert "Use the MangaDex title" not in markup


def test_custom_title_form_offers_clearing_a_stored_title(client, factory, library_root):
    manga_id = add_manga(factory, library_root)
    with factory.begin() as session:
        session.get(Manga, manga_id).custom_title = "My Sky"

    response = client.get(custom_title_url(manga_id))

    markup = text(response)
    assert is_full_page(markup)
    assert 'name="custom_title" value="My Sky"' in markup
    assert 'name="action" value="clear"' in markup


def test_saving_a_custom_title_stores_it_and_renames_the_folder(client, factory, library_root):
    manga_id = add_manga(factory, library_root)

    response = client.post(
        custom_title_url(manga_id), data={"custom_title": "  Red Sea  ", "action": "save"}, headers=HTMX
    )

    assert response.status_code == 200
    row = manga_row(factory, manga_id)
    assert row["custom_title"] == "Red Sea"
    assert row["folder_name"] == "Red Sea"
    assert row["files"] == {"1": "Red Sea/Red Sea Vol. 1.epub", "2": "Red Sea/Red Sea Vol. 2.epub"}
    assert tree(library_root) == RED_SEA_TREE
    markup = text(response)
    assert 'Custom title saved as "Red Sea". The folder and files were renamed to "Red Sea".' in markup
    assert 'name="custom_title" value="Red Sea"' in markup
    assert notice_level(markup) == "success"
    assert response.headers["HX-Trigger"] == MANGA_CHANGED_EVENT


def test_clearing_a_custom_title_goes_back_to_the_mangadex_title(client, factory, library_root):
    manga_id = add_manga(factory, library_root)
    client.post(custom_title_url(manga_id), data={"custom_title": "Red Sea"}, headers=HTMX)

    response = client.post(custom_title_url(manga_id), data={"custom_title": "", "action": "clear"}, headers=HTMX)

    assert response.status_code == 200
    row = manga_row(factory, manga_id)
    assert row["custom_title"] is None
    assert row["folder_name"] == "Blue Sky"
    assert (library_root / "Blue Sky" / "Blue Sky Vol. 1.epub").exists()
    assert not (library_root / "Red Sea").exists()
    assert "Custom title cleared." in text(response)


def test_saving_a_custom_title_while_a_job_runs_postpones_the_rename(client, factory, library_root):
    manga_id = add_manga(factory, library_root)
    add_job(factory, manga_id, "downloading")
    before = tree(library_root)

    response = client.post(custom_title_url(manga_id), data={"custom_title": "Red Sea"}, headers=HTMX)

    assert response.status_code == 200
    assert manga_row(factory, manga_id)["custom_title"] == "Red Sea"
    assert tree(library_root) == before
    assert rename_requests(factory, manga_id) == [STATE_PENDING]
    assert "will be renamed when the running download or conversion ends" in text(response)


def test_a_failed_rename_keeps_the_title_and_warns(client, factory, library_root, monkeypatch):
    manga_id = add_manga(factory, library_root)
    before = tree(library_root)

    def refuse(src, dst):
        raise PermissionError("read-only folder")

    monkeypatch.setattr(library_manage, "_move", refuse)

    response = client.post(custom_title_url(manga_id), data={"custom_title": "Red Sea"}, headers=HTMX)

    assert response.status_code == 200
    row = manga_row(factory, manga_id)
    assert row["custom_title"] == "Red Sea"
    assert row["folder_name"] == "Blue Sky"
    assert tree(library_root) == before
    markup = text(response)
    assert "could not be renamed and keep their old names" in markup
    assert notice_level(markup) == "warning"


def test_full_page_custom_title_save_redirects_to_the_detail_page(client, factory, library_root):
    manga_id = add_manga(factory, library_root)

    response = client.post(custom_title_url(manga_id), data={"custom_title": "Red Sea"}, follow_redirects=False)

    assert response.status_code == 303
    assert response.headers["location"] == detail_url(manga_id)
    assert manga_row(factory, manga_id)["custom_title"] == "Red Sea"


@pytest.mark.parametrize("value", ["", "   ", "x" * 201], ids=["empty", "blank", "too-long"])
def test_an_invalid_custom_title_is_rejected_for_htmx(client, factory, library_root, value):
    manga_id = add_manga(factory, library_root)

    response = client.post(custom_title_url(manga_id), data={"custom_title": value}, headers=HTMX)

    assert response.status_code == 422
    markup = text(response)
    assert "Custom title must be 1 to 200 characters." in markup
    assert notice_level(markup) == "error"
    assert manga_row(factory, manga_id)["custom_title"] is None


def test_an_invalid_custom_title_redisplays_the_full_page_form_with_the_error(client, factory, library_root):
    manga_id = add_manga(factory, library_root)

    response = client.post(custom_title_url(manga_id), data={"custom_title": "   "})

    assert response.status_code == 200
    markup = text(response)
    assert is_full_page(markup)
    assert "Custom title must be 1 to 200 characters." in markup
    assert 'aria-invalid="true"' in markup
    assert manga_row(factory, manga_id)["custom_title"] is None


def test_a_custom_title_of_exactly_200_characters_is_accepted(client, factory, library_root):
    manga_id = add_manga(factory, library_root)

    response = client.post(custom_title_url(manga_id), data={"custom_title": "x" * 200}, headers=HTMX)

    assert response.status_code == 200
    assert manga_row(factory, manga_id)["custom_title"] == "x" * 200


def test_an_unknown_custom_title_action_is_rejected(client, factory, library_root):
    manga_id = add_manga(factory, library_root)

    response = client.post(custom_title_url(manga_id), data={"custom_title": "Red Sea", "action": "drop"}, headers=HTMX)

    assert response.status_code == 422
    assert manga_row(factory, manga_id)["custom_title"] is None


@pytest.mark.parametrize("method", ["get", "post"])
def test_custom_title_of_an_unknown_manga_is_404(client, factory, method):
    kwargs = {"data": {"custom_title": "Red Sea"}} if method == "post" else {}

    response = getattr(client, method)(custom_title_url(999), headers=HTMX, **kwargs)

    assert response.status_code == 404
    assert MANGA_NOT_FOUND_MESSAGE in text(response)


# --- Format_Override form ---------------------------------------------------


def test_format_form_offers_the_default_and_the_five_formats(client, factory, library_root):
    manga_id = add_manga(factory, library_root)

    response = client.get(format_url(manga_id), headers=HTMX)

    assert response.status_code == 200
    markup = text(response)
    options = re.findall(r'<option value="([^"]*)"', markup)
    assert sorted(options) == sorted(["", "epub", "cbz", "pdf", "mobi", "azw3"])
    assert "Default format (EPUB)" in markup
    assert selected_option(markup) == ""


def test_format_form_names_the_configured_default_format(client, factory, library_root):
    manga_id = add_manga(factory, library_root)
    with factory.begin() as session:
        session.get(AppSettings, 1).default_format = "cbz"

    response = client.get(format_url(manga_id))

    markup = text(response)
    assert is_full_page(markup)
    assert "Default format (CBZ)" in markup


@pytest.mark.parametrize("value, stored, label", [("pdf", "pdf", "PDF"), (" AZW3 ", "azw3", "AZW3")])
def test_saving_a_format_override_stores_it(client, factory, library_root, value, stored, label):
    manga_id = add_manga(factory, library_root)

    response = client.post(format_url(manga_id), data={"format_override": value}, headers=HTMX)

    assert response.status_code == 200
    assert manga_row(factory, manga_id)["format_override"] == stored
    markup = text(response)
    assert f"Format override saved. Blue Sky is saved as {label}." in markup
    assert selected_option(markup) == stored
    assert notice_level(markup) == "success"
    assert response.headers["HX-Trigger"] == MANGA_CHANGED_EVENT


def test_an_empty_format_override_clears_it(client, factory, library_root):
    manga_id = add_manga(factory, library_root)
    client.post(format_url(manga_id), data={"format_override": "mobi"}, headers=HTMX)

    response = client.post(format_url(manga_id), data={"format_override": ""}, headers=HTMX)

    assert response.status_code == 200
    assert manga_row(factory, manga_id)["format_override"] is None
    markup = text(response)
    assert "Format override cleared. Blue Sky uses the default format (EPUB)." in markup
    assert selected_option(markup) == ""


def test_full_page_format_save_redirects_to_the_detail_page(client, factory, library_root):
    manga_id = add_manga(factory, library_root)

    response = client.post(format_url(manga_id), data={"format_override": "cbz"}, follow_redirects=False)

    assert response.status_code == 303
    assert response.headers["location"] == detail_url(manga_id)
    assert manga_row(factory, manga_id)["format_override"] == "cbz"


def test_an_unknown_format_is_rejected_for_htmx(client, factory, library_root):
    manga_id = add_manga(factory, library_root)
    client.post(format_url(manga_id), data={"format_override": "pdf"}, headers=HTMX)

    response = client.post(format_url(manga_id), data={"format_override": "docx"}, headers=HTMX)

    assert response.status_code == 422
    markup = text(response)
    assert "Unknown format: docx" in markup
    assert notice_level(markup) == "error"
    assert manga_row(factory, manga_id)["format_override"] == "pdf"


def test_an_unknown_format_redisplays_the_full_page_form_with_the_error(client, factory, library_root):
    manga_id = add_manga(factory, library_root)

    response = client.post(format_url(manga_id), data={"format_override": "docx"})

    assert response.status_code == 200
    markup = text(response)
    assert is_full_page(markup)
    assert "Unknown format: docx" in markup
    assert 'aria-invalid="true"' in markup
    assert manga_row(factory, manga_id)["format_override"] is None


@pytest.mark.parametrize("method", ["get", "post"])
def test_format_override_of_an_unknown_manga_is_404(client, factory, method):
    kwargs = {"data": {"format_override": "pdf"}} if method == "post" else {}

    response = getattr(client, method)(format_url(999), headers=HTMX, **kwargs)

    assert response.status_code == 404
    assert MANGA_NOT_FOUND_MESSAGE in text(response)
