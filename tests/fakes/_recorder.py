"""Call recording and error injection shared by the fakes."""
from __future__ import annotations

from typing import Any


class Recorder:
    def __init__(self) -> None:
        # (method name, arguments) in call order, so tests can assert on sequence as well as content.
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.errors: dict[str, BaseException] = {}

    def fail(self, method: str, error: BaseException) -> None:
        """Make every later call to ``method`` raise ``error`` until ``clear_failure`` is called."""
        self.errors[method] = error

    def clear_failure(self, method: str) -> None:
        self.errors.pop(method, None)

    def calls_to(self, method: str) -> list[dict[str, Any]]:
        return [args for name, args in self.calls if name == method]

    def _record(self, method: str, **args: Any) -> None:
        self.calls.append((method, args))
        error = self.errors.get(method)
        if error is not None:
            raise error
