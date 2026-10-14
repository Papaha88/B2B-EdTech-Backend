"""Add retry_on_incorrect to lessons and lesson_versions.

Revision ID: e7f8a9b0c1d2
Revises: d3a4b5c6e7f8
Create Date: 2026-10-14

Enables per-lesson "re-answer incorrect questions" behavior; the setting is
snapshotted on the lesson version at publish time so existing assignments
keep the behavior of the version they pin.
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

# revision identifiers, used by Alembic.
revision: str = "e7f8a9b0c1d2"
down_revision: Union[str, Sequence[str], None] = "d3a4b5c6e7f8"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column(
        "lessons",
        sa.Column("retry_on_incorrect", sa.Boolean(), nullable=False, server_default=sa.false()),
    )
    op.add_column(
        "lesson_versions",
        sa.Column("retry_on_incorrect", sa.Boolean(), nullable=False, server_default=sa.false()),
    )


def downgrade() -> None:
    op.drop_column("lesson_versions", "retry_on_incorrect")
    op.drop_column("lessons", "retry_on_incorrect")
