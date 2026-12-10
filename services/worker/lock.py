"""Worker_Lock: an exclusive file lock that keeps a single Background_Worker running."""
from __future__ import annotations

import fcntl
import os
from contextlib import contextmanager
from typing import Iterator

from config.paths import PathLike, worker_lock_path


@contextmanager
def worker_lock(data_dir: PathLike) -> Iterator[bool]:
    """Try to take the Worker_Lock without blocking; yield whether it was acquired.

    The lock is released when the block exits, including on an exception.
    """
    path = worker_lock_path(data_dir)
    # The lock follows the open file description, so the fd stays open for the whole block
    # and the kernel drops the lock if the process dies without reaching the release.
    fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_CLOEXEC, 0o644)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            yield False
            return
        try:
            yield True
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        # The file is left in place: unlinking it would let a newcomer lock a fresh inode
        # while another process still holds the old one.
        os.close(fd)
