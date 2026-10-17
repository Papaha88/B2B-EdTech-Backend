"""Tests for assignment revocation."""

from __future__ import annotations

import pytest
from sqlalchemy import select

from app.assignments.models import Attempt
from app.assignments.service import create_assignments, revoke_assignment
from app.lessons.service import add_block, create_lesson, publish_lesson


async def _make_published_lesson(session, *, organization_id, actor_id):
    lesson = await create_lesson(
        session, organization_id=organization_id, actor_id=actor_id, title="Revoke Lesson"
    )
    await session.flush()
    await add_block(
        session, organization_id=organization_id, actor_id=actor_id,
        lesson_id=lesson.id, block_type="text", payload={"content": "content"},
    )
    version = await publish_lesson(
        session, organization_id=organization_id, actor_id=actor_id, lesson_id=lesson.id
    )
    return lesson, version


class TestRevokeAssignment:
    @pytest.mark.asyncio
    async def test_revoke_assigned_assignment(self, session, organization, admin):
        """An assigned assignment can be revoked; status becomes revoked."""
        from app.users.models import User

        emp = User(
            organization_id=organization.id, email="revoke-emp@test.local",
            first_name="Rev", last_name="Oke", status="active", role_code="employee",
        )
        session.add(emp)
        await session.flush()

        lesson, version = await _make_published_lesson(
            session, organization_id=organization.id, actor_id=admin.id
        )
        created = await create_assignments(
            session, organization_id=organization.id, actor_id=admin.id,
            lesson_id=lesson.id, employee_ids=[emp.id], department_ids=[],
            due_at=None, is_required=True,
        )
        assert len(created) == 1
        assignment = created[0]
        assert assignment.status == "assigned"

        revoked = await revoke_assignment(
            session, organization_id=organization.id,
            actor_id=admin.id, assignment_id=assignment.id,
        )
        assert revoked.status == "revoked"

    @pytest.mark.asyncio
    async def test_revoke_is_idempotent(self, session, organization, admin):
        """Revoking an already-revoked assignment returns it unchanged."""
        from app.users.models import User

        emp = User(
            organization_id=organization.id, email="idem-revoke@test.local",
            first_name="Id", last_name="Em", status="active", role_code="employee",
        )
        session.add(emp)
        await session.flush()

        lesson, version = await _make_published_lesson(
            session, organization_id=organization.id, actor_id=admin.id
        )
        created = await create_assignments(
            session, organization_id=organization.id, actor_id=admin.id,
            lesson_id=lesson.id, employee_ids=[emp.id], department_ids=[],
            due_at=None, is_required=True,
        )
        assignment = created[0]

        r1 = await revoke_assignment(
            session, organization_id=organization.id,
            actor_id=admin.id, assignment_id=assignment.id,
        )
        r2 = await revoke_assignment(
            session, organization_id=organization.id,
            actor_id=admin.id, assignment_id=assignment.id,
        )
        assert r1.status == r2.status == "revoked"

    @pytest.mark.asyncio
    async def test_completed_assignment_cannot_be_revoked(self, session, organization, admin):
        """A completed assignment cannot be revoked — the result is final."""
        from app.api.errors import ValidationError
        from app.users.models import User

        emp = User(
            organization_id=organization.id, email="done-revoke@test.local",
            first_name="Don", last_name="E", status="active", role_code="employee",
        )
        session.add(emp)
        await session.flush()

        lesson, version = await _make_published_lesson(
            session, organization_id=organization.id, actor_id=admin.id
        )
        created = await create_assignments(
            session, organization_id=organization.id, actor_id=admin.id,
            lesson_id=lesson.id, employee_ids=[emp.id], department_ids=[],
            due_at=None, is_required=True,
        )
        assignment = created[0]
        assignment.status = "completed"
        await session.flush()

        with pytest.raises(ValidationError, match="completed"):
            await revoke_assignment(
                session, organization_id=organization.id,
                actor_id=admin.id, assignment_id=assignment.id,
            )

    @pytest.mark.asyncio
    async def test_revoke_abandons_in_progress_attempt(
        self, session, organization, admin
    ):
        """Revoking an assignment with an in-progress attempt marks the attempt abandoned."""
        from app.users.models import User

        emp = User(
            organization_id=organization.id, email="attempt-revoke@test.local",
            first_name="Att", last_name="Empt", status="active", role_code="employee",
        )
        session.add(emp)
        await session.flush()

        lesson, version = await _make_published_lesson(
            session, organization_id=organization.id, actor_id=admin.id
        )
        created = await create_assignments(
            session, organization_id=organization.id, actor_id=admin.id,
            lesson_id=lesson.id, employee_ids=[emp.id], department_ids=[],
            due_at=None, is_required=True,
        )
        assignment = created[0]
        assignment.status = "in_progress"

        attempt = Attempt(
            assignment_id=assignment.id,
            employee_id=emp.id,
            lesson_version_id=version.id,
            status="in_progress",
        )
        session.add(attempt)
        await session.flush()

        await revoke_assignment(
            session, organization_id=organization.id,
            actor_id=admin.id, assignment_id=assignment.id,
        )

        await session.flush()
        await session.refresh(attempt)
        assert attempt.status == "abandoned"
        assert attempt.completed_at is not None

    @pytest.mark.asyncio
    async def test_revoke_cross_tenant_not_found(self, session, organization, other_organization, admin):
        """A cross-tenant revoke returns NotFoundError."""
        from app.api.errors import NotFoundError
        from app.users.models import User

        emp = User(
            organization_id=organization.id, email="tenant-revoke@test.local",
            first_name="Ten", last_name="Ant", status="active", role_code="employee",
        )
        session.add(emp)
        await session.flush()

        lesson, version = await _make_published_lesson(
            session, organization_id=organization.id, actor_id=admin.id
        )
        created = await create_assignments(
            session, organization_id=organization.id, actor_id=admin.id,
            lesson_id=lesson.id, employee_ids=[emp.id], department_ids=[],
            due_at=None, is_required=True,
        )
        assignment = created[0]

        with pytest.raises(NotFoundError):
            await revoke_assignment(
                session, organization_id=other_organization.id,
                actor_id=admin.id, assignment_id=assignment.id,
            )

    @pytest.mark.asyncio
    async def test_revoke_emits_outbox_event(self, session, organization, admin):
        """Revoking emits an assignment.revoked event via the outbox."""
        from app.events.models import OutboxEvent
        from app.users.models import User

        emp = User(
            organization_id=organization.id, email="event-revoke@test.local",
            first_name="Eve", last_name="Nt", status="active", role_code="employee",
        )
        session.add(emp)
        await session.flush()

        lesson, version = await _make_published_lesson(
            session, organization_id=organization.id, actor_id=admin.id
        )
        created = await create_assignments(
            session, organization_id=organization.id, actor_id=admin.id,
            lesson_id=lesson.id, employee_ids=[emp.id], department_ids=[],
            due_at=None, is_required=True,
        )
        assignment = created[0]

        await revoke_assignment(
            session, organization_id=organization.id,
            actor_id=admin.id, assignment_id=assignment.id,
        )
        await session.flush()

        events = (await session.execute(
            select(OutboxEvent).where(
                OutboxEvent.event_type == "assignment.revoked",
                OutboxEvent.aggregate_id == assignment.id,
            )
        )).scalars().all()
        assert len(events) == 1
        payload = events[0].payload
        assert payload["employee_id"] == str(emp.id)
        assert payload["lesson_id"] == str(lesson.id)

    @pytest.mark.asyncio
    async def test_revoke_expired_assignment(self, session, organization, admin):
        """An expired assignment can be revoked (only completed is blocked)."""
        from app.users.models import User

        emp = User(
            organization_id=organization.id, email="expired-revoke@test.local",
            first_name="Exp", last_name="Ired", status="active", role_code="employee",
        )
        session.add(emp)
        await session.flush()

        lesson, version = await _make_published_lesson(
            session, organization_id=organization.id, actor_id=admin.id
        )
        created = await create_assignments(
            session, organization_id=organization.id, actor_id=admin.id,
            lesson_id=lesson.id, employee_ids=[emp.id], department_ids=[],
            due_at=None, is_required=True,
        )
        assignment = created[0]
        assignment.status = "expired"
        await session.flush()

        revoked = await revoke_assignment(
            session, organization_id=organization.id,
            actor_id=admin.id, assignment_id=assignment.id,
        )
        assert revoked.status == "revoked"
