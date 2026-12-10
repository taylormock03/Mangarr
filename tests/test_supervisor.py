"""Unit tests for the Supervisor, driven by fake child processes and a fake clock."""
import logging
import os
import signal
import sys
from itertools import count
from pathlib import Path

import pytest

from services import supervisor as supervisor_module
from services.supervisor import STOP_TIMEOUT_SECONDS, Supervisor
from tests.fakes.clock import FakeClock

PYTHON = "python"
MAIN = "main.py"
# Exact in binary floating point, so tick arithmetic on the fake clock stays exact.
TICK = 0.25


class EventClock(FakeClock):
    """Fake clock that runs scheduled callbacks once time reaches them."""

    def __init__(self):
        super().__init__()
        self._events = []

    def call_at(self, when, callback):
        self._events.append((when, callback))

    def sleep(self, duration):
        super().sleep(duration)
        due = [event for event in self._events if event[0] <= self.monotonic()]
        for event in due:
            self._events.remove(event)
            event[1]()


class FakeChild:
    """Popen-style child whose exit is scripted against the fake clock."""

    def __init__(self, clock, pid, argv, exit_after=None, exit_code=0, on_signal=0):
        self.clock = clock
        self.pid = pid
        self.argv = list(argv)
        self.command = argv[-1]
        self.started_at = clock.monotonic()
        self.exit_at = None if exit_after is None else self.started_at + exit_after
        self.exit_code = exit_code
        # Exit code to leave with on a stop signal; None ignores the signal.
        self.on_signal = on_signal
        self.returncode = None
        self.signals = []
        self.killed_at = None
        self.reaped = False

    def poll(self):
        if self.returncode is None and self.exit_at is not None and self.clock.monotonic() >= self.exit_at:
            self.returncode = self.exit_code
        if self.returncode is not None:
            self.reaped = True
        return self.returncode

    def wait(self):
        # The Supervisor only waits after a kill, so a block here would be a hang in real life.
        assert self.returncode is not None, f"wait() on running {self.command} would block"
        self.reaped = True
        return self.returncode

    def send_signal(self, sig):
        self.signals.append((self.clock.monotonic(), sig))
        if self.on_signal is not None and self.returncode is None:
            self.exit_at = self.clock.monotonic()
            self.exit_code = self.on_signal

    def kill(self):
        self.killed_at = self.clock.monotonic()
        self.returncode = -signal.SIGKILL


class FakeFactory:
    """Process factory that hands out scripted children per subcommand."""

    def __init__(self, clock, **scripts):
        self.clock = clock
        # Default: the migrate step succeeds after 1 s, long-running children run until signalled.
        self.scripts = {"migrate": [{"exit_after": 1.0}], **scripts}
        self.started = []
        self._pids = count(100)

    def __call__(self, argv):
        command = argv[-1]
        queue = self.scripts.get(command, [])
        spec = queue.pop(0) if queue else {}
        if isinstance(spec, Exception):
            raise spec
        child = FakeChild(self.clock, next(self._pids), argv, **spec)
        self.started.append(child)
        return child

    def of(self, command):
        return [child for child in self.started if child.command == command]


def make_supervisor(clock, factory, environ=None):
    return Supervisor(
        process_factory=factory,
        clock=clock,
        environ={} if environ is None else environ,
        python=PYTHON,
        main_script=MAIN,
        poll_interval=TICK,
    )


def stop_at(clock, sup, when, signum=signal.SIGTERM):
    clock.call_at(when, lambda: sup._handle_signal(signum))


@pytest.fixture
def clock():
    return EventClock()


def test_migrate_runs_first_then_web_then_worker(clock):
    factory = FakeFactory(clock, migrate=[{"exit_after": 5.0}])
    sup = make_supervisor(clock, factory)
    stop_at(clock, sup, 20.0)

    assert sup.run() == 0

    assert [child.argv for child in factory.started] == [
        [PYTHON, MAIN, "migrate"],
        [PYTHON, MAIN, "web"],
        [PYTHON, MAIN, "worker"],
    ]
    migrate, web, worker = factory.started
    # Neither long-running child may start while the migrate step is still running.
    assert web.started_at >= migrate.exit_at
    assert worker.started_at >= web.started_at


def test_default_command_runs_main_py_with_the_current_interpreter(clock):
    factory = FakeFactory(clock, migrate=[{"exit_after": 0.0, "exit_code": 1}])
    sup = Supervisor(process_factory=factory, clock=clock, environ={}, poll_interval=TICK)

    sup.run()

    main_py = Path(supervisor_module.__file__).resolve().parent.parent / "main.py"
    assert factory.started[0].argv == [sys.executable, str(main_py), "migrate"]


@pytest.mark.parametrize("exit_code", [1, 2, -signal.SIGKILL])
def test_failed_migrate_step_exits_non_zero_without_starting_children(clock, caplog, exit_code):
    factory = FakeFactory(clock, migrate=[{"exit_after": 2.0, "exit_code": exit_code}])
    sup = make_supervisor(clock, factory)

    with caplog.at_level(logging.INFO, logger=supervisor_module.__name__):
        assert sup.run() != 0

    assert [child.command for child in factory.started] == ["migrate"]
    assert factory.started[0].reaped
    assert "migrate step failed" in caplog.text


def test_migrate_step_that_cannot_start_exits_non_zero(clock):
    factory = FakeFactory(clock, migrate=[FileNotFoundError("python")])
    sup = make_supervisor(clock, factory)

    assert sup.run() != 0
    assert factory.started == []


def test_stop_signal_during_migrate_step_starts_no_children(clock):
    factory = FakeFactory(clock, migrate=[{"exit_after": 30.0}])
    sup = make_supervisor(clock, factory)
    stop_at(clock, sup, 3.0)

    assert sup.run() != 0

    (migrate,) = factory.started
    assert [sig for _, sig in migrate.signals] == [signal.SIGTERM]
    assert migrate.reaped


@pytest.mark.parametrize(
    "name, value, allowed",
    [
        ("MANGARR_WEB_WORKERS", "0", "1 to 8"),
        ("MANGARR_WEB_WORKERS", "9", "1 to 8"),
        ("MANGARR_WEB_WORKERS", "-1", "1 to 8"),
        ("MANGARR_WEB_WORKERS", "2.5", "1 to 8"),
        ("MANGARR_WEB_WORKERS", "two", "1 to 8"),
        ("MANGARR_WEB_WORKERS", "0x2", "1 to 8"),
        ("MANGARR_WORKER_NICE", "-1", "0 to 19"),
        ("MANGARR_WORKER_NICE", "20", "0 to 19"),
        ("MANGARR_WORKER_NICE", "1.0", "0 to 19"),
        ("MANGARR_WORKER_NICE", "low", "0 to 19"),
    ],
)
def test_invalid_environment_value_exits_non_zero_before_any_child(clock, caplog, name, value, allowed):
    factory = FakeFactory(clock)
    sup = make_supervisor(clock, factory, environ={name: value})

    with caplog.at_level(logging.ERROR, logger=supervisor_module.__name__):
        assert sup.run() != 0

    assert factory.started == []
    messages = [record.getMessage() for record in caplog.records]
    assert any(name in message and allowed in message for message in messages)


@pytest.mark.parametrize(
    "environ, web_workers, worker_nice",
    [
        ({}, 2, 10),
        ({"MANGARR_WEB_WORKERS": "", "MANGARR_WORKER_NICE": ""}, 2, 10),
        ({"MANGARR_WEB_WORKERS": "1", "MANGARR_WORKER_NICE": "0"}, 1, 0),
        ({"MANGARR_WEB_WORKERS": "8", "MANGARR_WORKER_NICE": "19"}, 8, 19),
    ],
)
def test_valid_environment_values_start_the_children(clock, environ, web_workers, worker_nice):
    factory = FakeFactory(clock)
    sup = make_supervisor(clock, factory, environ=environ)
    stop_at(clock, sup, 5.0)

    assert sup.run() == 0

    assert (sup.web_workers, sup.worker_nice) == (web_workers, worker_nice)
    assert [child.command for child in factory.started] == ["migrate", "web", "worker"]


@pytest.mark.parametrize("signum", [signal.SIGTERM, signal.SIGINT])
def test_stop_signal_is_forwarded_to_both_children(clock, signum):
    factory = FakeFactory(clock)
    sup = make_supervisor(clock, factory)
    stop_at(clock, sup, 10.0, signum)

    assert sup.run() == 0

    _, web, worker = factory.started
    for child in (web, worker):
        assert [sig for _, sig in child.signals] == [signum]
        assert child.killed_at is None
        assert child.reaped
    assert sup.children == {}


def test_os_signal_reaches_the_installed_handler_and_handlers_are_restored(clock):
    previous = signal.getsignal(signal.SIGTERM)
    factory = FakeFactory(clock)
    sup = make_supervisor(clock, factory)
    clock.call_at(5.0, lambda: os.kill(os.getpid(), signal.SIGTERM))

    assert sup.run() == 0

    _, web, worker = factory.started
    assert [sig for _, sig in web.signals] == [signal.SIGTERM]
    assert [sig for _, sig in worker.signals] == [signal.SIGTERM]
    assert signal.getsignal(signal.SIGTERM) is previous


def test_repeated_signals_are_forwarded_once(clock):
    factory = FakeFactory(clock, web=[{"on_signal": None}])
    sup = make_supervisor(clock, factory)
    stop_at(clock, sup, 5.0, signal.SIGTERM)
    stop_at(clock, sup, 6.0, signal.SIGINT)

    sup.run()

    web = factory.of("web")[0]
    assert [sig for _, sig in web.signals] == [signal.SIGTERM]


def test_children_still_running_8_seconds_after_the_signal_are_killed(clock):
    factory = FakeFactory(clock, web=[{"on_signal": None}], worker=[{"on_signal": None}])
    sup = make_supervisor(clock, factory)
    stop_at(clock, sup, 10.0)

    assert sup.run() == 0

    _, web, worker = factory.started
    for child in (web, worker):
        (signalled_at, _), = child.signals
        assert child.killed_at == signalled_at + STOP_TIMEOUT_SECONDS
        assert child.reaped
    # The container's stop limit is 10 s from the signal.
    assert clock.monotonic() - 10.0 < 10.0
    assert sup.children == {}


def test_only_the_child_that_ignores_the_signal_is_killed(clock):
    factory = FakeFactory(clock, worker=[{"on_signal": None}])
    sup = make_supervisor(clock, factory)
    stop_at(clock, sup, 10.0)

    sup.run()

    _, web, worker = factory.started
    assert web.killed_at is None
    assert worker.killed_at == worker.signals[0][0] + STOP_TIMEOUT_SECONDS


def test_child_that_exits_just_before_the_deadline_is_not_killed(clock):
    factory = FakeFactory(clock, worker=[{"on_signal": None}])
    sup = make_supervisor(clock, factory)
    stop_at(clock, sup, 10.0)
    # Simulates a slow but successful shutdown that finishes inside the 8 s window.
    clock.call_at(10.0 + STOP_TIMEOUT_SECONDS - 1.0, lambda: setattr(factory.of("worker")[0], "returncode", 0))

    sup.run()

    worker = factory.of("worker")[0]
    assert worker.killed_at is None
    assert worker.reaped


def test_every_exited_child_is_reaped_across_restarts_and_web_exit(clock):
    factory = FakeFactory(
        clock,
        web=[{"exit_after": 30.0, "exit_code": 3}],
        worker=[{"exit_after": 2.0, "exit_code": 1}, {"exit_after": 4.0, "exit_code": -signal.SIGSEGV}, {}],
    )
    sup = make_supervisor(clock, factory)

    # A web exit takes the whole container down so its restart policy can recover it.
    assert sup.run() != 0

    assert [child.command for child in factory.started] == ["migrate", "web", "worker", "worker", "worker"]
    assert all(child.reaped for child in factory.started)
    assert sup.children == {}
    last_worker = factory.of("worker")[-1]
    assert [sig for _, sig in last_worker.signals] == [signal.SIGTERM]


def test_worker_that_ignores_the_stop_after_a_web_exit_is_killed_and_reaped(clock):
    factory = FakeFactory(clock, web=[{"exit_after": 5.0, "exit_code": 0}], worker=[{"on_signal": None}])
    sup = make_supervisor(clock, factory)

    assert sup.run() != 0

    worker = factory.of("worker")[0]
    assert worker.killed_at == worker.signals[0][0] + STOP_TIMEOUT_SECONDS
    assert worker.reaped


def test_worker_that_cannot_start_stops_the_web_process(clock):
    factory = FakeFactory(clock, worker=[OSError("fork failed")])
    sup = make_supervisor(clock, factory)

    assert sup.run() != 0

    web = factory.of("web")[0]
    assert [sig for _, sig in web.signals] == [signal.SIGTERM]
    assert web.reaped
    assert sup.children == {}
