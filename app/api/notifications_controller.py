"""In-app notification endpoints."""

from __future__ import annotations

import uuid
from datetime import datetime, timezone
from typing import Annotated

from litestar import Controller, get, post
from litestar.di import Provide
from litestar.params import Parameter
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.dtos import (
    NotificationResponse,
    PaginatedNotifications,
    UnreadCountResponse,
)
from app.auth.guards import load_user
from app.infrastructure.db.base import utcnow
from app.infrastructure.db.engine import get_db_session
from app.notifications.in_app_models import Notification
from app.users.models import User


class NotificationsController(Controller):
    path = "/notifications"
    dependencies = {
        "session": Provide(get_db_session),
        "user": Provide(load_user),
    }
    tags = ["notifications"]

    @get()
    async def list_notifications(
        self,
        session: AsyncSession,
        user: User,
        limit: Annotated[int, Parameter(ge=1, le=100)] = 20,
        offset: Annotated[int, Parameter(ge=0)] = 0,
        unread_only: Annotated[bool, Parameter()] = False,
    ) -> PaginatedNotifications:
        """List notifications for the current user. Unread first, then by created_at desc."""
        base_filter = [
            Notification.user_id == user.id,
            Notification.organization_id == user.organization_id,
        ]
        if unread_only:
            base_filter.append(Notification.read_at.is_(None))

        total = (
            await session.execute(
                select(func.count())
                .select_from(Notification)
                .where(*base_filter)
            )
        ).scalar_one()

        # Unread first (read_at IS NULL sorts before non-null in ascending),
        # then newest first.
        result = await session.execute(
            select(Notification)
            .where(*base_filter)
            .order_by(
                Notification.read_at.is_not(None),  # False (unread) first
                Notification.created_at.desc(),
                Notification.id,
            )
            .limit(limit)
            .offset(offset)
        )
        items = [
            NotificationResponse(
                id=str(n.id),
                type=n.type,
                title=n.title,
                body=n.body,
                data=n.data,
                read_at=n.read_at.isoformat() if n.read_at else None,
                created_at=n.created_at.isoformat() if n.created_at else None,
            )
            for n in result.scalars()
        ]
        return PaginatedNotifications(items=items, total=total, limit=limit, offset=offset)

    @get("/unread-count")
    async def unread_count(
        self,
        session: AsyncSession,
        user: User,
    ) -> UnreadCountResponse:
        """Count of unread notifications — for badge display (poll every 30s)."""
        count = (
            await session.execute(
                select(func.count())
                .select_from(Notification)
                .where(
                    Notification.user_id == user.id,
                    Notification.organization_id == user.organization_id,
                    Notification.read_at.is_(None),
                )
            )
        ).scalar_one()
        return UnreadCountResponse(unread=count)

    @post("/{notification_id:uuid}/read")
    async def mark_read(
        self,
        session: AsyncSession,
        notification_id: uuid.UUID,
        user: User,
    ) -> None:
        """Mark a single notification as read."""
        result = await session.execute(
            update(Notification)
            .where(
                Notification.id == notification_id,
                Notification.user_id == user.id,
                Notification.organization_id == user.organization_id,
                Notification.read_at.is_(None),  # only mark unread → read
            )
            .values(read_at=utcnow())
        )
        if result.rowcount == 0:
            from app.api.errors import NotFoundError

            raise NotFoundError("Notification not found")

    @post("/read-all")
    async def mark_all_read(
        self,
        session: AsyncSession,
        user: User,
    ) -> dict:
        """Mark all unread notifications as read."""
        result = await session.execute(
            update(Notification)
            .where(
                Notification.user_id == user.id,
                Notification.organization_id == user.organization_id,
                Notification.read_at.is_(None),
            )
            .values(read_at=utcnow())
        )
        return {"marked": result.rowcount}
