"""Handler registry for the Background_Worker.

Each track registers its behaviour from its own module under
``services/worker/handlers/`` at import time; the poll loop and runner
read the registrations back through the accessors below.
"""
from typing import Any, Callable, Dict, List, Optional

_request_handlers: Dict[str, Callable[..., Any]] = {}
_job_handler: Optional[Any] = None
_before_next_job: List[Callable[..., Any]] = []
_poll_hooks: List[Callable[..., Any]] = []
_startup_recovery: List[Callable[..., Any]] = []
_shutdown_hooks: List[Callable[..., Any]] = []
_settings_listeners: List[Callable[..., Any]] = []
_stop_requester: Optional[Callable[[], Any]] = None


def register_request_handler(kind: str, fn: Callable[..., Any]) -> None:
    """Register the handler that processes Worker_Requests of ``kind``."""
    # Two tracks claiming the same kind would silently drop one handler.
    if kind in _request_handlers:
        raise ValueError(f"request handler already registered for kind {kind!r}")
    _request_handlers[kind] = fn


def set_job_handler(handler: Any) -> None:
    """Set the Download_Job handler.

    The handler provides ``is_running``, ``start_next``, ``check_cancel`` and
    ``current_activity``.
    """
    global _job_handler
    _job_handler = handler


def register_before_next_job(fn: Callable[..., Any]) -> None:
    """Register a hook run when no job is running, before the next job starts."""
    _before_next_job.append(fn)


def register_poll_hook(fn: Callable[..., Any]) -> None:
    """Register a hook run on every poll iteration."""
    _poll_hooks.append(fn)


def register_startup_recovery(fn: Callable[..., Any]) -> None:
    """Register a hook run once at worker startup, before polling begins."""
    _startup_recovery.append(fn)


def register_shutdown_hook(fn: Callable[..., Any]) -> None:
    """Register a hook run when the worker receives a stop signal."""
    _shutdown_hooks.append(fn)


def register_settings_listener(fn: Callable[..., Any]) -> None:
    """Register ``fn(old, new)`` to be called after App_Settings are reloaded."""
    _settings_listeners.append(fn)


def notify_settings_changed(old: Any, new: Any) -> None:
    """Call every settings listener with the previous and the reloaded settings."""
    for fn in list(_settings_listeners):
        fn(old, new)


def set_stop_requester(fn: Optional[Callable[[], Any]]) -> None:
    """Set how a hook asks the running worker to stop; None while no worker is running."""
    global _stop_requester
    _stop_requester = fn


def request_worker_stop() -> bool:
    """Ask the running worker to stop; return False when no worker is running in this process."""
    requester = _stop_requester
    if requester is None:
        return False
    requester()
    return True


def get_request_handler(kind: str) -> Optional[Callable[..., Any]]:
    return _request_handlers.get(kind)


def get_job_handler() -> Optional[Any]:
    return _job_handler


def before_next_job_hooks() -> List[Callable[..., Any]]:
    return list(_before_next_job)


def poll_hooks() -> List[Callable[..., Any]]:
    return list(_poll_hooks)


def startup_recovery_hooks() -> List[Callable[..., Any]]:
    return list(_startup_recovery)


def shutdown_hooks() -> List[Callable[..., Any]]:
    return list(_shutdown_hooks)


def clear() -> None:
    """Drop every registration; registrations are process-global, so tests need a reset."""
    global _job_handler, _stop_requester
    _request_handlers.clear()
    _job_handler = None
    _stop_requester = None
    _before_next_job.clear()
    _poll_hooks.clear()
    _startup_recovery.clear()
    _shutdown_hooks.clear()
    _settings_listeners.clear()
