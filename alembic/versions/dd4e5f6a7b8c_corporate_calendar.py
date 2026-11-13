"""Corporate calendar: events and attendees.

Revision ID: dd4e5f6a7b8c
Revises: cc3d4e5f6a7b
Create Date: 2026-11-02
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision: str = "dd4e5f6a7b8c"
down_revision: Union[str, Sequence[str], None] = "cc3d4e5f6a7b"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "calendar_events",
        sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("organization_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("owner_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("organizer_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("type", sa.String(length=32), nullable=False),
        sa.Column("status", sa.String(length=16), nullable=False, server_default="confirmed"),
        sa.Column("title", sa.String(length=255), nullable=False),
        sa.Column("description", sa.Text(), nullable=True),
        sa.Column("start_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("end_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("timezone", sa.String(length=64), nullable=False, server_default="UTC"),
        sa.Column("all_day", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("lesson_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("assignment_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("department_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("meeting_url", sa.String(length=2048), nullable=True),
        sa.Column("meeting_url_source", sa.String(length=16), nullable=True),
        sa.Column("conference_status", sa.String(length=16), nullable=True),
        sa.Column("client_request_id", sa.String(length=64), nullable=True),
        sa.Column("version", sa.Integer(), nullable=False, server_default="1"),
        sa.Column("cancelled_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_by", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("external_id", sa.String(length=1024), nullable=True),
        sa.Column("external_calendar_id", sa.String(length=1024), nullable=True),
        sa.Column("external_etag", sa.String(length=255), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(
            ["organization_id"], ["organizations.id"],
            name=op.f("fk_calendar_events_organization_id_organizations"), ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["owner_id"], ["users.id"],
            name=op.f("fk_calendar_events_owner_id_users"), ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["organizer_id"], ["users.id"],
            name=op.f("fk_calendar_events_organizer_id_users"), ondelete="SET NULL",
        ),
        sa.ForeignKeyConstraint(
            ["lesson_id"], ["lessons.id"],
            name=op.f("fk_calendar_events_lesson_id_lessons"), ondelete="SET NULL",
        ),
        sa.ForeignKeyConstraint(
            ["assignment_id"], ["assignments.id"],
            name=op.f("fk_calendar_events_assignment_id_assignments"), ondelete="SET NULL",
        ),
        sa.ForeignKeyConstraint(
            ["department_id"], ["departments.id"],
            name=op.f("fk_calendar_events_department_id_departments"), ondelete="SET NULL",
        ),
        sa.ForeignKeyConstraint(
            ["created_by"], ["users.id"],
            name=op.f("fk_calendar_events_created_by_users"), ondelete="SET NULL",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_calendar_events")),
        sa.CheckConstraint("end_at > start_at", name="range"),
        sa.CheckConstraint(
            "type IN ('internal_meeting', 'study_slot', 'external_google')",
            name="type",
        ),
        sa.CheckConstraint(
            "status IN ('confirmed', 'cancelled')", name="status"
        ),
    )
    op.create_index(
        "ix_calendar_events_owner_window", "calendar_events",
        ["organization_id", "owner_id", "start_at"],
    )
    op.create_index(
        "ix_calendar_events_window", "calendar_events",
        ["organization_id", "start_at", "end_at"],
    )
    op.create_index(
        "uq_calendar_events_client_request", "calendar_events",
        ["owner_id", "client_request_id"],
        unique=True,
        postgresql_where=sa.text("client_request_id IS NOT NULL"),
    )
    op.create_index(
        "uq_calendar_events_external", "calendar_events",
        ["owner_id", "external_calendar_id", "external_id"],
        unique=True,
        postgresql_where=sa.text("external_id IS NOT NULL"),
    )

    op.create_table(
        "calendar_event_attendees",
        sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("organization_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("event_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("user_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("rsvp_status", sa.String(length=16), nullable=False, server_default="needs_action"),
        sa.Column("responded_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(
            ["organization_id"], ["organizations.id"],
            name=op.f("fk_calendar_event_attendees_organization_id_organizations"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["event_id"], ["calendar_events.id"],
            name=op.f("fk_calendar_event_attendees_event_id_calendar_events"), ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["user_id"], ["users.id"],
            name=op.f("fk_calendar_event_attendees_user_id_users"), ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_calendar_event_attendees")),
        sa.UniqueConstraint("event_id", "user_id", name="uq_calendar_attendee_event_user"),
        sa.CheckConstraint(
            "rsvp_status IN ('needs_action', 'accepted', 'declined', 'tentative')",
            name="rsvp",
        ),
    )
    op.create_index(
        "ix_calendar_attendees_user", "calendar_event_attendees",
        ["organization_id", "user_id", "event_id"],
    )


def downgrade() -> None:
    op.drop_table("calendar_event_attendees")
    op.drop_table("calendar_events")
