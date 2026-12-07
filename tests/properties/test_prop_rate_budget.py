"""Property tests: the worker and Web_Worker limiters together stay within MangaDex's five requests per second."""
import asyncio

import httpx
from hypothesis import given
from hypothesis import strategies as st

from services.mangadex_client import MangaDexClient
from tests.fakes import FakeClock, MangaDexMock

# Fixed rather than read from the module, so raising a budget there fails this test.
WORKER_BUDGET = 2.0
WEB_PROCESS_BUDGET = 3.0
MANGADEX_BUDGET = 5.0
# Absorbs float drift in the accumulated fake monotonic time.
EPSILON = 1e-6

COVER_PATH = "/covers/manga-1/cover.jpg"

web_worker_counts = st.integers(min_value=1, max_value=64)
# Idle gaps let the bucket refill, which is where a limiter could wrongly allow a burst.
idle_gaps = st.lists(st.floats(min_value=0.0, max_value=3.0, allow_nan=False), min_size=1, max_size=12)


def _recording_mock(clock, admitted):
    def answer(request):
        admitted.append(clock.monotonic())
        return httpx.Response(200, content=b"cover")

    mock = MangaDexMock()
    mock.add("GET", COVER_PATH, answer)
    return mock


async def _sequential(client, clock, gaps):
    for gap in gaps:
        clock.advance(gap)
        await client.fetch_cover_bytes("manga-1", "cover.jpg")


async def _concurrent(client, count):
    await asyncio.gather(*(client.fetch_cover_bytes("manga-1", "cover.jpg") for _ in range(count)))


def _run(client, coroutine):
    async def body():
        try:
            await coroutine
        finally:
            await client.aclose()

    asyncio.run(body())


def _assert_spacing(admitted, rate):
    # A one-token bucket admits nothing closer than 1/rate apart, so no window of T seconds sees more than rate*T + 1.
    for earlier, later in zip(admitted, admitted[1:]):
        assert later - earlier >= 1.0 / rate - EPSILON


@given(web_worker_count=web_worker_counts)
def test_configured_budgets_sum_to_at_most_five_per_second(web_worker_count):
    clock = FakeClock()
    worker = MangaDexClient("worker", transport=MangaDexMock().transport, clock=clock)
    web = MangaDexClient("web", web_worker_count=web_worker_count, transport=MangaDexMock().transport, clock=clock)
    try:
        assert worker.rate <= WORKER_BUDGET
        assert web.rate <= WEB_PROCESS_BUDGET / web_worker_count + EPSILON
        assert worker.rate + web.rate * web_worker_count <= MANGADEX_BUDGET + EPSILON
    finally:
        asyncio.run(worker.aclose())
        asyncio.run(web.aclose())


@given(gaps=idle_gaps)
def test_worker_limiter_admits_at_most_two_per_second(gaps):
    clock = FakeClock()
    admitted = []
    client = MangaDexClient("worker", transport=_recording_mock(clock, admitted).transport, clock=clock)
    _run(client, _sequential(client, clock, gaps))
    assert len(admitted) == len(gaps)
    _assert_spacing(admitted, WORKER_BUDGET)


@given(web_worker_count=web_worker_counts, gaps=idle_gaps)
def test_web_worker_limiter_admits_at_most_its_share_per_second(web_worker_count, gaps):
    clock = FakeClock()
    admitted = []
    client = MangaDexClient(
        "web", web_worker_count=web_worker_count, transport=_recording_mock(clock, admitted).transport, clock=clock
    )
    _run(client, _sequential(client, clock, gaps))
    assert len(admitted) == len(gaps)
    _assert_spacing(admitted, WEB_PROCESS_BUDGET / web_worker_count)


@given(
    role=st.sampled_from(["worker", "web"]),
    web_worker_count=web_worker_counts,
    count=st.integers(min_value=1, max_value=12),
)
def test_concurrent_callers_share_one_limiter(role, web_worker_count, count):
    clock = FakeClock()
    admitted = []
    client = MangaDexClient(
        role, web_worker_count=web_worker_count, transport=_recording_mock(clock, admitted).transport, clock=clock
    )
    _run(client, _concurrent(client, count))
    assert len(admitted) == count
    rate = WORKER_BUDGET if role == "worker" else WEB_PROCESS_BUDGET / web_worker_count
    # One caller's fake sleep moves the clock for requests still in flight, so arrival times are skewed here;
    # the time the callers spent waiting together still shows they drew from one bucket.
    assert clock.monotonic() >= (count - 1) / rate - EPSILON
