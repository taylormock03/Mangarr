"""Deleting manga and volume files, and renaming manga folders, against a temporary Library_Root."""
import logging
import os

import pytest
from sqlalchemy import select

from config.paths import UnsafePathError
from models.models import AppSettings, DownloadJob, Manga, Volume, WorkerRequest
from services import library_manage
from services.errors import ConflictError
from services.library_manage import (
    JOB_RUNNING_MESSAGE,
    RENAME_POSTPONED,
    RENAME_RENAMED,
    JobRunningError,
    RenameError,
    apply_rename,
    delete_manga,
    delete_volume_file,
    set_custom_title,
)
from services.worker_requests import KIND_RENAME, STATE_PENDING

MANGADEX_ID = "abcdef12-3456-7890-abcd-ef1234567890"
OTHER_MANGADEX_ID = "99999999-0000-0000-0000-000000000000"
LOGGER = "services.library_manage"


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


def _add_manga(factory, root, title, mangadex_id=MANGADEX_ID, labels=("1", "2"), ext=".epub", cover=True):
    """Store a manga whose folder and volume files exist on disk, as an earlier download left them."""
    folder = root / title
    folder.mkdir()
    volumes = []
    for label in labels:
        file_label = "None" if label == "Unknown" else label
        relative = f"{title}/{title} Vol. {file_label}{ext}"
        (root / relative).write_bytes(f"volume {label}".encode())
        volumes.append(
            Volume(
                volume_label=label,
                sort_key=float("inf") if label == "Unknown" else float(label),
                file_path=relative,
                file_format=ext.lstrip("."),
                file_state="downloaded",
            )
        )
    cover_path = None
    if cover:
        (folder / "cover.jpg").write_bytes(b"cover")
        cover_path = f"{title}/cover.jpg"
    with factory.begin() as session:
        manga = Manga(
            mangadex_id=mangadex_id,
            title=title,
            titles={"en": title},
            original_language="ja",
            folder_name=title,
            cover_path=cover_path,
            volumes=volumes,
        )
        session.add(manga)
        session.flush()
        return manga.id


def _add_job(factory, manga_id, state):
    with factory.begin() as session:
        job = DownloadJob(manga_id=manga_id, scope="missing", state=state)
        session.add(job)
        session.flush()
        return job.id


def _set_job_state(factory, job_id, state):
    with factory.begin() as session:
        session.get(DownloadJob, job_id).state = state


def _set_custom_title(factory, manga_id, custom_title):
    with factory.begin() as session:
        session.get(Manga, manga_id).custom_title = custom_title


def _manga(factory, manga_id):
    with factory() as session:
        manga = session.get(Manga, manga_id)
        if manga is None:
            return None
        return {
            "title": manga.title,
            "folder_name": manga.folder_name,
            "cover_path": manga.cover_path,
            "files": {v.volume_label: v.file_path for v in manga.volumes},
        }


def _volume_id(factory, manga_id, label):
    with factory() as session:
        return session.scalar(
            select(Volume.id).where(Volume.manga_id == manga_id, Volume.volume_label == label)
        )


def _tree(root):
    return sorted(p.relative_to(root).as_posix() for p in root.rglob("*"))


def _rename_requests(factory, manga_id):
    with factory() as session:
        return session.scalars(
            select(WorkerRequest).where(
                WorkerRequest.kind == KIND_RENAME, WorkerRequest.scope == str(manga_id)
            )
        ).all()


# --- Deletion ---------------------------------------------------------------


def test_delete_volume_file_removes_the_file_and_marks_the_volume_missing(factory, library_root):
    manga_id = _add_manga(factory, library_root, "Blue Sky")
    volume_id = _volume_id(factory, manga_id, "1")

    delete_volume_file(volume_id, session_factory=factory)

    assert not (library_root / "Blue Sky" / "Blue Sky Vol. 1.epub").exists()
    assert (library_root / "Blue Sky" / "Blue Sky Vol. 2.epub").exists()
    with factory() as session:
        volume = session.get(Volume, volume_id)
        assert (volume.file_path, volume.file_format, volume.file_state) == (None, None, "missing")


def _share_one_file(factory, root, manga_id, labels, name):
    """Replace the files of ``labels`` with one file holding them all, as an import of such a file does."""
    with factory.begin() as session:
        manga = session.get(Manga, manga_id)
        relative = f"{manga.folder_name}/{name}"
        (root / relative).write_bytes(b"several volumes")
        for volume in manga.volumes:
            if volume.volume_label in labels:
                (root / volume.file_path).unlink(missing_ok=True)
                volume.file_path = relative
    return relative


def test_delete_volume_file_of_a_shared_file_clears_every_volume_linked_to_it(factory, library_root):
    manga_id = _add_manga(factory, library_root, "Blue Sky", labels=("1", "2", "3"))
    shared = _share_one_file(factory, library_root, manga_id, ("1", "2"), "Blue Sky Vol. 1-2.epub")

    delete_volume_file(_volume_id(factory, manga_id, "2"), session_factory=factory)

    assert not (library_root / shared).exists()
    with factory() as session:
        states = {
            v.volume_label: (v.file_path, v.file_format, v.file_state)
            for v in session.scalars(select(Volume).where(Volume.manga_id == manga_id))
        }
    assert states["1"] == (None, None, "missing")
    assert states["2"] == (None, None, "missing")
    assert states["3"] == ("Blue Sky/Blue Sky Vol. 3.epub", "epub", "downloaded")
    assert (library_root / "Blue Sky" / "Blue Sky Vol. 3.epub").exists()


def test_delete_manga_with_files_removes_the_folder_and_cancels_queued_jobs(factory, library_root):
    manga_id = _add_manga(factory, library_root, "Blue Sky")
    other_id = _add_manga(factory, library_root, "Red Sea", mangadex_id=OTHER_MANGADEX_ID)
    queued = _add_job(factory, manga_id, "queued")
    other_queued = _add_job(factory, other_id, "queued")

    cancelled = delete_manga(manga_id, True, session_factory=factory)

    assert cancelled == 1
    assert not (library_root / "Blue Sky").exists()
    assert (library_root / "Red Sea" / "Red Sea Vol. 1.epub").exists()
    with factory() as session:
        assert session.get(Manga, manga_id) is None
        assert session.get(DownloadJob, queued) is None
        assert session.scalars(select(Volume).where(Volume.manga_id == manga_id)).all() == []
        assert session.get(DownloadJob, other_queued).state == "queued"


def test_delete_manga_without_files_keeps_the_folder(factory, library_root):
    manga_id = _add_manga(factory, library_root, "Blue Sky")
    before = _tree(library_root)

    delete_manga(manga_id, False, session_factory=factory)

    assert _manga(factory, manga_id) is None
    assert _tree(library_root) == before


def test_delete_manga_sharing_a_folder_deletes_only_its_own_files(factory, library_root):
    manga_id = _add_manga(factory, library_root, "Blue Sky", cover=False)
    (library_root / "Blue Sky" / "Blue Sky Vol. 9.epub").write_bytes(b"other manga")
    with factory.begin() as session:
        session.add(
            Manga(
                mangadex_id=OTHER_MANGADEX_ID,
                title="Blue Sky",
                titles={"en": "Blue Sky"},
                folder_name="Blue Sky",
                volumes=[
                    Volume(volume_label="9", sort_key=9.0, file_path="Blue Sky/Blue Sky Vol. 9.epub")
                ],
            )
        )

    delete_manga(manga_id, True, session_factory=factory)

    assert _tree(library_root) == ["Blue Sky", "Blue Sky/Blue Sky Vol. 9.epub"]


@pytest.mark.parametrize("state", ["downloading", "converting"])
def test_delete_manga_is_rejected_while_a_job_runs(factory, library_root, state):
    manga_id = _add_manga(factory, library_root, "Blue Sky")
    _add_job(factory, manga_id, state)
    queued = _add_job(factory, manga_id, "queued")
    before = _tree(library_root)

    with pytest.raises(JobRunningError) as raised:
        delete_manga(manga_id, True, session_factory=factory)

    assert isinstance(raised.value, ConflictError)
    assert str(raised.value) == JOB_RUNNING_MESSAGE
    assert _manga(factory, manga_id) is not None
    assert _tree(library_root) == before
    with factory() as session:
        assert session.get(DownloadJob, queued).state == "queued"


@pytest.mark.parametrize("state", ["downloading", "converting"])
def test_delete_volume_file_is_rejected_while_a_job_runs(factory, library_root, state):
    manga_id = _add_manga(factory, library_root, "Blue Sky")
    _add_job(factory, manga_id, state)
    volume_id = _volume_id(factory, manga_id, "1")

    with pytest.raises(JobRunningError):
        delete_volume_file(volume_id, session_factory=factory)

    assert (library_root / "Blue Sky" / "Blue Sky Vol. 1.epub").exists()
    with factory() as session:
        assert session.get(Volume, volume_id).file_state == "downloaded"


@pytest.mark.parametrize("state", ["completed", "failed", "cancelled"])
def test_finished_jobs_do_not_block_deletion(factory, library_root, state):
    manga_id = _add_manga(factory, library_root, "Blue Sky")
    _add_job(factory, manga_id, state)

    delete_manga(manga_id, True, session_factory=factory)

    assert _manga(factory, manga_id) is None


@pytest.mark.parametrize("escape", ["relative", "absolute"])
def test_delete_volume_file_refuses_a_path_outside_the_library_root(
    factory, library_root, tmp_dir, caplog, escape
):
    outside = tmp_dir / "outside.epub"
    outside.write_bytes(b"not ours")
    manga_id = _add_manga(factory, library_root, "Blue Sky")
    volume_id = _volume_id(factory, manga_id, "1")
    stored = "../outside.epub" if escape == "relative" else str(outside)
    with factory.begin() as session:
        session.get(Volume, volume_id).file_path = stored

    with caplog.at_level(logging.WARNING, logger=LOGGER), pytest.raises(UnsafePathError):
        delete_volume_file(volume_id, session_factory=factory)

    assert outside.read_bytes() == b"not ours"
    assert any("outside.epub" in r.getMessage() for r in caplog.records if r.name == LOGGER)
    with factory() as session:
        volume = session.get(Volume, volume_id)
        assert (volume.file_path, volume.file_state) == (stored, "downloaded")


def test_delete_manga_refuses_a_folder_outside_the_library_root(factory, library_root, tmp_dir, caplog):
    elsewhere = tmp_dir / "elsewhere"
    elsewhere.mkdir()
    (elsewhere / "keep.txt").write_text("not ours")
    manga_id = _add_manga(factory, library_root, "Blue Sky")
    with factory.begin() as session:
        session.get(Manga, manga_id).folder_name = "../elsewhere"
    queued = _add_job(factory, manga_id, "queued")

    with caplog.at_level(logging.WARNING, logger=LOGGER), pytest.raises(UnsafePathError):
        delete_manga(manga_id, True, session_factory=factory)

    assert (elsewhere / "keep.txt").read_text() == "not ours"
    assert any("elsewhere" in r.getMessage() for r in caplog.records if r.name == LOGGER)
    assert _manga(factory, manga_id) is not None
    with factory() as session:
        assert session.get(DownloadJob, queued).state == "queued"


def test_delete_manga_refuses_a_folder_link_that_leaves_the_library_root(factory, library_root, tmp_dir, caplog):
    elsewhere = tmp_dir / "elsewhere"
    elsewhere.mkdir()
    (elsewhere / "keep.txt").write_text("not ours")
    try:
        (library_root / "Linked").symlink_to(elsewhere, target_is_directory=True)
    except OSError as exc:
        pytest.skip(f"symlinks are not available here: {exc}")
    with factory.begin() as session:
        session.add(Manga(mangadex_id=MANGADEX_ID, title="Linked", titles={"en": "Linked"}, folder_name="Linked"))
        session.flush()
        manga_id = session.scalar(select(Manga.id))

    with caplog.at_level(logging.WARNING, logger=LOGGER), pytest.raises(UnsafePathError):
        delete_manga(manga_id, True, session_factory=factory)

    assert (elsewhere / "keep.txt").read_text() == "not ours"
    assert any(r.name == LOGGER and r.levelno == logging.WARNING for r in caplog.records)
    assert _manga(factory, manga_id) is not None


# --- Rename -----------------------------------------------------------------


def test_custom_title_renames_the_folder_files_and_cover(factory, library_root):
    manga_id = _add_manga(factory, library_root, "Blue Sky", labels=("1", "Unknown"))

    outcome = set_custom_title(manga_id, "Azure: Heights", session_factory=factory)

    assert (outcome.status, outcome.folder) == (RENAME_RENAMED, "Azure Heights")
    assert _tree(library_root) == [
        "Azure Heights",
        "Azure Heights/Azure Heights Vol. 1.epub",
        "Azure Heights/Azure Heights Vol. None.epub",
        "Azure Heights/cover.jpg",
    ]
    assert _manga(factory, manga_id) == {
        "title": "Azure: Heights",
        "folder_name": "Azure Heights",
        "cover_path": "Azure Heights/cover.jpg",
        "files": {
            "1": "Azure Heights/Azure Heights Vol. 1.epub",
            "Unknown": "Azure Heights/Azure Heights Vol. None.epub",
        },
    }


def test_rename_moves_a_shared_file_once_and_keeps_its_name(factory, library_root):
    manga_id = _add_manga(factory, library_root, "Blue Sky", labels=("1", "2", "3"))
    _share_one_file(factory, library_root, manga_id, ("1", "2"), "Blue Sky Vol. 1-2.epub")

    outcome = set_custom_title(manga_id, "Azure", session_factory=factory)

    assert (outcome.status, outcome.folder) == (RENAME_RENAMED, "Azure")
    assert _tree(library_root) == [
        "Azure",
        "Azure/Azure Vol. 3.epub",
        "Azure/Blue Sky Vol. 1-2.epub",
        "Azure/cover.jpg",
    ]
    assert (library_root / "Azure" / "Blue Sky Vol. 1-2.epub").read_bytes() == b"several volumes"
    assert _manga(factory, manga_id)["files"] == {
        "1": "Azure/Blue Sky Vol. 1-2.epub",
        "2": "Azure/Blue Sky Vol. 1-2.epub",
        "3": "Azure/Azure Vol. 3.epub",
    }


@pytest.mark.parametrize(
    ("chosen", "expected"),
    [
        (["2"], "Blue Sky Vol. 2.epub"),
        (["Unknown"], "Blue Sky Vol. None.epub"),
        (["1", "2", "3", "Unknown"], "Blue Sky Complete.epub"),
        (["1", "2", "3"], "Blue Sky Vol. 1-3.epub"),
        (["2", "3"], "Blue Sky Vol. 2-3.epub"),
        (["1", "3"], "Blue Sky Vol. 1, 3.epub"),
        (["3", "Unknown"], "Blue Sky Vol. 3, None.epub"),
    ],
)
def test_import_file_name_describes_the_volumes_the_file_holds(chosen, expected):
    assert library_manage.import_file_name("Blue Sky", chosen, ["1", "2", "3", "Unknown"], ".epub") == expected


def test_import_file_name_of_the_only_volume_is_a_single_volume_name():
    assert library_manage.import_file_name("Blue Sky", ["1"], ["1"], ".cbz") == "Blue Sky Vol. 1.cbz"


@pytest.mark.parametrize("stored_folder_name", [True, False], ids=["stored", "derived"])
def test_rename_onto_another_mangas_folder_name_appends_the_id_prefix(factory, library_root, stored_folder_name):
    other_id = _add_manga(factory, library_root, "Taken", mangadex_id=OTHER_MANGADEX_ID, labels=("1",))
    if not stored_folder_name:
        with factory.begin() as session:
            session.get(Manga, other_id).folder_name = None
    manga_id = _add_manga(factory, library_root, "Blue Sky", labels=("1",), cover=False)

    outcome = set_custom_title(manga_id, "Taken", session_factory=factory)

    assert outcome.folder == "Taken (abcdef12)"
    assert (library_root / "Taken (abcdef12)" / "Taken (abcdef12) Vol. 1.epub").read_bytes() == b"volume 1"
    assert (library_root / "Taken" / "Taken Vol. 1.epub").read_bytes() == b"volume 1"
    stored = _manga(factory, manga_id)
    assert stored["folder_name"] == "Taken (abcdef12)"
    assert stored["files"] == {"1": "Taken (abcdef12)/Taken (abcdef12) Vol. 1.epub"}
    assert _manga(factory, other_id)["files"] == {"1": "Taken/Taken Vol. 1.epub"}


def test_rename_onto_an_unowned_folder_appends_the_id_prefix(factory, library_root):
    (library_root / "Stray").mkdir()
    (library_root / "Stray" / "notes.txt").write_text("not a manga")
    manga_id = _add_manga(factory, library_root, "Blue Sky", labels=("1",), cover=False)

    outcome = set_custom_title(manga_id, "Stray", session_factory=factory)

    assert outcome.folder == "Stray (abcdef12)"
    assert _tree(library_root / "Stray") == ["notes.txt"]
    assert (library_root / "Stray (abcdef12)" / "Stray (abcdef12) Vol. 1.epub").exists()


@pytest.mark.parametrize("numbered_taken", [0, 2], ids=["first-number", "next-free-number"])
def test_rename_takes_a_numbered_name_when_the_suffixed_name_is_taken_too(factory, library_root, numbered_taken):
    _add_manga(factory, library_root, "Taken", mangadex_id=OTHER_MANGADEX_ID, labels=("1",))
    (library_root / "Taken (abcdef12)").mkdir()
    for number in range(2, 2 + numbered_taken):
        (library_root / f"Taken (abcdef12) ({number})").mkdir()
    manga_id = _add_manga(factory, library_root, "Blue Sky", labels=("1",), cover=False)
    _set_custom_title(factory, manga_id, "Taken")
    expected = f"Taken (abcdef12) ({2 + numbered_taken})"

    outcome = apply_rename(manga_id, session_factory=factory)

    assert outcome.folder == expected
    assert (library_root / expected / f"{expected} Vol. 1.epub").read_bytes() == b"volume 1"
    assert _tree(library_root / "Taken (abcdef12)") == []
    assert _manga(factory, manga_id)["files"] == {"1": f"{expected}/{expected} Vol. 1.epub"}


@pytest.mark.parametrize("failing_call", [1, 2, 3, 4], ids=["folder", "file-1", "file-2", "file-3"])
def test_rename_failure_restores_every_name_and_keeps_stored_paths(factory, library_root, monkeypatch, failing_call):
    manga_id = _add_manga(factory, library_root, "Blue Sky", labels=("1", "2", "Unknown"))
    _set_custom_title(factory, manga_id, "Azure")
    before_tree = _tree(library_root)
    before = _manga(factory, manga_id)
    real_rename = os.rename
    calls = []

    def flaky_rename(src, dst):
        calls.append((src, dst))
        if len(calls) == failing_call:
            raise OSError("injected rename failure")
        real_rename(src, dst)

    monkeypatch.setattr(library_manage.os, "rename", flaky_rename)

    with pytest.raises(RenameError):
        apply_rename(manga_id, session_factory=factory)

    assert len(calls) >= failing_call
    assert _tree(library_root) == before_tree
    assert _manga(factory, manga_id) == before


def test_rename_failure_on_commit_restores_every_name(factory, library_root, monkeypatch):
    manga_id = _add_manga(factory, library_root, "Blue Sky")
    _set_custom_title(factory, manga_id, "Azure")
    before_tree = _tree(library_root)
    before = _manga(factory, manga_id)

    def failing_commit(self):
        raise OSError("injected commit failure")

    monkeypatch.setattr(library_manage.Session, "commit", failing_commit)

    with pytest.raises(OSError, match="injected commit failure"):
        apply_rename(manga_id, session_factory=factory)

    monkeypatch.undo()
    assert _tree(library_root) == before_tree
    assert _manga(factory, manga_id) == before


@pytest.mark.parametrize("state", ["downloading", "converting"])
def test_rename_is_postponed_while_a_job_runs(factory, library_root, state):
    manga_id = _add_manga(factory, library_root, "Blue Sky")
    job_id = _add_job(factory, manga_id, state)
    before_tree = _tree(library_root)
    before = _manga(factory, manga_id)

    outcome = set_custom_title(manga_id, "Azure", user_id=None, session_factory=factory)

    assert outcome.status == RENAME_POSTPONED
    assert outcome.folder is None
    requests = _rename_requests(factory, manga_id)
    assert [(r.id, r.state) for r in requests] == [(outcome.request_id, STATE_PENDING)]
    assert _tree(library_root) == before_tree
    assert _manga(factory, manga_id) == before

    again = apply_rename(manga_id, session_factory=factory)

    assert again.request_id == outcome.request_id
    assert len(_rename_requests(factory, manga_id)) == 1

    _set_job_state(factory, job_id, "completed")
    done = apply_rename(manga_id, session_factory=factory)

    assert (done.status, done.folder) == (RENAME_RENAMED, "Azure")
    assert (library_root / "Azure" / "Azure Vol. 1.epub").exists()


def test_rename_refuses_a_linked_file_outside_the_library_root(factory, library_root, tmp_dir, caplog):
    outside = tmp_dir / "outside.epub"
    outside.write_bytes(b"not ours")
    manga_id = _add_manga(factory, library_root, "Blue Sky", labels=("1",))
    volume_id = _volume_id(factory, manga_id, "1")
    with factory.begin() as session:
        session.get(Volume, volume_id).file_path = "../outside.epub"
    _set_custom_title(factory, manga_id, "Azure")
    before_tree = _tree(library_root)
    before = _manga(factory, manga_id)

    with caplog.at_level(logging.WARNING, logger=LOGGER), pytest.raises(UnsafePathError):
        apply_rename(manga_id, session_factory=factory)

    assert outside.read_bytes() == b"not ours"
    assert any("outside.epub" in r.getMessage() for r in caplog.records if r.name == LOGGER)
    assert _tree(library_root) == before_tree
    assert _manga(factory, manga_id) == before
