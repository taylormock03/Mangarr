"""Record the runs of scheduled tasks for the scheduled tasks page.

Revision ID: 0009_task_runs
Revises: 0008_log_settings
Create Date: 2027-01-12
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

# revision identifiers, used by Alembic.
revision: str = "0009_task_runs"
down_revision: Union[str, Sequence[str], None] = "0008_log_settings"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "task_runs",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("task_key", sa.String(40), nullable=False),
        sa.Column("trigger", sa.String(20), nullable=False),
        sa.Column("started_at", sa.DateTime(), nullable=False),
        sa.Column("finished_at", sa.DateTime()),
        sa.Column("duration_seconds", sa.Float()),
        sa.Column("outcome", sa.String(20), nullable=False),
        sa.Column("message", sa.Text()),
    )
    op.create_index("ix_task_runs_task_started_at", "task_runs", ["task_key", "started_at"])


def downgrade() -> None:
    op.drop_index("ix_task_runs_task_started_at", table_name="task_runs")
    op.drop_table("task_runs")
