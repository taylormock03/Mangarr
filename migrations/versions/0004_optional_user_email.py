"""Make the user email address optional.

Revision ID: 0004_optional_user_email
Revises: 0003_folder_and_check_state
Create Date: 2026-12-21
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

# revision identifiers, used by Alembic.
revision: str = "0004_optional_user_email"
down_revision: Union[str, Sequence[str], None] = "0003_folder_and_check_state"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

# The downgrade needs a unique non-null value for every account that has no address.
PLACEHOLDER_EMAIL_SQL = "'user-' || id || '@mangarr.invalid'"


def _require_foreign_keys_off(bind) -> None:
    if bind.exec_driver_sql("PRAGMA foreign_keys").scalar():
        # Rebuilding users drops it, which would cascade-delete sessions and history with enforcement on.
        raise RuntimeError("PRAGMA foreign_keys must be OFF on the migration connection")


def upgrade() -> None:
    bind = op.get_bind()
    _require_foreign_keys_off(bind)
    with op.batch_alter_table("users") as batch:
        batch.alter_column("email", existing_type=sa.String(255), nullable=True)
    # Earlier setup code stored "" for "no address", which UNIQUE would allow only once.
    bind.execute(sa.text("UPDATE users SET email = NULL WHERE email = ''"))


def downgrade() -> None:
    bind = op.get_bind()
    _require_foreign_keys_off(bind)
    bind.execute(sa.text(f"UPDATE users SET email = {PLACEHOLDER_EMAIL_SQL} WHERE email IS NULL"))
    with op.batch_alter_table("users") as batch:
        batch.alter_column("email", existing_type=sa.String(255), nullable=False)
