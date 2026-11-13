"""Cleanup worker: auto-deletes read notifications older than 30 days."""

from __future__ import annotations

import asyncio
import logging
from datetime import timedelta

from sqlalchemy import delete

from app.infrastructure.db.base import utcnow
from app.infrastructure.db.engine import get_session_factory
from app.notifications.in_app_models import Notification

logger = logging.getLogger(__name__)

RETENTION_DAYS = 30
CLEANUP_INTERVAL = 3600  # 1 hour


async def notification_cleanup_loop() -> None:
    """Periodically delete read notifications older than RETENTION_DAYS.

    Unread notifications are never deleted.
    """
    factory = get_session_factory()
    while True:
        try:
            async with factory() as session:
                cutoff = utcnow() - timedelta(days=RETENTION_DAYS)
                result = await session.execute(
                    delete(Notification).where(
                        Notification.read_at.is_not(None),
                        Notification.read_at < cutoff,
                    )
                )
                deleted = result.rowcount
                if deleted:
                    logger.info("Cleaned up %d old read notifications", deleted)
                await session.commit()
        except Exception:
            logger.exception("Notification cleanup iteration failed")
        await asyncio.sleep(CLEANUP_INTERVAL)
