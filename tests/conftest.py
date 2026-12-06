import asyncio
import os
import shutil
import socket
import tempfile
from pathlib import Path

import pytest
from hypothesis import settings

from models.models import Base
from services import database_utils
from tests.fakes import FakeClock, MangaDexMock, SubprocessRecorder

# Hypothesis profiles can only be registered from Python; pytest.ini selects this one.
settings.register_profile("mangarr", max_examples=100)

pytest_plugins = ["tests.fixtures.web"]

REPO_ROOT = Path(__file__).resolve().parents[1]
USER_FILES = REPO_ROOT / "user-files"
TMP_ROOT = REPO_ROOT / "tmp" / "tests"

_INET_FAMILIES = {socket.AF_INET, socket.AF_INET6}


class OutboundSocketBlocked(RuntimeError):
    """Raised instead of opening a network connection from a test."""


@pytest.fixture(autouse=True)
def block_outbound_sockets(monkeypatch):
    attempts = []

    def refuse(target):
        attempts.append(repr(target))
        raise OutboundSocketBlocked(f"tests must not open network connections (tried {target!r})")

    real_connect = socket.socket.connect
    real_connect_ex = socket.socket.connect_ex
    real_sendto = socket.socket.sendto

    # Unix sockets stay allowed: they never leave the machine.
    def connect(self, address):
        if self.family in _INET_FAMILIES:
            refuse(address)
        return real_connect(self, address)

    def connect_ex(self, address):
        if self.family in _INET_FAMILIES:
            refuse(address)
        return real_connect_ex(self, address)

    def sendto(self, *args):
        if self.family in _INET_FAMILIES:
            refuse(args[-1])
        return real_sendto(self, *args)

    # DNS lookups already reach the network, and they come before any connect().
    def getaddrinfo(host, *args, **kwargs):
        refuse(host)

    monkeypatch.setattr(socket.socket, "connect", connect)
    monkeypatch.setattr(socket.socket, "connect_ex", connect_ex)
    monkeypatch.setattr(socket.socket, "sendto", sendto)
    monkeypatch.setattr(socket, "getaddrinfo", getaddrinfo)
    yield
    # Code under test may swallow the error (httpx wraps it, clients retry), so fail here as well.
    if attempts:
        pytest.fail(f"test attempted outbound network access: {', '.join(attempts)}")


def _snapshot(root):
    if not root.exists():
        return {}
    entries = {}
    for directory, dirnames, filenames in os.walk(root):
        for name in dirnames + filenames:
            path = Path(directory, name)
            info = path.lstat()
            entries[path.relative_to(root).as_posix()] = (info.st_mode, info.st_size, info.st_mtime_ns)
    return entries


@pytest.fixture(scope="session", autouse=True)
def guard_user_files():
    before = _snapshot(USER_FILES)
    yield
    after = _snapshot(USER_FILES)
    if after != before:
        changed = sorted(name for name in before.keys() | after.keys() if before.get(name) != after.get(name))
        pytest.fail(f"the test run changed files under user-files/: {', '.join(changed[:20])}")


@pytest.fixture
def tmp_dir():
    TMP_ROOT.mkdir(parents=True, exist_ok=True)
    path = Path(tempfile.mkdtemp(dir=TMP_ROOT))
    yield path
    shutil.rmtree(path)


@pytest.fixture
def db_path(tmp_dir):
    return tmp_dir / "mangarr.db"


@pytest.fixture
def db_session_factory(db_path, monkeypatch):
    # Start from no default factory and restore that afterwards, so code calling
    # session_scope() without a factory reaches this database and never a real one.
    monkeypatch.setattr(database_utils, "_default_session_factory", None)
    factory = database_utils.init_db(db_path)
    engine = factory.kw["bind"]
    # create_all keeps fixtures independent of the migration chain, which has its own tests.
    Base.metadata.create_all(engine)
    yield factory
    engine.dispose()


@pytest.fixture
def db_engine(db_session_factory):
    return db_session_factory.kw["bind"]


@pytest.fixture
def db_session(db_session_factory):
    session = db_session_factory()
    yield session
    session.rollback()
    session.close()


@pytest.fixture
def fake_clock():
    return FakeClock()


@pytest.fixture
def mangadex_transport():
    """Factory: ``mangadex_transport({("GET", "/manga"): body})`` returns a MangaDexMock."""
    return MangaDexMock


@pytest.fixture
def subprocess_recorder(monkeypatch):
    recorder = SubprocessRecorder()
    monkeypatch.setattr(asyncio, "create_subprocess_exec", recorder.create_subprocess_exec)
    monkeypatch.setattr(asyncio.subprocess, "create_subprocess_exec", recorder.create_subprocess_exec)
    return recorder
