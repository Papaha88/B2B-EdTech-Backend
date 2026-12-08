"""Repair email-verification registration schema.

Revision ID: 0021
Revises: 0020
Create Date: 2026-12-05
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import context, op

revision: str = "0021"
down_revision: str | None = "0020"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    bind = op.get_bind()
    if context.is_offline_mode():
        raise RuntimeError("This schema-repair migration requires online database inspection")
    inspector = sa.inspect(bind)
    tables = set(inspector.get_table_names())

    if "workspace_invitations" in tables:
        invitation_columns = {column["name"] for column in inspector.get_columns("workspace_invitations")}
        if "registration_key" not in invitation_columns:
            op.add_column(
                "workspace_invitations", sa.Column("registration_key", sa.String(length=64), nullable=True)
            )
        indexes = {index["name"] for index in sa.inspect(bind).get_indexes("workspace_invitations")}
        if "ix_workspace_invitations_registration_key" not in indexes:
            op.create_index(
                "ix_workspace_invitations_registration_key", "workspace_invitations", ["registration_key"]
            )

    if "pending_registrations" not in tables:
        op.create_table(
            "pending_registrations",
            sa.Column("id", sa.Uuid(), nullable=False),
            sa.Column("organization_name", sa.String(length=255), nullable=False),
            sa.Column("email", sa.String(length=320), nullable=False),
            sa.Column("registration_key", sa.String(length=64), nullable=False),
            sa.Column("password_hash", sa.String(length=255), nullable=False),
            sa.Column("first_name", sa.String(length=128), nullable=False),
            sa.Column("last_name", sa.String(length=128), nullable=False),
            sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
            sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
            sa.PrimaryKeyConstraint("id"),
            sa.UniqueConstraint("registration_key", name="uq_pending_registrations_registration_key"),
        )
        op.create_index(
            "ix_pending_registrations_email_created", "pending_registrations", ["email", "created_at"]
        )
        op.create_index(
            "ix_pending_registrations_registration_key", "pending_registrations", ["registration_key"]
        )

    if "email_verification_challenges" not in tables:
        op.create_table(
            "email_verification_challenges",
            sa.Column("id", sa.Uuid(), nullable=False),
            sa.Column("user_id", sa.Uuid(), nullable=True),
            sa.Column("registration_id", sa.Uuid(), nullable=True),
            sa.Column("code_hash", sa.String(length=64), nullable=False),
            sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
            sa.Column("attempts", sa.Integer(), server_default="0", nullable=False),
            sa.Column("used_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
            sa.ForeignKeyConstraint(["user_id"], ["users.id"], ondelete="CASCADE"),
            sa.ForeignKeyConstraint(["registration_id"], ["pending_registrations.id"], ondelete="CASCADE"),
            sa.PrimaryKeyConstraint("id"),
        )
    else:
        columns = {
            column["name"]: column for column in inspector.get_columns("email_verification_challenges")
        }
        if "registration_id" not in columns:
            op.add_column(
                "email_verification_challenges", sa.Column("registration_id", sa.Uuid(), nullable=True)
            )
        if columns.get("user_id", {}).get("nullable") is False:
            op.alter_column("email_verification_challenges", "user_id", nullable=True)

        foreign_keys = {
            (fk.get("constrained_columns") or ())[0]
            for fk in inspector.get_foreign_keys("email_verification_challenges")
            if fk.get("constrained_columns")
        }
        if "registration_id" not in foreign_keys:
            op.create_foreign_key(
                "fk_email_challenges_registration_pending",
                "email_verification_challenges",
                "pending_registrations",
                ["registration_id"],
                ["id"],
                ondelete="CASCADE",
            )

    indexes = {index["name"] for index in sa.inspect(bind).get_indexes("email_verification_challenges")}
    for name, column in (
        ("ix_email_verification_challenges_user_id", "user_id"),
        ("ix_email_verification_challenges_registration_id", "registration_id"),
    ):
        if name not in indexes:
            op.create_index(name, "email_verification_challenges", [column])


def downgrade() -> None:
    raise RuntimeError("This repair migration is intentionally irreversible to preserve registration data")
