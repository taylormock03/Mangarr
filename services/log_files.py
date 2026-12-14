"""Rotating log files for the Supervisor, the Web_Process and the Background_Worker.

Standard library only: the Supervisor and the migrate step load this before anything else.
"""
from __future__ import annotations

import fcntl
import logging
import logging.handlers
import os
import re
import sqlite3
import threading
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable, Iterator, Optional, Union

from config.log_settings import (
    DEFAULT_LOG_FILE_COUNT,
    DEFAULT_LOG_LEVEL,
    DEFAULT_LOG_MAX_SIZE_MB,
    LOG_FILE_COUNT_MAX,
    LOG_FILE_COUNT_MIN,
    LOG_MAX_SIZE_MB_MAX,
    LOG_MAX_SIZE_MB_MIN,
)
from config.paths import database_path, log_dir

PathLike = Union[str, Path]

LOG_FORMAT = "%(asctime)s %(levelname)s [%(process)d] %(name)s: %(message)s"

PROCESS_SUPERVISOR = "supervisor"
PROCESS_WEB = "web"
PROCESS_WORKER = "worker"
PROCESSES = (PROCESS_SUPERVISOR, PROCESS_WEB, PROCESS_WORKER)

LEVELS = {
    "error": logging.ERROR,
    "warning": logging.WARNING,
    "info": logging.INFO,
    "verbose": logging.DEBUG,
}
SETTINGS_POLL_SECONDS = 5
MEGABYTE = 1024 * 1024

_RECORD_RE = re.compile(r"^(\d{4}-\d\d-\d\d \d\d:\d\d:\d\d,\d{3}) ([A-Z]+) \[(\d+)\] ([^:]+): (.*)$")


def log_file_path(data_dir: PathLike, process: str) -> Path:
    if process not in PROCESSES:
        raise ValueError(f"Unknown process for a log file: {process!r}")
    return log_dir(data_dir) / f"{process}.log"


class SharedRotatingFileHandler(logging.handlers.RotatingFileHandler):
    """Rotating file handler that several processes can write to at once.

    Gunicorn's workers share web.log, and the migrate step shares supervisor.log with the Supervisor,
    so every write and rotation happens under an exclusive lock on ``<file>.lock``.
    """

    def __init__(self, filename: PathLike, max_bytes: int, backup_count: int) -> None:
        super().__init__(
            filename, maxBytes=max_bytes, backupCount=backup_count, encoding="utf-8", delay=True
        )
        self.lock_path = self.baseFilename + ".lock"
        self._lock_fd: Optional[int] = None
        self._lock_pid: Optional[int] = None

    def _lock_descriptor(self) -> int:
        pid = os.getpid()
        if self._lock_fd is None or self._lock_pid != pid:
            # flock belongs to the open file description, which a forked child shares with its parent.
            if self._lock_fd is not None:
                os.close(self._lock_fd)
            os.makedirs(os.path.dirname(self.baseFilename), exist_ok=True)
            self._lock_fd = os.open(self.lock_path, os.O_RDWR | os.O_CREAT, 0o644)
            self._lock_pid = pid
        return self._lock_fd

    @contextmanager
    def file_lock(self) -> Iterator[None]:
        fd = self._lock_descriptor()
        fcntl.flock(fd, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)

    def _open(self):  # type: ignore[no-untyped-def]
        # The log folder may have been removed while the process runs.
        os.makedirs(os.path.dirname(self.baseFilename), exist_ok=True)
        return super()._open()

    def _reopen_if_moved(self) -> None:
        if self.stream is None:
            return
        try:
            on_disk = os.stat(self.baseFilename)
            open_file = os.fstat(self.stream.fileno())
            moved = (on_disk.st_dev, on_disk.st_ino) != (open_file.st_dev, open_file.st_ino)
        except OSError:
            # A missing path means it was rotated; some mounts (WSL's DrvFs) also fail fstat on a renamed file.
            moved = True
        if moved:
            # Another process rotated the file; keep writing to the current one, not the renamed copy.
            self.stream.close()
            self.stream = None  # type: ignore[assignment]

    def shouldRollover(self, record: logging.LogRecord) -> bool:
        if self.stream is None:
            self.stream = self._open()
        if self.maxBytes <= 0:
            return False
        # Other processes append to the same file, so its size is the end of the file, not this stream's position.
        size = self.stream.seek(0, os.SEEK_END)
        # Rotating an empty file would only push a full one out.
        if size == 0:
            return False
        return size + len(self.format(record).encode("utf-8")) + 1 >= self.maxBytes

    def emit(self, record: logging.LogRecord) -> None:
        try:
            with self.file_lock():
                self._reopen_if_moved()
                super().emit(record)
        except Exception:
            self.handleError(record)

    def doRollover(self) -> None:
        if self.backupCount > 0:
            super().doRollover()
        else:
            # A single kept file starts over instead of growing without limit.
            if self.stream:
                self.stream.close()
                self.stream = None  # type: ignore[assignment]
            try:
                os.truncate(self.baseFilename, 0)
            except FileNotFoundError:
                pass
        self.remove_extra_files()

    def remove_extra_files(self) -> None:
        """Delete rotated files beyond the kept count, left behind when the count was lowered."""
        for index in range(max(self.backupCount, 0) + 1, LOG_FILE_COUNT_MAX):
            try:
                os.remove(f"{self.baseFilename}.{index}")
            except FileNotFoundError:
                pass

    def set_limits(self, max_bytes: int, backup_count: int) -> None:
        self.acquire()
        try:
            self.maxBytes = max_bytes
            self.backupCount = backup_count
            with self.file_lock():
                self.remove_extra_files()
        finally:
            self.release()

    def close(self) -> None:
        self.acquire()
        try:
            if self._lock_fd is not None and self._lock_pid == os.getpid():
                os.close(self._lock_fd)
            self._lock_fd = None
            self._lock_pid = None
        finally:
            self.release()
        super().close()


@dataclass(frozen=True)
class LogSettings:
    revision: int
    level: str
    max_size_mb: int
    file_count: int


def _whole(value: object, low: int, high: int) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and low <= value <= high


def read_log_settings(db_path: PathLike) -> Optional[LogSettings]:
    """Read the stored log settings, or None when they cannot be read or are not usable."""
    path = Path(db_path).expanduser().resolve()
    if not path.is_file():
        return None
    try:
        # Read-only, so a process that only watches its log settings never creates or changes the database.
        connection = sqlite3.connect(f"{path.as_uri()}?mode=ro", uri=True, timeout=1)
    except sqlite3.Error:
        return None
    try:
        row = connection.execute(
            "SELECT revision, log_level, log_max_size_mb, log_file_count FROM app_settings WHERE id = 1"
        ).fetchone()
    except sqlite3.Error:
        # The migrate step and a new install run before the log columns exist.
        return None
    finally:
        connection.close()
    if row is None:
        return None
    revision, level, max_size_mb, file_count = row
    if not isinstance(revision, int) or level not in LEVELS:
        return None
    if not _whole(max_size_mb, LOG_MAX_SIZE_MB_MIN, LOG_MAX_SIZE_MB_MAX):
        return None
    if not _whole(file_count, LOG_FILE_COUNT_MIN, LOG_FILE_COUNT_MAX):
        return None
    return LogSettings(revision, level, max_size_mb, file_count)


_installed: dict[str, "ProcessLogging"] = {}
_install_lock = threading.Lock()
_fork_hook_registered = False


class ProcessLogging:
    """One process's log file handler and the watcher that keeps it in line with the stored settings."""

    def __init__(self, process: str, data_dir: PathLike, logger: logging.Logger, poll_seconds: float) -> None:
        self.process = process
        self.path = log_file_path(data_dir, process)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._db_path = database_path(data_dir)
        self._logger = logger
        self._change_logger = logger.getChild(__name__)
        self._previous_level = logger.level
        self._poll_seconds = poll_seconds
        self._stop: Optional[threading.Event] = None
        self._thread: Optional[threading.Thread] = None
        self._closed = False

        self._stored = read_log_settings(self._db_path)
        if self._stored is not None:
            level, max_size_mb, file_count = self._stored.level, self._stored.max_size_mb, self._stored.file_count
        else:
            level, max_size_mb, file_count = DEFAULT_LOG_LEVEL, DEFAULT_LOG_MAX_SIZE_MB, DEFAULT_LOG_FILE_COUNT
        self.handler = SharedRotatingFileHandler(self.path, max_size_mb * MEGABYTE, file_count - 1)
        self.handler.setFormatter(logging.Formatter(LOG_FORMAT))
        self.level, self.max_size_mb, self.file_count = level, max_size_mb, file_count
        self._set_level(level)
        self.handler.set_limits(max_size_mb * MEGABYTE, file_count - 1)
        logger.addHandler(self.handler)

    def _set_level(self, level: str) -> None:
        value = LEVELS[level]
        self._logger.setLevel(value)
        self.handler.setLevel(value)

    def apply(self, level: str, max_size_mb: int, file_count: int) -> bool:
        """Change the level, file size and file count in place; return whether anything changed."""
        if level not in LEVELS:
            raise ValueError(f"Unknown log level: {level!r}")
        if (level, max_size_mb, file_count) == (self.level, self.max_size_mb, self.file_count):
            return False
        self.handler.set_limits(max_size_mb * MEGABYTE, file_count - 1)
        self.level, self.max_size_mb, self.file_count = level, max_size_mb, file_count
        message = "Log settings changed: level %s, %d MB per file, %d files"
        # Logged on whichever side of the level change still lets an info line through.
        if LEVELS[level] > logging.INFO:
            self._change_logger.info(message, level, max_size_mb, file_count)
            self._set_level(level)
        else:
            self._set_level(level)
            self._change_logger.info(message, level, max_size_mb, file_count)
        return True

    def refresh(self) -> bool:
        """Apply the stored settings when they differ from the last ones read; return whether they did."""
        stored = read_log_settings(self._db_path)
        if stored is None or stored == self._stored:
            return False
        self._stored = stored
        self.apply(stored.level, stored.max_size_mb, stored.file_count)
        return True

    def start_watcher(self) -> None:
        if self._closed or (self._thread is not None and self._thread.is_alive()):
            return
        self._stop = threading.Event()
        self._thread = threading.Thread(
            target=self._watch, args=(self._stop,), name=f"log-settings-{self.process}", daemon=True
        )
        self._thread.start()

    def _watch(self, stop: threading.Event) -> None:
        while not stop.wait(self._poll_seconds):
            try:
                self.refresh()
            except Exception:
                # The watcher must outlive a bad read; the next poll tries again.
                pass

    def _after_fork_in_child(self) -> None:
        # Threads do not survive a fork, so a Gunicorn worker needs a watcher of its own.
        if self._stop is not None and not self._closed:
            self._thread = None
            self.start_watcher()

    def close(self) -> None:
        self._closed = True
        if self._stop is not None:
            self._stop.set()
        if self._thread is not None and self._thread is not threading.current_thread():
            self._thread.join(timeout=1)
        self._logger.removeHandler(self.handler)
        self.handler.close()
        self._logger.setLevel(self._previous_level)
        with _install_lock:
            if _installed.get(self._logger.name) is self:
                del _installed[self._logger.name]


def _restart_watchers_after_fork() -> None:
    global _install_lock
    # The parent's lock may have been held by another thread at the moment of the fork.
    _install_lock = threading.Lock()
    for instance in list(_installed.values()):
        instance._after_fork_in_child()


def install(
    process: str,
    data_dir: PathLike,
    *,
    logger: Optional[logging.Logger] = None,
    poll_seconds: float = SETTINGS_POLL_SECONDS,
    start_watcher: bool = True,
) -> ProcessLogging:
    """Add the process's log file to ``logger`` (the root logger by default) and keep it configured."""
    global _fork_hook_registered
    target = logger if logger is not None else logging.getLogger()
    with _install_lock:
        existing = _installed.get(target.name)
        if existing is not None:
            return existing
        instance = ProcessLogging(process, data_dir, target, poll_seconds)
        _installed[target.name] = instance
        if not _fork_hook_registered:
            os.register_at_fork(after_in_child=_restart_watchers_after_fork)
            _fork_hook_registered = True
    if start_watcher:
        instance.start_watcher()
    return instance


def installed(logger: Optional[logging.Logger] = None) -> Optional[ProcessLogging]:
    """Return the log file set up for ``logger`` (the root logger by default), if any."""
    target = logger if logger is not None else logging.getLogger()
    return _installed.get(target.name)


@dataclass(frozen=True)
class LogLine:
    time: str
    level: str
    pid: int
    logger: str
    # Includes the record's continuation lines, such as a traceback.
    message: str


def _read_tail(path: Path, max_bytes: int) -> Optional[tuple[bytes, bool]]:
    """Return up to ``max_bytes`` from the end of ``path`` and whether the limit cut it short."""
    try:
        with open(path, "rb") as handle:
            size = handle.seek(0, os.SEEK_END)
            start = max(0, size - max_bytes)
            # One byte more shows whether the limit falls on a line start.
            handle.seek(max(0, start - 1))
            data = handle.read()
    except OSError:
        return None
    if start > 0:
        # Drop the line the byte limit cut through, or just the newline before an intact one.
        newline = data.find(b"\n")
        data = data[newline + 1 :] if newline >= 0 else b""
    return data, start > 0


def _wanted(name: str, loggers: Optional[tuple[str, ...]]) -> bool:
    if loggers is None:
        return True
    return any(name == wanted or name.startswith(wanted + ".") for wanted in loggers)


def read_recent(
    data_dir: PathLike,
    process: str,
    *,
    loggers: Optional[Iterable[str]] = None,
    limit: int = 50,
    max_bytes: int = MEGABYTE,
) -> list[LogLine]:
    """Return the newest ``limit`` records of a process's log files, oldest first.

    Reads at most ``max_bytes`` from the end of the current file and its rotated copies, and keeps
    records whose logger is one of ``loggers`` or a child of one (all records when None).
    """
    if limit <= 0 or max_bytes <= 0:
        return []
    base = log_file_path(data_dir, process)
    wanted = None if loggers is None else tuple(loggers)
    chunks: list[bytes] = []
    remaining = max_bytes
    # A rotation leaves no current file until the next write, so a missing file does not end the search.
    for index in range(LOG_FILE_COUNT_MAX):
        if remaining <= 0:
            break
        path = base if index == 0 else Path(f"{base}.{index}")
        tail = _read_tail(path, remaining)
        if tail is None:
            continue
        data, cut = tail
        chunks.append(data)
        if cut:
            break
        remaining -= len(data)
    text = b"".join(reversed(chunks)).decode("utf-8", errors="replace")

    records: list[tuple[str, str, int, str, list[str]]] = []
    for line in text.splitlines():
        match = _RECORD_RE.match(line)
        if match:
            time, level, pid, name, message = match.groups()
            records.append((time, level, int(pid), name, [message]))
        elif records:
            records[-1][4].append(line)
    lines = [
        LogLine(time, level, pid, name, "\n".join(parts))
        for time, level, pid, name, parts in records
        if _wanted(name, wanted)
    ]
    return lines[-limit:]
