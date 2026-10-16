"""Tests for lesson reviews: submission, semi-anonymity, summary, event emission."""

from __future__ import annotations

import uuid

import pytest
from sqlalchemy import select

from app.assignments.models import Assignment, Attempt, AttemptAnswer
from app.events.models import OutboxEvent
from app.lessons.models import Block, Lesson, LessonVersion
from app.lessons.service import add_block, create_lesson, publish_lesson
from app.reviews.models import LessonReview
from app.reviews.service import (
    get_review_summary,
    list_lesson_reviews,
    list_my_reviews,
    submit_review,
)


def _q(payload=None, **kw):
    payload = payload or {}
    payload.setdefault("prompt", "Q?")
    payload.setdefault("options", {"a": "A", "b": "B"})
    payload.setdefault("correct_option_key", "a")
    return {"type": "question_single", "payload": payload}


async def _make_published_lesson(session, *, organization_id, actor_id):
    lesson = await create_lesson(
        session, organization_id=organization_id, actor_id=actor_id, title="Reviewable Lesson"
    )
    await session.flush()
    await add_block(
        session, organization_id=organization_id, actor_id=actor_id, lesson_id=lesson.id,
        block_type="question_single",
        payload={"prompt": "2+2?", "options": {"a": "4", "b": "5"}, "correct_option_key": "a"},
    )
    version = await publish_lesson(
        session, organization_id=organization_id, actor_id=actor_id, lesson_id=lesson.id
    )
    return lesson, version


async def _make_completed_attempt(session, *, org_id, admin_id, employee_id, lesson, version):
    from app.attempts.service import complete_attempt, start_or_continue_attempt, submit_answer

    assignment = Assignment(
        organization_id=org_id, employee_id=employee_id, lesson_id=lesson.id,
        lesson_version_id=version.id, assigned_by=admin_id, is_required=True, status="assigned",
    )
    session.add(assignment)
    await session.flush()
    attempt = await start_or_continue_attempt(
        session, organization_id=org_id, actor_id=employee_id, assignment_id=assignment.id
    )
    await session.flush()
    block = (await session.execute(
        select(Block).where(Block.lesson_version_id == version.id)
    )).scalar_one()
    await submit_answer(
        session, organization_id=org_id, actor_id=employee_id, attempt_id=attempt.id,
        block_id=block.id, answer_payload={"option_key": "a"}, idempotency_key="ans-1",
    )
    await complete_attempt(
        session, organization_id=org_id, actor_id=employee_id, attempt_id=attempt.id
    )
    await session.flush()
    return attempt


class TestSubmitReview:
    @pytest.mark.asyncio
    async def test_submit_review_creates_and_emits_event(self, session, organization, admin):
        from app.users.models import User

        emp = User(
            organization_id=organization.id, email="reviewer@test.local",
            first_name="Rev", last_name="Er", status="active", role_code="employee",
        )
        session.add(emp)
        await session.flush()

        lesson, version = await _make_published_lesson(
            session, organization_id=organization.id, actor_id=admin.id
        )
        await _make_completed_attempt(
            session, org_id=organization.id, admin_id=admin.id,
            employee_id=emp.id, lesson=lesson, version=version,
        )

        review = await submit_review(
            session, organization_id=organization.id, employee_id=emp.id,
            lesson_id=lesson.id, rating=5, comment="Great lesson!",
        )
        assert review.rating == 5
        assert review.comment == "Great lesson!"
        assert review.employee_id == emp.id  # stored in DB

        # Event emitted via outbox
        await session.flush()
        events = (await session.execute(
            select(OutboxEvent).where(OutboxEvent.event_type == "lesson.review_submitted")
        )).scalars()
        event_list = list(events)
        assert len(event_list) >= 1
        ev = event_list[-1]
        assert ev.payload["rating"] == 5
        assert ev.payload["has_comment"] is True
        assert "comment" not in ev.payload  # comment text NOT in event
        assert "employee_id" not in ev.payload  # employee_id NOT in payload
        assert ev.actor_id == emp.id  # actor in envelope (Kafka/ClickHouse internal)

    @pytest.mark.asyncio
    async def test_review_requires_completed_attempt(self, session, organization, admin):
        from app.api.errors import ConflictError
        from app.users.models import User

        emp = User(
            organization_id=organization.id, email="no-complete@test.local",
            first_name="No", last_name="Comp", status="active", role_code="employee",
        )
        session.add(emp)
        await session.flush()

        lesson, version = await _make_published_lesson(
            session, organization_id=organization.id, actor_id=admin.id
        )
        # No completed attempt — should fail
        with pytest.raises(ConflictError, match="not completed"):
            await submit_review(
                session, organization_id=organization.id, employee_id=emp.id,
                lesson_id=lesson.id, rating=4,
            )

    @pytest.mark.asyncio
    async def test_review_upsert_updates_existing(self, session, organization, admin):
        from app.users.models import User

        emp = User(
            organization_id=organization.id, email="upsert@test.local",
            first_name="Up", last_name="Sert", status="active", role_code="employee",
        )
        session.add(emp)
        await session.flush()

        lesson, version = await _make_published_lesson(
            session, organization_id=organization.id, actor_id=admin.id
        )
        await _make_completed_attempt(
            session, org_id=organization.id, admin_id=admin.id,
            employee_id=emp.id, lesson=lesson, version=version,
        )

        r1 = await submit_review(
            session, organization_id=organization.id, employee_id=emp.id,
            lesson_id=lesson.id, rating=2, comment="Meh",
        )
        r2 = await submit_review(
            session, organization_id=organization.id, employee_id=emp.id,
            lesson_id=lesson.id, rating=5, comment="Actually great",
        )
        # Same row, updated values
        assert r1.id == r2.id
        assert r2.rating == 5
        assert r2.comment == "Actually great"


class TestSemiAnonymity:
    @pytest.mark.asyncio
    async def test_list_reviews_excludes_employee_id(self, session, organization, admin):
        """Admin-facing review list must NOT contain employee_id."""
        from app.users.models import User

        emp = User(
            organization_id=organization.id, email="anon@test.local",
            first_name="Anon", last_name="Ymous", status="active", role_code="employee",
        )
        session.add(emp)
        await session.flush()

        lesson, version = await _make_published_lesson(
            session, organization_id=organization.id, actor_id=admin.id
        )
        await _make_completed_attempt(
            session, org_id=organization.id, admin_id=admin.id,
            employee_id=emp.id, lesson=lesson, version=version,
        )
        await submit_review(
            session, organization_id=organization.id, employee_id=emp.id,
            lesson_id=lesson.id, rating=4, comment="Good",
        )
        await session.flush()

        items, total = await list_lesson_reviews(
            session, organization_id=organization.id, lesson_id=lesson.id,
            limit=20, offset=0,
        )
        assert total == 1
        assert items[0]["rating"] == 4
        assert items[0]["comment"] == "Good"
        # The critical semi-anonymity assertion: no employee_id in the projection
        assert "employee_id" not in items[0]
        assert "employee" not in items[0]

    @pytest.mark.asyncio
    async def test_my_reviews_includes_lesson_title(self, session, organization, admin):
        from app.users.models import User

        emp = User(
            organization_id=organization.id, email="myrev@test.local",
            first_name="My", last_name="Rev", status="active", role_code="employee",
        )
        session.add(emp)
        await session.flush()

        lesson, version = await _make_published_lesson(
            session, organization_id=organization.id, actor_id=admin.id
        )
        await _make_completed_attempt(
            session, org_id=organization.id, admin_id=admin.id,
            employee_id=emp.id, lesson=lesson, version=version,
        )
        await submit_review(
            session, organization_id=organization.id, employee_id=emp.id,
            lesson_id=lesson.id, rating=3,
        )
        await session.flush()

        items, total = await list_my_reviews(
            session, organization_id=organization.id, employee_id=emp.id,
            limit=20, offset=0,
        )
        assert total == 1
        assert items[0]["lesson_title"] == "Reviewable Lesson"
        assert items[0]["rating"] == 3


class TestReviewSummary:
    @pytest.mark.asyncio
    async def test_summary_aggregates_ratings(self, session, organization, admin):
        from app.users.models import User

        lesson, version = await _make_published_lesson(
            session, organization_id=organization.id, actor_id=admin.id
        )
        for i in range(3):
            emp = User(
                organization_id=organization.id, email=f"sum-{i}@test.local",
                first_name=f"S{i}", last_name="Um", status="active", role_code="employee",
            )
            session.add(emp)
            await session.flush()
            await _make_completed_attempt(
                session, org_id=organization.id, admin_id=admin.id,
                employee_id=emp.id, lesson=lesson, version=version,
            )
            await submit_review(
                session, organization_id=organization.id, employee_id=emp.id,
                lesson_id=lesson.id, rating=5 - i,  # 5, 4, 3
            )
        await session.flush()

        summary = await get_review_summary(
            session, organization_id=organization.id, lesson_id=lesson.id,
        )
        assert summary["total_reviews"] == 3
        assert summary["average_rating"] == 4.0  # (5+4+3)/3
        assert summary["distribution"]["5"] == 1
        assert summary["distribution"]["4"] == 1
        assert summary["distribution"]["3"] == 1
        assert summary["distribution"]["1"] == 0

    @pytest.mark.asyncio
    async def test_summary_empty_lesson(self, session, organization, admin):
        lesson, _ = await _make_published_lesson(
            session, organization_id=organization.id, actor_id=admin.id
        )
        summary = await get_review_summary(
            session, organization_id=organization.id, lesson_id=lesson.id,
        )
        assert summary["total_reviews"] == 0
        assert summary["average_rating"] is None


class TestReviewValidation:
    @pytest.mark.asyncio
    async def test_rating_out_of_range_rejected(self, session, organization, admin):
        from app.api.errors import ValidationError
        from app.users.models import User

        emp = User(
            organization_id=organization.id, email="range@test.local",
            first_name="Ra", last_name="Nge", status="active", role_code="employee",
        )
        session.add(emp)
        await session.flush()

        lesson, version = await _make_published_lesson(
            session, organization_id=organization.id, actor_id=admin.id
        )
        await _make_completed_attempt(
            session, org_id=organization.id, admin_id=admin.id,
            employee_id=emp.id, lesson=lesson, version=version,
        )
        # Service validates rating range in Python before hitting the DB
        with pytest.raises(ValidationError):
            await submit_review(
                session, organization_id=organization.id, employee_id=emp.id,
                lesson_id=lesson.id, rating=0,
            )
        # Rating 6 should also be rejected
        with pytest.raises(ValidationError):
            await submit_review(
                session, organization_id=organization.id, employee_id=emp.id,
                lesson_id=lesson.id, rating=6,
            )

    @pytest.mark.asyncio
    async def test_cross_tenant_review_not_found(self, session, organization, other_organization, admin):
        from app.api.errors import NotFoundError
        from app.users.models import User

        lesson, version = await _make_published_lesson(
            session, organization_id=organization.id, actor_id=admin.id
        )
        other_emp = User(
            organization_id=other_organization.id, email="other-rev@test.local",
            first_name="Oth", last_name="Er", status="active", role_code="employee",
        )
        session.add(other_emp)
        await session.flush()

        with pytest.raises(NotFoundError):
            await submit_review(
                session, organization_id=other_organization.id, employee_id=other_emp.id,
                lesson_id=lesson.id, rating=5,
            )
