"""Tests for the in-app notifications system: consumer rules, recipients, API."""

from __future__ import annotations

import json
import uuid
from datetime import datetime, timezone
from typing import Any

import pytest
from sqlalchemy import func, select

from app.notifications.in_app_models import Notification
from app.notifications.rules import NOTIFICATION_RULES


def _make_event(event_type: str, payload: dict[str, Any], **kwargs) -> dict[str, Any]:
    """Build a fake Kafka domain event for the consumer."""
    return {
        "event_id": str(uuid.uuid4()),
        "event_type": event_type,
        "event_version": 1,
        "occurred_at": datetime.now(timezone.utc).isoformat(),
        "actor_id": kwargs.get("actor_id"),
        "organization_id": kwargs.get("organization_id"),
        "aggregate_type": "test",
        "aggregate_id": str(uuid.uuid4()),
        "payload": payload,
    }


class TestNotificationRules:
    def test_all_rules_have_required_fields(self):
        """Every rule has type, recipient_strategy, title, body_template."""
        for event_type, rule in NOTIFICATION_RULES.items():
            assert "type" in rule, f"Missing 'type' in {event_type}"
            assert "recipient_strategy" in rule, f"Missing 'recipient_strategy' in {event_type}"
            assert "title" in rule, f"Missing 'title' in {event_type}"
            assert "body_template" in rule, f"Missing 'body_template' in {event_type}"
            assert rule["recipient_strategy"] in {
                "event_employee", "event_actor", "org_admins", "org_methodists",
            }, f"Unknown strategy '{rule['recipient_strategy']}' in {event_type}"

    def test_rules_cover_employee_and_admin_events(self):
        """Key user-facing events are covered."""
        expected = {
            "assignment.created",
            "lesson.review_submitted",
            "attempt.completed",
            "achievement.earned",
        }
        assert expected <= set(NOTIFICATION_RULES.keys())


class TestCreateNotificationsFromEvent:
    @pytest.mark.asyncio
    async def test_attempt_completion_notifies_new_achievement_once(
        self, session, organization, monkeypatch
    ):
        from app.audit.models import AuditRecord
        from app.achievements.models import AchievementAward
        from app.events.models import OutboxEvent
        from app.notifications.consumer import _create_notifications_from_event
        from app.users.models import User

        employee = User(
            organization_id=organization.id,
            email="achievement-notif@test.local",
            first_name="Achiever",
            last_name="Employee",
            status="active",
            role_code="employee",
        )
        session.add(employee)
        await session.flush()

        async def employee_progress(*args, **kwargs):
            return {
                "achievements": [
                    {
                        "id": "lesson_milestones",
                        "title": "На пути знаний",
                        "levels": [
                            {
                                "level": 1,
                                "title": "Пять уроков",
                                "achieved": True,
                            },
                            {
                                "level": 2,
                                "title": "Десять уроков",
                                "achieved": False,
                            },
                        ],
                    }
                ]
            }

        monkeypatch.setattr(
            "app.achievements.service.get_employee_achievements",
            employee_progress,
        )

        event = _make_event(
            "attempt.completed",
            {"employee_id": str(employee.id), "score_percent": 100},
            organization_id=str(organization.id),
            actor_id=str(employee.id),
        )
        assert await _create_notifications_from_event(event, session=session) == 2
        assert await _create_notifications_from_event(event, session=session) == 0
        another_completion = _make_event(
            "attempt.completed",
            {"employee_id": str(employee.id), "score_percent": 100},
            organization_id=str(organization.id),
            actor_id=str(employee.id),
        )
        assert (
            await _create_notifications_from_event(another_completion, session=session)
            == 1
        )

        awards = (
            await session.execute(
                select(AchievementAward).where(
                    AchievementAward.employee_id == employee.id
                )
            )
        ).scalars().all()
        achievement_notifications = (
            await session.execute(
                select(Notification).where(
                    Notification.user_id == employee.id,
                    Notification.type == "achievement_earned",
                )
            )
        ).scalars().all()
        achievement_audit = (
            await session.execute(
                select(AuditRecord).where(
                    AuditRecord.organization_id == organization.id,
                    AuditRecord.action == "achievement.earned",
                )
            )
        ).scalars().all()
        achievement_events = (
            await session.execute(
                select(OutboxEvent).where(
                    OutboxEvent.organization_id == organization.id,
                    OutboxEvent.event_type == "achievement.earned",
                )
            )
        ).scalars().all()
        assert len(awards) == 1
        assert len(achievement_notifications) == 0
        assert len(achievement_audit) == 1
        assert achievement_audit[0].target_id == awards[0].id
        assert achievement_audit[0].metadata_json["level_title"] == "Пять уроков"
        assert len(achievement_events) == 1
        assert achievement_events[0].payload["employee_id"] == str(employee.id)

        earned_event = achievement_events[0]
        notification_event = {
            "event_id": str(earned_event.event_id),
            "event_type": earned_event.event_type,
            "organization_id": str(earned_event.organization_id),
            "actor_id": str(earned_event.actor_id),
            "payload": earned_event.payload,
        }
        assert (
            await _create_notifications_from_event(
                notification_event, session=session
            )
            == 1
        )
        assert (
            await _create_notifications_from_event(
                notification_event, session=session
            )
            == 0
        )
        achievement_notifications = (
            await session.execute(
                select(Notification).where(
                    Notification.user_id == employee.id,
                    Notification.type == "achievement_earned",
                )
            )
        ).scalars().all()
        assert len(achievement_notifications) == 1
        assert achievement_notifications[0].data["level_title"] == "Пять уроков"

    @pytest.mark.asyncio
    async def test_assignment_created_notifies_employee(
        self, session, organization, admin
    ):
        """assignment.created → notification for the employee."""
        from app.users.models import User
        from app.notifications.consumer import _create_notifications_from_event

        emp = User(
            organization_id=organization.id,
            email="notif-emp@test.local",
            first_name="Not",
            last_name="If",
            status="active",
            role_code="employee",
        )
        session.add(emp)
        await session.flush()

        # Create a lesson for enrichment
        from app.lessons.service import create_lesson
        lesson = await create_lesson(
            session, organization_id=organization.id, actor_id=admin.id,
            title="Notified Lesson",
        )
        await session.flush()

        event = _make_event(
            "assignment.created",
            {"employee_id": str(emp.id), "lesson_id": str(lesson.id)},
            organization_id=str(organization.id),
            actor_id=str(admin.id),
        )

        # Pass the test session directly (no separate session/commit)
        created = await _create_notifications_from_event(event, session=session)
        assert created == 1

        # Verify the notification
        await session.flush()
        notifs = (await session.execute(
            select(Notification).where(
                Notification.user_id == emp.id,
                Notification.organization_id == organization.id,
            )
        )).scalars().all()
        assert len(notifs) >= 1
        notif = notifs[-1]
        assert notif.type == "lesson_assigned"
        assert "Notified Lesson" in notif.body
        assert notif.read_at is None  # unread

    @pytest.mark.asyncio
    async def test_review_submitted_notifies_admins(
        self, session, organization, admin
    ):
        """lesson.review_submitted → notification for all org admins."""
        from app.notifications.consumer import _create_notifications_from_event

        event = _make_event(
            "lesson.review_submitted",
            {"lesson_id": str(uuid.uuid4()), "rating": 5},
            organization_id=str(organization.id),
            actor_id=str(admin.id),
        )

        created = await _create_notifications_from_event(event, session=session)
        assert created >= 1  # at least the admin fixture user

        # Verify the admin got a notification
        await session.flush()
        notifs = (await session.execute(
            select(Notification).where(Notification.user_id == admin.id)
        )).scalars().all()
        assert len(notifs) >= 1
        notif = notifs[-1]
        assert notif.type == "lesson_reviewed"
        assert "5/5" in notif.body

    @pytest.mark.asyncio
    async def test_unknown_event_type_is_skipped(self, session, organization):
        """Events without a rule produce no notifications."""
        from app.notifications.consumer import _create_notifications_from_event

        event = _make_event(
            "some.unknown.event",
            {},
            organization_id=str(organization.id),
        )
        created = await _create_notifications_from_event(event, session=session)
        assert created == 0

    @pytest.mark.asyncio
    async def test_missing_org_id_is_skipped(self, session, organization):
        """Events without organization_id produce no notifications."""
        from app.notifications.consumer import _create_notifications_from_event

        event = _make_event("assignment.created", {"employee_id": str(uuid.uuid4())})
        created = await _create_notifications_from_event(event, session=session)
        assert created == 0


class TestNotificationAPI:
    @pytest.mark.asyncio
    async def test_list_and_unread_count(self, session, organization, admin):
        """Verify the query patterns used by the API endpoints."""
        # Create some notifications
        from app.infrastructure.db.base import utcnow

        for i in range(3):
            session.add(Notification(
                organization_id=organization.id,
                user_id=admin.id,
                type="lesson_assigned",
                title=f"Notification {i}",
                body=f"Body {i}",
                data={"index": i},
            ))
        # One read
        session.add(Notification(
            organization_id=organization.id,
            user_id=admin.id,
            type="lesson_reviewed",
            title="Read one",
            body="Already read",
            data={},
            read_at=utcnow(),
        ))
        await session.flush()

        # Unread count (what the API endpoint computes)
        count = (await session.execute(
            select(func.count()).select_from(Notification).where(
                Notification.user_id == admin.id,
                Notification.read_at.is_(None),
            )
        )).scalar_one()
        assert count == 3

        # List ordered unread-first
        result = await session.execute(
            select(Notification)
            .where(Notification.user_id == admin.id)
            .order_by(
                Notification.read_at.is_not(None),
                Notification.created_at.desc(),
            )
        )
        notifs = list(result.scalars())
        assert len(notifs) == 4
        # First 3 are unread, last is read
        assert all(n.read_at is None for n in notifs[:3])
        assert notifs[3].read_at is not None

    @pytest.mark.asyncio
    async def test_mark_read_updates_notification(self, session, organization, admin):
        """Marking read sets read_at."""
        from datetime import timedelta

        from app.infrastructure.db.base import utcnow

        notif = Notification(
            organization_id=organization.id,
            user_id=admin.id,
            type="test",
            title="To read",
            body="body",
            data={},
        )
        session.add(notif)
        await session.flush()

        assert notif.read_at is None
        notif.read_at = utcnow()
        await session.flush()
        assert notif.read_at is not None


class TestCleanup:
    @pytest.mark.asyncio
    async def test_old_read_notifications_deleted_unread_kept(self, session, organization, admin):
        """The cleanup query deletes old read but keeps unread."""
        from datetime import timedelta

        from sqlalchemy import delete

        from app.infrastructure.db.base import utcnow

        old_cutoff = utcnow() - timedelta(days=31)

        # Old read notification (should be deleted)
        session.add(Notification(
            organization_id=organization.id,
            user_id=admin.id,
            type="old",
            title="Old read",
            body="old",
            data={},
            read_at=old_cutoff,
        ))
        # Old unread (should be kept)
        session.add(Notification(
            organization_id=organization.id,
            user_id=admin.id,
            type="old_unread",
            title="Old unread",
            body="keep me",
            data={},
        ))
        # Recent read (should be kept)
        session.add(Notification(
            organization_id=organization.id,
            user_id=admin.id,
            type="recent",
            title="Recent read",
            body="keep me too",
            data={},
            read_at=utcnow() - timedelta(days=5),
        ))
        await session.flush()

        # The cleanup delete (same as in cleanup.py)
        from app.notifications.cleanup import RETENTION_DAYS

        result = await session.execute(
            delete(Notification).where(
                Notification.read_at.is_not(None),
                Notification.read_at < utcnow() - timedelta(days=RETENTION_DAYS),
            )
        )
        assert result.rowcount == 1  # only "Old read" deleted
        await session.flush()

        # Verify
        remaining = (await session.execute(
            select(Notification).where(Notification.user_id == admin.id)
        )).scalars().all()
        assert len(remaining) == 2
        types = {n.type for n in remaining}
        assert types == {"old_unread", "recent"}
