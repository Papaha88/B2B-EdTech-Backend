"""ai providers and quotas

Revision ID: 0007
Revises: 0006
Create Date: 2026-11-13 14:54:20.175758
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0007"
down_revision: str | None = "0006"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "ai_usage_daily",
        sa.Column("organization_id", sa.Uuid(), nullable=False),
        sa.Column("subject_id", sa.Uuid(), nullable=False),
        sa.Column("day", sa.Date(), nullable=False),
        sa.Column("requests", sa.Integer(), nullable=False),
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.ForeignKeyConstraint(
            ["organization_id"],
            ["organizations.id"],
            name=op.f("fk_ai_usage_daily_organization_id_organizations"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_ai_usage_daily")),
        sa.UniqueConstraint(
            "organization_id",
            "subject_id",
            "day",
            name=op.f("uq_ai_usage_daily_organization_id_subject_id_day"),
        ),
    )
    op.create_table(
        "ai_provider_settings",
        sa.Column("organization_id", sa.Uuid(), nullable=False),
        sa.Column("base_url", sa.String(length=500), nullable=True),
        sa.Column("model_name", sa.String(length=128), nullable=True),
        sa.Column("api_key_encrypted", sa.Text(), nullable=True),
        sa.Column("api_key_hint", sa.String(length=16), nullable=True),
        sa.Column("is_custom_enabled", sa.Boolean(), nullable=False),
        sa.Column("verified_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("updated_by", sa.Uuid(), nullable=True),
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.ForeignKeyConstraint(
            ["organization_id"],
            ["organizations.id"],
            name=op.f("fk_ai_provider_settings_organization_id_organizations"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["updated_by"],
            ["users.id"],
            name=op.f("fk_ai_provider_settings_updated_by_users"),
            ondelete="SET NULL",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_ai_provider_settings")),
        sa.UniqueConstraint("organization_id", name=op.f("uq_ai_provider_settings_organization_id")),
    )
    op.add_column("ai_chat_messages", sa.Column("client_message_id", sa.String(length=64), nullable=True))
    op.create_index(
        "uq_ai_chat_messages_client_message",
        "ai_chat_messages",
        ["user_id", "client_message_id"],
        unique=True,
        postgresql_where=sa.text("client_message_id IS NOT NULL"),
    )
    op.add_column("plans", sa.Column("price_monthly_rub", sa.Integer(), nullable=True))
    op.add_column("plans", sa.Column("ai_requests_per_day", sa.Integer(), server_default="10", nullable=True))
    op.add_column(
        "plans",
        sa.Column("ai_quota_per_employee", sa.Boolean(), server_default=sa.text("false"), nullable=False),
    )
    op.add_column(
        "plans",
        sa.Column("ai_custom_provider", sa.Boolean(), server_default=sa.text("false"), nullable=False),
    )
    op.alter_column("plans", "price_monthly_usd", existing_type=sa.INTEGER(), nullable=True)
    # AI limits of the existing tariffs and the two tariffs that allow a custom provider
    op.execute(
        """
        UPDATE plans SET
            price_monthly_rub = CASE code WHEN 'free' THEN 0 WHEN 'starter' THEN 2990 WHEN 'team' THEN 9990 END,
            ai_requests_per_day = CASE code WHEN 'free' THEN 10 WHEN 'starter' THEN 30 WHEN 'team' THEN 100 END,
            ai_quota_per_employee = code <> 'free'
        WHERE code IN ('free', 'starter', 'team')
        """
    )
    op.execute(
        """
        INSERT INTO plans (id, code, name, max_employees, price_monthly_usd, price_monthly_rub, is_active,
                           ai_requests_per_day, ai_quota_per_employee, ai_custom_provider)
        VALUES (gen_random_uuid(), 'business', 'Business', 2000, NULL, 24990, true, 300, true, true),
               (gen_random_uuid(), 'enterprise', 'Enterprise', 100000, NULL, NULL, true, 300, true, true)
        ON CONFLICT (code) DO NOTHING
        """
    )


def downgrade() -> None:
    # the two new tariffs have no USD price: move their subscribers to the closest older tariff first
    op.execute("UPDATE subscriptions SET plan_code = 'team' WHERE plan_code IN ('business', 'enterprise')")
    op.execute("DELETE FROM plans WHERE code IN ('business', 'enterprise')")
    op.alter_column("plans", "price_monthly_usd", existing_type=sa.INTEGER(), nullable=False)
    op.drop_column("plans", "ai_custom_provider")
    op.drop_column("plans", "ai_quota_per_employee")
    op.drop_column("plans", "ai_requests_per_day")
    op.drop_column("plans", "price_monthly_rub")
    op.drop_index(
        "uq_ai_chat_messages_client_message",
        table_name="ai_chat_messages",
        postgresql_where=sa.text("client_message_id IS NOT NULL"),
    )
    op.drop_column("ai_chat_messages", "client_message_id")
    op.drop_table("ai_provider_settings")
    op.drop_table("ai_usage_daily")
