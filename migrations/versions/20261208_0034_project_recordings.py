"""Store background recording jobs for project knowledge bases."""

import sqlalchemy as sa
from alembic import op

revision = "0034"
down_revision = "0033"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "project_recordings",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("space_id", sa.Uuid(), sa.ForeignKey("kb_spaces.id", ondelete="CASCADE"), nullable=False),
        sa.Column("user_id", sa.Uuid(), sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
        sa.Column("filename", sa.String(255), nullable=False),
        sa.Column("status", sa.String(16), nullable=False),
        sa.Column("lease_token", sa.Uuid()),
        sa.Column("lease_until", sa.DateTime(timezone=True)),
        sa.Column("document_id", sa.Uuid(), sa.ForeignKey("kb_documents.id", ondelete="SET NULL")),
        sa.Column("error_code", sa.String(64)),
        sa.UniqueConstraint("space_id", "user_id"),
        sa.CheckConstraint("status IN ('queued', 'processing', 'ready', 'failed')", name="valid_status"),
    )
    op.create_index(
        "ix_project_recordings_pending",
        "project_recordings",
        ["created_at"],
        postgresql_where=sa.text("status IN ('queued', 'processing')"),
    )


def downgrade() -> None:
    op.drop_table("project_recordings")
