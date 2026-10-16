"""Lesson reviews: semi-anonymous employee feedback on completed lessons."""

from __future__ import annotations

import uuid
from datetime import datetime

from sqlalchemy import (
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    Text,
    UniqueConstraint,
)
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.infrastructure.db.base import Base, TimestampMixin, UUIDPrimaryKeyMixin


class LessonReview(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """Employee review of a completed lesson.

    Semi-anonymous: ``employee_id`` is stored for accountability and uniqueness
    but is never exposed through admin-facing review endpoints. The field is
    only visible to the employee themselves (via ``/me/reviews``) and to
    internal infrastructure (Kafka/ClickHouse event envelope ``actor_id``).
    """

    __tablename__ = "lesson_reviews"

    organization_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("organizations.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    lesson_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("lessons.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    lesson_version_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("lesson_versions.id", ondelete="RESTRICT"),
        nullable=False,
    )
    employee_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
        # NOT indexed on purpose — admin queries never filter by employee_id;
        # the unique constraint below provides the lookup path for upserts.
    )
    rating: Mapped[int] = mapped_column(Integer, nullable=False)
    comment: Mapped[str | None] = mapped_column(Text, nullable=True)

    __table_args__ = (
        UniqueConstraint("lesson_id", "employee_id", name="uq_lesson_review_employee"),
        CheckConstraint("rating >= 1 AND rating <= 5", name="ck_lesson_reviews_rating_range"),
        Index("ix_lesson_reviews_org_employee", "organization_id", "employee_id"),
    )
