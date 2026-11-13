"""Unit tests for JWT and event envelope."""

from __future__ import annotations

import uuid

from app.auth.jwt_auth import (
    AccessToken,
    create_access_token,
    create_refresh_token,
    decode_refresh_token,
)
from app.events.outbox import EVENT_TYPES
from app.events.publisher import event_to_kafka_message
from app.infrastructure.config import get_settings


class TestJwt:
    def test_access_token_roundtrip(self) -> None:
        user_id, org_id = uuid.uuid4(), uuid.uuid4()
        token = create_access_token(
            user_id=user_id,
            organization_id=org_id,
            role_code="admin",
            email="a@b.com",
        )
        decoded = AccessToken.decode(
            token, secret=get_settings().jwt_secret_str, algorithm="HS256"
        )
        assert decoded.sub == str(org_id)
        assert decoded.extras["user_id"] == str(user_id)
        assert decoded.extras["role_code"] == "admin"
        assert decoded.extras["token_type"] == "access"

    def test_refresh_token_roundtrip(self) -> None:
        user_id, org_id = uuid.uuid4(), uuid.uuid4()
        token = create_refresh_token(user_id=user_id, organization_id=org_id)
        decoded = decode_refresh_token(token)
        assert decoded.extras["user_id"] == str(user_id)
        assert decoded.extras["token_type"] == "refresh"


class TestEventEnvelope:
    def test_all_spec_events_registered(self) -> None:
        expected = {
            "organization.created",
            "user.invited",
            "user.activated",
            "user.updated",
            "user.deleted",
            "user.department_changed",
            "csv_import.started",
            "csv_import.completed",
            "department.created",
            "department.updated",
            "department.moved",
            "department.archived",
            "department.deleted",
            "course.created",
            "course.updated",
            "course.deleted",
            "course.assigned",
            "lesson.created",
            "lesson.updated",
            "lesson.published",
            "lesson.deleted",
            "lesson.image_uploaded",
            "lesson.block_order_changed",
            "notification_template.updated",
            "audit.action_recorded",
            "user.role_assigned",
            "user.role_revoked",
            "workspace.created",
            "workspace.member_added",
            "workspace.member_updated",
            "workspace.invited",
            "workspace.deleted",
            "assignment.created",
            "assignment.revoked",
            "attempt.started",
            "attempt.answer_submitted",
            "attempt.completed",
            "notification.requested",
            "subscription.viewed",
            "lesson.review_submitted",
            "ai.session.started",
            "ai.session.completed",
            "ai.proposal.created",
            "ai.proposal.applied",
            "ai.proposal.rejected",
            "ai.practice.completed",
            "ai.index.rebuild_requested",
            "ai.escalation.created",
            "achievement.earned",
            "calendar.event_created",
            "calendar.event_updated",
            "calendar.event_cancelled",
            "calendar.rsvp_responded",
        }
        assert expected == EVENT_TYPES

    def test_kafka_message_contract(self) -> None:
        from datetime import datetime, timezone

        from app.events.models import OutboxEvent

        event = OutboxEvent(
            event_id=uuid.uuid4(),
            event_type="lesson.published",
            event_version=1,
            occurred_at=datetime.now(timezone.utc),
            actor_id=uuid.uuid4(),
            organization_id=uuid.uuid4(),
            aggregate_type="lesson",
            aggregate_id=uuid.uuid4(),
            payload={"version_number": 2},
        )
        message = event_to_kafka_message(event)
        for key in (
            "event_id",
            "event_type",
            "event_version",
            "occurred_at",
            "actor_id",
            "organization_id",
            "workspace_id",
            "aggregate_type",
            "aggregate_id",
            "payload",
        ):
            assert key in message


class TestOnboardingTokenEnvelope:
    def test_raw_token_is_not_stored_in_email_payload(self) -> None:
        from app.notifications.service import (
            decrypt_onboarding_token,
            encrypt_onboarding_token,
        )

        raw_token = "one-time-secret"
        encrypted = encrypt_onboarding_token(raw_token)
        assert raw_token not in encrypted
        assert decrypt_onboarding_token(encrypted) == raw_token


class TestOnboardingOrganizationLookup:
    async def test_returns_slug_without_consuming_token(self, session, organization, admin) -> None:
        from datetime import datetime, timedelta, timezone

        from app.auth.security import generate_onboarding_token
        from app.users.models import OnboardingToken, User
        from app.users.service import get_onboarding_organization_slug

        employee = User(
            organization_id=organization.id,
            email=f"employee-{uuid.uuid4().hex}@test.local",
            first_name="Test",
            last_name="Employee",
            status="pending",
            role_code="employee",
        )
        session.add(employee)
        await session.flush()
        raw_token, token_hash = generate_onboarding_token()
        onboarding_token = OnboardingToken(
            user_id=employee.id,
            token_hash=token_hash,
            expires_at=datetime.now(timezone.utc) + timedelta(hours=1),
        )
        session.add(onboarding_token)
        await session.flush()

        slug = await get_onboarding_organization_slug(session, raw_token=raw_token)

        assert slug == organization.slug
        assert onboarding_token.used_at is None

    async def test_rejects_expired_token(self, session, organization) -> None:
        from datetime import datetime, timedelta, timezone

        import pytest

        from app.api.errors import NotFoundError
        from app.auth.security import generate_onboarding_token
        from app.users.models import OnboardingToken, User
        from app.users.service import get_onboarding_organization_slug

        employee = User(
            organization_id=organization.id,
            email=f"employee-{uuid.uuid4().hex}@test.local",
            first_name="Test",
            last_name="Employee",
            status="pending",
            role_code="employee",
        )
        session.add(employee)
        await session.flush()
        raw_token, token_hash = generate_onboarding_token()
        session.add(
            OnboardingToken(
                user_id=employee.id,
                token_hash=token_hash,
                expires_at=datetime.now(timezone.utc) - timedelta(seconds=1),
            )
        )
        await session.flush()

        with pytest.raises(NotFoundError):
            await get_onboarding_organization_slug(session, raw_token=raw_token)
