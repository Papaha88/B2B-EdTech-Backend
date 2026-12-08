"""Lower the Free plan employee limit from 25 to 10."""

from alembic import op

revision = "0036"
down_revision = "0035"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("UPDATE plans SET max_employees = 10 WHERE code = 'free'")


def downgrade() -> None:
    op.execute("UPDATE plans SET max_employees = 25 WHERE code = 'free'")
