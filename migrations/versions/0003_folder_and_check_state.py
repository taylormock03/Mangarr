"""Store each manga's folder name and mark a running Update_Checker run.

Revision ID: 0003_folder_and_check_state
Revises: 0002_mangarr_model
Create Date: 2026-12-20

"""
from collections import Counter
from pathlib import PurePosixPath
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = "0003_folder_and_check_state"
down_revision: Union[str, Sequence[str], None] = "0002_mangarr_model"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def _backfill_folder_names(bind) -> None:
    # Existing files may sit in a folder that no longer matches the Display_Title, so keep where they are.
    rows = bind.execute(
        sa.text("SELECT manga_id, file_path FROM volumes WHERE file_path IS NOT NULL ORDER BY id")
    ).all()
    folders: dict[int, Counter] = {}
    for manga_id, file_path in rows:
        parts = PurePosixPath(file_path.replace("\\", "/")).parts
        if len(parts) > 1:
            folders.setdefault(manga_id, Counter())[parts[0]] += 1
    for manga_id, counts in folders.items():
        bind.execute(
            sa.text("UPDATE manga SET folder_name = :name WHERE id = :id"),
            {"name": counts.most_common(1)[0][0], "id": manga_id},
        )


def upgrade() -> None:
    op.add_column("manga", sa.Column("folder_name", sa.String(500)))
    op.add_column("scheduled_tasks", sa.Column("running_since", sa.DateTime()))
    _backfill_folder_names(op.get_bind())


def downgrade() -> None:
    with op.batch_alter_table("scheduled_tasks") as batch:
        batch.drop_column("running_since")
    with op.batch_alter_table("manga") as batch:
        batch.drop_column("folder_name")
