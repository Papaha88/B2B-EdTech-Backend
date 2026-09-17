"""departments tree: parent_id/path/depth/status + outbox department_id

Revision ID: b7c4e2f9a3d1
Revises: a1f3c7d9b2e4
Create Date: 2026-09-17 20:00:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

# revision identifiers, used by Alembic.
revision: str = 'b7c4e2f9a3d1'
down_revision: Union[str, Sequence[str], None] = 'a1f3c7d9b2e4'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

# Sentinel used to fold NULL parent_id into the sibling-name unique index
# (spec §5.1). For PostgreSQL >= 15, UNIQUE NULLS NOT DISTINCT would also work.
_SENTINEL_PARENT = "00000000-0000-0000-0000-000000000000"


def upgrade() -> None:
    """Additive migration: existing departments become tree roots."""
    # 1. New columns (nullable first, backfilled, then set NOT NULL)
    op.add_column(
        'departments',
        sa.Column('parent_id', sa.UUID(), nullable=True),
    )
    op.create_foreign_key(
        'fk_departments_parent_id_departments',
        'departments',
        'departments',
        ['parent_id'],
        ['id'],
        ondelete='RESTRICT',
    )
    op.add_column('departments', sa.Column('path', sa.Text(), nullable=True))
    op.add_column('departments', sa.Column('depth', sa.SmallInteger(), nullable=True))
    # op.add_column does not create enum types automatically
    status_enum = postgresql.ENUM('active', 'archived', name='department_status')
    status_enum.create(op.get_bind(), checkfirst=True)
    op.add_column(
        'departments',
        sa.Column('status', status_enum, nullable=True, server_default='active'),
    )

    # 2. Backfill: every existing department becomes a root
    op.execute("UPDATE departments SET path = '/' || id || '/', depth = 1, status = 'active'")

    # 3. Tighten constraints
    op.alter_column('departments', 'path', nullable=False)
    op.alter_column('departments', 'depth', nullable=False)
    op.alter_column('departments', 'status', nullable=False)

    # 4. Replace org-wide name uniqueness with sibling uniqueness
    op.drop_constraint('uq_department_org_name', 'departments', type_='unique')
    op.execute(
        f"""
        CREATE UNIQUE INDEX uq_department_sibling_name
          ON departments (organization_id,
                          (COALESCE(parent_id, '{_SENTINEL_PARENT}'::uuid)), name)
        """
    )
    op.create_index(
        'ix_departments_org_parent', 'departments', ['organization_id', 'parent_id']
    )
    op.execute(
        "CREATE INDEX ix_departments_path ON departments (path text_pattern_ops)"
    )
    op.create_index('ix_users_department_id', 'users', ['department_id'])

    # 5. Optional department context in the event envelope (spec §8.2)
    op.add_column('outbox_events', sa.Column('department_id', sa.UUID(), nullable=True))


def downgrade() -> None:
    op.drop_column('outbox_events', 'department_id')
    op.drop_index('ix_users_department_id', table_name='users')
    op.execute("DROP INDEX IF EXISTS ix_departments_path")
    op.drop_index('ix_departments_org_parent', table_name='departments')
    op.execute("DROP INDEX IF EXISTS uq_department_sibling_name")
    # Restore the stricter org-wide uniqueness; fails if same-named siblings
    # exist in different branches, which is expected.
    op.create_unique_constraint(
        'uq_department_org_name', 'departments', ['organization_id', 'name']
    )
    op.alter_column('departments', 'status', nullable=True)
    op.alter_column('departments', 'depth', nullable=True)
    op.alter_column('departments', 'path', nullable=True)
    op.drop_constraint('fk_departments_parent_id_departments', 'departments', type_='foreignkey')
    op.drop_column('departments', 'parent_id')
    op.drop_column('departments', 'path')
    op.drop_column('departments', 'depth')
    op.drop_column('departments', 'status')
    postgresql.ENUM(name='department_status').drop(op.get_bind(), checkfirst=True)
