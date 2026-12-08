"""Department metadata and unique, private department knowledge bases.

Revision ID: 0021b
Revises: 0021
"""

import uuid

import sqlalchemy as sa
from alembic import op

revision = "0021b"
down_revision = "0021"
branch_labels = None
depends_on = None


def backfill(connection) -> None:  # noqa: ANN001
    """Retry-safe; never infer content ACLs from department ownership."""
    departments = connection.execute(
        sa.text("""
        SELECT d.id, d.organization_id, d.name FROM departments d
        WHERE NOT EXISTS (SELECT 1 FROM kb_spaces s WHERE s.department_id = d.id)
    """)
    ).mappings()
    for dept in departments:
        connection.execute(
            sa.text("""
            INSERT INTO kb_spaces
                (id, organization_id, department_id, name, created_at, updated_at)
            VALUES (:id, :organization_id, :department_id, :name, now(), now())
            ON CONFLICT (department_id) DO NOTHING
        """),
            {
                "id": uuid.uuid4(),
                "organization_id": dept["organization_id"],
                "department_id": dept["id"],
                "name": dept["name"],
            },
        )


def upgrade() -> None:
    op.add_column("departments", sa.Column("description", sa.Text(), nullable=True))
    op.add_column("departments", sa.Column("head_user_id", sa.Uuid(), nullable=True))
    op.create_foreign_key(
        "fk_departments_head_user", "departments", "users", ["head_user_id"], ["id"], ondelete="SET NULL"
    )
    op.add_column("kb_spaces", sa.Column("department_id", sa.Uuid(), nullable=True))
    op.create_foreign_key(
        "fk_kb_spaces_department", "kb_spaces", "departments", ["department_id"], ["id"], ondelete="SET NULL"
    )
    op.create_unique_constraint("uq_kb_spaces_department_id", "kb_spaces", ["department_id"])
    backfill(op.get_bind())


def downgrade() -> None:
    # Keep provisioned spaces and their content; only remove the association and metadata.
    op.drop_constraint("uq_kb_spaces_department_id", "kb_spaces", type_="unique")
    op.drop_constraint("fk_kb_spaces_department", "kb_spaces", type_="foreignkey")
    op.drop_column("kb_spaces", "department_id")
    op.drop_constraint("fk_departments_head_user", "departments", type_="foreignkey")
    op.drop_column("departments", "head_user_id")
    op.drop_column("departments", "description")
