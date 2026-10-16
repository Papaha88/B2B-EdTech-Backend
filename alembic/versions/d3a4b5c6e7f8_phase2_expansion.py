"""Phase-two product expansion persistence."""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = "d3a4b5c6e7f8"
down_revision = ("c91d4b2e7a61", "b2b_add_workspace_invitations")
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("ALTER TYPE block_type ADD VALUE IF NOT EXISTS 'question_multiple'")
    op.execute("ALTER TYPE block_type ADD VALUE IF NOT EXISTS 'question_matching'")
    op.add_column("lesson_versions", sa.Column("draft_revision", sa.Integer(), nullable=False, server_default="1"))
    op.execute("INSERT INTO roles (id, code, description, created_at, updated_at) VALUES (gen_random_uuid(), 'methodist', 'Course and lesson author', now(), now()), (gen_random_uuid(), 'department_manager', 'Department-scoped manager', now(), now()), (gen_random_uuid(), 'observer', 'Read-only observer', now(), now()) ON CONFLICT (code) DO NOTHING")
    op.create_table(
        "notification_templates",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column("organization_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("organizations.id", ondelete="CASCADE"), nullable=False),
        sa.Column("template_key", sa.String(64), nullable=False),
        sa.Column("subject_template", sa.String(255), nullable=False),
        sa.Column("body_text_template", sa.Text(), nullable=False),
        sa.Column("body_html_template", sa.Text()),
        sa.Column("enabled", sa.Boolean(), nullable=False, server_default=sa.true()),
        sa.Column("updated_by", postgresql.UUID(as_uuid=True), sa.ForeignKey("users.id", ondelete="SET NULL")),
        sa.Column("version", sa.Integer(), nullable=False, server_default="1"),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("organization_id", "template_key", name="uq_notification_template_org_key"),
    )
    op.create_index("ix_notification_templates_organization_id", "notification_templates", ["organization_id"])
    op.create_table(
        "user_role_assignments",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column("organization_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("organizations.id", ondelete="CASCADE"), nullable=False),
        sa.Column("user_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
        sa.Column("role_code", sa.String(32), sa.ForeignKey("roles.code", ondelete="CASCADE"), nullable=False),
        sa.Column("department_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("departments.id", ondelete="CASCADE")),
        sa.Column("workspace_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("workspaces.id", ondelete="CASCADE")),
        sa.Column("permissions", postgresql.JSONB(), nullable=False, server_default=sa.text("'[]'::jsonb")),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("user_id", "role_code", "department_id", "workspace_id", name="uq_user_role_scope"),
    )
    op.create_index("ix_user_role_assignments_organization_id", "user_role_assignments", ["organization_id"])
    op.create_index("ix_user_role_assignments_user_id", "user_role_assignments", ["user_id"])
    op.execute("CREATE UNIQUE INDEX uq_user_role_scope_nulls ON user_role_assignments (user_id, role_code, COALESCE(department_id, '00000000-0000-0000-0000-000000000000'::uuid), COALESCE(workspace_id, '00000000-0000-0000-0000-000000000000'::uuid))")
    op.create_table(
        "audit_records",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column("organization_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("organizations.id", ondelete="CASCADE"), nullable=False),
        sa.Column("workspace_id", postgresql.UUID(as_uuid=True)),
        sa.Column("department_id", postgresql.UUID(as_uuid=True)),
        sa.Column("actor_user_id", postgresql.UUID(as_uuid=True)), 
        sa.Column("actor_type", sa.String(16), nullable=False),
        sa.Column("action", sa.String(128), nullable=False),
        sa.Column("target_type", sa.String(64), nullable=False),
        sa.Column("target_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("occurred_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("request_id", sa.String(128)),
        sa.Column("changes", postgresql.JSONB(), nullable=False, server_default=sa.text("'{}'::jsonb")),
        sa.Column("department_scope_ids", postgresql.JSONB(), nullable=False, server_default=sa.text("'[]'::jsonb")),
        sa.Column("metadata", postgresql.JSONB(), nullable=False, server_default=sa.text("'{}'::jsonb")),
    )
    op.create_index("ix_audit_org_occurred_id", "audit_records", ["organization_id", "occurred_at", "id"])
    op.create_index("ix_audit_org_department", "audit_records", ["organization_id", "department_id", "occurred_at"])
    op.create_index("ix_audit_department_scopes_gin", "audit_records", ["department_scope_ids"], postgresql_using="gin")


def downgrade() -> None:
    op.drop_index("ix_audit_department_scopes_gin", table_name="audit_records")
    op.drop_index("ix_audit_org_department", table_name="audit_records")
    op.drop_index("ix_audit_org_occurred_id", table_name="audit_records")
    op.drop_table("audit_records")
    op.execute("DROP INDEX uq_user_role_scope_nulls")
    op.drop_index("ix_user_role_assignments_user_id", table_name="user_role_assignments")
    op.drop_index("ix_user_role_assignments_organization_id", table_name="user_role_assignments")
    op.drop_table("user_role_assignments")
    op.drop_index("ix_notification_templates_organization_id", table_name="notification_templates")
    op.drop_table("notification_templates")
    # PostgreSQL enum values are not safely removable; keep them on downgrade.
