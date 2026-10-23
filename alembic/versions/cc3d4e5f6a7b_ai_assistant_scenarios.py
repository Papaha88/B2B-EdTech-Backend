"""AI assistant scenarios: session action type/state and editor proposals.

Revision ID: cc3d4e5f6a7b
Revises: bb2c3d4e5f6a
Create Date: 2026-10-23
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision: str = "cc3d4e5f6a7b"
down_revision: Union[str, Sequence[str], None] = "bb2c3d4e5f6a"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column(
        "ai_sessions",
        sa.Column("action_type", sa.String(length=32), nullable=False, server_default="agent"),
    )
    op.add_column(
        "ai_sessions",
        sa.Column("lesson_id", postgresql.UUID(as_uuid=True), nullable=True),
    )
    op.add_column(
        "ai_sessions",
        sa.Column("conversation_id", postgresql.UUID(as_uuid=True), nullable=True),
    )
    op.add_column(
        "ai_sessions",
        sa.Column("state", postgresql.JSONB(), nullable=True),
    )
    op.create_foreign_key(
        "fk_ai_sessions_lesson_id_lessons",
        "ai_sessions",
        "lessons",
        ["lesson_id"],
        ["id"],
        ondelete="SET NULL",
    )
    op.create_index(
        op.f("ix_ai_sessions_conversation_id"), "ai_sessions", ["conversation_id"]
    )

    op.create_table(
        "ai_proposals",
        sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("organization_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("session_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("actor_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("lesson_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("action_type", sa.String(length=32), nullable=False),
        sa.Column("operation", sa.String(length=16), nullable=False),
        sa.Column("block_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("block_type", sa.String(length=32), nullable=False),
        sa.Column("before", postgresql.JSONB(), nullable=True),
        sa.Column("payload", postgresql.JSONB(), nullable=False),
        sa.Column("status", sa.String(length=16), nullable=False, server_default="pending"),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("resolved_at", sa.DateTime(timezone=True), nullable=True),
        sa.ForeignKeyConstraint(["organization_id"], ["organizations.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["session_id"], ["ai_sessions.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["actor_id"], ["users.id"], ondelete="SET NULL"),
        sa.ForeignKeyConstraint(["lesson_id"], ["lessons.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_ai_proposals")),
    )
    op.create_index(op.f("ix_ai_proposals_organization_id"), "ai_proposals", ["organization_id"])
    op.create_index(op.f("ix_ai_proposals_session_id"), "ai_proposals", ["session_id"])


def downgrade() -> None:
    op.drop_index(op.f("ix_ai_proposals_session_id"), table_name="ai_proposals")
    op.drop_index(op.f("ix_ai_proposals_organization_id"), table_name="ai_proposals")
    op.drop_table("ai_proposals")
    op.drop_index(op.f("ix_ai_sessions_conversation_id"), table_name="ai_sessions")
    op.drop_constraint("fk_ai_sessions_lesson_id_lessons", "ai_sessions", type_="foreignkey")
    op.drop_column("ai_sessions", "state")
    op.drop_column("ai_sessions", "conversation_id")
    op.drop_column("ai_sessions", "lesson_id")
    op.drop_column("ai_sessions", "action_type")
