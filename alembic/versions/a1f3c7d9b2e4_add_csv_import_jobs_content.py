"""add csv_import_jobs.content

Revision ID: a1f3c7d9b2e4
Revises: 2ee5f98d0e1e
Create Date: 2026-09-13 12:00:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

# revision identifiers, used by Alembic.
revision: str = 'a1f3c7d9b2e4'
down_revision: Union[str, Sequence[str], None] = '2ee5f98d0e1e'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Store the uploaded CSV content on the job for async processing."""
    op.add_column(
        'csv_import_jobs',
        sa.Column('content', sa.LargeBinary(), nullable=False, server_default=''),
    )
    op.add_column(
        'email_tasks',
        sa.Column('updated_at', sa.DateTime(timezone=True), nullable=False, server_default=sa.text('now()')),
    )


def downgrade() -> None:
    op.drop_column('email_tasks', 'updated_at')
    op.drop_column('csv_import_jobs', 'content')
