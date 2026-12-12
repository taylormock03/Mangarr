"""Device-copy Worker_Requests: convert a Library file into a user's preferred format for Save to device."""
from __future__ import annotations

import asyncio
import logging
from typing import Any, Optional, Set

from models.models import AppSettings, Volume
from services import device_copy, worker_requests
from services.database_utils import session_scope
from services.errors import ConversionError
from services.worker import registry

logger = logging.getLogger(__name__)

COPY_READY_MESSAGE = "The {label} copy is ready."
COPY_FAILED_MESSAGE = "The {label} copy could not be made: {error}"
COPY_ERROR_MESSAGE = "The {label} copy could not be made. The worker log has the details."
NO_FILE_MESSAGE = "The volume has no file in the Library."

# The event loop keeps only weak references to tasks, so a conversion could be collected mid-run.
_runs: Set["asyncio.Task[None]"] = set()
_lock: Optional[asyncio.Lock] = None
_lock_loop: Optional[asyncio.AbstractEventLoop] = None


def _conversion_lock() -> asyncio.Lock:
    global _lock, _lock_loop
    loop = asyncio.get_running_loop()
    # A lock is bound to the loop it is used on, and each worker run (or test) has its own loop.
    if _lock is None or _lock_loop is not loop:
        _lock, _lock_loop = asyncio.Lock(), loop
    return _lock


def _now(ctx: Any):
    clock = getattr(ctx, "clock", None)
    return clock.now() if clock is not None else None


def _source(volume_id: int) -> tuple[Optional[str], Optional[str]]:
    with session_scope() as session:
        volume = session.get(Volume, volume_id)
        settings = session.get(AppSettings, 1)
        return (
            settings.library_root if settings is not None else None,
            volume.file_path if volume is not None else None,
        )


def _sweep(data_dir: Any) -> None:
    try:
        removed = device_copy.sweep(data_dir)
    except Exception:
        # Old copies only take up space, so a failed cleanup must not stop a conversion or the worker.
        logger.exception("Could not clean up old device copies")
        return
    if removed:
        logger.info("Removed %d old device cop%s", removed, "y" if removed == 1 else "ies")


async def _make_copy(volume_id: int, fmt: str, ctx: Any) -> tuple[str, str]:
    label = device_copy.label(fmt)
    library_root, file_path = _source(volume_id)
    source = device_copy.library_file(library_root, file_path)
    if source is None:
        return worker_requests.STATE_FAILED, NO_FILE_MESSAGE
    # From the file as it is now, so a file replaced since the request gets a copy of the new version.
    fingerprint = device_copy.fingerprint(file_path, source.stat())
    data_dir = ctx.config.data_dir
    output = device_copy.copy_path(data_dir, volume_id, fingerprint, fmt)
    if output.is_file():
        return worker_requests.STATE_COMPLETED, COPY_READY_MESSAGE.format(label=label)
    _sweep(data_dir)
    try:
        await ctx.converter.convert_copy(source, fmt, output)
    except ConversionError as exc:
        return worker_requests.STATE_FAILED, COPY_FAILED_MESSAGE.format(label=label, error=exc)
    device_copy.discard_stale(data_dir, volume_id, keep=fingerprint)
    return worker_requests.STATE_COMPLETED, COPY_READY_MESSAGE.format(label=label)


async def _run_copy(req: Any, ctx: Any) -> None:
    payload = req.payload or {}
    fmt = device_copy.clean_format(payload.get("format")) or ""
    label = device_copy.label(fmt)
    try:
        if fmt not in device_copy.COPY_TARGET_FORMATS:
            raise ConversionError(f"Unsupported conversion format: {payload.get('format')}")
        volume_id = int(payload["volume_id"])
        # One Calibre run at a time, so copies never compete with each other for the worker's CPU.
        async with _conversion_lock():
            state, message = await _make_copy(volume_id, fmt, ctx)
    except ConversionError as exc:
        state, message = worker_requests.STATE_FAILED, COPY_FAILED_MESSAGE.format(label=label, error=exc)
    except Exception:
        logger.exception("Device-copy request %s failed", req.id)
        state, message = worker_requests.STATE_FAILED, COPY_ERROR_MESSAGE.format(label=label)
    # A cancelled run (worker stopping) leaves the request running, so startup recovery requeues it.
    worker_requests.finish(req, state, message, now=_now(ctx))


def _run_done(task: "asyncio.Task[None]") -> None:
    _runs.discard(task)
    if not task.cancelled() and task.exception() is not None:
        # Recording the result failed; the request stays running until the next worker start.
        logger.error("Could not record the device-copy result", exc_info=task.exception())


def handle_device_copy(req: Any, ctx: Any) -> None:
    """Start the conversion in the background and finish ``req`` when it ends.

    A conversion can take many minutes, and awaiting it here would hold up the poll loop.
    """
    task = asyncio.get_running_loop().create_task(_run_copy(req, ctx))
    _runs.add(task)
    task.add_done_callback(_run_done)


def sweep_on_startup(ctx: Any) -> None:
    """Startup hook: remove the copies a stopped worker left behind and the ones no longer needed."""
    _sweep(ctx.config.data_dir)


def stop(ctx: Any = None) -> None:
    """Shutdown hook: cancel running conversions; Calibre is killed and the requests run again after a restart."""
    for task in list(_runs):
        task.cancel()


registry.register_request_handler(worker_requests.KIND_DEVICE_COPY, handle_device_copy)
registry.register_startup_recovery(sweep_on_startup)
registry.register_shutdown_hook(stop)
