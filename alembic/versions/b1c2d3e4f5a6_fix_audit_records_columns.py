"""Fix audit_records: add missing department_id and department_scope_ids columns.

These columns were in the d3a4b5c6e7f8 migration source but were missing
from the version that was first applied to some databases.

Revision ID: b1c2d3e4f5a6
Revises: a9c0d1e2f3a4
Create Date: 2026-10-16
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision: str = "b1c2d3e4f5a6"
down_revision: Union[str, Sequence[str], None] = "a9c0d1e2f3a4"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    # Add department_id if it doesn't exist (idempotent — some DBs already have it
    # from the corrected d3a4b5c6e7f8 migration, others were migrated from older versions)
    op.execute(
        "ALTER TABLE audit_records "
        "ADD COLUMN IF NOT EXISTS department_id UUID"
    )
    # Add department_scope_ids if it doesn't exist
    op.execute(
        "ALTER TABLE audit_records "
        "ADD COLUMN IF NOT EXISTS department_scope_ids JSONB NOT NULL DEFAULT '[]'::jsonb"
    )
    # Index for department-scoped audit queries (drop if exists first for idempotency)
    op.execute(
        "DROP INDEX IF EXISTS ix_audit_org_department"
    )
    op.create_index(
        "ix_audit_org_department",
        "audit_records",
        ["organization_id", "department_id", "occurred_at"],
    )


def downgrade() -> None:
    # No-op: the original migration (d3a4b5c6e7f8) handles column/index drops
    # in its own downgrade when downgrading past that revision.
    pass
