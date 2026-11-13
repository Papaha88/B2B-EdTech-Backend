"""AI answer origin metadata and "ask the methodologist" escalations.

Revision ID: a0b1c2d3e4f5
Revises: ff6a7b8c9d0e
Create Date: 2026-11-04
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision: str = "a0b1c2d3e4f5"
down_revision: Union[str, Sequence[str], None] = "ff6a7b8c9d0e"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column("ai_sessions", sa.Column("answer_meta", postgresql.JSONB(), nullable=True))

    op.create_table(
        "ai_escalations",
        sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("organization_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("session_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("requester_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("lesson_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("lesson_title", sa.String(length=255), nullable=True),
        sa.Column("route", sa.String(length=16), nullable=False),
        sa.Column("recipients", postgresql.JSONB(), nullable=False),
        sa.Column("question", sa.Text(), nullable=False),
        sa.Column("ai_answer", sa.Text(), nullable=False),
        sa.Column("origin", sa.String(length=24), nullable=True),
        sa.Column("comment", sa.Text(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(["organization_id"], ["organizations.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["session_id"], ["ai_sessions.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["requester_id"], ["users.id"], ondelete="SET NULL"),
        sa.ForeignKeyConstraint(["lesson_id"], ["lessons.id"], ondelete="SET NULL"),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_ai_escalations")),
        sa.UniqueConstraint("session_id", name=op.f("uq_ai_escalations_session_id")),
    )
    op.create_index(op.f("ix_ai_escalations_organization_id"), "ai_escalations", ["organization_id"])
    op.create_index(op.f("ix_ai_escalations_requester_id"), "ai_escalations", ["requester_id"])
    op.create_index(
        "ix_ai_escalations_org_created", "ai_escalations", ["organization_id", "created_at"]
    )


def downgrade() -> None:
    op.drop_index("ix_ai_escalations_org_created", table_name="ai_escalations")
    op.drop_index(op.f("ix_ai_escalations_requester_id"), table_name="ai_escalations")
    op.drop_index(op.f("ix_ai_escalations_organization_id"), table_name="ai_escalations")
    op.drop_table("ai_escalations")
    op.drop_column("ai_sessions", "answer_meta")
