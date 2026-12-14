"""Stops the Background_Worker while an Administrator restores the database.

The worker stops itself and the Supervisor starts it again, so the usual stop and startup paths requeue
interrupted work and read settings and schedule from the restored database.
"""
from __future__ import annotations

import logging
from typing import Any

from services import db_backup
from services.worker import registry

logger = logging.getLogger(__name__)

_announced = False


def stop_for_restore(ctx: Any, now: Any = None) -> bool:
    """Poll hook: ask the worker to stop while a restore is pending; return whether it asked."""
    global _announced
    if not db_backup.restore_pending(ctx.config.data_dir):
        _announced = False
        return False
    if not _announced:
        logger.info("Stopping for a database restore")
        _announced = True
    return registry.request_worker_stop()


registry.register_poll_hook(stop_for_restore)
