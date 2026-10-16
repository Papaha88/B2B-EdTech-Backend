"""Tests for the attempt review endpoint (completed lesson replay)."""

from __future__ import annotations

import uuid

import pytest
from sqlalchemy import select

from app.assignments.models import Assignment, Attempt, AttemptAnswer
from app.attempts.service import review_attempt
from app.lessons.models import Block, Lesson, LessonVersion


def _make_question_single() -> dict:
    return {
        "type": "question_single",
        "payload": {
            "prompt": "Capital of France?",
            "options": {"a": "Paris", "b": "London"},
            "correct_option_key": "a",
        },
    }


def _make_text_block() -> dict:
    return {
        "type": "text",
        "payload": {"content": "Welcome to the course"},
    }


async def _create_published_lesson(
    session, *, organization_id, actor_id, blocks_spec
):
    """Helper: create a lesson, add blocks, publish, return (lesson, version)."""
    from app.lessons.service import add_block, create_lesson, publish_lesson

    lesson = await create_lesson(
        session,
        organization_id=organization_id,
        actor_id=actor_id,
        title="Review Test Lesson",
    )
    await session.flush()  # autoflush is off; flush the draft version v1 before add_block
    for spec in blocks_spec:
        await add_block(
            session,
            organization_id=organization_id,
            actor_id=actor_id,
            lesson_id=lesson.id,
            block_type=spec["type"],
            payload=spec["payload"],
        )
    version = await publish_lesson(
        session,
        organization_id=organization_id,
        actor_id=actor_id,
        lesson_id=lesson.id,
    )
    return lesson, version


async def _create_completed_attempt(
    session, *, organization_id, admin_id, employee_id, lesson, version, answers
):
    """Helper: create an assignment, attempt, submit answers, complete."""
    assignment = Assignment(
        organization_id=organization_id,
        employee_id=employee_id,
        lesson_id=lesson.id,
        lesson_version_id=version.id,
        assigned_by=admin_id,
        is_required=True,
        status="assigned",
    )
    session.add(assignment)
    await session.flush()

    attempt = Attempt(
        assignment_id=assignment.id,
        employee_id=employee_id,
        lesson_version_id=version.id,
        status="in_progress",
    )
    session.add(attempt)
    await session.flush()

    # Fetch blocks in position order
    blocks_result = await session.execute(
        select(Block)
        .where(Block.lesson_version_id == version.id)
        .order_by(Block.position)
    )
    blocks = list(blocks_result.scalars())

    for block in blocks:
        ans = answers.get(block.type, {})
        answer = AttemptAnswer(
            attempt_id=attempt.id,
            block_id=block.id,
            answer_payload=ans,
            is_correct=None,
            idempotency_key=f"test-{block.id}",
        )
        # Compute is_correct for question blocks
        if block.type == "question_single":
            answer.is_correct = ans.get("option_key") == block.payload.get(
                "correct_option_key"
            )
        elif block.type == "question_multiple":
            answer.is_correct = set(ans.get("option_keys", [])) == set(
                block.payload.get("correct_option_keys", [])
            )
        elif block.type == "question_matching":
            pairs = ans.get("pairs", [])
            answer.is_correct = {
                p["left_key"]: p["right_key"] for p in pairs
            } == block.payload.get("correct_pairs")

        session.add(answer)

    attempt.progress_percent = 100
    attempt.status = "completed"
    attempt.completed_at = attempt.started_at
    assignment.status = "completed"

    # Flush pending answers so we can query them for score computation
    await session.flush()

    # Compute score_percent the same way complete_attempt does
    answers_list = list(
        (
            await session.execute(
                select(AttemptAnswer).where(AttemptAnswer.attempt_id == attempt.id)
            )
        ).scalars()
    )
    question_answers = [a for a in answers_list if a.is_correct is not None]
    if question_answers:
        correct = sum(1 for a in question_answers if a.is_correct)
        attempt.score_percent = int(correct / len(question_answers) * 100)
    else:
        attempt.score_percent = None

    await session.flush()
    return attempt


class TestReviewAttempt:
    @pytest.mark.asyncio
    async def test_review_completed_attempt_shows_blocks_and_answers(
        self, session, organization, admin
    ):
        """A completed attempt returns all blocks with user answers and correct answers."""
        from app.users.models import User

        employee = User(
            organization_id=organization.id,
            email="reviewer@test.local",
            first_name="Rev",
            last_name="Tester",
            status="active",
            role_code="employee",
        )
        session.add(employee)
        await session.flush()

        lesson, version = await _create_published_lesson(
            session,
            organization_id=organization.id,
            actor_id=admin.id,
            blocks_spec=[_make_text_block(), _make_question_single()],
        )

        attempt = await _create_completed_attempt(
            session,
            organization_id=organization.id,
            admin_id=admin.id,
            employee_id=employee.id,
            lesson=lesson,
            version=version,
            answers={
                "text": {},
                "question_single": {"option_key": "b"},  # wrong answer
            },
        )

        review = await review_attempt(
            session,
            organization_id=organization.id,
            actor_id=employee.id,
            attempt_id=attempt.id,
        )

        assert review["status"] == "completed"
        assert review["score_percent"] == 0  # 0 correct out of 1 question
        assert len(review["blocks"]) == 2

        # Block 0: text
        text_block = review["blocks"][0]
        assert text_block["type"] == "text"
        assert text_block["answer"] is not None
        assert text_block["answer"]["answer_payload"] == {}
        assert text_block["answer"]["is_correct"] is None

        # Block 1: question_single — user answered "b" (wrong)
        q_block = review["blocks"][1]
        assert q_block["type"] == "question_single"
        assert q_block["answer"] is not None
        assert q_block["answer"]["answer_payload"] == {"option_key": "b"}
        assert q_block["answer"]["is_correct"] is False
        # Correct answer is visible in the payload (attempt is completed)
        assert q_block["payload"]["correct_option_key"] == "a"

    @pytest.mark.asyncio
    async def test_review_shows_correct_answer_for_correct_answer(
        self, session, organization, admin
    ):
        """When the user answered correctly, is_correct is True and correct answer is shown."""
        from app.users.models import User

        employee = User(
            organization_id=organization.id,
            email="correct-answerer@test.local",
            first_name="Good",
            last_name="Student",
            status="active",
            role_code="employee",
        )
        session.add(employee)
        await session.flush()

        lesson, version = await _create_published_lesson(
            session,
            organization_id=organization.id,
            actor_id=admin.id,
            blocks_spec=[_make_question_single()],
        )

        attempt = await _create_completed_attempt(
            session,
            organization_id=organization.id,
            admin_id=admin.id,
            employee_id=employee.id,
            lesson=lesson,
            version=version,
            answers={"question_single": {"option_key": "a"}},  # correct
        )

        review = await review_attempt(
            session,
            organization_id=organization.id,
            actor_id=employee.id,
            attempt_id=attempt.id,
        )

        assert review["score_percent"] == 100
        q_block = review["blocks"][0]
        assert q_block["answer"]["is_correct"] is True
        assert q_block["payload"]["correct_option_key"] == "a"

    @pytest.mark.asyncio
    async def test_review_rejects_in_progress_attempt(
        self, session, organization, admin
    ):
        """Only completed attempts can be reviewed."""
        from app.users.models import User

        employee = User(
            organization_id=organization.id,
            email="inprogress@test.local",
            first_name="Mid",
            last_name="Way",
            status="active",
            role_code="employee",
        )
        session.add(employee)
        await session.flush()

        lesson, version = await _create_published_lesson(
            session,
            organization_id=organization.id,
            actor_id=admin.id,
            blocks_spec=[_make_text_block()],
        )

        assignment = Assignment(
            organization_id=organization.id,
            employee_id=employee.id,
            lesson_id=lesson.id,
            lesson_version_id=version.id,
            assigned_by=admin.id,
            is_required=True,
            status="assigned",
        )
        session.add(assignment)
        await session.flush()

        attempt = Attempt(
            assignment_id=assignment.id,
            employee_id=employee.id,
            lesson_version_id=version.id,
            status="in_progress",
        )
        session.add(attempt)
        await session.flush()

        from app.api.errors import ConflictError

        with pytest.raises(ConflictError, match="Only completed attempts"):
            await review_attempt(
                session,
                organization_id=organization.id,
                actor_id=employee.id,
                attempt_id=attempt.id,
            )

    @pytest.mark.asyncio
    async def test_review_rejects_other_user_attempt(
        self, session, organization, admin
    ):
        """An employee cannot review another employee's attempt."""
        from app.users.models import User

        owner = User(
            organization_id=organization.id,
            email="owner@test.local",
            first_name="Own",
            last_name="Er",
            status="active",
            role_code="employee",
        )
        intruder = User(
            organization_id=organization.id,
            email="intruder@test.local",
            first_name="Intr",
            last_name="Uder",
            status="active",
            role_code="employee",
        )
        session.add_all([owner, intruder])
        await session.flush()

        lesson, version = await _create_published_lesson(
            session,
            organization_id=organization.id,
            actor_id=admin.id,
            blocks_spec=[_make_question_single()],
        )

        attempt = await _create_completed_attempt(
            session,
            organization_id=organization.id,
            admin_id=admin.id,
            employee_id=owner.id,
            lesson=lesson,
            version=version,
            answers={"question_single": {"option_key": "a"}},
        )

        from app.api.errors import NotFoundError

        with pytest.raises(NotFoundError):
            await review_attempt(
                session,
                organization_id=organization.id,
                actor_id=intruder.id,
                attempt_id=attempt.id,
            )

    @pytest.mark.asyncio
    async def test_review_admin_can_access_any_attempt(
        self, session, organization, admin
    ):
        """An admin can review any employee's completed attempt."""
        from app.users.models import User

        employee = User(
            organization_id=organization.id,
            email="admin-review@test.local",
            first_name="Emp",
            last_name="Loyee",
            status="active",
            role_code="employee",
        )
        session.add(employee)
        await session.flush()

        lesson, version = await _create_published_lesson(
            session,
            organization_id=organization.id,
            actor_id=admin.id,
            blocks_spec=[_make_question_single()],
        )

        attempt = await _create_completed_attempt(
            session,
            organization_id=organization.id,
            admin_id=admin.id,
            employee_id=employee.id,
            lesson=lesson,
            version=version,
            answers={"question_single": {"option_key": "a"}},
        )

        # Admin reviews on behalf of employee
        review = await review_attempt(
            session,
            organization_id=organization.id,
            actor_id=admin.id,
            attempt_id=attempt.id,
            actor_is_admin=True,
        )

        assert review["status"] == "completed"
        assert len(review["blocks"]) == 1
        assert review["blocks"][0]["answer"]["is_correct"] is True

    @pytest.mark.asyncio
    async def test_review_cross_tenant_returns_not_found(
        self, session, organization, other_organization, admin
    ):
        """Cross-tenant attempt access returns NotFoundError (no existence leak)."""
        from app.users.models import User

        employee = User(
            organization_id=organization.id,
            email="tenant-owner@test.local",
            first_name="Ten",
            last_name="Ant",
            status="active",
            role_code="employee",
        )
        other_admin = User(
            organization_id=other_organization.id,
            email="other-admin@test.local",
            first_name="Oth",
            last_name="Er",
            status="active",
            role_code="admin",
        )
        session.add_all([employee, other_admin])
        await session.flush()

        lesson, version = await _create_published_lesson(
            session,
            organization_id=organization.id,
            actor_id=admin.id,
            blocks_spec=[_make_question_single()],
        )

        attempt = await _create_completed_attempt(
            session,
            organization_id=organization.id,
            admin_id=admin.id,
            employee_id=employee.id,
            lesson=lesson,
            version=version,
            answers={"question_single": {"option_key": "a"}},
        )

        from app.api.errors import NotFoundError

        with pytest.raises(NotFoundError):
            await review_attempt(
                session,
                organization_id=other_organization.id,
                actor_id=other_admin.id,
                attempt_id=attempt.id,
                actor_is_admin=True,
            )

    @pytest.mark.asyncio
    async def test_review_shows_correct_answers_for_all_question_types(
        self, session, organization, admin
    ):
        """question_multiple and question_matching payloads expose correct keys/pairs."""
        from app.users.models import User

        employee = User(
            organization_id=organization.id,
            email="all-q-types@test.local",
            first_name="Multi",
            last_name="Question",
            status="active",
            role_code="employee",
        )
        session.add(employee)
        await session.flush()

        lesson, version = await _create_published_lesson(
            session,
            organization_id=organization.id,
            actor_id=admin.id,
            blocks_spec=[
                {
                    "type": "question_multiple",
                    "payload": {
                        "prompt": "Select all even numbers",
                        "options": {"a": "2", "b": "3", "c": "4"},
                        "correct_option_keys": ["a", "c"],
                    },
                },
                {
                    "type": "question_matching",
                    "payload": {
                        "prompt": "Match capitals",
                        "left_items": [
                            {"key": "fr", "label": "France"},
                            {"key": "de", "label": "Germany"},
                        ],
                        "right_items": [
                            {"key": "paris", "label": "Paris"},
                            {"key": "berlin", "label": "Berlin"},
                        ],
                        "correct_pairs": {"fr": "paris", "de": "berlin"},
                    },
                },
            ],
        )

        attempt = await _create_completed_attempt(
            session,
            organization_id=organization.id,
            admin_id=admin.id,
            employee_id=employee.id,
            lesson=lesson,
            version=version,
            answers={
                "question_multiple": {"option_keys": ["a"]},  # wrong (missing "c")
                "question_matching": {  # correct
                    "pairs": [
                        {"left_key": "fr", "right_key": "paris"},
                        {"left_key": "de", "right_key": "berlin"},
                    ]
                },
            },
        )

        review = await review_attempt(
            session,
            organization_id=organization.id,
            actor_id=employee.id,
            attempt_id=attempt.id,
        )

        assert len(review["blocks"]) == 2

        # question_multiple: user answered ["a"] (wrong), correct is ["a", "c"]
        multi = review["blocks"][0]
        assert multi["type"] == "question_multiple"
        assert multi["answer"]["is_correct"] is False
        assert multi["answer"]["answer_payload"] == {"option_keys": ["a"]}
        # Correct keys visible in payload
        assert sorted(multi["payload"]["correct_option_keys"]) == ["a", "c"]

        # question_matching: user answered correctly
        match = review["blocks"][1]
        assert match["type"] == "question_matching"
        assert match["answer"]["is_correct"] is True
        # Correct pairs visible in payload
        assert match["payload"]["correct_pairs"] == {"fr": "paris", "de": "berlin"}

        # Score: 1 correct out of 2 questions = 50%
        assert review["score_percent"] == 50
