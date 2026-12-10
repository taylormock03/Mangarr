"""A failure at any point of file registration leaves the database as it was, apart from the failed job."""
import shutil
from pathlib import Path

import pytest
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st
from sqlalchemy import delete, event, select

from models.models import AppSettings, Base, DownloadJob, Manga, Volume
from services.file_registration import register_files
from services.library_common import volume_sort_key

FOLDER = "Blue Sky"
LABELS = ["1", "2", "3", "10.5", "Unknown", "Special"]
# "None" is the Downloader's name for the no-volume file and "99" matches no volume.
FILE_LABELS = LABELS + ["None", "99"]
FILE_EXTENSIONS = [".epub", ".cbz", ".pdf", ".mobi", ".azw3", ".txt"]
FORMATS = ["epub", "cbz", "pdf", "mobi", "azw3"]
VOLUME_STATES = ["missing", "queued", "downloaded", "file-not-found"]
JOB_ID = 1
# Rewritten when the job is marked failed, which is expected rather than a leak.
JOB_FAILURE_COLUMNS = ("state", "error_message", "updated_at")

volume_specs = st.lists(
    st.tuples(st.sampled_from(LABELS), st.sampled_from(VOLUME_STATES)),
    min_size=1,
    max_size=5,
    unique_by=lambda spec: spec[0],
)
file_specs = st.lists(
    st.tuples(st.sampled_from(FILE_LABELS), st.sampled_from(FILE_EXTENSIONS)),
    max_size=6,
    unique=True,
)


class InjectedFailure(Exception):
    pass


class _Injector:
    """Counts the points where registration can fail and raises at the chosen one."""

    def __init__(self):
        self.reset(None)

    def reset(self, fire_at):
        self.fire_at = fire_at
        self.points = []
        self.armed = True

    def point(self, name):
        if not self.armed:
            return
        self.points.append(name)
        if len(self.points) - 1 == self.fire_at:
            # Disarmed so that marking the job failed, which follows, is not itself broken.
            self.armed = False
            raise InjectedFailure(f"injected at {name} #{self.fire_at}")


def _seed(factory, library_root, volumes, files, default_format, with_job):
    with factory.begin() as session:
        for table in reversed(Base.metadata.sorted_tables):
            session.execute(delete(table))
        session.add(AppSettings(id=1, library_root=str(library_root), default_format=default_format))
        manga = Manga(mangadex_id="a" * 36, title=FOLDER, folder_name=FOLDER)
        # Another manga's records must not be touched either.
        other = Manga(mangadex_id="b" * 36, title="Other", folder_name="Other")
        session.add_all([manga, other])
        session.flush()
        for label, state in volumes:
            linked = state in ("downloaded", "file-not-found")
            session.add(
                Volume(
                    manga_id=manga.id,
                    volume_label=label,
                    sort_key=volume_sort_key(label),
                    file_state=state,
                    file_path=f"{FOLDER}/Old Vol. {label}.cbz" if linked else None,
                    file_format="cbz" if linked else None,
                )
            )
        session.add(
            Volume(
                manga_id=other.id,
                volume_label="1",
                sort_key=1.0,
                file_state="downloaded",
                file_path="Other/Other Vol. 1.epub",
                file_format="epub",
            )
        )
        if with_job:
            session.add(DownloadJob(id=JOB_ID, manga_id=manga.id, scope="all", state="downloading"))
        manga_id = manga.id

    folder = library_root / FOLDER
    shutil.rmtree(library_root, ignore_errors=True)
    folder.mkdir(parents=True)
    for label, extension in files:
        (folder / f"{FOLDER} Vol. {label}{extension}").write_bytes(b"ebook")

    with factory() as session:
        manga = session.get(Manga, manga_id)
        session.expunge(manga)
    job = None
    if with_job:
        with factory() as session:
            job = session.get(DownloadJob, JOB_ID)
            session.expunge(job)
    return manga, job


def _snapshot(factory, mask_job):
    rows = {}
    with factory() as session:
        for table in Base.metadata.sorted_tables:
            found = []
            for row in session.execute(select(table)).mappings():
                values = dict(row)
                if mask_job and table.name == DownloadJob.__tablename__ and values["id"] == JOB_ID:
                    for column in JOB_FAILURE_COLUMNS:
                        values[column] = None
                found.append(tuple(sorted(values.items(), key=lambda item: item[0])))
            rows[table.name] = sorted(found, key=repr)
    return rows


@pytest.fixture
def injector(db_engine, monkeypatch):
    injector = _Injector()

    def before_cursor_execute(*_args):
        injector.point("statement")

    def on_commit(_conn):
        injector.point("commit")

    def on_link(*_args):
        injector.point("link")

    real_iterdir = Path.iterdir

    def iterdir(self):
        injector.point("scan")
        return real_iterdir(self)

    event.listen(db_engine, "before_cursor_execute", before_cursor_execute)
    event.listen(db_engine, "commit", on_commit)
    # Fires as each volume is linked in the session, before anything is flushed.
    event.listen(Volume.file_path, "set", on_link)
    monkeypatch.setattr(Path, "iterdir", iterdir)
    # Disarmed outside register_files so seeding and snapshots never fail.
    injector.armed = False
    yield injector
    event.remove(Volume.file_path, "set", on_link)
    event.remove(db_engine, "commit", on_commit)
    event.remove(db_engine, "before_cursor_execute", before_cursor_execute)


# One database per test, reseeded per example: creating a file per example is slow on this mount.
@settings(suppress_health_check=[HealthCheck.function_scoped_fixture], deadline=None)
@given(
    volumes=volume_specs,
    files=file_specs,
    default_format=st.sampled_from(FORMATS),
    with_job=st.booleans(),
    data=st.data(),
)
def test_failed_registration_leaves_database_unchanged(
    db_session_factory, tmp_dir, injector, volumes, files, default_format, with_job, data
):
    library_root = tmp_dir / "library"

    # A clean run lists every point at which this registration could fail.
    manga, job = _seed(db_session_factory, library_root, volumes, files, default_format, with_job)
    injector.reset(None)
    register_files(manga, job, session_factory=db_session_factory)
    injector.armed = False
    points = list(injector.points)
    assert points, "registration passed no failure point"

    manga, job = _seed(db_session_factory, library_root, volumes, files, default_format, with_job)
    before = _snapshot(db_session_factory, mask_job=with_job)
    fire_at = data.draw(st.integers(min_value=0, max_value=len(points) - 1), label="fire_at")
    injector.reset(fire_at)
    with pytest.raises(InjectedFailure):
        register_files(manga, job, session_factory=db_session_factory)
    assert not injector.armed, "the injected failure did not fire"

    assert _snapshot(db_session_factory, mask_job=with_job) == before
    if with_job:
        with db_session_factory() as session:
            stored = session.get(DownloadJob, JOB_ID)
            assert stored.state == "failed"
            assert stored.error_message.startswith("File registration failed")
        assert job.state == "failed"
