"""Command-line entrypoint: ``python main.py [supervise|web|worker|migrate]``, ``supervise`` by default."""
from __future__ import annotations

import logging
import sys
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, Optional, Sequence

COMMANDS = ("supervise", "web", "worker", "migrate")
DEFAULT_COMMAND = "supervise"
EXIT_USAGE = 2
GUNICORN_CONFIG = Path(__file__).resolve().parent / "gunicorn.conf.py"
LOG_FORMAT = "%(asctime)s %(levelname)s [%(process)d] %(name)s: %(message)s"

logger = logging.getLogger("mangarr")


def configure_logging() -> None:
    logging.basicConfig(level=logging.INFO, format=LOG_FORMAT)


def _close_client_on_shutdown(app: Any, client: Any) -> None:
    inner = app.router.lifespan_context

    @asynccontextmanager
    async def lifespan(asgi_app: Any):
        try:
            async with inner(asgi_app) as state:
                yield state
        finally:
            await client.aclose()

    app.router.lifespan_context = lifespan


def create_web_app() -> Any:
    """Build the Web_App for one Web_Worker; Gunicorn calls this in every worker process."""
    # Imported here so the Supervisor and the migrate step never load the web stack.
    from gunicorn.arbiter import Arbiter

    from app import create_app
    from app.auth import check_bcrypt_available
    from app.security import load_or_create_secret_key
    from config.paths import DataDirectoryError, database_path, ensure_data_dir
    from config.settings import load_settings
    from services import worker_requests
    from services.cover_cache import CoverCache
    from services.database_utils import init_db
    from services.download_manager import DownloadManager
    from services.errors import StartupError
    from services.interfaces import AppServices
    from services.mangadex_client import MangaDexClient
    from services.migration_runner import assert_schema_current
    from services.settings_service import ensure_library_root

    config = load_settings()
    try:
        data_dir = ensure_data_dir(config.data_dir)
        check_bcrypt_available()
        session_factory = init_db(database_path(data_dir))
        assert_schema_current(session_factory.kw["bind"])
        secret_key = load_or_create_secret_key(data_dir)
        ensure_library_root(session_factory, data_dir)
    except (DataDirectoryError, StartupError) as exc:
        logger.error("Web_Worker cannot start: %s", exc)
        # Any other exit code makes Gunicorn respawn a worker that would fail the same way.
        raise SystemExit(Arbiter.WORKER_BOOT_ERROR) from exc

    client = MangaDexClient(role="web", web_worker_count=config.web_workers)
    services = AppServices(
        mangadex_client=client,
        cover_cache=CoverCache(client, data_dir),
        download_queue=DownloadManager(),
        worker_requests=worker_requests,
    )
    app = create_app(config, services, secret_key=secret_key)
    _close_client_on_shutdown(app, client)
    return app


def run_gunicorn() -> int:
    from gunicorn import util
    from gunicorn.app.base import Application

    class WebServer(Application):
        # Only gunicorn.conf.py configures the server, so argv meant for main.py never reaches Gunicorn.
        def load_config(self) -> None:
            self.load_config_from_file(str(GUNICORN_CONFIG))

        def load(self) -> Any:
            return util.import_app(self.cfg.wsgi_app)

    WebServer(prog="mangarr web").run()
    return 0


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = list(sys.argv if argv is None else argv)
    command = args[1] if len(args) > 1 else DEFAULT_COMMAND
    if command not in COMMANDS:
        print(f"usage: python main.py [{'|'.join(COMMANDS)}]", file=sys.stderr)
        return EXIT_USAGE
    configure_logging()
    if command == "supervise":
        from services import supervisor

        return supervisor.run()
    if command == "migrate":
        from services import migration_runner

        return migration_runner.run()
    if command == "worker":
        from services.worker import bootstrap

        return bootstrap.run()
    return run_gunicorn()


if __name__ == "__main__":
    sys.exit(main())
