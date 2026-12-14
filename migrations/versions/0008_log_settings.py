"""Store the log level, log file size and number of log files chosen on the settings page.

Revision ID: 0008_log_settings
Revises: 0007_user_preferred_format
Create Date: 2027-01-12
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

# revision identifiers, used by Alembic.
revision: str = "0008_log_settings"
down_revision: Union[str, Sequence[str], None] = "0007_user_preferred_format"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    # Server defaults fill the existing settings row, which NOT NULL would otherwise reject.
    op.add_column(
        "app_settings", sa.Column("log_level", sa.String(length=20), nullable=False, server_default="info")
    )
    op.add_column("app_settings", sa.Column("log_max_size_mb", sa.Integer(), nullable=False, server_default="4"))
    op.add_column("app_settings", sa.Column("log_file_count", sa.Integer(), nullable=False, server_default="5"))


def downgrade() -> None:
    with op.batch_alter_table("app_settings") as batch:
        batch.drop_column("log_file_count")
        batch.drop_column("log_max_size_mb")
        batch.drop_column("log_level")
