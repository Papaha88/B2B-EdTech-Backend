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


def test_lesson_creation_requires_course_id() -> None:
    with pytest.raises(PydanticValidationError):
        CreateLessonRequest(title="Lesson")
    request = CreateLessonRequest(course_id=uuid.uuid4(), title="Lesson")
    assert request.course_id


def test_course_assignment_email_template_is_available() -> None:
    assert "course_assigned" in TEMPLATES
    assert "{course_title}" in TEMPLATES["course_assigned"]
