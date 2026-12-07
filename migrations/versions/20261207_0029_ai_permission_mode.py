"""Store the agent permission mode per AI conversation."""

import sqlalchemy as sa
from alembic import op

revision = "0029"
down_revision = "0028"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "ai_conversations",
        sa.Column(
            "permission_mode",
            sa.Enum(
                "default",
                "accept_edits",
                "plan",
                "auto",
                name="ai_permission_mode",
                native_enum=False,
                create_constraint=True,
                length=32,
            ),
            nullable=False,
            server_default="default",
        ),
    )


def downgrade() -> None:
    op.drop_column("ai_conversations", "permission_mode")
