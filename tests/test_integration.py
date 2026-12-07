"""One user's whole path through the wired Web_App and Background_Worker.

First-run setup, sign-in, search, add, download, file registration and conversion,
with MangaDex behind a mocked transport and fakes for the Downloader and the Converter.
"""
import re
from pathlib import Path

from app import auth, security
from app.constants import (
    ACTIVITY,
    CSRF_FORM_FIELD,
    CSRF_HEADER_NAME,
    LIBRARY_ADD,
    MANGA_DETAIL,
    PRE_SESSION_COOKIE_NAME,
    SEARCH,
    SESSION_COOKIE_NAME,
    SETTINGS,
)
from app.routers.auth_routes import SIGN_OUT_PATH
from app.routers.settings_routes import SAVED_MESSAGE
from app.session_gate import SETUP_PATH, SIGN_IN_PATH
from config.paths import secret_key_path
from models.models import Manga
from services.database_utils import read_settings_snapshot, session_scope
from tests.worker_wiring import (  # noqa: F401 (fixtures)
    COVER_BYTES,
    HTMX,
    MANGA_ID,
    TITLE,
    browser,
    catalog,
    converter,
    data_dir,
    downloader,
    job_rows,
    page_csrf_token,
    until,
    volume_rows,
    web_app,
    worker,
    worker_clock,
    worker_context,
    worker_registry,
)

USERNAME = "first-admin"
PASSWORD = "a long enough password"
TARGET_FORMAT = "azw3"


def _form_token(response) -> str:
    match = re.search(rf'name="{CSRF_FORM_FIELD}" value="([^"]+)"', response.text)
    assert match, "the form carries no CSRF token"
    return match.group(1)


def _manga() -> Manga:
    with session_scope() as session:
        (manga,) = session.query(Manga).all()
        return manga


async def test_a_new_install_takes_a_user_from_setup_to_a_converted_download(
    browser, worker, downloader, converter, catalog, monkeypatch
):
    # The lowest work factor keeps the two password hashes fast; the flow is the same.
    monkeypatch.setattr(auth, "BCRYPT_ROUNDS", 4)

    # First-run setup creates the Administrator and signs them in.
    assert browser.get("/", follow_redirects=False).headers["location"] == SETUP_PATH
    form = browser.get(SETUP_PATH)
    response = browser.post(
        SETUP_PATH,
        data={
            "username": USERNAME,
            "password": PASSWORD,
            "password_confirm": PASSWORD,
            CSRF_FORM_FIELD: _form_token(form),
        },
        follow_redirects=False,
    )
    assert response.status_code == 303
    assert SESSION_COOKIE_NAME in browser.cookies

    # Signing out and back in with the new account.
    response = browser.post(
        SIGN_OUT_PATH, data={CSRF_FORM_FIELD: page_csrf_token(browser.get("/"))}, follow_redirects=False
    )
    assert response.headers["location"] == SIGN_IN_PATH
    assert browser.get("/", follow_redirects=False).headers["location"].startswith(SIGN_IN_PATH)
    form = browser.get(SIGN_IN_PATH)
    response = browser.post(
        SIGN_IN_PATH,
        data={"username": USERNAME, "password": PASSWORD, CSRF_FORM_FIELD: _form_token(form)},
        follow_redirects=False,
    )
    assert response.status_code == 303
    home = browser.get("/")
    assert home.status_code == 200
    browser.headers[CSRF_HEADER_NAME] = page_csrf_token(home)
    await worker.step()

    # A Target_Format that needs the Converter.
    current = read_settings_snapshot()
    response = browser.post(
        SETTINGS,
        data={
            "default_format": TARGET_FORMAT,
            "preferred_language": current.preferred_language,
            "title_preference": current.title_preference,
            "library_root": current.library_root,
            "check_interval": str(current.check_interval),
            "auto_download": "on",
            "image_quality": current.image_quality,
        },
    )
    assert SAVED_MESSAGE in response.text

    # Search finds the manga on MangaDex.
    results = browser.get(SEARCH, params={"q": "blue sky"})
    assert results.status_code == 200
    assert TITLE in results.text
    assert MANGA_ID in results.text

    # Adding it stores the record and cover and queues every volume.
    response = browser.post(LIBRARY_ADD, data={"ref": MANGA_ID}, headers=HTMX)
    assert response.status_code == 200
    assert "Added to the Library." in response.text
    manga = _manga()
    assert (manga.mangadex_id, manga.title, manga.folder_name) == (MANGA_ID, TITLE, TITLE)
    library_root = Path(current.library_root)
    assert (library_root / manga.cover_path).read_bytes() == COVER_BYTES
    jobs = job_rows()
    assert [(job.volume_labels, job.state) for job in jobs] == [(["1"], "queued"), (["2"], "queued")]

    # The worker downloads, registers and converts each volume, one job per poll.
    await worker.poll_after()
    await until(lambda: job_rows()[0].state == "completed")
    await worker.poll_after()
    await until(lambda: job_rows()[1].state == "completed")

    assert [call["volume_range"] for call in downloader.calls_to("run")] == [("1", "1"), ("2", "2")]
    folder = library_root / TITLE
    assert [(call["epub_path"], call["target_format"]) for call in converter.calls_to("convert")] == [
        (folder / f"{TITLE} Vol. 1.epub", TARGET_FORMAT),
        (folder / f"{TITLE} Vol. 2.epub", TARGET_FORMAT),
    ]
    assert [call["cover_path"] for call in converter.calls_to("embed_cover")] == [library_root / manga.cover_path] * 2
    volumes = volume_rows(manga.id)
    for label in ("1", "2"):
        volume = volumes[label]
        relative = f"{TITLE}/{TITLE} Vol. {label}.{TARGET_FORMAT}"
        assert (volume.file_state, volume.file_format, volume.file_path) == ("downloaded", TARGET_FORMAT, relative)
        assert (library_root / relative).is_file()

    # The pages show the finished work.
    detail = browser.get(MANGA_DETAIL.format(manga_id=manga.id)).text
    assert detail.count("Downloaded") >= 2
    assert TARGET_FORMAT.upper() in detail
    assert browser.get(ACTIVITY).text.count("Completed") >= 2


def test_the_anonymous_forms_are_signed_with_the_stored_secret_key(browser, data_dir):
    response = browser.get(SETUP_PATH)

    assert response.status_code == 200
    token = browser.cookies.get(PRE_SESSION_COOKIE_NAME)
    stored_key = secret_key_path(data_dir).read_bytes()
    assert browser.app.state.secret_key == stored_key
    assert security.pre_session_token_is_signed(stored_key, token)
    assert not security.pre_session_token_is_signed(b"another-secret-key-of-32-bytes!!", token)
