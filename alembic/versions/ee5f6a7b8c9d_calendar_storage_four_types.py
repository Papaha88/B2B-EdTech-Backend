"""Calendar storage: lesson_deadline type, all-day local dates, Google mapping.

Revision ID: ee5f6a7b8c9d
Revises: dd4e5f6a7b8c
Create Date: 2026-11-02
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = "ee5f6a7b8c9d"
down_revision: Union[str, Sequence[str], None] = "dd4e5f6a7b8c"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

TABLE = "calendar_events"
FK_ASSIGNMENT = "fk_calendar_events_assignment_id_assignments"

# (short name, condition); the naming convention renders ck_calendar_events_<name>.
NEW_CHECKS = [
    (
        "all_day_dates",
        "(all_day AND local_date IS NOT NULL AND local_end_date IS NOT NULL"
        " AND local_end_date > local_date)"
        " OR (NOT all_day AND local_date IS NULL AND local_end_date IS NULL)",
    ),
    (
        "deadline_shape",
        "type <> 'lesson_deadline' OR (all_day AND assignment_id IS NOT NULL"
        " AND organizer_id IS NULL AND meeting_url IS NULL)",
    ),
    ("organizer_only_meetings", "type = 'internal_meeting' OR organizer_id IS NULL"),
    ("external_pair", "(external_id IS NULL) = (external_calendar_id IS NULL)"),
    ("external_needs_id", "type <> 'external_google' OR external_id IS NOT NULL"),
]


def upgrade() -> None:
    op.add_column(TABLE, sa.Column("local_date", sa.Date(), nullable=True))
    op.add_column(TABLE, sa.Column("local_end_date", sa.Date(), nullable=True))
    op.add_column(TABLE, sa.Column("external_ical_uid", sa.String(length=1024), nullable=True))
    op.add_column(
        TABLE, sa.Column("external_updated_at", sa.DateTime(timezone=True), nullable=True)
    )

    # Rows of the previous revision that were already all-day (none are written
    # by the service, but keep the new constraint satisfiable): derive the dates
    # from the stored zone.
    op.execute(
        f"""
        UPDATE {TABLE}
        SET local_date = (start_at AT TIME ZONE timezone)::date,
            local_end_date = (end_at AT TIME ZONE timezone)::date
        WHERE all_day
        """
    )

    op.drop_constraint(op.f("ck_calendar_events_type"), TABLE, type_="check")
    op.create_check_constraint(
        "type",
        TABLE,
        "type IN ('internal_meeting', 'study_slot', 'lesson_deadline', 'external_google')",
    )
    for name, condition in NEW_CHECKS:
        op.create_check_constraint(name, TABLE, condition)

    # A study slot or deadline is meaningless without its assignment.
    op.drop_constraint(FK_ASSIGNMENT, TABLE, type_="foreignkey")
    op.create_foreign_key(
        FK_ASSIGNMENT, TABLE, "assignments", ["assignment_id"], ["id"], ondelete="CASCADE"
    )

    op.create_index(
        "uq_calendar_events_deadline_assignment",
        TABLE,
        ["assignment_id"],
        unique=True,
        postgresql_where=sa.text("type = 'lesson_deadline'"),
    )


def downgrade() -> None:
    op.drop_index("uq_calendar_events_deadline_assignment", table_name=TABLE)

    op.drop_constraint(FK_ASSIGNMENT, TABLE, type_="foreignkey")
    op.create_foreign_key(
        FK_ASSIGNMENT, TABLE, "assignments", ["assignment_id"], ["id"], ondelete="SET NULL"
    )

    for name, _ in reversed(NEW_CHECKS):
        op.drop_constraint(op.f(f"ck_calendar_events_{name}"), TABLE, type_="check")

    # The previous revision has no such type: its rows cannot be kept.
    op.execute(f"DELETE FROM {TABLE} WHERE type = 'lesson_deadline'")
    op.drop_constraint(op.f("ck_calendar_events_type"), TABLE, type_="check")
    op.create_check_constraint(
        "type", TABLE, "type IN ('internal_meeting', 'study_slot', 'external_google')"
    )

    op.drop_column(TABLE, "external_updated_at")
    op.drop_column(TABLE, "external_ical_uid")
    op.drop_column(TABLE, "local_end_date")
    op.drop_column(TABLE, "local_date")
