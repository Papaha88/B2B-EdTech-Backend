"""Store company agent model catalogs and bind queued runs to their provider configuration."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0037"
down_revision = "0036"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("UPDATE plans SET ai_custom_provider = true WHERE code = 'free'")
    op.add_column(
        "ai_provider_settings",
        sa.Column("is_agent_enabled", sa.Boolean(), server_default=sa.false(), nullable=False),
    )
    op.add_column("ai_provider_settings", sa.Column("models", postgresql.JSONB(), nullable=True))
    op.add_column(
        "ai_runs", sa.Column("custom_provider_updated_at", sa.DateTime(timezone=True), nullable=True)
    )


def downgrade() -> None:
    op.drop_column("ai_runs", "custom_provider_updated_at")
    op.drop_column("ai_provider_settings", "models")
    op.drop_column("ai_provider_settings", "is_agent_enabled")
    op.execute("UPDATE plans SET ai_custom_provider = false WHERE code = 'free'")
