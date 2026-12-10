"""Concurrent claim_next_job calls over separate connections never hand one Download_Job to two claimers."""
import threading
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta

import pytest
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st
from sqlalchemy import delete, select

from models.models import DownloadJob, Manga
from services import download_manager
from services.database_utils import create_db_engine, create_session_factory, session_scope

MAX_CLAIMERS = 6
CLAIM_TIME = datetime(2030, 1, 1, 12, 0, 0)
BASE_TIME = datetime(2030, 1, 1, 0, 0, 0)

job_states = st.lists(
    st.sampled_from(
        [
            download_manager.STATE_QUEUED,
            download_manager.STATE_DOWNLOADING,
            download_manager.STATE_CONVERTING,
            download_manager.STATE_COMPLETED,
            download_manager.STATE_FAILED,
            download_manager.STATE_CANCELLED,
        ]
    ),
    max_size=10,
)


@pytest.fixture
def claimer_factories(db_session_factory, db_path):
    # One engine per claimer, so each claims over its own SQLite connection as separate processes would.
    engines = [create_db_engine(db_path) for _ in range(MAX_CLAIMERS)]
    yield [create_session_factory(engine) for engine in engines]
    for engine in engines:
        engine.dispose()


def _seed(session_factory, states):
    with session_scope(session_factory) as session:
        session.execute(delete(DownloadJob))
        session.execute(delete(Manga))
        manga = Manga(mangadex_id="00000000-0000-4000-8000-000000000001", title="Claim Race")
        session.add(manga)
        session.flush()
        rows = [
            DownloadJob(
                manga_id=manga.id,
                scope=download_manager.SCOPE_ONE,
                volume_labels=[str(index)],
                state=state,
                cancel_requested=False,
                # Shared timestamps make claimers race for the same oldest row.
                created_at=BASE_TIME + timedelta(seconds=index // 3),
                updated_at=BASE_TIME,
            )
            for index, state in enumerate(states)
        ]
        session.add_all(rows)
        session.flush()
        return {row.id: row.state for row in rows}


def _drain(session_factory, barrier):
    manager = download_manager.DownloadManager(session_factory)
    barrier.wait(timeout=30)
    claimed = []
    while (job := manager.claim_next_job(CLAIM_TIME)) is not None:
        claimed.append(job)
    return claimed


@settings(deadline=None, suppress_health_check=[HealthCheck.function_scoped_fixture])
@given(states=job_states, claimer_count=st.integers(min_value=2, max_value=MAX_CLAIMERS))
def test_concurrent_claimers_each_claim_a_distinct_queued_job(
    db_session_factory, claimer_factories, states, claimer_count
):
    seeded = _seed(db_session_factory, states)
    queued_ids = {row_id for row_id, state in seeded.items() if state == download_manager.STATE_QUEUED}
    factories = claimer_factories[:claimer_count]
    barrier = threading.Barrier(claimer_count)
    with ThreadPoolExecutor(max_workers=claimer_count) as pool:
        futures = [pool.submit(_drain, factory, barrier) for factory in factories]
        results = [future.result(timeout=60) for future in futures]

    claimed = [job for per_claimer in results for job in per_claimer]
    claim_counts = Counter(job.id for job in claimed)
    assert not [row_id for row_id, count in claim_counts.items() if count > 1], "a job was claimed twice"
    assert set(claim_counts) == queued_ids
    assert all(
        job.state == download_manager.STATE_DOWNLOADING and job.updated_at == CLAIM_TIME for job in claimed
    )
    with session_scope(db_session_factory) as session:
        stored = {row.id: (row.state, row.updated_at) for row in session.scalars(select(DownloadJob))}
    for row_id, state in seeded.items():
        if row_id in queued_ids:
            assert stored[row_id] == (download_manager.STATE_DOWNLOADING, CLAIM_TIME)
        else:
            # Rows that were not queued must be skipped, not claimed or touched.
            assert stored[row_id] == (state, BASE_TIME)
