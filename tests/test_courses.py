"""Course and course-assignment API contract tests."""

from __future__ import annotations

import uuid

import pytest
from pydantic import ValidationError as PydanticValidationError

from app.api.dtos import CreateAssignmentRequest, CreateLessonRequest
from app.events.outbox import EVENT_TYPES
from app.notifications.service import TEMPLATES


def test_course_events_are_registered() -> None:
    assert {
        "course.created",
        "course.updated",
        "course.deleted",
        "course.assigned",
    } <= EVENT_TYPES


def test_course_assignment_requires_exactly_one_content_target() -> None:
    user_id = uuid.uuid4()
    course_id = uuid.uuid4()
    lesson_id = uuid.uuid4()
    CreateAssignmentRequest(course_id=course_id, employee_ids=[user_id])
    CreateAssignmentRequest(lesson_id=lesson_id, employee_ids=[user_id])
    with pytest.raises(PydanticValidationError):
        CreateAssignmentRequest(employee_ids=[user_id])
    with pytest.raises(PydanticValidationError):
        CreateAssignmentRequest(
            course_id=course_id, lesson_id=lesson_id, employee_ids=[user_id]
        )


def test_lesson_creation_course_id_is_optional() -> None:
    # Standalone lesson (no course) is allowed
    request = CreateLessonRequest(title="Standalone Lesson")
    assert request.course_id is None

    # Lesson bound to a course is still supported
    request = CreateLessonRequest(course_id=uuid.uuid4(), title="Lesson")
    assert request.course_id is not None


@pytest.mark.asyncio
async def test_create_standalone_lesson_without_course(session, organization, admin):
    """A lesson created without course_id is a standalone draft with a v1 draft version."""
    from app.lessons.service import create_lesson

    lesson = await create_lesson(
        session,
        organization_id=organization.id,
        actor_id=admin.id,
        title="Standalone Safety Brief",
        description="No course needed",
    )
    assert lesson.course_id is None
    assert lesson.status == "draft"
    assert lesson.organization_id == organization.id
    assert lesson.workspace_id is None
    assert lesson.created_by == admin.id

    # A draft LessonVersion v1 must be created automatically
    from app.lessons.models import LessonVersion

    from sqlalchemy import select

    await session.flush()  # autoflush is off; flush pending adds before querying
    result = await session.execute(
        select(LessonVersion).where(LessonVersion.lesson_id == lesson.id)
    )
    versions = list(result.scalars())
    assert len(versions) == 1
    assert versions[0].version_number == 1
    assert versions[0].status == "draft"
    assert versions[0].title == "Standalone Safety Brief"


def test_course_assignment_email_template_is_available() -> None:
    assert "course_assigned" in TEMPLATES
    assert "{course_title}" in TEMPLATES["course_assigned"]
