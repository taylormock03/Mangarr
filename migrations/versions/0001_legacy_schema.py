"""Schema of the database created by the code base before Alembic was introduced.

Revision ID: 0001_legacy_schema
Revises:
Create Date: 2026-12-06

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = "0001_legacy_schema"
down_revision: Union[str, Sequence[str], None] = None
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def _tables() -> list[tuple[str, list]]:
    # Ordered so every foreign key target is created first.
    return [
        ("users", [
            sa.Column("id", sa.Integer(), nullable=False),
            sa.Column("username", sa.String(100), nullable=False),
            sa.Column("email", sa.String(255), nullable=False),
            sa.Column("password_hash", sa.String(255), nullable=False),
            sa.Column("is_active", sa.Boolean()),
            sa.Column("is_superuser", sa.Boolean()),
            sa.Column("created_at", sa.DateTime()),
            sa.Column("updated_at", sa.DateTime()),
            sa.PrimaryKeyConstraint("id"),
            sa.UniqueConstraint("username"),
            sa.UniqueConstraint("email"),
        ]),
        ("app_settings", [
            sa.Column("id", sa.Integer(), nullable=False),
            sa.Column("default_format", sa.String(20), nullable=False),
            sa.Column("preferred_language", sa.String(50), nullable=False),
            sa.Column("download_directory", sa.String(500), nullable=False),
            sa.Column("check_frequency_hours", sa.Integer(), nullable=False),
            sa.Column("auto_download", sa.Boolean(), nullable=False),
            sa.Column("quality_preference", sa.String(20), nullable=False),
            sa.Column("updated_at", sa.DateTime()),
            sa.PrimaryKeyConstraint("id"),
            sa.CheckConstraint("id = 1", name="ck_app_settings_singleton"),
        ]),
        ("scheduled_tasks", [
            sa.Column("id", sa.Integer(), nullable=False),
            sa.Column("task_type", sa.String(20)),
            sa.Column("schedule_interval_hours", sa.Integer()),
            sa.Column("enabled", sa.Boolean()),
            sa.Column("last_run_at", sa.DateTime()),
            sa.Column("next_run_at", sa.DateTime()),
            sa.Column("failure_count", sa.Integer()),
            sa.Column("created_at", sa.DateTime()),
            sa.Column("updated_at", sa.DateTime()),
            sa.PrimaryKeyConstraint("id"),
        ]),
        ("user_sessions", [
            sa.Column("id", sa.Integer(), nullable=False),
            sa.Column("user_id", sa.Integer(), nullable=False),
            sa.Column("token_hash", sa.String(255), nullable=False),
            sa.Column("ip_address", sa.String(45)),
            sa.Column("is_valid", sa.Boolean()),
            sa.Column("expires_at", sa.DateTime(), nullable=False),
            sa.PrimaryKeyConstraint("id"),
            sa.ForeignKeyConstraint(["user_id"], ["users.id"]),
            sa.UniqueConstraint("token_hash"),
        ]),
        ("manga", [
            sa.Column("id", sa.Integer(), nullable=False),
            sa.Column("user_id", sa.Integer(), nullable=False),
            sa.Column("title", sa.String(500), nullable=False),
            sa.Column("artists", sa.JSON()),
            sa.Column("authors", sa.JSON()),
            sa.Column("tags", sa.JSON()),
            sa.Column("status", sa.String(20)),
            sa.Column("monitored", sa.Boolean()),
            sa.Column("description", sa.Text()),
            sa.Column("website_url", sa.String(500)),
            sa.Column("created_at", sa.DateTime()),
            sa.Column("updated_at", sa.DateTime()),
            sa.PrimaryKeyConstraint("id"),
            sa.ForeignKeyConstraint(["user_id"], ["users.id"]),
        ]),
        ("user_manga_searches", [
            sa.Column("id", sa.Integer(), nullable=False),
            sa.Column("user_id", sa.Integer(), nullable=False),
            sa.Column("search_query", sa.String(500), nullable=False),
            sa.Column("filters_applied", sa.Text()),
            sa.Column("results_count", sa.Integer()),
            sa.Column("created_at", sa.DateTime()),
            sa.PrimaryKeyConstraint("id"),
            sa.ForeignKeyConstraint(["user_id"], ["users.id"]),
        ]),
        ("volumes", [
            sa.Column("id", sa.Integer(), nullable=False),
            sa.Column("manga_id", sa.Integer(), nullable=False),
            sa.Column("volume_number", sa.Integer(), nullable=False),
            sa.Column("file_path", sa.String(1000)),
            sa.Column("created_at", sa.DateTime()),
            sa.Column("updated_at", sa.DateTime()),
            sa.PrimaryKeyConstraint("id"),
            sa.ForeignKeyConstraint(["manga_id"], ["manga.id"]),
        ]),
        ("user_manga_history", [
            sa.Column("id", sa.Integer(), nullable=False),
            sa.Column("user_id", sa.Integer(), nullable=False),
            sa.Column("manga_id", sa.Integer(), nullable=False),
            sa.Column("viewed_at", sa.DateTime()),
            sa.Column("spent_seconds", sa.Integer()),
            sa.Column("is_favorite", sa.Boolean()),
            sa.PrimaryKeyConstraint("id"),
            sa.ForeignKeyConstraint(["user_id"], ["users.id"]),
            sa.ForeignKeyConstraint(["manga_id"], ["manga.id"]),
        ]),
    ]


def upgrade() -> None:
    # Databases from before Alembic already hold these tables but no version row, so only fill gaps.
    existing = set(sa.inspect(op.get_bind()).get_table_names())
    for name, items in _tables():
        if name not in existing:
            op.create_table(name, *items)


def downgrade() -> None:
    for name, _items in reversed(_tables()):
        op.drop_table(name)
