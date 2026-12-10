"""Live App_Settings reload for the Background_Worker, driven by the settings revision."""
from __future__ import annotations

import logging
from typing import Any, Optional

from sqlalchemy.orm import sessionmaker

from services.database_utils import read_settings_snapshot, run_write
from services.errors import DatabaseBusyError
from services.interfaces import SettingsSnapshot
from services.worker import registry

logger = logging.getLogger(__name__)


class SettingsReloader:
    """Keeps the last loaded App_Settings and reloads them when the stored revision is higher."""

    def __init__(self, session_factory: Optional[sessionmaker] = None) -> None:
        self._session_factory = session_factory
        self._loaded: Optional[SettingsSnapshot] = None

    @property
    def loaded(self) -> Optional[SettingsSnapshot]:
        return self._loaded

    def reset(self) -> None:
        self._loaded = None

    def load(self, ctx: Any = None) -> Optional[SettingsSnapshot]:
        """Record the stored settings as loaded, without rescheduling or notifying anyone."""
        snapshot = self._read()
        if snapshot is not None:
            self._loaded = snapshot
        return snapshot

    def reload_if_revision_changed(self, ctx: Any, now: Any = None) -> bool:
        """Poll hook: return whether a higher stored revision was found and loaded."""
        if self._loaded is None:
            # Nothing loaded yet means nothing to compare against, so this read becomes the baseline.
            self.load(ctx)
            return False
        new = self._read()
        if new is None or new.revision <= self._loaded.revision:
            return False
        old = self._loaded
        if new.check_interval != old.check_interval:
            try:
                ctx.scheduler.reschedule(new.check_interval)
            except Exception:
                # Keeping the old snapshot makes the next poll retry the reschedule.
                logger.exception("Could not reschedule the Update_Checker to every %s hours", new.check_interval)
                return False
        self._loaded = new
        logger.info("App_Settings reloaded at revision %s", new.revision)
        try:
            registry.notify_settings_changed(old, new)
        except Exception:
            # A failing listener must not stop the poll loop; the new settings are already loaded.
            logger.exception("A settings listener failed after the reload to revision %s", new.revision)
        return True

    def _read(self) -> Optional[SettingsSnapshot]:
        try:
            # run_write because the read inserts the default row on a fresh database.
            return run_write(read_settings_snapshot, self._session_factory)
        except DatabaseBusyError:
            # The next poll reads again, so a busy database only delays the reload.
            logger.warning("Could not read the App_Settings revision: the database is busy")
            return None


reloader = SettingsReloader()

registry.register_startup_recovery(reloader.load)
registry.register_poll_hook(reloader.reload_if_revision_changed)
