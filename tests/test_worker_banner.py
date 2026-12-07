"""The offline banner and the /health worker status for fresh, stale and missing heartbeats."""
from datetime import datetime, timedelta, timezone
from html.parser import HTMLParser

import pytest

from app.constants import HEALTH
from app.worker_banner import WORKER_BANNER_PATH
from models.models import WorkerHeartbeat
from tests import stand_in_gate

OFFLINE_TEXT = "Background worker offline"
DASHBOARD = "/"


def _now():
    # Whole seconds, so the stored time matches the seconds-precision text the banner shows.
    return datetime.now(timezone.utc).replace(tzinfo=None, microsecond=0)


@pytest.fixture(autouse=True)
def signed_in_state(web_app, db_session_factory):
    stand_in_gate.install(web_app, db_session_factory)


@pytest.fixture
def store_heartbeat(db_session_factory):
    """Replace the heartbeat row; ``"missing"`` removes it, ``None`` keeps a row without a time."""

    def store(last_seen_at):
        with db_session_factory() as session:
            session.query(WorkerHeartbeat).delete()
            if last_seen_at != "missing":
                session.add(WorkerHeartbeat(id=1, last_seen_at=last_seen_at, worker_pid=4321, current_activity="idle"))
            session.commit()

    return store


def fresh():
    return _now()


def stale():
    return _now() - timedelta(seconds=61)


MISSING = [pytest.param("missing", id="no-row"), pytest.param(None, id="row-without-time")]


class _BannerFinder(HTMLParser):
    def __init__(self):
        super().__init__()
        self.attributes = None

    def handle_starttag(self, tag, attrs):
        attributes = dict(attrs)
        if attributes.get("id") == "worker-banner":
            self.attributes = attributes


def _banner_attributes(html):
    finder = _BannerFinder()
    finder.feed(html)
    return finder.attributes


@pytest.mark.parametrize("path", [WORKER_BANNER_PATH, DASHBOARD], ids=["partial", "page"])
def test_banner_is_hidden_while_heartbeat_is_fresh(web_client, store_heartbeat, path):
    store_heartbeat(fresh())

    response = web_client().get(path)

    assert response.status_code == 200
    assert _banner_attributes(response.text) is not None
    assert OFFLINE_TEXT not in response.text


@pytest.mark.parametrize("path", [WORKER_BANNER_PATH, DASHBOARD], ids=["partial", "page"])
def test_banner_shows_last_heartbeat_when_older_than_sixty_seconds(web_client, store_heartbeat, path):
    last_seen_at = stale()
    store_heartbeat(last_seen_at)

    response = web_client().get(path)

    assert response.status_code == 200
    assert OFFLINE_TEXT in response.text
    assert f"{last_seen_at:%Y-%m-%d %H:%M:%S} UTC" in response.text
    assert f'datetime="{last_seen_at:%Y-%m-%dT%H:%M:%S}Z"' in response.text


@pytest.mark.parametrize("path", [WORKER_BANNER_PATH, DASHBOARD], ids=["partial", "page"])
@pytest.mark.parametrize("missing", MISSING)
def test_banner_shows_never_when_heartbeat_is_missing(web_client, store_heartbeat, path, missing):
    store_heartbeat(missing)

    response = web_client().get(path)

    assert response.status_code == 200
    assert OFFLINE_TEXT in response.text
    assert "Last heartbeat: never" in response.text


@pytest.mark.parametrize("path", [WORKER_BANNER_PATH, DASHBOARD], ids=["partial", "page"])
@pytest.mark.parametrize("heartbeat", [fresh, stale, lambda: "missing"], ids=["fresh", "stale", "missing"])
def test_banner_refreshes_every_thirty_seconds(web_client, store_heartbeat, path, heartbeat):
    store_heartbeat(heartbeat())

    attributes = _banner_attributes(web_client().get(path).text)

    assert attributes is not None
    assert attributes["hx-get"] == WORKER_BANNER_PATH
    assert attributes["hx-trigger"] == "every 30s"
    # The partial replaces the whole wrapper, so the next response carries the polling on.
    assert attributes["hx-swap"] == "outerHTML"


def test_health_reports_worker_online_for_fresh_heartbeat(web_client, store_heartbeat):
    store_heartbeat(fresh())

    response = web_client(None).get(HEALTH)

    assert response.status_code == 200
    assert response.json()["worker"] == "online"


def test_health_reports_worker_offline_when_heartbeat_is_older_than_sixty_seconds(web_client, store_heartbeat):
    store_heartbeat(stale())

    response = web_client(None).get(HEALTH)

    assert response.status_code == 200
    assert response.json()["worker"] == "offline"


@pytest.mark.parametrize("missing", MISSING)
def test_health_reports_worker_offline_when_heartbeat_is_missing(web_client, store_heartbeat, missing):
    store_heartbeat(missing)

    response = web_client(None).get(HEALTH)

    assert response.status_code == 200
    assert response.json()["worker"] == "offline"
