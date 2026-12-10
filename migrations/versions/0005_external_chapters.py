"""Store the publisher link of manga whose chapters are published outside MangaDex.

Revision ID: 0005_external_chapters
Revises: 0004_optional_user_email
Create Date: 2026-12-22
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

# revision identifiers, used by Alembic.
revision: str = "0005_external_chapters"
down_revision: Union[str, Sequence[str], None] = "0004_optional_user_email"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column("manga", sa.Column("external_chapters_url", sa.String(1000)))


def downgrade() -> None:
    with op.batch_alter_table("manga") as batch:
        batch.drop_column("external_chapters_url")
