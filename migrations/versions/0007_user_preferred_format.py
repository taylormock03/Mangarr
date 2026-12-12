"""Store each user's preferred format for saving volumes to their device.
Revision ID: 0007_user_preferred_format
Revises: 0006_download_progress
Create Date: 2027-01-05
"""
from typing import Sequence, Union
from alembic import op
import sqlalchemy as sa
# revision identifiers, used by Alembic.
revision: str = "0007_user_preferred_format"
down_revision: Union[str, Sequence[str], None] = "0006_download_progress"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None
def upgrade() -> None:
    op.add_column("users", sa.Column("preferred_format", sa.String(length=20)))
def downgrade() -> None:
    if op.get_bind().exec_driver_sql("PRAGMA foreign_keys").scalar():
        # Rebuilding users drops it, which would cascade-delete sessions and history with enforcement on.
        raise RuntimeError("PRAGMA foreign_keys must be OFF on the migration connection")
    with op.batch_alter_table("users") as batch:
        batch.drop_column("preferred_format")
