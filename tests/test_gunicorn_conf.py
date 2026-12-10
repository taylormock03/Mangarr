import sys

import pytest
from gunicorn.app.base import Application
from uvicorn_worker import UvicornWorker

from tests.conftest import REPO_ROOT

CONF_PATH = REPO_ROOT / "gunicorn.conf.py"

ENV_VARIABLES = ("MANGARR_PORT", "MANGARR_WEB_WORKERS")


class _ConfigOnlyApp(Application):
    # Skips argv parsing so the file goes through Gunicorn's own loader and validators.
    def __init__(self):
        self.usage = None
        self.prog = None
        self.callable = None
        self.logger = None
        self.load_default_config()

    def init(self, parser, opts, args):
        return None

    def load(self):
        raise AssertionError("the config test never loads an app")


@pytest.fixture
def clean_env(monkeypatch):
    # The developer's shell may export MANGARR_* values that would mask the defaults.
    for name in ENV_VARIABLES:
        monkeypatch.delenv(name, raising=False)
    # Gunicorn registers the exec'd file under this name; drop it so tests stay independent.
    monkeypatch.delitem(sys.modules, "__config__", raising=False)
    return monkeypatch


def load_gunicorn_cfg():
    app = _ConfigOnlyApp()
    app.load_config_from_file(str(CONF_PATH))
    return app.cfg


def test_defaults_when_no_variable_is_set(clean_env):
    cfg = load_gunicorn_cfg()

    assert cfg.workers == 2
    assert cfg.bind == ["0.0.0.0:8000"]
    assert cfg.graceful_timeout == 7


def test_worker_count_and_port_follow_the_environment(clean_env):
    clean_env.setenv("MANGARR_WEB_WORKERS", "5")
    clean_env.setenv("MANGARR_PORT", "9123")

    cfg = load_gunicorn_cfg()

    assert cfg.workers == 5
    assert cfg.bind == ["0.0.0.0:9123"]


@pytest.mark.parametrize("workers", ["1", "8"])
def test_worker_count_accepts_the_range_bounds(clean_env, workers):
    clean_env.setenv("MANGARR_WEB_WORKERS", workers)

    assert load_gunicorn_cfg().workers == int(workers)


def test_empty_values_fall_back_to_the_defaults(clean_env):
    clean_env.setenv("MANGARR_WEB_WORKERS", "")
    clean_env.setenv("MANGARR_PORT", "  ")

    cfg = load_gunicorn_cfg()

    assert cfg.workers == 2
    assert cfg.bind == ["0.0.0.0:8000"]


def test_graceful_timeout_ignores_the_environment(clean_env):
    clean_env.setenv("MANGARR_WEB_WORKERS", "3")
    clean_env.setenv("MANGARR_PORT", "9000")

    # Must stay below the Supervisor's 8-second kill whatever else is configured.
    assert load_gunicorn_cfg().graceful_timeout == 7


def test_workers_use_the_uvicorn_worker_package(clean_env):
    assert load_gunicorn_cfg().worker_class is UvicornWorker
