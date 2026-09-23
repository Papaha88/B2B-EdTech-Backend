"""Add cross-organization workspace context to courses.

Revision ID: a1b2c3d4e5f6
Revises: 2ee5f98d0e1e
Create Date: 2026-09-23 19:10:00.000000
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "a1b2c3d4e5f6"
down_revision: Union[str, Sequence[str], None] = "2ee5f98d0e1e"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column("courses", sa.Column("workspace_id", sa.UUID(), nullable=True))
    op.create_index(op.f("ix_courses_workspace_id"), "courses", ["workspace_id"], unique=False)
    op.create_foreign_key(
        op.f("fk_courses_workspace_id_workspaces"),
        "courses",
        "workspaces",
        ["workspace_id"],
        ["id"],
        ondelete="SET NULL",
    )


def downgrade() -> None:
    op.drop_constraint(op.f("fk_courses_workspace_id_workspaces"), "courses", type_="foreignkey")
    op.drop_index(op.f("ix_courses_workspace_id"), table_name="courses")
    op.drop_column("courses", "workspace_id")
