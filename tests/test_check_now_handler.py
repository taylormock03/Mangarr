"""Check-now Worker_Requests picked up by the poll loop and finished by the handler."""
import asyncio
from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest

from models.models import WorkerRequest
from services import worker_requests
from services.scheduler import CHECK_ALREADY_RUNNING_MESSAGE, Scheduler
from services.worker import registry
from services.worker.handlers import check_now
from services.worker.poller import Poller
from services.worker.runner import POLL_INTERVAL_SECONDS

START_LIMIT = timedelta(seconds=10)
MANGA_ID = 5
OTHER_MANGA_ID = 7


class _Checker:
    """Update_Checker stand-in that records when each run starts on the fake clock."""

    def __init__(self, clock):
        self.clock = clock
        self.runs = []
        self.gate = None
        self.error = None

    async def run(self, scope):
        self.runs.append((scope, self.clock.now()))
        if self.gate is not None:
            await self.gate.wait()
        if self.error is not None:
            raise self.error


@pytest.fixture
def fake_created_at(monkeypatch, fake_clock):
    # Request creation stamps created_at itself, so it has to read the same clock the poll loop uses.
    class _ClockDatetime(datetime):
        @classmethod
        def utcnow(cls):
            return fake_clock.now()

    monkeypatch.setattr(worker_requests, "datetime", _ClockDatetime)


@pytest.fixture
def only_check_now(monkeypatch):
    # Registrations are process-global; other tracks' hooks and handlers must not run in these polls.
    monkeypatch.setattr(registry, "_request_handlers", {worker_requests.KIND_CHECK_NOW: check_now.handle_check_now})
    monkeypatch.setattr(registry, "_poll_hooks", [])
    monkeypatch.setattr(registry, "_before_next_job", [])
    monkeypatch.setattr(registry, "_job_handler", None)


@pytest.fixture
def checker(fake_clock):
    return _Checker(fake_clock)


@pytest.fixture
def poller(db_session_factory, fake_clock, fake_created_at, only_check_now, checker):
    scheduler = Scheduler(checker, db_session_factory, fake_clock)
    ctx = SimpleNamespace(scheduler=scheduler, clock=fake_clock)
    return Poller(ctx, db_session_factory)


async def _settle():
    # Lets the background run reach the checker before the clock moves on to the next poll.
    for _ in range(5):
        await asyncio.sleep(0)


async def _drain():
    while check_now._runs:
        await asyncio.gather(*list(check_now._runs), return_exceptions=True)


async def _poll_until(poller, clock, done, deadline):
    """Poll on the worker's cadence until ``done()`` or the fake clock passes ``deadline``."""
    while clock.now() <= deadline:
        await poller.step(clock.now())
        await _settle()
        if done():
            return True
        await clock.asleep(POLL_INTERVAL_SECONDS)
    return False


async def _create_between_polls(poller, clock, scope, offset):
    """Create a request ``offset`` seconds after an idle poll, then wait out the rest of the interval."""
    await poller.step(clock.now())
    clock.advance(offset)
    req = worker_requests.create(worker_requests.KIND_CHECK_NOW, scope, user_id=1)
    clock.advance(POLL_INTERVAL_SECONDS - offset)
    return req


def _row(factory, req_id):
    with factory() as session:
        row = session.get(WorkerRequest, req_id)
        return row.state, row.result_message


def test_check_now_requests_are_registered_to_the_handler():
    assert registry.get_request_handler(worker_requests.KIND_CHECK_NOW) is check_now.handle_check_now


@pytest.mark.parametrize("offset", [0, 0.5, POLL_INTERVAL_SECONDS - 0.1])
@pytest.mark.parametrize(
    "scope, message",
    [(None, check_now.LIBRARY_CHECK_FINISHED_MESSAGE), (MANGA_ID, check_now.MANGA_CHECK_FINISHED_MESSAGE)],
)
async def test_pending_request_starts_a_run_within_ten_seconds_and_completes(
    poller, fake_clock, checker, db_session_factory, scope, message, offset
):
    req = await _create_between_polls(poller, fake_clock, scope, offset)

    started = await _poll_until(poller, fake_clock, lambda: checker.runs, req.created_at + START_LIMIT)
    await _drain()

    assert started
    assert len(checker.runs) == 1
    run_scope, started_at = checker.runs[0]
    assert run_scope == scope
    assert started_at - req.created_at <= START_LIMIT
    assert _row(db_session_factory, req.id) == (worker_requests.STATE_COMPLETED, message)


async def test_aborted_run_ends_the_request_failed_with_a_message(poller, fake_clock, checker, db_session_factory):
    checker.error = RuntimeError("MangaDex is down")
    req = await _create_between_polls(poller, fake_clock, None, 1)

    assert await _poll_until(poller, fake_clock, lambda: checker.runs, req.created_at + START_LIMIT)
    await _drain()

    assert checker.runs[0][1] - req.created_at <= START_LIMIT
    assert _row(db_session_factory, req.id) == (worker_requests.STATE_FAILED, check_now.CHECK_FAILED_MESSAGE)


async def test_unreadable_scope_ends_the_request_failed_without_a_run(
    poller, fake_clock, checker, db_session_factory
):
    req = await _create_between_polls(poller, fake_clock, "not-a-manga-id", 1)

    def finished():
        return _row(db_session_factory, req.id)[0] in worker_requests.FINISHED_STATES

    assert await _poll_until(poller, fake_clock, finished, req.created_at + START_LIMIT)

    assert checker.runs == []
    assert _row(db_session_factory, req.id) == (worker_requests.STATE_FAILED, check_now.CHECK_FAILED_MESSAGE)


async def test_request_during_a_running_check_ends_failed_with_the_already_running_message(
    poller, fake_clock, checker, db_session_factory
):
    checker.gate = asyncio.Event()
    first = await _create_between_polls(poller, fake_clock, None, 1)
    assert await _poll_until(poller, fake_clock, lambda: checker.runs, first.created_at + START_LIMIT)

    second = await _create_between_polls(poller, fake_clock, OTHER_MANGA_ID, 1)

    def second_finished():
        return _row(db_session_factory, second.id)[0] in worker_requests.FINISHED_STATES

    # The first run is still held at the gate, so the poll loop kept going while it ran.
    assert await _poll_until(poller, fake_clock, second_finished, second.created_at + START_LIMIT)
    assert _row(db_session_factory, second.id) == (worker_requests.STATE_FAILED, CHECK_ALREADY_RUNNING_MESSAGE)
    assert _row(db_session_factory, first.id)[0] == worker_requests.STATE_RUNNING
    assert [scope for scope, _ in checker.runs] == [None]

    checker.gate.set()
    await _drain()

    assert _row(db_session_factory, first.id) == (
        worker_requests.STATE_COMPLETED,
        check_now.LIBRARY_CHECK_FINISHED_MESSAGE,
    )
