"""Store the page the user sent an agent request from (drives tutor mode on the lesson player)."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0031"
down_revision = "0030"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("ai_runs", sa.Column("page_context", postgresql.JSONB(), nullable=True))


def downgrade() -> None:
    op.drop_column("ai_runs", "page_context")
