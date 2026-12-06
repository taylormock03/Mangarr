"""Concurrent claim_next calls over separate connections never hand one Worker_Request to two claimers."""
import threading
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta

import pytest
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st
from sqlalchemy import delete, select

from models.models import WorkerRequest
from services import worker_requests
from services.database_utils import create_db_engine, create_session_factory, session_scope

MAX_CLAIMERS = 6
CLAIM_TIME = datetime(2030, 1, 1, 12, 0, 0)
BASE_TIME = datetime(2030, 1, 1, 0, 0, 0)

request_states = st.lists(
    st.sampled_from(
        [
            worker_requests.STATE_PENDING,
            worker_requests.STATE_RUNNING,
            worker_requests.STATE_COMPLETED,
            worker_requests.STATE_FAILED,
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
        session.execute(delete(WorkerRequest))
        rows = [
            WorkerRequest(
                kind=worker_requests.KIND_BULK_ADD,
                scope=str(index),
                payload={},
                state=state,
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
    barrier.wait(timeout=30)
    claimed = []
    while (request := worker_requests.claim_next(CLAIM_TIME, session_factory=session_factory)) is not None:
        claimed.append(request)
    return claimed


@settings(deadline=None, suppress_health_check=[HealthCheck.function_scoped_fixture])
@given(states=request_states, claimer_count=st.integers(min_value=2, max_value=MAX_CLAIMERS))
def test_concurrent_claimers_each_claim_a_distinct_pending_request(
    db_session_factory, claimer_factories, states, claimer_count
):
    seeded = _seed(db_session_factory, states)
    pending_ids = {row_id for row_id, state in seeded.items() if state == worker_requests.STATE_PENDING}

    factories = claimer_factories[:claimer_count]
    barrier = threading.Barrier(claimer_count)
    with ThreadPoolExecutor(max_workers=claimer_count) as pool:
        futures = [pool.submit(_drain, factory, barrier) for factory in factories]
        results = [future.result(timeout=60) for future in futures]

    claimed = [request for per_claimer in results for request in per_claimer]
    claim_counts = Counter(request.id for request in claimed)
    assert not [row_id for row_id, count in claim_counts.items() if count > 1], "a request was claimed twice"
    assert set(claim_counts) == pending_ids
    assert all(
        request.state == worker_requests.STATE_RUNNING and request.updated_at == CLAIM_TIME
        for request in claimed
    )

    with session_scope(db_session_factory) as session:
        stored = {row.id: (row.state, row.updated_at) for row in session.scalars(select(WorkerRequest))}
    for row_id, state in seeded.items():
        if row_id in pending_ids:
            assert stored[row_id] == (worker_requests.STATE_RUNNING, CLAIM_TIME)
        else:
            # Rows that were not pending must be skipped, not claimed or touched.
            assert stored[row_id] == (state, BASE_TIME)
