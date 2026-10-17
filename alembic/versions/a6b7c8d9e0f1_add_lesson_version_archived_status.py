"""Add 'archived' status to lesson_version_status enum.

When a new version is published, the previous published version is now
set to 'archived' instead of remaining 'published'. Only one version
per lesson has status='published' at any time.

Revision ID: a6b7c8d9e0f1
Revises: f5a6b7c8d9e0
Create Date: 2026-10-16
"""
from typing import Sequence, Union

from alembic import op

revision: str = "a6b7c8d9e0f1"
down_revision: Union[str, Sequence[str], None] = "f5a6b7c8d9e0"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.execute(
        "ALTER TYPE lesson_version_status ADD VALUE IF NOT EXISTS 'archived'"
    )


def downgrade() -> None:
    # No-op: PostgreSQL enum values cannot be removed. The 'archived' value
    # stays in the type. Existing archived rows are preserved (they represent
    # historical version snapshots). A full DB reset recreates the enum from
    # the initial migration which only has 'draft' and 'published'.
    pass
