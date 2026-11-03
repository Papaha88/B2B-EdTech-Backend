"""AI knowledge base: lesson chunks, index state and queue; session sources.

Revision ID: ff6a7b8c9d0e
Revises: ee5f6a7b8c9d
Create Date: 2026-11-03
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision: str = "ff6a7b8c9d0e"
down_revision: Union[str, Sequence[str], None] = "ee5f6a7b8c9d"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column("ai_sessions", sa.Column("sources", postgresql.JSONB(), nullable=True))

    op.create_table(
        "ai_chunks",
        sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("organization_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("lesson_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("lesson_version_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("version_number", sa.Integer(), nullable=False),
        sa.Column("ordinal", sa.Integer(), nullable=False),
        sa.Column("text", sa.Text(), nullable=False),
        sa.Column("token_count", sa.Integer(), nullable=False),
        sa.Column("lesson_title", sa.String(length=255), nullable=False),
        sa.Column("tags", sa.JSON(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(["organization_id"], ["organizations.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["lesson_id"], ["lessons.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["lesson_version_id"], ["lesson_versions.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_ai_chunks")),
    )
    op.create_index(op.f("ix_ai_chunks_organization_id"), "ai_chunks", ["organization_id"])
    op.create_index("ix_ai_chunks_lesson_version", "ai_chunks", ["lesson_id", "lesson_version_id"])

    op.create_table(
        "ai_index_states",
        sa.Column("lesson_version_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("organization_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("lesson_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("content_hash", sa.String(length=64), nullable=False),
        sa.Column("draft_revision", sa.Integer(), nullable=False),
        sa.Column("embedding_signature", sa.String(length=128), nullable=False),
        sa.Column("chunk_count", sa.Integer(), nullable=False),
        sa.Column("indexed_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(["lesson_version_id"], ["lesson_versions.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["organization_id"], ["organizations.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["lesson_id"], ["lessons.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("lesson_version_id", name=op.f("pk_ai_index_states")),
    )
    op.create_index(op.f("ix_ai_index_states_organization_id"), "ai_index_states", ["organization_id"])
    op.create_index(op.f("ix_ai_index_states_lesson_id"), "ai_index_states", ["lesson_id"])

    op.create_table(
        "ai_index_tasks",
        sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("organization_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("lesson_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("reason", sa.String(length=32), nullable=False),
        sa.Column("status", sa.String(length=16), nullable=False, server_default="pending"),
        sa.Column("attempts", sa.Integer(), nullable=False),
        sa.Column("last_error", sa.Text(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(["organization_id"], ["organizations.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_ai_index_tasks")),
    )
    op.create_index(op.f("ix_ai_index_tasks_organization_id"), "ai_index_tasks", ["organization_id"])
    op.create_index(
        "uq_ai_index_task_pending_lesson",
        "ai_index_tasks",
        ["lesson_id"],
        unique=True,
        postgresql_where=sa.text("status = 'pending'"),
    )


def downgrade() -> None:
    op.drop_index("uq_ai_index_task_pending_lesson", table_name="ai_index_tasks")
    op.drop_index(op.f("ix_ai_index_tasks_organization_id"), table_name="ai_index_tasks")
    op.drop_table("ai_index_tasks")
    op.drop_index(op.f("ix_ai_index_states_lesson_id"), table_name="ai_index_states")
    op.drop_index(op.f("ix_ai_index_states_organization_id"), table_name="ai_index_states")
    op.drop_table("ai_index_states")
    op.drop_index("ix_ai_chunks_lesson_version", table_name="ai_chunks")
    op.drop_index(op.f("ix_ai_chunks_organization_id"), table_name="ai_chunks")
    op.drop_table("ai_chunks")
    op.drop_column("ai_sessions", "sources")
