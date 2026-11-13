"""Add partial unique index: only one published lesson version per lesson.

Defense-in-depth for the "one published version per lesson" invariant,
previously enforced only in application code.

Revision ID: c8d9e0f1a2b3
Revises: a6b7c8d9e0f1
Create Date: 2026-10-16
"""
from typing import Sequence, Union

from alembic import op

revision: str = "c8d9e0f1a2b3"
down_revision: Union[str, Sequence[str], None] = "a6b7c8d9e0f1"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS uq_lesson_version_one_published "
        "ON lesson_versions (lesson_id) WHERE status = 'published'"
    )


def downgrade() -> None:
    op.execute("DROP INDEX IF EXISTS uq_lesson_version_one_published")
