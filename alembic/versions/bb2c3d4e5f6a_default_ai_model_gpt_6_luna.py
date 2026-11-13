"""Switch the default plan AI model to gpt-6-luna.

Revision ID: bb2c3d4e5f6a
Revises: aa1b2c3d4e5f
Create Date: 2026-10-23
"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = "bb2c3d4e5f6a"
down_revision: Union[str, Sequence[str], None] = "aa1b2c3d4e5f"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.alter_column("plans", "ai_model", server_default="gpt-6-luna")
    # Only plans still on the old default are moved; custom choices are kept.
    op.execute(sa.text("UPDATE plans SET ai_model = 'gpt-6-luna' WHERE ai_model = 'glm-5.3'"))


def downgrade() -> None:
    op.alter_column("plans", "ai_model", server_default="glm-5.3")
    op.execute(sa.text("UPDATE plans SET ai_model = 'glm-5.3' WHERE ai_model = 'gpt-6-luna'"))
