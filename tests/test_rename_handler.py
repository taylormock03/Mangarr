"""The worker side of renaming: postponed renames and renames after a Title_Preference change."""
from datetime import timedelta
from types import SimpleNamespace

import pytest
from sqlalchemy import select, update

from models.models import AppSettings, DownloadJob, Manga, Volume, WorkerRequest
from services.library_manage import RENAME_POSTPONED, RENAME_RENAMED, RUNNING_JOB_STATES, set_custom_title
from services.worker import registry
from services.worker.handlers import rename
from services.worker.poller import Poller
from services.worker.settings_reload import SettingsReloader
from services.worker_requests import KIND_RENAME, STATE_COMPLETED, STATE_PENDING, STATE_RUNNING

BLUE_ID = "abcdef12-3456-7890-abcd-ef1234567890"
RED_ID = "99999999-0000-0000-0000-000000000000"
GREEN_ID = "12345678-aaaa-bbbb-cccc-dddddddddddd"


class _JobHandler:
    """Stands in for the Download_Job handler and records what the library looked like when each job started."""

    def __init__(self, factory, root):
        self._factory = factory
        self._root = root
        self.started = []

    def is_running(self):
        with self._factory() as session:
            query = select(DownloadJob.id).where(DownloadJob.state.in_(RUNNING_JOB_STATES))
            return session.scalars(query.limit(1)).first() is not None

    def start_next(self, ctx, now):
        with self._factory.begin() as session:
            job = session.scalars(
                select(DownloadJob).where(DownloadJob.state == "queued").order_by(DownloadJob.id).limit(1)
            ).first()
            if job is None:
                return
            job.state = "downloading"
            folder = session.get(Manga, job.manga_id).folder_name
            self.started.append((job.id, folder, _tree(self._root)))

    def check_cancel(self, ctx, now):
        pass

    def current_activity(self):
        return None


@pytest.fixture
def worker_registry(monkeypatch):
    # Registrations are process-global, so each test gets only the rename handler's.
    monkeypatch.setattr(registry, "_request_handlers", {})
    monkeypatch.setattr(registry, "_job_handler", None)
    for name in ("_before_next_job", "_poll_hooks", "_startup_recovery", "_shutdown_hooks", "_settings_listeners"):
        monkeypatch.setattr(registry, name, [])
    registry.register_request_handler(KIND_RENAME, rename.handle_rename)
    registry.register_before_next_job(rename.perform_pending_renames)
    registry.register_settings_listener(rename.rename_all_on_title_preference_change)
    return registry


@pytest.fixture
def library_root(tmp_dir, db_session_factory):
    root = tmp_dir / "library"
    root.mkdir()
    with db_session_factory.begin() as session:
        session.add(AppSettings(id=1, library_root=str(root), title_preference="english", revision=1))
    return root.resolve()


@pytest.fixture
def factory(db_session_factory, library_root):
    return db_session_factory


@pytest.fixture
def job_handler(worker_registry, factory, library_root):
    handler = _JobHandler(factory, library_root)
    registry.set_job_handler(handler)
    return handler


@pytest.fixture
def poller(job_handler, factory, fake_clock):
    return Poller(SimpleNamespace(clock=fake_clock, scheduler=None), session_factory=factory)


def _add_manga(factory, root, titles, mangadex_id, labels=("1", "2")):
    """Store a manga whose folder and volume files exist on disk under its English title."""
    folder = titles["en"]
    (root / folder).mkdir()
    volumes = []
    for label in labels:
        relative = f"{folder}/{folder} Vol. {label}.epub"
        (root / relative).write_bytes(f"volume {label}".encode())
        volumes.append(
            Volume(
                volume_label=label,
                sort_key=float(label),
                file_path=relative,
                file_format="epub",
                file_state="downloaded",
            )
        )
    with factory.begin() as session:
        manga = Manga(
            mangadex_id=mangadex_id,
            title=folder,
            titles=titles,
            original_language="ja",
            folder_name=folder,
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


def _change_settings(factory, **values):
    with factory.begin() as session:
        session.execute(
            update(AppSettings).where(AppSettings.id == 1).values(revision=AppSettings.revision + 1, **values)
        )


def _folder_name(factory, manga_id):
    with factory() as session:
        return session.get(Manga, manga_id).folder_name


def _files(factory, manga_id):
    with factory() as session:
        return sorted(v.file_path for v in session.get(Manga, manga_id).volumes)


def _rename_requests(factory, manga_id):
    with factory() as session:
        rows = session.scalars(
            select(WorkerRequest)
            .where(WorkerRequest.kind == KIND_RENAME, WorkerRequest.scope == str(manga_id))
            .order_by(WorkerRequest.id)
        )
        return [(r.state, r.result_message) for r in rows]


def _tree(root):
    return sorted(p.relative_to(root).as_posix() for p in root.rglob("*"))


# --- Postponed rename --------------------------------------------------------


@pytest.mark.parametrize("claimed_during_job", [True, False], ids=["claimed-during-job", "still-pending"])
async def test_postponed_rename_runs_before_the_next_job_starts(
    factory, library_root, poller, job_handler, fake_clock, claimed_during_job
):
    manga_id = _add_manga(factory, library_root, {"en": "Blue Sky"}, BLUE_ID)
    running = _add_job(factory, manga_id, "downloading")
    queued = _add_job(factory, manga_id, "queued")
    outcome = set_custom_title(manga_id, "Clear Sky", session_factory=factory)
    assert outcome.status == RENAME_POSTPONED
    before = _tree(library_root)

    if claimed_during_job:
        await poller.step(fake_clock.now())
        # The request waits for the job instead of renaming the folder the job writes to.
        assert _rename_requests(factory, manga_id) == [(STATE_RUNNING, None)]
        assert _tree(library_root) == before
        assert job_handler.started == []
    else:
        assert _rename_requests(factory, manga_id) == [(STATE_PENDING, None)]

    _set_job_state(factory, running, "completed")
    fake_clock.advance(timedelta(seconds=3))
    await poller.step(fake_clock.now())

    renamed = ["Clear Sky", "Clear Sky/Clear Sky Vol. 1.epub", "Clear Sky/Clear Sky Vol. 2.epub"]
    assert job_handler.started == [(queued, "Clear Sky", renamed)]
    assert _files(factory, manga_id) == renamed[1:]
    assert _rename_requests(factory, manga_id) == [(STATE_COMPLETED, rename.RENAMED_MESSAGE.format(folder="Clear Sky"))]


async def test_repeated_postponed_renames_apply_the_latest_title_before_the_next_job(
    factory, library_root, poller, job_handler, fake_clock
):
    blue = _add_manga(factory, library_root, {"en": "Blue Sky"}, BLUE_ID)
    red = _add_manga(factory, library_root, {"en": "Red Sea"}, RED_ID)
    running = _add_job(factory, blue, "downloading")
    queued = _add_job(factory, red, "queued")
    # A job of one manga postpones only that manga's rename.
    assert set_custom_title(blue, "Clear Sky", session_factory=factory).status == RENAME_POSTPONED
    assert set_custom_title(red, "Dark Sea", session_factory=factory).status == RENAME_RENAMED
    assert set_custom_title(blue, "Grey Sky", session_factory=factory).status == RENAME_POSTPONED

    _set_job_state(factory, running, "completed")
    await poller.step(fake_clock.now())

    [(job_id, folder, tree)] = job_handler.started
    assert (job_id, folder) == (queued, "Dark Sea")
    assert "Grey Sky/Grey Sky Vol. 1.epub" in tree
    assert "Blue Sky" not in tree
    assert _rename_requests(factory, blue) == [(STATE_COMPLETED, rename.RENAMED_MESSAGE.format(folder="Grey Sky"))]


# --- Title_Preference change -------------------------------------------------


def _three_manga(factory, root):
    return [
        _add_manga(factory, root, {"en": "Blue Sky", "ja-ro": "Aoi Sora"}, BLUE_ID),
        _add_manga(factory, root, {"en": "Red Sea", "ja-ro": "Akai Umi"}, RED_ID),
        _add_manga(factory, root, {"en": "Green Hill", "ja-ro": "Midori no Oka"}, GREEN_ID),
    ]


def test_title_preference_change_renames_every_manga(factory, library_root, worker_registry):
    manga_ids = _three_manga(factory, library_root)
    reloader = SettingsReloader(factory)
    reloader.load()

    _change_settings(factory, title_preference="romanized")
    assert reloader.reload_if_revision_changed(SimpleNamespace(scheduler=None)) is True

    expected = ["Aoi Sora", "Akai Umi", "Midori no Oka"]
    assert [_folder_name(factory, manga_id) for manga_id in manga_ids] == expected
    for manga_id, name in zip(manga_ids, expected):
        assert _files(factory, manga_id) == [f"{name}/{name} Vol. 1.epub", f"{name}/{name} Vol. 2.epub"]
    assert sorted(p.name for p in library_root.iterdir()) == sorted(expected)


def test_other_settings_changes_rename_nothing(factory, library_root, worker_registry):
    manga_ids = _three_manga(factory, library_root)
    before = _tree(library_root)
    reloader = SettingsReloader(factory)
    reloader.load()

    _change_settings(factory, default_format="cbz")
    assert reloader.reload_if_revision_changed(SimpleNamespace(scheduler=None)) is True

    assert _tree(library_root) == before
    assert [_folder_name(factory, manga_id) for manga_id in manga_ids] == ["Blue Sky", "Red Sea", "Green Hill"]


async def test_title_preference_change_postpones_a_manga_with_a_running_job_until_it_ends(
    factory, library_root, poller, job_handler, fake_clock
):
    blue, red, green = _three_manga(factory, library_root)
    running = _add_job(factory, red, "converting")
    queued = _add_job(factory, green, "queued")
    reloader = SettingsReloader(factory)
    reloader.load()

    _change_settings(factory, title_preference="romanized")
    reloader.reload_if_revision_changed(SimpleNamespace(scheduler=None))

    assert [_folder_name(factory, m) for m in (blue, red, green)] == ["Aoi Sora", "Red Sea", "Midori no Oka"]
    assert _rename_requests(factory, red) == [(STATE_PENDING, None)]
    assert _rename_requests(factory, blue) == []

    _set_job_state(factory, running, "completed")
    await poller.step(fake_clock.now())

    assert job_handler.started[0][0] == queued
    assert "Akai Umi/Akai Umi Vol. 1.epub" in job_handler.started[0][2]
    assert _folder_name(factory, red) == "Akai Umi"
    assert _rename_requests(factory, red) == [(STATE_COMPLETED, rename.RENAMED_MESSAGE.format(folder="Akai Umi"))]
