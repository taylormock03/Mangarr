"""Property test: processes that start together with no stored Secret_Key all end up with one key."""
import multiprocessing
import os
import queue
import secrets
import tempfile
import time

from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from app import security
from config.paths import SECRET_KEY_FILE, secret_key_path

# Fork, so each start costs milliseconds rather than a fresh interpreter importing FastAPI.
_fork = multiprocessing.get_context("fork")
START_TIMEOUT_SECONDS = 30


def _start(data_dir, barrier, start_delay, write_delay, results):
    try:
        if write_delay:
            # Holding the winner between its exclusive create and its write makes the others
            # read an empty or missing key and wait, the interleaving most likely to break.
            real_token_bytes = secrets.token_bytes

            def slow_token_bytes(count):
                time.sleep(write_delay)
                return real_token_bytes(count)

            secrets.token_bytes = slow_token_bytes
        barrier.wait(timeout=START_TIMEOUT_SECONDS)
        time.sleep(start_delay)
        key = security.load_or_create_secret_key(data_dir)
        results.put((os.getpid(), "key", key))
    except BaseException as exc:
        results.put((os.getpid(), "error", repr(exc)))


@settings(deadline=None, suppress_health_check=[HealthCheck.function_scoped_fixture])
@given(
    start_delays=st.lists(st.floats(min_value=0, max_value=0.005), min_size=2, max_size=5),
    write_delay=st.one_of(st.just(0.0), st.floats(min_value=0.001, max_value=0.05)),
)
def test_simultaneous_first_starts_share_one_key_file(tmp_dir, monkeypatch, start_delays, write_delay):
    monkeypatch.delenv(security.SECRET_KEY_ENV, raising=False)
    data_dir = tempfile.mkdtemp(dir=tmp_dir)
    barrier = _fork.Barrier(len(start_delays))
    results = _fork.Queue()
    processes = [
        _fork.Process(target=_start, args=(data_dir, barrier, delay, write_delay, results)) for delay in start_delays
    ]
    for process in processes:
        process.start()
    try:
        outcomes = [results.get(timeout=START_TIMEOUT_SECONDS) for _ in processes]
    except queue.Empty:
        outcomes = None
    finally:
        for process in processes:
            process.join(timeout=START_TIMEOUT_SECONDS)
            if process.is_alive():
                process.kill()
                process.join()
    assert outcomes is not None, "a starting process did not report a key"

    assert len({pid for pid, _, _ in outcomes}) == len(processes)
    errors = [detail for _, kind, detail in outcomes if kind == "error"]
    assert not errors
    keys = {key for _, _, key in outcomes}
    assert len(keys) == 1
    assert os.listdir(data_dir) == [SECRET_KEY_FILE]
    stored = secret_key_path(data_dir).read_bytes()
    assert keys == {stored}
    assert len(stored) >= security.SECRET_KEY_BYTES
