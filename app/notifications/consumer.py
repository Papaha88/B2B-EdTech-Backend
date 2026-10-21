"""In-app notifications consumer: listens to domain events and creates
Notification records for the appropriate users.

Runs as a separate Kafka consumer group (``edtech-in-app-notifications``)
alongside the analytics and email consumers. Each event is processed
independently — failure to create a notification does not affect the
business transaction that emitted the event.
"""

from __future__ import annotations

import asyncio
import json
import logging
import uuid
from datetime import datetime, timezone
from typing import Any

import aiokafka
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.infrastructure.config import get_settings
from app.infrastructure.db.engine import get_session_factory
from app.notifications.in_app_models import Notification
from app.notifications.rules import NOTIFICATION_RULES
from app.users.models import User

logger = logging.getLogger(__name__)


async def _enrich(
    session: AsyncSession,
    rule: dict[str, Any],
    event: dict[str, Any],
    org_id: uuid.UUID,
) -> dict[str, Any]:
    """Fetch DB data needed to fill body_template placeholders."""
    payload = event.get("payload", {})
    ctx: dict[str, Any] = {}

    for field in rule.get("payload_fields", []):
        ctx[field] = payload.get(field)

    for field in rule.get("enrich", []):
        if field == "lesson_title":
            lesson_id = _uuid_or_none(payload.get("lesson_id"))
            if lesson_id:
                from app.lessons.models import Lesson

                lesson = await session.get(Lesson, lesson_id)
                ctx["lesson_title"] = lesson.title if lesson else "неизвестный урок"
            else:
                ctx["lesson_title"] = "неизвестный урок"

        elif field == "course_title":
            course_id = _uuid_or_none(payload.get("course_id"))
            if course_id:
                from app.lessons.models import Course

                course = await session.get(Course, course_id)
                ctx["course_title"] = course.title if course else "неизвестный курс"
            else:
                ctx["course_title"] = "неизвестный курс"

    return ctx


def _uuid_or_none(value: Any) -> uuid.UUID | None:
    if value is None:
        return None
    try:
        return uuid.UUID(str(value))
    except (ValueError, TypeError):
        return None


async def _resolve_recipients(
    session: AsyncSession,
    rule: dict[str, Any],
    event: dict[str, Any],
    org_id: uuid.UUID,
) -> list[uuid.UUID]:
    """Determine which user IDs should receive the notification.

    Direct-id strategies (event_employee, event_actor) verify org membership
    to prevent cross-tenant notification creation.
    """
    strategy = rule["recipient_strategy"]
    payload = event.get("payload", {})

    if strategy == "event_employee":
        emp_id = _uuid_or_none(payload.get("employee_id"))
        if not emp_id:
            return []
        # Verify the employee belongs to this org
        result = await session.execute(
            select(User.id).where(
                User.id == emp_id,
                User.organization_id == org_id,
                User.status == "active",
            )
        )
        return [row[0] for row in result]

    if strategy == "event_actor":
        actor_id = _uuid_or_none(event.get("actor_id"))
        if not actor_id:
            return []
        # Verify the actor belongs to this org
        result = await session.execute(
            select(User.id).where(
                User.id == actor_id,
                User.organization_id == org_id,
            )
        )
        return [row[0] for row in result]

    if strategy in ("org_admins", "org_methodists"):
        role = "admin" if strategy == "org_admins" else "methodist"
        result = await session.execute(
            select(User.id).where(
                User.organization_id == org_id,
                User.role_code == role,
                User.status == "active",
            )
        )
        return [row[0] for row in result]

    return []


async def _create_achievement_notifications(
    session: AsyncSession,
    event: dict[str, Any],
    organization_id: uuid.UUID,
) -> int:
    """Persist each newly earned level and notify the employee exactly once."""
    employee_id = _uuid_or_none(event.get("payload", {}).get("employee_id"))
    if employee_id is None:
        return 0

    from app.achievements.models import AchievementAward
    from app.achievements.service import get_employee_achievements
    from sqlalchemy.dialects.postgresql import insert as pg_insert

    employee = await session.execute(
        select(User.id).where(
            User.id == employee_id,
            User.organization_id == organization_id,
            User.status == "active",
        )
    )
    if employee.scalar_one_or_none() is None:
        return 0

    progress = await get_employee_achievements(
        session,
        organization_id=organization_id,
        employee_id=employee_id,
    )
    awards_created = 0
    for achievement in progress["achievements"]:
        for level in achievement["levels"]:
            if not level["achieved"]:
                continue

            award_id = uuid.uuid5(
                uuid.NAMESPACE_URL,
                (
                    f"achievement-award:{organization_id}:{employee_id}:"
                    f"{achievement['id']}:{level['level']}"
                ),
            )
            award_insert = (
                pg_insert(AchievementAward.__table__)
                .values(
                    id=award_id,
                    organization_id=organization_id,
                    employee_id=employee_id,
                    achievement_id=achievement["id"],
                    level=level["level"],
                )
                .on_conflict_do_nothing(
                    constraint="uq_achievement_award_employee_level"
                )
                .returning(AchievementAward.id)
            )
            inserted_award = await session.execute(award_insert)
            if inserted_award.scalar_one_or_none() is None:
                continue

            from app.audit.service import record_action
            from app.events.outbox import emit_event

            metadata = {
                "achievement_id": achievement["id"],
                "achievement_title": achievement["title"],
                "level": level["level"],
                "level_title": level["title"],
            }
            await record_action(
                session,
                organization_id=organization_id,
                actor_id=employee_id,
                action="achievement.earned",
                target_type="achievement_award",
                target_id=award_id,
                metadata=metadata,
            )
            await emit_event(
                session,
                event_type="achievement.earned",
                aggregate_type="achievement_award",
                aggregate_id=award_id,
                actor_id=employee_id,
                organization_id=organization_id,
                payload={"employee_id": str(employee_id), **metadata},
            )
            awards_created += 1

    await session.flush()
    return awards_created


async def _create_notifications_from_event(
    event: dict[str, Any],
    session: AsyncSession | None = None,
) -> int:
    """Process a single domain event and create Notification records.

    If ``session`` is provided (testing), use it directly without committing.
    Otherwise create an independent session (production consumer path).
    """
    event_type = event.get("event_type")
    rule = NOTIFICATION_RULES.get(event_type)
    if rule is None:
        return 0

    org_id = _uuid_or_none(event.get("organization_id"))
    if org_id is None:
        return 0

    async def _do(sess: AsyncSession) -> int:
        recipients = await _resolve_recipients(sess, rule, event, org_id)
        if not recipients:
            return 0

        ctx = await _enrich(sess, rule, event, org_id)

        # Format title and body — guard against None rendering as "None"
        format_ctx = {k: (v if v is not None else "—") for k, v in ctx.items()}
        try:
            title = rule["title"].format(**format_ctx) if "{" in rule["title"] else rule["title"]
            body = rule["body_template"].format(**format_ctx)
        except (KeyError, IndexError):
            title = rule["title"]
            body = rule["body_template"]

        notif_data = {k: v for k, v in ctx.items() if v is not None}
        event_id_str = event.get("event_id")

        from sqlalchemy.dialects.postgresql import insert as pg_insert

        count = 0
        for user_id in recipients:
            stmt = pg_insert(Notification.__table__).values(
                organization_id=org_id,
                user_id=user_id,
                type=rule["type"],
                title=title,
                body=body,
                data=notif_data,
                event_id=event_id_str,
            )
            stmt = stmt.on_conflict_do_nothing(
                index_elements=["event_id", "user_id"],
            )
            result = await sess.execute(stmt)
            count += result.rowcount
        if event_type == "attempt.completed":
            count += await _create_achievement_notifications(sess, event, org_id)
        await sess.flush()
        return count

    if session is not None:
        # Test path: let exceptions propagate so tests catch real bugs
        return await _do(session)

    factory = get_session_factory()
    try:
        async with factory() as own_session:
            count = await _do(own_session)
            await own_session.commit()
            return count
    except Exception:
        logger.exception("Failed to create in-app notifications for event %s", event_type)
        return 0


async def in_app_notifications_consumer_loop() -> None:
    """Consume domain events from Kafka and create in-app notifications."""
    settings = get_settings()
    consumer = aiokafka.AIOKafkaConsumer(
        settings.kafka_topic_domain_events,
        bootstrap_servers=settings.kafka_bootstrap_servers,
        group_id="edtech-in-app-notifications",
        value_deserializer=lambda v: json.loads(v.decode("utf-8")),
        enable_auto_commit=False,
    )
    await consumer.start()
    logger.info("In-app notifications consumer started")
    try:
        while True:
            data = await consumer.getmany(timeout_ms=1000)
            for topic_partition, messages in data.items():
                for message in messages:
                    event = message.value
                    if not isinstance(event, dict):
                        continue
                    try:
                        await _create_notifications_from_event(event)
                    except Exception:
                        logger.exception(
                            "In-app notification processing failed for event %s",
                            event.get("event_type"),
                        )
                    await consumer.commit({topic_partition: message.offset + 1})
    finally:
        await consumer.stop()
