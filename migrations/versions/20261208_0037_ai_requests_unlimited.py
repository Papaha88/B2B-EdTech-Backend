"""Remove the daily AI request quota from every plan."""

from alembic import op

revision = "0037"
down_revision = "0036"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        "UPDATE plans SET ai_requests_per_day = NULL, ai_custom_provider = CASE WHEN code = 'free' THEN true ELSE ai_custom_provider END"
    )
    op.alter_column("plans", "ai_requests_per_day", server_default=None)


def downgrade() -> None:
    op.alter_column("plans", "ai_requests_per_day", server_default="10")
    op.execute(
        """
        UPDATE plans SET ai_requests_per_day = CASE code
            WHEN 'free' THEN 10 WHEN 'starter' THEN 30 WHEN 'team' THEN 100 ELSE 300 END
        """
    )
