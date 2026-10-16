"""Lesson review lifecycle: submit, list (semi-anonymous), summarize."""

from __future__ import annotations

import uuid
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.errors import ConflictError, NotFoundError, ValidationError
from app.assignments.models import Assignment, Attempt
from app.events.outbox import emit_event
from app.lessons.models import Lesson, LessonVersion
from app.lessons.service import get_lesson
from app.reviews.models import LessonReview


async def _get_published_lesson(
    session: AsyncSession, *, organization_id: uuid.UUID, lesson_id: uuid.UUID
) -> Lesson:
    """Fetch a lesson with full tenant + workspace scoping (delegates to the
    lessons service so cross-organization workspace lessons are supported)."""
    lesson = await get_lesson(session, organization_id=organization_id, lesson_id=lesson_id)
    if lesson.status != "published":
        raise NotFoundError("Lesson not found")
    return lesson


async def _check_completed_attempt(
    session: AsyncSession,
    *,
    organization_id: uuid.UUID,
    employee_id: uuid.UUID,
    lesson_id: uuid.UUID,
) -> Attempt:
    """Ensure the employee has a completed attempt for this lesson."""
    result = await session.execute(
        select(Attempt)
        .join(Assignment, Assignment.id == Attempt.assignment_id)
        .where(
            Assignment.organization_id == organization_id,
            Assignment.employee_id == employee_id,
            Assignment.lesson_id == lesson_id,
            Attempt.status == "completed",
        )
        .limit(1)
    )
    attempt = result.scalar_one_or_none()
    if attempt is None:
        raise ConflictError(
            "Cannot review a lesson you have not completed",
            errors=[{"field": "lesson_id", "code": "LESSON_NOT_COMPLETED"}],
        )
    return attempt


async def submit_review(
    session: AsyncSession,
    *,
    organization_id: uuid.UUID,
    employee_id: uuid.UUID,
    lesson_id: uuid.UUID,
    rating: int,
    comment: str | None = None,
) -> LessonReview:
    """Create or update the employee's review for a completed lesson.

    The ``employee_id`` is stored in the row for accountability and uniqueness
    but is never returned through admin-facing endpoints (see
    ``list_lesson_reviews``). An event is emitted via the transactional outbox
    so the analytics consumer can aggregate ratings in ClickHouse.
    """
    lesson = await _get_published_lesson(
        session, organization_id=organization_id, lesson_id=lesson_id
    )

    attempt = await _check_completed_attempt(
        session,
        organization_id=organization_id,
        employee_id=employee_id,
        lesson_id=lesson_id,
    )

    # Normalize comment: strip whitespace; empty becomes None.
    if comment is not None:
        comment = comment.strip() or None

    # Defensive rating validation (DTO also enforces ge=1 le=5).
    if not isinstance(rating, int) or not (1 <= rating <= 5):
        raise ValidationError(
            "Rating must be an integer between 1 and 5",
            errors=[{"field": "rating", "code": "INVALID_RATING"}],
        )

    # Upsert: one review per (lesson, employee). An existing review is updated
    # in place — the employee can change their rating and comment.
    existing_result = await session.execute(
        select(LessonReview).where(
            LessonReview.lesson_id == lesson_id,
            LessonReview.employee_id == employee_id,
        )
    )
    review = existing_result.scalar_one_or_none()

    if review is not None:
        review.rating = rating
        review.comment = comment
        review.lesson_version_id = attempt.lesson_version_id
    else:
        review = LessonReview(
            organization_id=organization_id,
            lesson_id=lesson_id,
            lesson_version_id=attempt.lesson_version_id,
            employee_id=employee_id,
            rating=rating,
            comment=comment,
        )
        session.add(review)
        try:
            await session.flush()
        except IntegrityError as exc:
            # Only handle unique-constraint races (concurrent double-submit).
            # Other IntegrityErrors (e.g. CheckViolation) are re-raised.
            from asyncpg.exceptions import UniqueViolationError

            if not isinstance(exc.orig, UniqueViolationError):
                raise
            # Concurrent double-submit: another request inserted a review for
            # this (lesson, employee) between our SELECT and INSERT. Reload
            # and update the existing row.
            await session.rollback()
            existing_result = await session.execute(
                select(LessonReview).where(
                    LessonReview.lesson_id == lesson_id,
                    LessonReview.employee_id == employee_id,
                )
            )
            review = existing_result.scalar_one()
            review.rating = rating
            review.comment = comment
            review.lesson_version_id = attempt.lesson_version_id
    await session.flush()

    # Event payload excludes the comment text and employee_id for privacy.
    # The actor_id in the envelope is the employee (flows to Kafka/ClickHouse
    # internal infra, not to admin-facing API).
    await emit_event(
        session,
        event_type="lesson.review_submitted",
        aggregate_type="lesson",
        aggregate_id=lesson_id,
        actor_id=employee_id,
        organization_id=organization_id,
        payload={
            "lesson_id": str(lesson_id),
            "rating": rating,
            "has_comment": comment is not None,
        },
    )
    return review


async def list_lesson_reviews(
    session: AsyncSession,
    *,
    organization_id: uuid.UUID,
    lesson_id: uuid.UUID,
    limit: int,
    offset: int,
) -> tuple[list[dict[str, Any]], int]:
    """Semi-anonymous list: returns ratings and comments WITHOUT employee_id.

    The admin sees what was said but not who said it. The employee_id is
    stored in the database for accountability but deliberately excluded from
    this projection — the query itself does not select the column.

    Published-status and role-based authorization are enforced by the
    controller before this function is called; here we only scope by tenant.
    """
    await get_lesson(session, organization_id=organization_id, lesson_id=lesson_id)

    total = (
        await session.execute(
            select(func.count())
            .select_from(LessonReview)
            .where(
                LessonReview.organization_id == organization_id,
                LessonReview.lesson_id == lesson_id,
            )
        )
    ).scalar_one()

    # Column-level projection: employee_id is never loaded into Python objects.
    result = await session.execute(
        select(
            LessonReview.id,
            LessonReview.rating,
            LessonReview.comment,
            LessonReview.created_at,
            LessonReview.updated_at,
        )
        .where(
            LessonReview.organization_id == organization_id,
            LessonReview.lesson_id == lesson_id,
        )
        .order_by(LessonReview.created_at.desc(), LessonReview.id)
        .limit(limit)
        .offset(offset)
    )
    items = [
        {
            "id": str(row.id),
            "rating": row.rating,
            "comment": row.comment,
            "created_at": row.created_at.isoformat() if row.created_at else None,
            "updated_at": row.updated_at.isoformat() if row.updated_at else None,
        }
        for row in result
    ]
    return items, total


async def get_review_summary(
    session: AsyncSession,
    *,
    organization_id: uuid.UUID,
    lesson_id: uuid.UUID,
) -> dict[str, Any]:
    """Aggregate stats: average rating, total count, distribution 1-5.

    Published-status and role-based authorization are enforced by the
    controller before this function is called; here we only scope by tenant.
    """
    await get_lesson(session, organization_id=organization_id, lesson_id=lesson_id)

    total = (
        await session.execute(
            select(func.count())
            .select_from(LessonReview)
            .where(
                LessonReview.organization_id == organization_id,
                LessonReview.lesson_id == lesson_id,
            )
        )
    ).scalar_one()

    if total == 0:
        return {
            "lesson_id": str(lesson_id),
            "average_rating": None,
            "total_reviews": 0,
            "distribution": {str(i): 0 for i in range(1, 6)},
        }

    avg_result = await session.execute(
        select(func.avg(LessonReview.rating)).where(
            LessonReview.organization_id == organization_id,
            LessonReview.lesson_id == lesson_id,
        )
    )
    average = avg_result.scalar_one()

    dist_result = await session.execute(
        select(LessonReview.rating, func.count())
        .where(
            LessonReview.organization_id == organization_id,
            LessonReview.lesson_id == lesson_id,
        )
        .group_by(LessonReview.rating)
    )
    distribution = {str(i): 0 for i in range(1, 6)}
    for rating_val, count in dist_result:
        distribution[str(rating_val)] = count

    return {
        "lesson_id": str(lesson_id),
        "average_rating": round(float(average), 2) if average is not None else None,
        "total_reviews": total,
        "distribution": distribution,
    }


async def list_my_reviews(
    session: AsyncSession,
    *,
    organization_id: uuid.UUID,
    employee_id: uuid.UUID,
    limit: int,
    offset: int,
) -> tuple[list[dict[str, Any]], int]:
    """Employee's own reviews — full info including lesson title."""
    total = (
        await session.execute(
            select(func.count())
            .select_from(LessonReview)
            .where(
                LessonReview.organization_id == organization_id,
                LessonReview.employee_id == employee_id,
            )
        )
    ).scalar_one()

    result = await session.execute(
        select(LessonReview, Lesson.title)
        .join(Lesson, Lesson.id == LessonReview.lesson_id)
        .where(
            LessonReview.organization_id == organization_id,
            LessonReview.employee_id == employee_id,
        )
        .order_by(LessonReview.created_at.desc(), LessonReview.id)
        .limit(limit)
        .offset(offset)
    )
    items = [
        {
            "id": str(review.id),
            "lesson_id": str(review.lesson_id),
            "lesson_title": lesson_title,
            "rating": review.rating,
            "comment": review.comment,
            "created_at": review.created_at.isoformat() if review.created_at else None,
            "updated_at": review.updated_at.isoformat() if review.updated_at else None,
        }
        for review, lesson_title in result
    ]
    return items, total
