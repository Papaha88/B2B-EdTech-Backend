from __future__ import annotations

import pytest

from app.api.errors import ValidationError
from app.lessons.validation import strip_correct_answers, validate_block_payload
from app.notifications.templates import _validate, render, render_html


def test_question_multiple_is_exact_set_and_strips_key():
    payload = validate_block_payload("question_multiple", {"prompt": "Pick", "options": {"a": "A", "b": "B"}, "correct_option_keys": ["a"]})
    assert payload["scoring_policy"] == "exact_set_v1"
    assert "correct_option_keys" not in strip_correct_answers(payload, "question_multiple")


def test_matching_rejects_reused_solution_item():
    with pytest.raises(ValidationError):
        validate_block_payload("question_matching", {"prompt": "Match", "left_items": [{"key": "a", "label": "A"}, {"key": "b", "label": "B"}], "right_items": [{"key": "x", "label": "X"}, {"key": "y", "label": "Y"}], "correct_pairs": {"a": "x", "b": "x"}})


def test_matching_public_payload_hides_answer_map():
    payload = validate_block_payload("question_matching", {"prompt": "Match", "left_items": [{"key": "a", "label": "A"}, {"key": "b", "label": "B"}], "right_items": [{"key": "x", "label": "X"}, {"key": "y", "label": "Y"}], "correct_pairs": {"a": "x", "b": "y"}})
    assert "correct_pairs" not in strip_correct_answers(payload, "question_matching")


def test_template_variables_and_rendering():
    template = "Hi {{ employee_first_name }}"
    _validate("assignment_created", "{{ lesson_title }}", template, None, {})
    assert render(template, {"employee_first_name": "Alex"}) == "Hi Alex"
    with pytest.raises(ValidationError):
        _validate("assignment_created", "{{ unknown }}", template, None, {})


def test_unhashable_question_keys_are_validation_errors():
    with pytest.raises(ValidationError):
        validate_block_payload("question_multiple", {"prompt": "Pick", "options": {"a": "A", "b": "B"}, "correct_option_keys": [["a"]]})
    with pytest.raises(ValidationError):
        validate_block_payload("question_matching", {"prompt": "Match", "left_items": [{"key": "a", "label": "A"}, {"key": "b", "label": "B"}], "right_items": [{"key": "x", "label": "X"}, {"key": "y", "label": "Y"}], "correct_pairs": {"a": ["x"], "b": "y"}})


def test_html_template_values_are_escaped():
    assert render_html("<p>{{ employee_first_name }}</p>", {"employee_first_name": "<img src=x onerror=alert(1)>"}) == "<p>&lt;img src=x onerror=alert(1)&gt;</p>"


@pytest.mark.asyncio
async def test_department_role_permissions_follow_current_tree_scope(session, organization, admin):
    import uuid
    from app.api.errors import AuthorizationError
    from app.auth.permissions import check_permission
    from app.departments.service import create_department
    from app.users.models import User, UserRoleAssignment

    manager = User(organization_id=organization.id, email=f"manager-{uuid.uuid4().hex}@test.local", first_name="Dept", last_name="Manager", status="active", role_code="employee")
    session.add(manager)
    await session.flush()
    root = await create_department(session, organization_id=organization.id, actor_id=admin.id, name="Engineering")
    child = await create_department(session, organization_id=organization.id, actor_id=admin.id, name="Platform", parent_id=root.id)
    sibling = await create_department(session, organization_id=organization.id, actor_id=admin.id, name="Sales")
    session.add(UserRoleAssignment(organization_id=organization.id, user_id=manager.id, role_code="department_manager", department_id=root.id, permissions=[]))
    await session.flush()

    await check_permission(session, manager, "employees:read:department", department_id=child.id)
    with pytest.raises(AuthorizationError):
        await check_permission(session, manager, "employees:read:department", department_id=sibling.id)


@pytest.mark.asyncio
async def test_workspace_role_permission_is_revoked_with_membership(session, organization, other_organization):
    import uuid
    from app.api.errors import AuthorizationError
    from app.auth.permissions import check_permission
    from app.organizations.service import create_workspace
    from app.organizations.models import WorkspaceMember
    from app.users.models import User, UserRoleAssignment

    owner = User(organization_id=organization.id, email=f"owner-{uuid.uuid4().hex}@test.local", first_name="Owner", last_name="User", status="active", role_code="admin")
    observer = User(organization_id=other_organization.id, email=f"observer-{uuid.uuid4().hex}@test.local", first_name="Read", last_name="Only", status="active", role_code="employee")
    session.add_all([owner, observer])
    await session.flush()
    workspace = await create_workspace(session, organization_id=organization.id, actor_id=owner.id, name="Shared")
    membership = WorkspaceMember(workspace_id=workspace.id, organization_id=other_organization.id, can_read=True, can_write=False, can_assign=False)
    session.add(membership)
    session.add(UserRoleAssignment(organization_id=other_organization.id, user_id=observer.id, role_code="observer", workspace_id=workspace.id, permissions=[]))
    await session.flush()

    await check_permission(session, observer, "courses:read", workspace_id=workspace.id)
    membership.can_read = False
    await session.flush()
    with pytest.raises(AuthorizationError):
        await check_permission(session, observer, "courses:read", workspace_id=workspace.id)


@pytest.mark.asyncio
async def test_audit_writes_safe_changes_and_outbox_event(session, organization, admin):
    import uuid
    from sqlalchemy import select
    from app.audit.models import AuditRecord
    from app.audit.service import record_action, set_request_id, reset_request_id
    from app.events.models import OutboxEvent

    token = set_request_id("request-phase2-test")
    try:
        target = uuid.uuid4()
        await record_action(session, organization_id=organization.id, actor_id=admin.id, action="test.changed", target_type="lesson", target_id=target, changes={"title": "Safe title", "answer": "must-not-be-persisted"})
        await session.flush()
    finally:
        reset_request_id(token)
    record = (await session.execute(select(AuditRecord).where(AuditRecord.target_id == target))).scalar_one()
    assert record.request_id == "request-phase2-test"
    assert record.changes == {"title": "Safe title"}
    event = (await session.execute(select(OutboxEvent).where(OutboxEvent.aggregate_id == record.id, OutboxEvent.event_type == "audit.action_recorded"))).scalar_one()
    assert event.payload["action"] == "test.changed"


@pytest.mark.asyncio
async def test_block_reorder_uses_revision_and_persists_complete_order(session, organization, admin):
    import uuid
    from app.api.errors import ConflictError
    from app.lessons.models import Block, Course, Lesson, LessonVersion
    from app.lessons.service import reorder_blocks

    course = Course(organization_id=organization.id, title="Course", created_by=admin.id)
    session.add(course)
    await session.flush()
    lesson = Lesson(organization_id=organization.id, course_id=course.id, title="Lesson", status="draft", created_by=admin.id)
    session.add(lesson)
    await session.flush()
    version = LessonVersion(lesson_id=lesson.id, version_number=1, status="draft", title="Lesson", draft_revision=1)
    session.add(version)
    await session.flush()
    first = Block(lesson_version_id=version.id, type="text", position=1, payload={"content": "first"})
    second = Block(lesson_version_id=version.id, type="text", position=2, payload={"content": "second"})
    session.add_all([first, second])
    await session.flush()

    blocks, current_revision = await reorder_blocks(session, organization_id=organization.id, actor_id=admin.id, lesson_id=lesson.id, block_ids=[second.id, first.id], expected_version=1)
    assert [block.id for block in blocks] == [second.id, first.id]
    assert [block.position for block in blocks] == [1, 2]
    assert current_revision == 2
    with pytest.raises(ConflictError):
        await reorder_blocks(session, organization_id=organization.id, actor_id=admin.id, lesson_id=lesson.id, block_ids=[first.id, second.id], expected_version=1)


@pytest.mark.asyncio
async def test_email_task_pins_template_snapshot_at_enqueue(session, organization, admin):
    import uuid
    from app.notifications.models import EmailTask, NotificationTemplate
    from app.notifications.service import enqueue_email

    template = NotificationTemplate(organization_id=organization.id, template_key="assignment_created", subject_template="Pinned {{ lesson_title }}", body_text_template="Hello {{ employee_first_name }}: {{ lesson_title }}", enabled=True, updated_by=admin.id, version=4)
    session.add(template)
    await session.flush()
    task = await enqueue_email(session, recipient_email="learner@example.test", template="assignment_created", payload={"first_name": "Learner", "lesson_title": "Safety", "due_at": "tomorrow", "is_required": "yes"}, organization_id=organization.id)
    assert isinstance(task, EmailTask)
    snapshot = task.payload["_template_snapshot"]
    assert snapshot["version"] == 4
    assert snapshot["subject_template"] == "Pinned {{ lesson_title }}"
    assert snapshot["values"]["employee_first_name"] == "Learner"

