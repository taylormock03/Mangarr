"""Property tests: the Worker_Lock lets at most one Background_Worker run per Data_Directory."""
import subprocess
import sys
from contextlib import ExitStack

from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from config.paths import worker_lock_path
from services.worker.lock import worker_lock
from tests.conftest import REPO_ROOT

# The Data_Directory fixture is reused across examples; every example releases all locks it takes.
reuse_dir = settings(suppress_health_check=[HealthCheck.function_scoped_fixture])

WORKERS = 4
steps = st.lists(
    st.tuples(st.integers(min_value=0, max_value=WORKERS - 1), st.sampled_from(["start", "stop", "crash"])),
    max_size=30,
)

# The child mirrors a worker start: it takes the lock, reports, and holds it until stdin closes.
_HOLDER = """
import sys
from services.worker.lock import worker_lock
with worker_lock(sys.argv[1]) as acquired:
    print("held" if acquired else "refused", flush=True)
    sys.stdin.read()
"""

# Stand-in for the runner start: a refused lock means a non-zero exit.
_SECOND_START = """
import sys
from services.worker.lock import worker_lock
with worker_lock(sys.argv[1]) as acquired:
    sys.exit(0 if acquired else 1)
"""


@reuse_dir
@given(steps=steps)
def test_at_most_one_worker_holds_the_lock_at_a_time(tmp_dir, steps):
    # flock conflicts between separate opens even within one process, so each
    # context stands in for a separate Background_Worker process.
    running = {}
    holder = None
    try:
        for worker, action in steps:
            if action == "start" and worker not in running:
                stack = ExitStack()
                acquired = stack.enter_context(worker_lock(tmp_dir))
                assert acquired == (holder is None)
                if acquired:
                    running[worker] = stack
                    holder = worker
                else:
                    # A refused worker exits straight away.
                    stack.close()
            elif action == "stop" and worker in running:
                running.pop(worker).close()
                holder = None
            elif action == "crash" and worker in running:
                error = RuntimeError("worker crashed")
                # The exception is not suppressed, so it leaves the lock block the way a crash would.
                assert not running.pop(worker).__exit__(RuntimeError, error, None)
                holder = None
            assert len(running) <= 1
    finally:
        for stack in running.values():
            stack.close()

    # Once every worker has stopped, the next start gets the lock.
    with worker_lock(tmp_dir) as acquired:
        assert acquired


def _python(script, data_dir, **kwargs):
    return subprocess.Popen(
        [sys.executable, "-c", script, str(data_dir)],
        cwd=REPO_ROOT,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
        **kwargs,
    )


def _start_holder(data_dir):
    holder = _python(_HOLDER, data_dir)
    assert holder.stdout.readline().strip() == "held"
    return holder


def test_second_worker_process_exits_non_zero_while_the_lock_is_held(tmp_dir):
    holder = _start_holder(tmp_dir)
    try:
        second = _python(_SECOND_START, tmp_dir)
        second.communicate(timeout=30)
        assert second.returncode != 0
        assert worker_lock_path(tmp_dir).exists()
    finally:
        holder.communicate(input="", timeout=30)
    assert holder.returncode == 0

    after = _python(_SECOND_START, tmp_dir)
    after.communicate(timeout=30)
    assert after.returncode == 0


def test_lock_held_by_another_process_is_refused_in_this_one(tmp_dir):
    holder = _start_holder(tmp_dir)
    try:
        with worker_lock(tmp_dir) as acquired:
            assert not acquired
    finally:
        holder.communicate(input="", timeout=30)


def test_killed_worker_does_not_leave_the_lock_held(tmp_dir):
    holder = _start_holder(tmp_dir)
    holder.kill()
    holder.communicate(timeout=30)
    # The kernel drops a flock when its last descriptor closes, so a crashed worker cannot block a restart.
    with worker_lock(tmp_dir) as acquired:
        assert acquired
