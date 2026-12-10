"""Recording stand-in for ``asyncio.create_subprocess_exec``."""
from __future__ import annotations

import asyncio
import itertools
import signal
from collections import deque
from dataclasses import dataclass
from typing import Any


@dataclass
class ProcessScript:
    returncode: int = 0
    stdout: bytes = b""
    stderr: bytes = b""
    # Keep running until terminate() or kill(), for timeout and cancellation tests.
    hang: bool = False


_pids = itertools.count(40000)


def _stream(data: bytes) -> asyncio.StreamReader:
    reader = asyncio.StreamReader()
    reader.feed_data(data)
    reader.feed_eof()
    return reader


class FakeProcess:
    """Mimics the parts of ``asyncio.subprocess.Process`` the runners use."""

    def __init__(self, argv: list[Any], kwargs: dict[str, Any], script: ProcessScript) -> None:
        self.argv = argv
        self.kwargs = kwargs
        self.script = script
        self.pid = next(_pids)
        self.returncode: int | None = None
        self.stdin = None
        self.stdout = _stream(script.stdout)
        self.stderr = _stream(script.stderr)
        self.signals: list[int] = []
        self._exited = asyncio.Event()

    async def wait(self) -> int:
        if not self.script.hang and self.returncode is None:
            self._exit(self.script.returncode)
        await self._exited.wait()
        return self.returncode

    async def communicate(self, input: bytes | None = None) -> tuple[bytes, bytes]:
        await self.wait()
        return await self.stdout.read(), await self.stderr.read()

    def send_signal(self, sig: int) -> None:
        if self.returncode is not None:
            raise ProcessLookupError(self.pid)
        self.signals.append(sig)
        # A killed process reports the negated signal, as asyncio does on POSIX.
        self._exit(-sig)

    def terminate(self) -> None:
        self.send_signal(signal.SIGTERM)

    def kill(self) -> None:
        self.send_signal(signal.SIGKILL)

    def _exit(self, returncode: int) -> None:
        self.returncode = returncode
        self._exited.set()


class SubprocessRecorder:
    """Records each call and hands back a FakeProcess driven by the next queued script."""

    def __init__(self) -> None:
        self.processes: list[FakeProcess] = []
        self.default = ProcessScript()
        self._scripts: deque[ProcessScript] = deque()

    def queue(self, **script: Any) -> ProcessScript:
        queued = ProcessScript(**script)
        self._scripts.append(queued)
        return queued

    @property
    def calls(self) -> list[list[Any]]:
        return [process.argv for process in self.processes]

    async def create_subprocess_exec(self, program: Any, *args: Any, **kwargs: Any) -> FakeProcess:
        script = self._scripts.popleft() if self._scripts else self.default
        process = FakeProcess([program, *args], kwargs, script)
        self.processes.append(process)
        return process
