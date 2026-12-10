"""CPU and IO priority helpers for the Background_Worker.

Children (Downloader, Converter) inherit both settings, so the worker only
lowers its own priority once at startup.
"""
from __future__ import annotations

import ctypes
import errno
import logging
import os
import platform
import subprocess
from typing import List, Optional

from config.settings import DEFAULT_WORKER_IO_CLASS, DEFAULT_WORKER_NICE

logger = logging.getLogger(__name__)

IO_CLASS_IDLE = "idle"
BEST_EFFORT_LEVEL = 7

# Values from linux/ioprio.h.
_IOPRIO_CLASS_SHIFT = 13
_IOPRIO_CLASS_BE = 2
_IOPRIO_CLASS_IDLE = 3
_IOPRIO_WHO_PROCESS = 1

# The syscall number differs per architecture and libc exposes no wrapper.
_IOPRIO_SET_NR = {
    "x86_64": 251,
    "amd64": 251,
    "i386": 289,
    "i686": 289,
    "aarch64": 30,
    "arm64": 30,
    "armv7l": 314,
    "armv6l": 314,
}

_IONICE_TIMEOUT_SECONDS = 10


class _SyscallUnavailable(Exception):
    """The ioprio_set syscall cannot be reached on this platform."""


def _ioprio_syscall(ioprio_class: int, level: int) -> None:
    nr = _IOPRIO_SET_NR.get(platform.machine().lower())
    if nr is None:
        raise _SyscallUnavailable("unknown architecture")
    try:
        libc = ctypes.CDLL(None, use_errno=True)
        syscall = libc.syscall
    except (OSError, AttributeError) as exc:
        raise _SyscallUnavailable(str(exc)) from exc
    value = (ioprio_class << _IOPRIO_CLASS_SHIFT) | level
    if syscall(nr, _IOPRIO_WHO_PROCESS, 0, value) != 0:
        err = ctypes.get_errno()
        if err == errno.ENOSYS:
            raise _SyscallUnavailable(os.strerror(err))
        raise OSError(err, os.strerror(err))


def _ionice_argv(ioprio_class: int, level: Optional[int], pid: int) -> List[str]:
    argv = ["ionice", "-c", str(ioprio_class)]
    if level is not None:
        argv += ["-n", str(level)]
    argv += ["-p", str(pid)]
    return argv


def _run_ionice(argv: List[str]) -> None:
    try:
        result = subprocess.run(
            argv,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            timeout=_IONICE_TIMEOUT_SECONDS,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        raise OSError(errno.ETIMEDOUT, "ionice timed out") from exc
    if result.returncode != 0:
        detail = (result.stderr or b"").decode("utf-8", "replace").strip()
        raise OSError(f"ionice exited with status {result.returncode}: {detail}")


def _set_ioprio(ioprio_class: int, level: Optional[int]) -> None:
    try:
        _ioprio_syscall(ioprio_class, 0 if level is None else level)
    except _SyscallUnavailable:
        _run_ionice(_ionice_argv(ioprio_class, level, os.getpid()))


def set_ioprio_best_effort(level: int = BEST_EFFORT_LEVEL) -> None:
    """Set the best-effort IO class at ``level``; raises OSError when rejected."""
    _set_ioprio(_IOPRIO_CLASS_BE, level)


def set_ioprio_idle() -> None:
    """Set the idle IO class; raises OSError when rejected."""
    _set_ioprio(_IOPRIO_CLASS_IDLE, None)


def apply_priority(nice: int = DEFAULT_WORKER_NICE, io_class: str = DEFAULT_WORKER_IO_CLASS) -> None:
    """Lower this process's CPU and IO priority, warning and continuing on rejection."""
    try:
        os.setpriority(os.PRIO_PROCESS, 0, nice)
    except OSError as exc:
        logger.warning("could not set nice value to %s: %s", nice, exc)

    idle = (io_class or "").strip().lower() == IO_CLASS_IDLE
    setting = "idle" if idle else f"best-effort level {BEST_EFFORT_LEVEL}"
    try:
        if idle:
            set_ioprio_idle()
        else:
            set_ioprio_best_effort(BEST_EFFORT_LEVEL)
    except OSError as exc:
        logger.warning("could not set IO priority to %s: %s", setting, exc)
