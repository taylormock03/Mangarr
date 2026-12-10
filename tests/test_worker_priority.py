"""CPU and IO priority of the Background_Worker."""
import errno
import logging
import os
import subprocess

import pytest

from services.worker import priority

BEST_EFFORT_CLASS = 2
IDLE_CLASS = 3


class _FakeLibc:
    """Records ioprio_set calls and answers with a chosen errno."""

    def __init__(self, err=0):
        self.calls = []
        self.err = err

    def syscall(self, *args):
        self.calls.append(args)
        return -1 if self.err else 0


@pytest.fixture
def nice_calls(monkeypatch):
    # The test process's own priority must never change.
    calls = []
    monkeypatch.setattr(priority.os, "setpriority", lambda which, who, value: calls.append((which, who, value)))
    return calls


@pytest.fixture
def libc(monkeypatch):
    fake = _FakeLibc()
    monkeypatch.setattr(priority.platform, "machine", lambda: "x86_64")
    monkeypatch.setattr(priority.ctypes, "CDLL", lambda *args, **kwargs: fake)
    monkeypatch.setattr(priority.ctypes, "get_errno", lambda: fake.err)
    return fake


class _IoniceRuns(list):
    """Records ionice argv lists and answers with a chosen exit status."""

    returncode = 0
    stderr = b""

    def run(self, argv, **kwargs):
        self.append(argv)
        return subprocess.CompletedProcess(argv, self.returncode, stderr=self.stderr)


@pytest.fixture
def ionice_runs(monkeypatch):
    runs = _IoniceRuns()
    monkeypatch.setattr(priority.subprocess, "run", runs.run)
    return runs


def _ioprio(ioprio_class, level):
    return (ioprio_class << 13) | level


def test_default_nice_value_is_ten(nice_calls, libc):
    priority.apply_priority()

    assert nice_calls == [(os.PRIO_PROCESS, 0, 10)]


def test_configured_nice_value_is_applied_to_this_process(nice_calls, libc):
    priority.apply_priority(nice=19)

    assert nice_calls == [(os.PRIO_PROCESS, 0, 19)]


def test_default_io_class_is_best_effort_level_seven(nice_calls, libc):
    priority.apply_priority()

    assert libc.calls == [(251, 1, 0, _ioprio(BEST_EFFORT_CLASS, 7))]


@pytest.mark.parametrize("io_class", ["idle", "IDLE", " Idle "])
def test_idle_io_class_sets_the_idle_scheduling_class(nice_calls, libc, io_class):
    priority.apply_priority(io_class=io_class)

    assert libc.calls == [(251, 1, 0, _ioprio(IDLE_CLASS, 0))]


@pytest.mark.parametrize(
    ("io_class", "argv_tail"),
    [
        ("best-effort", ["-c", "2", "-n", "7"]),
        ("idle", ["-c", "3"]),
    ],
)
def test_ionice_argv_is_used_when_the_syscall_is_unknown_on_this_architecture(
    monkeypatch, nice_calls, ionice_runs, io_class, argv_tail
):
    monkeypatch.setattr(priority.platform, "machine", lambda: "riscv64")

    priority.apply_priority(io_class=io_class)

    assert ionice_runs == [["ionice", *argv_tail, "-p", str(os.getpid())]]


def test_ionice_argv_is_used_when_the_kernel_lacks_the_syscall(nice_calls, libc, ionice_runs):
    libc.err = errno.ENOSYS

    priority.apply_priority(io_class="idle")

    assert len(libc.calls) == 1
    assert ionice_runs == [["ionice", "-c", "3", "-p", str(os.getpid())]]


def test_rejected_nice_value_logs_a_warning_and_still_sets_io_priority(monkeypatch, libc, caplog):
    def refuse(which, who, value):
        raise PermissionError(errno.EPERM, "Operation not permitted")

    monkeypatch.setattr(priority.os, "setpriority", refuse)

    with caplog.at_level(logging.WARNING, logger=priority.__name__):
        priority.apply_priority(nice=5)

    warnings = [record.getMessage() for record in caplog.records if record.levelno == logging.WARNING]
    assert len(warnings) == 1
    assert "nice value" in warnings[0] and "5" in warnings[0]
    assert libc.calls == [(251, 1, 0, _ioprio(BEST_EFFORT_CLASS, 7))]


@pytest.mark.parametrize(("io_class", "setting"), [("idle", "idle"), ("best-effort", "best-effort level 7")])
def test_rejected_io_priority_logs_a_warning_naming_the_setting(nice_calls, libc, ionice_runs, caplog, io_class, setting):
    libc.err = errno.EPERM

    with caplog.at_level(logging.WARNING, logger=priority.__name__):
        priority.apply_priority(io_class=io_class)

    warnings = [record.getMessage() for record in caplog.records if record.levelno == logging.WARNING]
    assert len(warnings) == 1
    assert "IO priority" in warnings[0] and setting in warnings[0]
    # A permission refusal would be refused by ionice too.
    assert ionice_runs == []
    assert nice_calls == [(os.PRIO_PROCESS, 0, 10)]


def test_failing_ionice_fallback_logs_a_warning_and_continues(monkeypatch, nice_calls, ionice_runs, caplog):
    monkeypatch.setattr(priority.platform, "machine", lambda: "riscv64")
    ionice_runs.returncode = 1
    ionice_runs.stderr = b"ionice: ioprio_set failed: Operation not permitted"

    with caplog.at_level(logging.WARNING, logger=priority.__name__):
        priority.apply_priority(io_class="idle")

    warnings = [record.getMessage() for record in caplog.records if record.levelno == logging.WARNING]
    assert len(warnings) == 1
    assert "IO priority" in warnings[0] and "idle" in warnings[0]
    assert "Operation not permitted" in warnings[0]


def test_missing_ionice_binary_logs_a_warning_and_continues(monkeypatch, nice_calls, caplog):
    monkeypatch.setattr(priority.platform, "machine", lambda: "riscv64")

    def missing(argv, **kwargs):
        raise FileNotFoundError(errno.ENOENT, "No such file or directory", argv[0])

    monkeypatch.setattr(priority.subprocess, "run", missing)

    with caplog.at_level(logging.WARNING, logger=priority.__name__):
        priority.apply_priority()

    warnings = [record.getMessage() for record in caplog.records if record.levelno == logging.WARNING]
    assert len(warnings) == 1
    assert "best-effort level 7" in warnings[0]
