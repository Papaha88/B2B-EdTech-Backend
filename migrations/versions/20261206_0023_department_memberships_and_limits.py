"""Add direct multi-department membership and tenant-configurable limits.

Revision ID: 0023
Revises: 0022
"""

import uuid

import sqlalchemy as sa
from alembic import op

revision = "0023"
down_revision = "0022"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("organizations", sa.Column("max_departments_per_employee", sa.Integer(), nullable=True))
    op.add_column("organizations", sa.Column("max_projects_per_employee", sa.Integer(), nullable=True))
    op.create_check_constraint(
        op.f("ck_organizations_max_departments_per_employee_positive"),
        "organizations",
        "max_departments_per_employee IS NULL OR max_departments_per_employee > 0",
    )
    op.create_check_constraint(
        op.f("ck_organizations_max_projects_per_employee_positive"),
        "organizations",
        "max_projects_per_employee IS NULL OR max_projects_per_employee > 0",
    )
    op.create_table(
        "department_memberships",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("organization_id", sa.Uuid(), nullable=False),
        sa.Column("user_id", sa.Uuid(), nullable=False),
        sa.Column("department_id", sa.Uuid(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.ForeignKeyConstraint(["organization_id"], ["organizations.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["department_id"], ["departments.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "user_id", "department_id", name="uq_department_memberships_user_id_department_id"
        ),
    )
    op.create_index(
        "ix_department_memberships_org_user",
        "department_memberships",
        ["organization_id", "user_id"],
    )
    op.create_index(
        "ix_department_memberships_org_department",
        "department_memberships",
        ["organization_id", "department_id"],
    )
    rows = (
        op.get_bind()
        .execute(
            sa.text(
                "SELECT u.organization_id, u.id AS user_id, u.department_id FROM users u "
                "JOIN departments d ON d.id = u.department_id AND d.organization_id = u.organization_id"
            )
        )
        .mappings()
        .all()
    )
    for user in rows:
        op.get_bind().execute(
            sa.text(
                "INSERT INTO department_memberships (id, organization_id, user_id, department_id) "
                "VALUES (:id, :organization_id, :user_id, :department_id) "
                "ON CONFLICT (user_id, department_id) DO NOTHING"
            ),
            {"id": uuid.uuid4(), **user},
        )


def downgrade() -> None:
    op.drop_index("ix_department_memberships_org_department", table_name="department_memberships")
    op.drop_index("ix_department_memberships_org_user", table_name="department_memberships")
    op.drop_table("department_memberships")
    op.drop_constraint(
        op.f("ck_organizations_max_projects_per_employee_positive"), "organizations", type_="check"
    )
    op.drop_constraint(
        op.f("ck_organizations_max_departments_per_employee_positive"), "organizations", type_="check"
    )
    op.drop_column("organizations", "max_projects_per_employee")
    op.drop_column("organizations", "max_departments_per_employee")
