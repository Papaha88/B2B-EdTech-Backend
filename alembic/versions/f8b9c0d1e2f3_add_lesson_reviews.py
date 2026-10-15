"""Add lesson_reviews table for semi-anonymous employee feedback.

Revision ID: f8b9c0d1e2f3
Revises: e7f8a9b0c1d2
Create Date: 2026-10-15
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision: str = "f8b9c0d1e2f3"
down_revision: Union[str, Sequence[str], None] = "e7f8a9b0c1d2"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "lesson_reviews",
        sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("organization_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("lesson_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("lesson_version_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("employee_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("rating", sa.Integer(), nullable=False),
        sa.Column("comment", sa.Text(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(
            ["organization_id"], ["organizations.id"], ondelete="CASCADE"
        ),
        sa.ForeignKeyConstraint(["lesson_id"], ["lessons.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(
            ["lesson_version_id"], ["lesson_versions.id"], ondelete="RESTRICT"
        ),
        sa.ForeignKeyConstraint(["employee_id"], ["users.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_lesson_reviews")),
        sa.UniqueConstraint(
            "lesson_id", "employee_id", name="uq_lesson_review_employee"
        ),
        sa.CheckConstraint("rating >= 1 AND rating <= 5", name="ck_lesson_reviews_rating_range"),
    )
    op.create_index(
        op.f("ix_lesson_reviews_organization_id"),
        "lesson_reviews",
        ["organization_id"],
        unique=False,
    )
    op.create_index(
        op.f("ix_lesson_reviews_lesson_id"),
        "lesson_reviews",
        ["lesson_id"],
        unique=False,
    )
    op.create_index(
        "ix_lesson_reviews_org_employee",
        "lesson_reviews",
        ["organization_id", "employee_id"],
        unique=False,
    )


def downgrade() -> None:
    op.drop_index("ix_lesson_reviews_org_employee", table_name="lesson_reviews")
    op.drop_index(op.f("ix_lesson_reviews_lesson_id"), table_name="lesson_reviews")
    op.drop_index(op.f("ix_lesson_reviews_organization_id"), table_name="lesson_reviews")
    op.drop_table("lesson_reviews")
