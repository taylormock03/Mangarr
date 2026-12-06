"""Upgrade the legacy schema to the current model, keeping users, settings and manga.

Revision ID: 0002_mangarr_model
Revises: 0001_legacy_schema
Create Date: 2026-12-06

"""
import json
import math
import re
import uuid
from pathlib import Path
from typing import Optional, Sequence, Union
from urllib.parse import urlsplit

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = "0002_mangarr_model"
down_revision: Union[str, Sequence[str], None] = "0001_legacy_schema"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

FORMATS = ("epub", "cbz", "pdf", "mobi", "azw3")
LANGUAGES_FILE = Path(__file__).resolve().parents[2] / "config" / "mangadex_languages.json"
MANGADEX_HOSTS = ("mangadex.org", "www.mangadex.org")
# File name pattern the legacy downloader wrote: "<title> Vol. <volume><ext>".
LEGACY_VOLUME_FILE = re.compile(r"^(?P<title>.+?) Vol\. (?P<label>.+)\.(?P<ext>[^.]+)$")
CHECK_INTERVAL_RANGE = (1, 168)


def _rows(bind, sql: str) -> list[dict]:
    # Plain text queries return stored values untouched, so JSON and timestamps copy over verbatim.
    return [dict(row._mapping) for row in bind.execute(sa.text(sql))]


def _insert(bind, table: str, rows: list[dict]) -> None:
    if not rows:
        return
    columns = list(rows[0])
    names = ", ".join(columns)
    params = ", ".join(f":{c}" for c in columns)
    bind.execute(sa.text(f"INSERT INTO {table} ({names}) VALUES ({params})"), rows)


def _rebuild(bind, name: str, items: list, rows: list[dict]) -> None:
    # SQLite cannot alter foreign keys or nullability in place, so copy into a new table and swap it in.
    temp = f"_new_{name}"
    op.create_table(temp, *items)
    _insert(bind, temp, rows)
    op.drop_table(name)
    op.rename_table(temp, name)


def _is_uuid(value: str) -> bool:
    try:
        return len(value) == 36 and str(uuid.UUID(value)) == value.lower()
    except ValueError:
        return False


def _mangadex_id(url: Optional[str]) -> Optional[str]:
    if not url:
        return None
    try:
        parts = urlsplit(url.strip())
        host = parts.hostname
    except ValueError:
        return None
    if host not in MANGADEX_HOSTS:
        return None
    for segment in parts.path.split("/"):
        if _is_uuid(segment):
            return segment.lower()
    return None


def _format(value: str) -> str:
    # Legacy values are downloader save-as modes such as "epub-volume".
    base = (value or "").lower().split("-")[0]
    return base if base in FORMATS else "epub"


def _language(value: str) -> str:
    # Legacy values are language names such as "english"; the model stores MangaDex codes.
    languages = json.loads(LANGUAGES_FILE.read_text(encoding="utf-8"))
    raw = (value or "").strip().lower()
    if raw in languages:
        return raw
    by_name = {re.sub(r"[^a-z]", "", name.lower()): code for code, name in languages.items()}
    return by_name.get(re.sub(r"[^a-z]", "", raw), "en")


def _upgrade_settings(bind) -> None:
    rows = []
    for row in _rows(bind, "SELECT * FROM app_settings"):
        low, high = CHECK_INTERVAL_RANGE
        quality = (row["quality_preference"] or "").lower()
        rows.append({
            "id": row["id"],
            "default_format": _format(row["default_format"]),
            "preferred_language": _language(row["preferred_language"]),
            "title_preference": "english",
            "library_root": row["download_directory"] or None,
            "check_interval": min(max(int(row["check_frequency_hours"]), low), high),
            "auto_download": row["auto_download"],
            "image_quality": "data-saver" if quality in ("data-saver", "low") else "original",
            "revision": 0,
            "updated_at": row["updated_at"],
        })
    _rebuild(bind, "app_settings", [
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("default_format", sa.String(20), nullable=False),
        sa.Column("preferred_language", sa.String(50), nullable=False),
        sa.Column("title_preference", sa.String(20), nullable=False),
        sa.Column("library_root", sa.String(1000)),
        sa.Column("check_interval", sa.Integer(), nullable=False),
        sa.Column("auto_download", sa.Boolean(), nullable=False),
        sa.Column("image_quality", sa.String(20), nullable=False),
        sa.Column("revision", sa.Integer(), nullable=False),
        sa.Column("updated_at", sa.DateTime()),
        sa.CheckConstraint("id = 1", name="ck_app_settings_singleton"),
    ], rows)


def _upgrade_manga(bind, user_ids: set) -> dict:
    """Rebuild manga and return a map from every legacy manga id to the id that now holds it."""
    legacy = _rows(bind, "SELECT * FROM manga ORDER BY id")
    unknown = [row["id"] for row in legacy if _mangadex_id(row["website_url"]) is None]
    if unknown:
        raise RuntimeError(
            f"manga rows {unknown} have no mangadex.org link in website_url, so their MangaDex ID is unknown"
        )
    kept: dict = {}
    id_map: dict = {}
    rows = []
    for row in legacy:
        mangadex_id = _mangadex_id(row["website_url"])
        # The legacy code allowed duplicate adds; fold them into the oldest record of that manga.
        if mangadex_id in kept:
            id_map[row["id"]] = kept[mangadex_id]
            continue
        kept[mangadex_id] = id_map[row["id"]] = row["id"]
        rows.append({
            "id": row["id"],
            # The adding user may already be gone; the model keeps such manga with no owner.
            "user_id": row["user_id"] if row["user_id"] in user_ids else None,
            "mangadex_id": mangadex_id,
            "mangadex_url": row["website_url"].strip(),
            "title": row["title"],
            "titles": "{}",
            "artists": row["artists"],
            "authors": row["authors"],
            "tags": row["tags"],
            "status": row["status"],
            "monitored": row["monitored"],
            "description": row["description"],
            "website_url": row["website_url"],
            "cover_retry_pending": False,
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
        })
    _rebuild(bind, "manga", [
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("user_id", sa.Integer(), sa.ForeignKey("users.id", ondelete="SET NULL")),
        sa.Column("mangadex_id", sa.String(36), nullable=False, unique=True),
        sa.Column("mangadex_url", sa.String(500)),
        sa.Column("title", sa.String(500), nullable=False),
        sa.Column("titles", sa.JSON()),
        sa.Column("original_language", sa.String(16)),
        sa.Column("artists", sa.JSON()),
        sa.Column("authors", sa.JSON()),
        sa.Column("tags", sa.JSON()),
        sa.Column("status", sa.String(20)),
        sa.Column("monitored", sa.Boolean()),
        sa.Column("description", sa.Text()),
        sa.Column("website_url", sa.String(500)),
        sa.Column("cover_path", sa.String(1000)),
        sa.Column("cover_retry_pending", sa.Boolean(), nullable=False),
        sa.Column("custom_title", sa.String(500)),
        sa.Column("format_override", sa.String(20)),
        sa.Column("latest_new_volume_at", sa.DateTime()),
        sa.Column("created_at", sa.DateTime()),
        sa.Column("updated_at", sa.DateTime()),
    ], rows)
    return id_map


def _volume_row(row: dict, manga_id: int) -> dict:
    path = row["file_path"] or None
    name = re.split(r"[\\/]", path)[-1] if path else None
    match = LEGACY_VOLUME_FILE.match(name) if name else None
    # The legacy code stored "Vol. Unknown" files as volume 1; the file name keeps the real label.
    label = match["label"] if match else str(row["volume_number"])
    if match and path == name:
        # Legacy rows hold only the file name; the downloader put it in a folder named after the title.
        path = f"{match['title']}/{name}"
    try:
        sort_key = float(label)
    except ValueError:
        sort_key = math.inf
    return {
        "id": row["id"],
        "manga_id": manga_id,
        "volume_label": label,
        "sort_key": sort_key,
        "chapter_count": 0,
        "file_path": path,
        "file_format": (Path(name).suffix[1:].lower() or None) if name else None,
        "file_state": "downloaded" if path else "missing",
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }


def _upgrade_volumes(bind, id_map: dict) -> None:
    by_key: dict = {}
    for row in _rows(bind, "SELECT * FROM volumes ORDER BY id"):
        manga_id = id_map.get(row["manga_id"])
        if manga_id is None:
            continue
        volume = _volume_row(row, manga_id)
        key = (manga_id, volume["volume_label"])
        current = by_key.get(key)
        # Labels are unique per manga now; prefer the row that points at a file.
        if current is None or (current["file_path"] is None and volume["file_path"] is not None):
            by_key[key] = volume
    rows = sorted(by_key.values(), key=lambda v: v["id"])
    _rebuild(bind, "volumes", [
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("manga_id", sa.Integer(), sa.ForeignKey("manga.id", ondelete="CASCADE"), nullable=False),
        sa.Column("volume_label", sa.String(50), nullable=False),
        sa.Column("sort_key", sa.Float(), nullable=False),
        sa.Column("chapter_count", sa.Integer(), nullable=False),
        sa.Column("earliest_chapter_at", sa.DateTime()),
        sa.Column("latest_chapter_at", sa.DateTime()),
        sa.Column("file_path", sa.String(1000)),
        sa.Column("file_format", sa.String(20)),
        sa.Column("file_state", sa.String(20), nullable=False),
        sa.Column("created_at", sa.DateTime()),
        sa.Column("updated_at", sa.DateTime()),
        sa.UniqueConstraint("manga_id", "volume_label", name="uq_volumes_manga_label"),
    ], rows)


def _upgrade_sessions(bind, user_ids: set) -> None:
    rows = [
        {**row, "csrf_token": None}
        for row in _rows(bind, "SELECT * FROM user_sessions ORDER BY id")
        if row["user_id"] in user_ids
    ]
    _rebuild(bind, "user_sessions", [
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("user_id", sa.Integer(), sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
        sa.Column("token_hash", sa.String(255), nullable=False, unique=True),
        sa.Column("csrf_token", sa.String(255)),
        sa.Column("ip_address", sa.String(45)),
        sa.Column("is_valid", sa.Boolean()),
        sa.Column("expires_at", sa.DateTime(), nullable=False),
    ], rows)


def _upgrade_searches(bind, user_ids: set) -> None:
    rows = [
        row for row in _rows(bind, "SELECT * FROM user_manga_searches ORDER BY id")
        if row["user_id"] in user_ids
    ]
    _rebuild(bind, "user_manga_searches", [
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("user_id", sa.Integer(), sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
        sa.Column("search_query", sa.String(500), nullable=False),
        sa.Column("filters_applied", sa.Text()),
        sa.Column("results_count", sa.Integer()),
        sa.Column("created_at", sa.DateTime()),
    ], rows)


def _upgrade_history(bind, user_ids: set, id_map: dict) -> None:
    rows = []
    for row in _rows(bind, "SELECT * FROM user_manga_history ORDER BY id"):
        manga_id = id_map.get(row["manga_id"])
        if row["user_id"] in user_ids and manga_id is not None:
            rows.append({**row, "manga_id": manga_id})
    _rebuild(bind, "user_manga_history", [
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("user_id", sa.Integer(), sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
        sa.Column("manga_id", sa.Integer(), sa.ForeignKey("manga.id", ondelete="CASCADE"), nullable=False),
        sa.Column("viewed_at", sa.DateTime()),
        sa.Column("spent_seconds", sa.Integer()),
        sa.Column("is_favorite", sa.Boolean()),
    ], rows)


def _upgrade_scheduled_tasks(bind) -> None:
    # The check interval now lives only in app_settings.
    rows = _rows(
        bind,
        "SELECT id, task_type, enabled, last_run_at, next_run_at, failure_count, created_at, updated_at"
        " FROM scheduled_tasks ORDER BY id",
    )
    _rebuild(bind, "scheduled_tasks", [
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("task_type", sa.String(20)),
        sa.Column("enabled", sa.Boolean()),
        sa.Column("last_run_at", sa.DateTime()),
        sa.Column("next_run_at", sa.DateTime()),
        sa.Column("failure_count", sa.Integer()),
        sa.Column("created_at", sa.DateTime()),
        sa.Column("updated_at", sa.DateTime()),
    ], rows)


def _create_new_tables() -> None:
    op.create_table(
        "login_attempts",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("username", sa.String(100), nullable=False),
        sa.Column("ip_address", sa.String(45)),
        sa.Column("succeeded", sa.Boolean(), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False),
    )
    op.create_index("ix_login_attempts_username_created_at", "login_attempts", ["username", "created_at"])
    op.create_table(
        "chapters",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("manga_id", sa.Integer(), sa.ForeignKey("manga.id", ondelete="CASCADE"), nullable=False),
        sa.Column("mangadex_chapter_id", sa.String(36), nullable=False),
        sa.Column("chapter_number", sa.String(50)),
        sa.Column("title", sa.String(500)),
        sa.Column("volume_label", sa.String(50)),
        sa.Column("language", sa.String(16)),
        sa.Column("publish_date", sa.DateTime()),
        sa.UniqueConstraint("manga_id", "mangadex_chapter_id", name="uq_chapters_manga_chapter"),
    )
    op.create_table(
        "download_jobs",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("manga_id", sa.Integer(), sa.ForeignKey("manga.id", ondelete="CASCADE"), nullable=False),
        sa.Column("scope", sa.String(20), nullable=False),
        sa.Column("volume_labels", sa.JSON()),
        sa.Column("state", sa.String(20), nullable=False),
        sa.Column("cancel_requested", sa.Boolean(), nullable=False),
        sa.Column("error_message", sa.Text()),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime()),
    )
    op.create_index("ix_download_jobs_state_created_at", "download_jobs", ["state", "created_at"])
    op.create_table(
        "worker_requests",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("kind", sa.String(20), nullable=False),
        sa.Column("scope", sa.String(100)),
        sa.Column("payload", sa.JSON()),
        sa.Column("state", sa.String(20), nullable=False),
        sa.Column("result_message", sa.Text()),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime()),
    )
    op.create_index("ix_worker_requests_state_created_at", "worker_requests", ["state", "created_at"])
    op.create_table(
        "worker_heartbeat",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("last_seen_at", sa.DateTime()),
        sa.Column("worker_pid", sa.Integer()),
        sa.Column("worker_started_at", sa.DateTime()),
        sa.Column("current_activity", sa.String(100)),
        sa.CheckConstraint("id = 1", name="ck_worker_heartbeat_singleton"),
    )


def upgrade() -> None:
    bind = op.get_bind()
    if bind.exec_driver_sql("PRAGMA foreign_keys").scalar():
        # Dropping a parent table with enforcement on would cascade-delete or reject the rebuild.
        raise RuntimeError("PRAGMA foreign_keys must be OFF on the migration connection")
    user_ids = {row[0] for row in bind.exec_driver_sql("SELECT id FROM users")}
    _upgrade_settings(bind)
    id_map = _upgrade_manga(bind, user_ids)
    _upgrade_volumes(bind, id_map)
    _upgrade_sessions(bind, user_ids)
    _upgrade_searches(bind, user_ids)
    _upgrade_history(bind, user_ids, id_map)
    _upgrade_scheduled_tasks(bind)
    _create_new_tables()
    violations = bind.exec_driver_sql("PRAGMA foreign_key_check").fetchall()
    if violations:
        raise RuntimeError(f"foreign key violations after upgrade: {violations}")


def downgrade() -> None:
    # The upgrade merges duplicates and drops legacy columns, so it cannot be reversed faithfully.
    raise NotImplementedError("restore the backup taken before the upgrade instead of downgrading")
