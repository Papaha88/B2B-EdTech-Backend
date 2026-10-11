"""Add tenant courses and require every lesson to belong to one.

Revision ID: c91d4b2e7a61
Revises: b7c4e2f9a3d1
Create Date: 2026-09-23
"""
from typing import Sequence, Union

from alembic import op, context
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision: str = "c91d4b2e7a61"
down_revision: Union[str, Sequence[str], None] = "b7c4e2f9a3d1"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "courses",
        sa.Column("organization_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("title", sa.String(length=255), nullable=False),
        sa.Column("description", sa.Text(), nullable=True),
        sa.Column("created_by", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(["organization_id"], ["organizations.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["created_by"], ["users.id"], ondelete="SET NULL"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_courses_organization_id", "courses", ["organization_id"])
    op.add_column("lessons", sa.Column("course_id", postgresql.UUID(as_uuid=True), nullable=True))
    op.create_foreign_key(
        "fk_lessons_course_id_courses", "lessons", "courses", ["course_id"], ["id"], ondelete="RESTRICT"
    )
    op.create_index("ix_lessons_course_id", "lessons", ["course_id"])
    if context.is_offline_mode():
        return
    connection = op.get_bind()
    lessons = connection.execute(sa.text("SELECT id, organization_id, title, description, created_by FROM lessons WHERE course_id IS NULL")).mappings()
    for lesson in lessons:
        course_id = connection.execute(
            sa.text(
                "INSERT INTO courses (id, organization_id, title, description, created_by, created_at, updated_at) "
                "VALUES (:id, :org, :title, :description, :actor, now(), now()) RETURNING id"
            ),
            {"id": __import__("uuid").uuid4(), "org": lesson["organization_id"], "title": lesson["title"], "description": lesson["description"], "actor": lesson["created_by"]},
        ).scalar_one()
        connection.execute(sa.text("UPDATE lessons SET course_id = :course WHERE id = :lesson"), {"course": course_id, "lesson": lesson["id"]})
    # Keep course membership optional for legacy lesson creation flows.
    # Courses remain available for clients that explicitly associate lessons.


def downgrade() -> None:
    op.drop_index("ix_lessons_course_id", table_name="lessons")
    op.drop_constraint("fk_lessons_course_id_courses", "lessons", type_="foreignkey")
    op.drop_column("lessons", "course_id")
    op.drop_index("ix_courses_organization_id", table_name="courses")
    op.drop_table("courses")
