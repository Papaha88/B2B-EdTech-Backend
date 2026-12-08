"""Personal and organization knowledge-base spaces; agent rules and skills pages (0035)."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "0035"
down_revision = "0034"
branch_labels = None
depends_on = None

_DOCUMENT_KINDS_OLD = ("page", "file")
_DOCUMENT_KINDS_NEW = ("page", "file", "agent_rules", "agent_skill")
_REASONS_OLD = ("autosave", "checkpoint", "import", "proposal", "restore", "convert")
_REASONS_NEW = (*_REASONS_OLD, "ai_memory")


def _in(column: str, values: tuple[str, ...]) -> str:
    return f"{column} IN ({', '.join(repr(v) for v in values)})"


def upgrade() -> None:
    op.drop_constraint(op.f("ck_ai_pii_maps_ai_pii_scope_type"), "ai_pii_maps", type_="check")
    op.create_check_constraint(
        op.f("ck_ai_pii_maps_ai_pii_scope_type"),
        "ai_pii_maps",
        _in("scope_type", ("agent_conversation", "assistant_thread", "memory_analysis")),
    )
    op.add_column(
        "ai_runs",
        sa.Column(
            "kb_space_id",
            sa.Uuid(),
            sa.ForeignKey("kb_spaces.id", ondelete="SET NULL", name="fk_ai_runs_kb_space_id_kb_spaces"),
            nullable=True,
        ),
    )
    op.add_column("ai_runs", sa.Column("memory_analyzed_at", sa.DateTime(timezone=True), nullable=True))
    op.execute("UPDATE ai_runs SET memory_analyzed_at = now() WHERE status = 'completed'")
    op.create_index(
        "ix_ai_runs_memory_pending",
        "ai_runs",
        ["finished_at"],
        postgresql_where=sa.text("status = 'completed' AND memory_analyzed_at IS NULL"),
    )
    op.add_column(
        "account_erasures",
        sa.Column("kb_file_keys", JSONB(), nullable=False, server_default=sa.text("'[]'::jsonb")),
    )
    op.add_column(
        "kb_spaces",
        sa.Column("kind", sa.String(length=32), nullable=False, server_default="shared"),
    )
    op.add_column(
        "kb_spaces",
        sa.Column(
            "owner_user_id",
            sa.Uuid(),
            sa.ForeignKey("users.id", ondelete="CASCADE", name="fk_kb_spaces_owner_user_id_users"),
            nullable=True,
        ),
    )
    op.create_check_constraint(
        op.f("ck_kb_spaces_kb_space_kind"), "kb_spaces", _in("kind", ("shared", "personal", "organization"))
    )
    op.create_check_constraint(
        op.f("ck_kb_spaces_personal_owner"), "kb_spaces", "(kind = 'personal') = (owner_user_id IS NOT NULL)"
    )
    op.create_index(
        "uq_kb_spaces_personal_owner",
        "kb_spaces",
        ["organization_id", "owner_user_id"],
        unique=True,
        postgresql_where=sa.text("kind = 'personal'"),
    )
    op.create_index(
        "uq_kb_spaces_organization_system",
        "kb_spaces",
        ["organization_id"],
        unique=True,
        postgresql_where=sa.text("kind = 'organization'"),
    )

    op.drop_constraint(op.f("ck_kb_documents_kb_document_kind"), "kb_documents", type_="check")
    op.create_check_constraint(
        op.f("ck_kb_documents_kb_document_kind"), "kb_documents", _in("kind", _DOCUMENT_KINDS_NEW)
    )
    op.add_column("kb_documents", sa.Column("summary", sa.Text(), nullable=True))
    op.create_index(
        "uq_kb_documents_agent_rules",
        "kb_documents",
        ["space_id"],
        unique=True,
        postgresql_where=sa.text("kind = 'agent_rules' AND archived_at IS NULL"),
    )

    op.drop_constraint(
        op.f("ck_kb_document_versions_kb_version_reason"), "kb_document_versions", type_="check"
    )
    op.create_check_constraint(
        op.f("ck_kb_document_versions_kb_version_reason"), "kb_document_versions", _in("reason", _REASONS_NEW)
    )


def downgrade() -> None:
    op.execute("DELETE FROM kb_document_versions WHERE reason = 'ai_memory'")
    op.drop_constraint(
        op.f("ck_kb_document_versions_kb_version_reason"), "kb_document_versions", type_="check"
    )
    op.create_check_constraint(
        op.f("ck_kb_document_versions_kb_version_reason"), "kb_document_versions", _in("reason", _REASONS_OLD)
    )
    op.drop_index("uq_kb_documents_agent_rules", table_name="kb_documents")
    op.execute("DELETE FROM kb_documents WHERE kind IN ('agent_rules', 'agent_skill')")
    op.drop_column("kb_documents", "summary")
    op.drop_constraint(op.f("ck_kb_documents_kb_document_kind"), "kb_documents", type_="check")
    op.create_check_constraint(
        op.f("ck_kb_documents_kb_document_kind"), "kb_documents", _in("kind", _DOCUMENT_KINDS_OLD)
    )
    op.execute("DELETE FROM kb_spaces WHERE kind IN ('personal', 'organization')")
    op.drop_index("uq_kb_spaces_organization_system", table_name="kb_spaces")
    op.drop_index("uq_kb_spaces_personal_owner", table_name="kb_spaces")
    op.drop_constraint(op.f("ck_kb_spaces_personal_owner"), "kb_spaces", type_="check")
    op.drop_constraint(op.f("ck_kb_spaces_kb_space_kind"), "kb_spaces", type_="check")
    op.drop_column("kb_spaces", "owner_user_id")
    op.drop_column("kb_spaces", "kind")
    op.drop_column("account_erasures", "kb_file_keys")
    op.drop_index("ix_ai_runs_memory_pending", table_name="ai_runs")
    op.drop_column("ai_runs", "memory_analyzed_at")
    op.drop_column("ai_runs", "kb_space_id")
    op.execute("DELETE FROM ai_pii_maps WHERE scope_type = 'memory_analysis'")
    op.drop_constraint(op.f("ck_ai_pii_maps_ai_pii_scope_type"), "ai_pii_maps", type_="check")
    op.create_check_constraint(
        op.f("ck_ai_pii_maps_ai_pii_scope_type"),
        "ai_pii_maps",
        _in("scope_type", ("agent_conversation", "assistant_thread")),
    )
