"""Store chapter page counts and the last progress of each download job.
Revision ID: 0006_download_progress
Revises: 0005_external_chapters
Create Date: 2026-12-23
"""
from typing import Sequence, Union
from alembic import op
import sqlalchemy as sa
# revision identifiers, used by Alembic.
revision: str = "0006_download_progress"
down_revision: Union[str, Sequence[str], None] = "0005_external_chapters"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None
def upgrade() -> None:
    op.add_column("chapters", sa.Column("pages", sa.Integer()))
    op.add_column("download_jobs", sa.Column("progress", sa.JSON()))
def downgrade() -> None:
    with op.batch_alter_table("download_jobs") as batch:
        batch.drop_column("progress")
    with op.batch_alter_table("chapters") as batch:
        batch.drop_column("pages")
