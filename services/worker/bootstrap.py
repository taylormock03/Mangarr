"""Builds the Background_Worker's services and hands them to the runner."""
from __future__ import annotations

import importlib
import logging
import pkgutil
from typing import Optional

from config.paths import DataDirectoryError, database_path, ensure_data_dir
from config.settings import Settings, load_settings
from services import db_backup, file_registration
from services.converter import CalibreConverter
from services.database_utils import init_db
from services.download_manager import DownloadManager
from services.downloader_runner import DownloaderRunner
from services.errors import StartupError
from services.interfaces import WorkerContext
from services.mangadex_client import MangaDexClient
from services.migration_runner import assert_schema_current
from services.scheduler import Scheduler
from services.settings_service import ensure_library_root
from services.update_checker import UpdateChecker
from services.worker import handlers, runner

logger = logging.getLogger(__name__)

SETTINGS_RELOAD_MODULE = "services.worker.settings_reload"


def import_handlers() -> None:
    """Import every handler module and the settings reloader so each one registers itself."""
    for module in pkgutil.iter_modules(handlers.__path__):
        importlib.import_module(f"{handlers.__name__}.{module.name}")
    importlib.import_module(SETTINGS_RELOAD_MODULE)


def build_context(config: Settings) -> WorkerContext:
    client = MangaDexClient(role="worker")
    download_manager = DownloadManager()
    update_checker = UpdateChecker(client, download_manager)
    return WorkerContext(
        config=config,
        mangadex_client=client,
        download_manager=download_manager,
        downloader=DownloaderRunner(),
        converter=CalibreConverter(config.data_dir, mangadex_client=client),
        file_registrar=file_registration,
        update_checker=update_checker,
        scheduler=Scheduler(update_checker),
    )


async def close_mangadex_client(ctx: WorkerContext) -> None:
    await ctx.mangadex_client.aclose()


def run(config: Optional[Settings] = None) -> int:
    """Start the Background_Worker and return its exit code."""
    # Imported here because app.security loads the web package, which only this step needs.
    from app.security import install_log_redaction

    config = config or load_settings()
    try:
        data_dir = ensure_data_dir(config.data_dir)
        # A worker the Supervisor restarts during a restore must not open the half-restored database.
        db_backup.wait_while_restoring(data_dir)
        session_factory = init_db(database_path(data_dir))
        assert_schema_current(session_factory.kw["bind"])
        ensure_library_root(session_factory, data_dir)
    except (DataDirectoryError, StartupError) as exc:
        logger.error("Background_Worker cannot start: %s", exc)
        return runner.EXIT_STARTUP_FAILED
    install_log_redaction()
    import_handlers()
    # Closed after the stop, so neither a running download nor an interrupted update check sees a closed client.
    return runner.run(build_context(config), after_stop=close_mangadex_client)
