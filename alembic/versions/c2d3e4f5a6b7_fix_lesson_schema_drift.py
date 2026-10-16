"""Fix schema drift: lesson_versions missing draft_revision/retry_on_incorrect,
lessons.course_id incorrectly NOT NULL, lessons missing retry_on_incorrect.

These columns/constraints were in the migration source files but were missing
from the versions first applied to some databases (same root cause as
b1c2d3e4f5a6 for audit_records).

Revision ID: c2d3e4f5a6b7
Revises: b1c2d3e4f5a6
Create Date: 2026-10-16
"""
from typing import Sequence, Union

from alembic import op

revision: str = "c2d3e4f5a6b7"
down_revision: Union[str, Sequence[str], None] = "b1c2d3e4f5a6"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    # lesson_versions: add draft_revision (added by d3a4b5c6e7f8 but missing in some DBs)
    op.execute(
        "ALTER TABLE lesson_versions "
        "ADD COLUMN IF NOT EXISTS draft_revision INTEGER NOT NULL DEFAULT 1"
    )
    # lesson_versions: add retry_on_incorrect (added by e7f8a9b0c1d2 but missing in some DBs)
    op.execute(
        "ALTER TABLE lesson_versions "
        "ADD COLUMN IF NOT EXISTS retry_on_incorrect BOOLEAN NOT NULL DEFAULT false"
    )
    # lessons: add retry_on_incorrect (added by e7f8a9b0c1d2 but missing in some DBs)
    op.execute(
        "ALTER TABLE lessons "
        "ADD COLUMN IF NOT EXISTS retry_on_incorrect BOOLEAN NOT NULL DEFAULT false"
    )
    # lessons: course_id should be nullable (standalone lessons feature)
    op.execute(
        "ALTER TABLE lessons ALTER COLUMN course_id DROP NOT NULL"
    )


def downgrade() -> None:
    # No-op: the original migrations (d3a4b5c6e7f8, e7f8a9b0c1d2) handle column
    # drops in their own downgrades. Removing columns here would cause
    # DuplicateColumn/UndefinedColumn errors when the original downgrades run.
    # The course_id NOT NULL constraint cannot be safely re-added (existing
    # NULL rows from standalone lessons would violate it).
    pass
