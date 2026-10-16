"""Add AI agent tables and per-plan AI fields.

Revision ID: a9c0d1e2f3a4
Revises: f8b9c0d1e2f3
Create Date: 2026-10-15
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision: str = "a9c0d1e2f3a4"
down_revision: Union[str, Sequence[str], None] = "f8b9c0d1e2f3"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    # --- Per-plan AI settings ---
    op.add_column(
        "plans",
        sa.Column("ai_model", sa.String(length=64), nullable=False, server_default="glm-5.3"),
    )
    op.add_column(
        "plans",
        sa.Column("ai_token_limit_daily", sa.Integer(), nullable=True),
    )
    op.add_column(
        "plans",
        sa.Column("ai_cost_limit_daily_usd", sa.Integer(), nullable=True),
    )

    # --- AI sessions ---
    op.create_table(
        "ai_sessions",
        sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("organization_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("actor_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("prompt", sa.Text(), nullable=False),
        sa.Column("status", sa.String(length=16), nullable=False, server_default="in_progress"),
        sa.Column("model", sa.String(length=64), nullable=False),
        sa.Column("total_tokens", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("turns", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("summary", sa.Text(), nullable=True),
        sa.Column("error", sa.Text(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("completed_at", sa.DateTime(timezone=True), nullable=True),
        sa.ForeignKeyConstraint(["organization_id"], ["organizations.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["actor_id"], ["users.id"], ondelete="SET NULL"),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_ai_sessions")),
    )
    op.create_index(op.f("ix_ai_sessions_organization_id"), "ai_sessions", ["organization_id"])
    op.create_index(op.f("ix_ai_sessions_status"), "ai_sessions", ["status"])
    op.create_index("ix_ai_sessions_org_created", "ai_sessions", ["organization_id", "created_at"])

    # --- AI action logs ---
    op.create_table(
        "ai_action_logs",
        sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("session_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("organization_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("turn", sa.Integer(), nullable=False),
        sa.Column("tool_name", sa.String(length=64), nullable=False),
        sa.Column("arguments", postgresql.JSONB(), nullable=False, server_default=sa.text("'{}'::jsonb")),
        sa.Column("result", postgresql.JSONB(), nullable=True),
        sa.Column("error", sa.Text(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(["session_id"], ["ai_sessions.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["organization_id"], ["organizations.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_ai_action_logs")),
    )
    op.create_index(op.f("ix_ai_action_logs_session_id"), "ai_action_logs", ["session_id"])
    op.create_index(op.f("ix_ai_action_logs_organization_id"), "ai_action_logs", ["organization_id"])


def downgrade() -> None:
    op.drop_index(op.f("ix_ai_action_logs_organization_id"), table_name="ai_action_logs")
    op.drop_index(op.f("ix_ai_action_logs_session_id"), table_name="ai_action_logs")
    op.drop_table("ai_action_logs")
    op.drop_index("ix_ai_sessions_org_created", table_name="ai_sessions")
    op.drop_index(op.f("ix_ai_sessions_status"), table_name="ai_sessions")
    op.drop_index(op.f("ix_ai_sessions_organization_id"), table_name="ai_sessions")
    op.drop_table("ai_sessions")
    op.drop_column("plans", "ai_cost_limit_daily_usd")
    op.drop_column("plans", "ai_token_limit_daily")
    op.drop_column("plans", "ai_model")
