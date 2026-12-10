"""The Background_Worker handles pending Worker_Requests one at a time, oldest first, and a restart requeues running ones."""
import asyncio
from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st
from sqlalchemy import delete, select

from models.models import WorkerHeartbeat, WorkerRequest
from services import worker_requests
from services.database_utils import session_scope
from services.worker import poller as poller_module
from services.worker import registry
from tests.fakes import FakeClock, FakeScheduler

BASE_TIME = datetime(2030, 1, 1, 0, 0, 0)
# Close to the seeded rows, so the poller's 7-day cleanup never removes one mid-run.
START_TIME = BASE_TIME + timedelta(hours=1)
POLL_SECONDS = 3
MAX_CRASHES = 3

ALL_STATES = [
    worker_requests.STATE_PENDING,
    worker_requests.STATE_RUNNING,
    worker_requests.STATE_COMPLETED,
    worker_requests.STATE_FAILED,
]

OUTCOME_COMPLETE = "complete"
OUTCOME_FAIL = "fail"
OUTCOME_RAISE = "raise"
# The handler returns without finishing, standing in for a worker that died mid-request.
OUTCOME_CRASH = "crash"
FINISHING_OUTCOMES = [OUTCOME_COMPLETE, OUTCOME_FAIL, OUTCOME_RAISE]

requests = st.lists(
    st.tuples(
        st.sampled_from(sorted(worker_requests.KINDS)),
        # A narrow range gives shared timestamps, and creation order then falls back to insertion order.
        st.integers(min_value=0, max_value=6),
        st.sampled_from(ALL_STATES),
    ),
    max_size=10,
)


@pytest.fixture
def isolated_registry(monkeypatch):
    # Fresh containers that monkeypatch puts back, so import-time registrations survive for other tests.
    monkeypatch.setattr(registry, "_request_handlers", {})
    monkeypatch.setattr(registry, "_job_handler", None)
    monkeypatch.setattr(registry, "_before_next_job", [])
    monkeypatch.setattr(registry, "_poll_hooks", [])
    return registry


class FakeHandlers:
    """Request handlers whose outcome per call is drawn by Hypothesis."""

    def __init__(self, session_factory):
        self._session_factory = session_factory
        self._clock = None
        self._draw = None
        self.calls = []
        self.running_at_call = []
        self.crashes = 0

    def reset(self, draw, clock):
        self._draw = draw
        self._clock = clock
        self.calls = []
        self.running_at_call = []
        self.crashes = 0

    def register(self):
        for kind in worker_requests.KINDS:
            registry.register_request_handler(kind, self.handle)

    async def handle(self, req, ctx):
        with session_scope(self._session_factory) as session:
            running = set(
                session.scalars(
                    select(WorkerRequest.id).where(WorkerRequest.state == worker_requests.STATE_RUNNING)
                )
            )
        self.running_at_call.append((req.id, req.state, running))
        choices = FINISHING_OUTCOMES + ([OUTCOME_CRASH] if self.crashes < MAX_CRASHES else [])
        outcome = self._draw(st.sampled_from(choices), label=f"outcome of request {req.id}")
        self.calls.append((req.id, outcome))
        if outcome == OUTCOME_CRASH:
            self.crashes += 1
            return
        if outcome == OUTCOME_RAISE:
            raise RuntimeError("fake handler failure")
        state = worker_requests.STATE_COMPLETED if outcome == OUTCOME_COMPLETE else worker_requests.STATE_FAILED
        worker_requests.finish(
            req, state, f"{outcome} {req.id}", now=self._clock.now(), session_factory=self._session_factory
        )


@pytest.fixture
def handlers(isolated_registry, db_session_factory):
    fakes = FakeHandlers(db_session_factory)
    fakes.register()
    return fakes


def _seed(session_factory, specs):
    with session_scope(session_factory) as session:
        session.execute(delete(WorkerRequest))
        session.execute(delete(WorkerHeartbeat))
        rows = [
            WorkerRequest(
                kind=kind,
                scope=str(index),
                payload={},
                state=state,
                result_message=None if state in worker_requests.ACTIVE_STATES else f"seeded {index}",
                created_at=BASE_TIME + timedelta(seconds=offset),
                updated_at=BASE_TIME,
            )
            for index, (kind, offset, state) in enumerate(specs)
        ]
        session.add_all(rows)
        session.flush()
        return {row.id: (row.created_at, row.state, row.result_message) for row in rows}


def _stored(session_factory):
    with session_scope(session_factory) as session:
        return {row.id: (row.state, row.result_message) for row in session.scalars(select(WorkerRequest))}


def _restart(session_factory, ctx):
    # The same startup recovery the runner performs before its first poll, then a fresh poller.
    worker_requests.recover_running(session_factory=session_factory)
    return poller_module.Poller(ctx, session_factory=session_factory)


def _expected_order(seeded, calls):
    """Model: each call takes the oldest unfinished request; a crashed one is still the oldest after the restart."""
    unfinished = sorted(
        (created_at, row_id)
        for row_id, (created_at, state, _) in seeded.items()
        if state in worker_requests.ACTIVE_STATES
    )
    order = []
    for _, outcome in calls:
        if not unfinished:
            break
        order.append(unfinished[0][1])
        if outcome != OUTCOME_CRASH:
            unfinished.pop(0)
    return order


async def _drive(session_factory, ctx, clock, handlers, step_limit):
    poller = _restart(session_factory, ctx)
    calls_per_step = []
    for _ in range(step_limit):
        before = len(handlers.calls)
        await poller.step(clock.now())
        clock.advance(POLL_SECONDS)
        calls_per_step.append(len(handlers.calls) - before)
        if handlers.calls[before:] and handlers.calls[-1][1] == OUTCOME_CRASH:
            poller = _restart(session_factory, ctx)
    return calls_per_step


@settings(deadline=None, suppress_health_check=[HealthCheck.function_scoped_fixture])
@given(specs=requests, data=st.data())
def test_requests_are_handled_one_at_a_time_in_creation_order_across_restarts(
    db_session_factory, handlers, specs, data
):
    seeded = _seed(db_session_factory, specs)
    clock = FakeClock(START_TIME)
    handlers.reset(data.draw, clock)
    ctx = SimpleNamespace(scheduler=FakeScheduler(), clock=clock)
    active = [row_id for row_id, (_, state, _) in seeded.items() if state in worker_requests.ACTIVE_STATES]
    # Two spare steps show the worker goes quiet once nothing is pending.
    step_limit = len(active) + MAX_CRASHES + 2

    calls_per_step = asyncio.run(_drive(db_session_factory, ctx, clock, handlers, step_limit))

    assert all(count <= 1 for count in calls_per_step), "a poll step handled more than one request"
    assert calls_per_step[-1] == 0, "the worker kept handling requests after none were pending"
    handled = [row_id for row_id, _ in handlers.calls]
    assert set(handled) == set(active)
    assert handled == _expected_order(seeded, handlers.calls)
    for row_id, state, running in handlers.running_at_call:
        assert state == worker_requests.STATE_RUNNING
        assert running == {row_id}, "another request was running while one was being handled"

    stored = _stored(db_session_factory)
    final_outcome = {row_id: outcome for row_id, outcome in handlers.calls}
    for row_id, (_, state, message) in seeded.items():
        if state not in worker_requests.ACTIVE_STATES:
            assert stored[row_id] == (state, message), "a finished request was touched"
            continue
        outcome = final_outcome[row_id]
        if outcome == OUTCOME_COMPLETE:
            assert stored[row_id] == (worker_requests.STATE_COMPLETED, f"complete {row_id}")
        elif outcome == OUTCOME_FAIL:
            assert stored[row_id] == (worker_requests.STATE_FAILED, f"fail {row_id}")
        else:
            assert stored[row_id] == (worker_requests.STATE_FAILED, poller_module.REQUEST_FAILED_MESSAGE)


@settings(deadline=None, suppress_health_check=[HealthCheck.function_scoped_fixture])
@given(specs=requests)
def test_restart_returns_every_running_request_to_pending_and_leaves_the_rest(db_session_factory, specs):
    seeded = _seed(db_session_factory, specs)

    recovered = worker_requests.recover_running(session_factory=db_session_factory)

    stored = _stored(db_session_factory)
    assert recovered == sum(1 for _, state, _ in seeded.values() if state == worker_requests.STATE_RUNNING)
    for row_id, (_, state, message) in seeded.items():
        expected = worker_requests.STATE_PENDING if state == worker_requests.STATE_RUNNING else state
        assert stored[row_id] == (expected, message)
