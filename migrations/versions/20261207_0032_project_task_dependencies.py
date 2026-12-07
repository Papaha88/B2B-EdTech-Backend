"""Store dependencies and acceptance criteria on project tasks (0032)."""

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB

from alembic import op

revision = "0032"
down_revision = "0031"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "project_tasks",
        sa.Column("acceptance_criteria", JSONB(), nullable=False, server_default=sa.text("'[]'::jsonb")),
    )
    op.create_table(
        "project_task_dependencies",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column(
            "task_id", sa.Uuid(), sa.ForeignKey("project_tasks.id", ondelete="CASCADE"), nullable=False
        ),
        sa.Column(
            "depends_on_task_id",
            sa.Uuid(),
            sa.ForeignKey("project_tasks.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.UniqueConstraint("task_id", "depends_on_task_id"),
        sa.CheckConstraint("task_id <> depends_on_task_id", name="ck_project_task_dependencies_not_self"),
    )
    op.create_index("ix_project_task_dependencies_task_id", "project_task_dependencies", ["task_id"])
    op.create_index(
        "ix_project_task_dependencies_depends_on_task_id",
        "project_task_dependencies",
        ["depends_on_task_id"],
    )


def downgrade() -> None:
    op.drop_table("project_task_dependencies")
    op.drop_column("project_tasks", "acceptance_criteria")
