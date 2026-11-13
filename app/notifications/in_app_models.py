"""In-app notification model (separate from email EmailTask)."""

from __future__ import annotations

import uuid
from datetime import datetime

from sqlalchemy import DateTime, ForeignKey, Index, String, Text
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.infrastructure.db.base import Base, TimestampMixin, UUIDPrimaryKeyMixin, utcnow


class Notification(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """In-app notification delivered to a specific user.

    Created by the in-app notifications consumer from domain events.
    Unread (``read_at IS NULL``) until the user marks it read.
    Auto-deleted 30 days after being marked read (cleanup worker).
    """

    __tablename__ = "notifications"

    organization_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("organizations.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    user_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    type: Mapped[str] = mapped_column(String(64), nullable=False)
    title: Mapped[str] = mapped_column(String(255), nullable=False)
    body: Mapped[str] = mapped_column(Text, nullable=False)
    data: Mapped[dict] = mapped_column(JSONB, default=dict, nullable=False)
    # Event_id from the domain event that created this notification.
    # Combined with user_id, provides idempotency against Kafka redelivery.
    event_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    read_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )

    __table_args__ = (
        # Fast "unread notifications for user X" queries
        Index("ix_notifications_user_read", "user_id", "read_at"),
        # Idempotency: one notification per (event_id, user_id)
        Index("uq_notifications_event_user", "event_id", "user_id", unique=True),
    )
