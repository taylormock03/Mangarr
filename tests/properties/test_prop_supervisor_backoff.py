"""Property tests: Background_Worker restarts back off 1, 2, 4, ... s up to 60 s, reset after
10 minutes of uptime, and a web exit stops the worker and ends the Supervisor non-zero."""
import signal
from itertools import count

from hypothesis import given
from hypothesis import strategies as st

from services.supervisor import Supervisor
from tests.fakes.clock import FakeClock

INITIAL = 1
CAP = 60
RESET_UPTIME = 600
# Whole-second ticks and uptimes keep every fake-clock reading exact.
TICK = 1.0

# Short runs build up consecutive exits; the band around 600 s exercises the reset edge.
uptimes = st.one_of(
    st.integers(min_value=1, max_value=30),
    st.integers(min_value=RESET_UPTIME - 3, max_value=RESET_UPTIME + 3),
    st.integers(min_value=31, max_value=RESET_UPTIME + 120),
)
endings = st.sampled_from(["stop_signal", "web_exit"])


class FakeChild:
    """Popen-style child that exits at a scripted time on the fake clock."""

    def __init__(self, clock, pid, command, exit_after=None, exit_code=1):
        self.clock = clock
        self.pid = pid
        self.command = command
        self.started_at = clock.monotonic()
        self.exit_at = None if exit_after is None else self.started_at + exit_after
        self.exit_code = exit_code
        self.returncode = None
        self.signals = []

    def poll(self):
        if self.returncode is None and self.exit_at is not None and self.clock.monotonic() >= self.exit_at:
            self.returncode = self.exit_code
        return self.returncode

    def wait(self):
        return self.returncode

    def send_signal(self, sig):
        self.signals.append(sig)
        if self.returncode is None:
            self.returncode = 0

    def kill(self):
        self.returncode = -signal.SIGKILL


class Scenario:
    """Starts a worker per scripted uptime, then ends the run the chosen way once the last one is up."""

    def __init__(self, worker_uptimes, ending):
        self.clock = FakeClock()
        self.worker_uptimes = list(worker_uptimes)
        self.ending = ending
        self.started = []
        self._pids = count(100)
        self.supervisor = Supervisor(
            process_factory=self, clock=self.clock, environ={}, python="python", main_script="main.py", poll_interval=TICK
        )

    def __call__(self, argv):
        command = argv[-1]
        exit_after, exit_code = None, 1
        if command == "migrate":
            exit_after, exit_code = 0, 0
        elif command == "worker":
            if self.worker_uptimes:
                exit_after = self.worker_uptimes.pop(0)
            elif self.ending == "stop_signal":
                self.supervisor._handle_signal(signal.SIGTERM)
            else:
                self.web.exit_at = self.clock.monotonic() + 5
        child = FakeChild(self.clock, next(self._pids), command, exit_after, exit_code)
        self.started.append(child)
        return child

    @property
    def web(self):
        return next(child for child in self.started if child.command == "web")

    @property
    def workers(self):
        return [child for child in self.started if child.command == "worker"]


def expected_delays(worker_uptimes):
    delays = []
    delay = INITIAL
    for uptime in worker_uptimes:
        if uptime >= RESET_UPTIME:
            delay = INITIAL
        delays.append(delay)
        delay = min(delay * 2, CAP)
    return delays


@given(worker_uptimes=st.lists(uptimes, max_size=10), ending=endings)
def test_worker_restart_delays_double_cap_and_reset(worker_uptimes, ending):
    scenario = Scenario(worker_uptimes, ending)

    status = scenario.supervisor.run()

    workers = scenario.workers
    assert len(workers) == len(worker_uptimes) + 1
    observed = [
        later.started_at - (earlier.started_at + uptime)
        for earlier, later, uptime in zip(workers, workers[1:], worker_uptimes)
    ]
    assert observed == expected_delays(worker_uptimes)

    web = scenario.web
    # The web process is started once and left alone while the worker restarts.
    assert [child.command for child in scenario.started].count("web") == 1
    if ending == "web_exit":
        assert status != 0
        assert workers[-1].signals == [signal.SIGTERM]
        assert web.signals == []
    else:
        assert status == 0
        assert web.signals == [signal.SIGTERM]
    assert scenario.supervisor.children == {}
