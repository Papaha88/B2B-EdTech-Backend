"""Organization-owned custom roles and scoped bindings.

Revision ID: 0022
Revises: 0021b
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0022"
down_revision = "0021b"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "custom_roles",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column(
            "organization_id",
            sa.Uuid(),
            sa.ForeignKey("organizations.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("name", sa.String(255), nullable=False),
        sa.Column("description", sa.Text(), nullable=True),
        sa.Column("permissions", postgresql.JSONB(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.UniqueConstraint("organization_id", "name"),
    )
    op.create_table(
        "custom_role_bindings",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column(
            "organization_id",
            sa.Uuid(),
            sa.ForeignKey("organizations.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("role_id", sa.Uuid(), sa.ForeignKey("custom_roles.id", ondelete="CASCADE"), nullable=False),
        sa.Column("subject_type", sa.String(16), nullable=False),
        sa.Column("subject_id", sa.Uuid(), nullable=False),
        sa.Column("boundary", sa.String(16), nullable=False),
        sa.Column("boundary_id", sa.Uuid(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.CheckConstraint("subject_type IN ('user', 'department')", name="subject_type"),
        sa.CheckConstraint(
            "(boundary = 'organization' AND boundary_id IS NULL) OR "
            "(boundary IN ('department', 'kb_space', 'kb_document') AND boundary_id IS NOT NULL)",
            name="boundary",
        ),
        sa.UniqueConstraint(
            "role_id",
            "subject_type",
            "subject_id",
            "boundary",
            "boundary_id",
            postgresql_nulls_not_distinct=True,
        ),
    )
    op.create_index(
        "ix_custom_role_bindings_org_subject",
        "custom_role_bindings",
        ["organization_id", "subject_type", "subject_id"],
    )


def downgrade() -> None:
    op.drop_table("custom_role_bindings")
    op.drop_table("custom_roles")
