"""Persist achievement level awards for notification idempotency.

Revision ID: aa1b2c3d4e5f
Revises: f8b9c0d1e2f3, c8d9e0f1a2b3
Create Date: 2026-10-21
"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision: str = "aa1b2c3d4e5f"
down_revision: Union[str, Sequence[str], None] = (
    "f8b9c0d1e2f3",
    "c8d9e0f1a2b3",
)
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "achievement_awards",
        sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("organization_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("employee_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("achievement_id", sa.String(length=64), nullable=False),
        sa.Column("level", sa.Integer(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(
            ["organization_id"], ["organizations.id"], ondelete="CASCADE"
        ),
        sa.ForeignKeyConstraint(["employee_id"], ["users.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_achievement_awards")),
        sa.UniqueConstraint(
            "organization_id",
            "employee_id",
            "achievement_id",
            "level",
            name="uq_achievement_award_employee_level",
        ),
    )
    op.create_index(
        "ix_achievement_awards_employee",
        "achievement_awards",
        ["organization_id", "employee_id"],
    )


def downgrade() -> None:
    op.drop_index("ix_achievement_awards_employee", table_name="achievement_awards")
    op.drop_table("achievement_awards")
