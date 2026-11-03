"""Corporate calendar: events and attendees (docs/AGENTS.md §24)."""

from __future__ import annotations

import uuid
from datetime import date, datetime

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    Date,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.infrastructure.db.base import Base, TimestampMixin, UUIDPrimaryKeyMixin

# lesson_deadline: system all-day marker of an assignment's due date. Until the
# materializer creates these rows, deadlines are derived at read time (service.py).
EVENT_TYPES = ("internal_meeting", "study_slot", "lesson_deadline", "external_google")
RSVP_STATUSES = ("needs_action", "accepted", "declined", "tentative")
CONFERENCE_STATUSES = ("pending", "ready", "failed")


class CalendarEvent(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    __tablename__ = "calendar_events"

    organization_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("organizations.id", ondelete="CASCADE"), nullable=False
    )
    # Whose calendar the event lives in. For internal meetings this is the organizer.
    owner_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    # Set for internal meetings only.
    organizer_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    type: Mapped[str] = mapped_column(String(32), nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="confirmed")
    title: Mapped[str] = mapped_column(String(255), nullable=False)
    description: Mapped[str | None] = mapped_column(Text, nullable=True)
    start_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    end_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    # IANA zone the author planned the event in (display + all-day dates).
    timezone: Mapped[str] = mapped_column(String(64), nullable=False, default="UTC")
    all_day: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    # All-day items keep the calendar date as the user sees it, in ``timezone``:
    # ``local_date`` is the first day, ``local_end_date`` the day after the last
    # (exclusive, like Google). start_at/end_at are the UTC bounds of those dates,
    # kept for range queries; the dates are the truth, so a deadline never slips
    # to another day because of UTC.
    local_date: Mapped[date | None] = mapped_column(Date, nullable=True)
    local_end_date: Mapped[date | None] = mapped_column(Date, nullable=True)

    lesson_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("lessons.id", ondelete="SET NULL"), nullable=True
    )
    # study_slot / lesson_deadline: the assignment they belong to; both go away with it.
    assignment_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("assignments.id", ondelete="CASCADE"), nullable=True
    )
    department_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("departments.id", ondelete="SET NULL"), nullable=True
    )

    meeting_url: Mapped[str | None] = mapped_column(String(2048), nullable=True)
    # "custom" = user-supplied link; "google_meet" = generated through Google.
    meeting_url_source: Mapped[str | None] = mapped_column(String(16), nullable=True)
    # Set while a Google Meet link is requested/being generated; null otherwise.
    conference_status: Mapped[str | None] = mapped_column(String(16), nullable=True)

    # Client-chosen key making POST idempotent per author (double drop, retry).
    client_request_id: Mapped[str | None] = mapped_column(String(64), nullable=True)

    # Optimistic concurrency: bumped on every change.
    version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    cancelled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_by: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )

    # External identifiers and versions (Google sync).
    external_id: Mapped[str | None] = mapped_column(String(1024), nullable=True)
    external_calendar_id: Mapped[str | None] = mapped_column(String(1024), nullable=True)
    external_etag: Mapped[str | None] = mapped_column(String(255), nullable=True)
    external_ical_uid: Mapped[str | None] = mapped_column(String(1024), nullable=True)
    # Google's own ``updated`` of the version we hold (conflict resolution).
    external_updated_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )

    __table_args__ = (
        CheckConstraint("end_at > start_at", name="range"),
        CheckConstraint(
            "type IN ('internal_meeting', 'study_slot', 'lesson_deadline', 'external_google')",
            name="type",
        ),
        CheckConstraint("status IN ('confirmed', 'cancelled')", name="status"),
        CheckConstraint(
            "(all_day AND local_date IS NOT NULL AND local_end_date IS NOT NULL"
            " AND local_end_date > local_date)"
            " OR (NOT all_day AND local_date IS NULL AND local_end_date IS NULL)",
            name="all_day_dates",
        ),
        CheckConstraint(
            "type <> 'lesson_deadline' OR (all_day AND assignment_id IS NOT NULL"
            " AND organizer_id IS NULL AND meeting_url IS NULL)",
            name="deadline_shape",
        ),
        CheckConstraint(
            "type = 'internal_meeting' OR organizer_id IS NULL", name="organizer_only_meetings"
        ),
        CheckConstraint(
            "(external_id IS NULL) = (external_calendar_id IS NULL)", name="external_pair"
        ),
        CheckConstraint(
            "type <> 'external_google' OR external_id IS NOT NULL", name="external_needs_id"
        ),
        # One system deadline per assignment.
        Index(
            "uq_calendar_events_deadline_assignment",
            "assignment_id",
            unique=True,
            postgresql_where=(type == "lesson_deadline"),
        ),
        # Grid query: one tenant, one calendar, a time window.
        Index("ix_calendar_events_owner_window", "organization_id", "owner_id", "start_at"),
        Index("ix_calendar_events_window", "organization_id", "start_at", "end_at"),
        Index(
            "uq_calendar_events_client_request",
            "owner_id",
            "client_request_id",
            unique=True,
            postgresql_where=(client_request_id.is_not(None)),
        ),
        # A synced Google event is cached once per calendar owner.
        Index(
            "uq_calendar_events_external",
            "owner_id",
            "external_calendar_id",
            "external_id",
            unique=True,
            postgresql_where=(external_id.is_not(None)),
        ),
    )


class CalendarEventAttendee(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    __tablename__ = "calendar_event_attendees"

    organization_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("organizations.id", ondelete="CASCADE"), nullable=False
    )
    event_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("calendar_events.id", ondelete="CASCADE"), nullable=False
    )
    user_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    rsvp_status: Mapped[str] = mapped_column(String(16), nullable=False, default="needs_action")
    responded_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    __table_args__ = (
        UniqueConstraint("event_id", "user_id", name="uq_calendar_attendee_event_user"),
        CheckConstraint(
            "rsvp_status IN ('needs_action', 'accepted', 'declined', 'tentative')",
            name="rsvp",
        ),
        Index("ix_calendar_attendees_user", "organization_id", "user_id", "event_id"),
    )
