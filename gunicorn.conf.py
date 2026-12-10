"""Gunicorn settings for the Mangarr Web_Process."""
import os
import sys

# Gunicorn execs this file on its own, so the project root may not be importable yet.
_ROOT = os.path.dirname(os.path.abspath(__file__))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from config.settings import load_settings  # noqa: E402

_settings = load_settings()

wsgi_app = "main:create_web_app()"
worker_class = "uvicorn_worker.UvicornWorker"
workers = _settings.web_workers
bind = f"0.0.0.0:{_settings.port}"

# Must finish before the Supervisor kills its children at 8 s, inside the 10 s container stop limit.
graceful_timeout = 7
