"""Property tests: MangaDex rate-limit and server errors are retried a bounded number of times."""
import asyncio
import math

import httpx
import pytest
from hypothesis import given
from hypothesis import strategies as st

from services.errors import MangaDexUnavailableError
from services.mangadex_client import MangaDexClient
from tests.fakes import FakeClock, MangaDexMock, mangadex_error

# Fixed rather than read from the module, so raising a limit there fails this test.
MAX_RATE_LIMIT_RETRIES = 3
MAX_SERVER_ERROR_RETRIES = 2
SERVER_ERROR_GAP = 2.0
WORKER_SPACING = 1.0 / 2.0
EPSILON = 1e-6

COVER_PATH = "/covers/manga-1/cover.jpg"
COVER = b"cover"

# Whole seconds, as MangaDex sends them, and within the range the client waits out rather than abandons.
rate_limited = st.tuples(
    st.just(429),
    st.integers(min_value=0, max_value=60),
    st.sampled_from(["Retry-After", "X-RateLimit-Retry-After"]),
)
server_error = st.tuples(st.integers(min_value=500, max_value=599), st.none(), st.none())
failures = st.lists(st.one_of(rate_limited, server_error), max_size=8)


def _expected_attempts(script):
    """Attempts the client should make, and whether the last one succeeds."""
    rate_limit_retries = server_error_retries = 0
    for attempt, (status, _, _) in enumerate(script, start=1):
        if status == 429:
            if rate_limit_retries == MAX_RATE_LIMIT_RETRIES:
                return attempt, False
            rate_limit_retries += 1
        else:
            if server_error_retries == MAX_SERVER_ERROR_RETRIES:
                return attempt, False
            server_error_retries += 1
    return len(script) + 1, True


def _scripted_mock(clock, script, attempts, indicated):
    pending = list(script)

    def answer(request):
        attempts.append(clock.monotonic())
        if not pending:
            return httpx.Response(200, content=COVER)
        status, delay, header = pending.pop(0)
        if header == "Retry-After":
            indicated.append(float(delay))
            return mangadex_error(status, headers={"Retry-After": str(delay)})
        if header == "X-RateLimit-Retry-After":
            # This header carries the whole-second Unix time at which the limit resets, not a duration.
            now = clock.time()
            reset_at = math.ceil(now) + delay
            indicated.append(reset_at - now)
            return mangadex_error(status, headers={header: str(reset_at)})
        indicated.append(SERVER_ERROR_GAP)
        return mangadex_error(status)

    mock = MangaDexMock()
    mock.add("GET", COVER_PATH, answer)
    return mock


async def _fetch(client):
    try:
        return await client.fetch_cover_bytes("manga-1", "cover.jpg")
    finally:
        await client.aclose()


@given(script=failures)
def test_failures_are_retried_within_limits_then_succeed_or_fail(script):
    clock = FakeClock()
    attempts = []
    indicated = []
    mock = _scripted_mock(clock, script, attempts, indicated)
    client = MangaDexClient("worker", transport=mock.transport, clock=clock)
    expected_attempts, succeeds = _expected_attempts(script)

    if succeeds:
        assert asyncio.run(_fetch(client)) == COVER
    else:
        with pytest.raises(MangaDexUnavailableError):
            asyncio.run(_fetch(client))

    assert len(attempts) == expected_attempts
    retried = script[: expected_attempts - 1]
    assert sum(1 for status, _, _ in retried if status == 429) <= MAX_RATE_LIMIT_RETRIES
    assert sum(1 for status, _, _ in retried if status >= 500) <= MAX_SERVER_ERROR_RETRIES

    for wanted, sent, next_sent in zip(indicated, attempts, attempts[1:]):
        gap = next_sent - sent
        assert gap >= wanted - EPSILON
        # Waiting much longer than asked would mean the indicated delay was ignored.
        assert gap <= max(wanted, WORKER_SPACING) + EPSILON
