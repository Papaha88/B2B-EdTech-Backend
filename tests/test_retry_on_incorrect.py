"""Tests for retry_on_incorrect lesson setting and re-answer behavior."""

from __future__ import annotations

import uuid

import pytest
from sqlalchemy import select

from app.assignments.models import Assignment, Attempt
from app.attempts.service import complete_attempt, get_next_block, start_or_continue_attempt, submit_answer
from app.lessons.service import add_block, create_lesson, publish_lesson


async def _make_lesson_with_retry(
    session, *, organization_id, actor_id, retry_on_incorrect
):
    lesson = await create_lesson(
        session,
        organization_id=organization_id,
        actor_id=actor_id,
        title="Retry Lesson" if retry_on_incorrect else "Strict Lesson",
        retry_on_incorrect=retry_on_incorrect,
    )
    await session.flush()
    await add_block(
        session,
        organization_id=organization_id,
        actor_id=actor_id,
        lesson_id=lesson.id,
        block_type="question_single",
        payload={
            "prompt": "2+2?",
            "options": {"a": "4", "b": "5"},
            "correct_option_key": "a",
        },
    )
    version = await publish_lesson(
        session, organization_id=organization_id, actor_id=actor_id, lesson_id=lesson.id
    )
    return lesson, version


async def _start_attempt(session, *, organization_id, admin_id, employee_id, lesson, version):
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
    attempt = await start_or_continue_attempt(
        session,
        organization_id=organization_id,
        actor_id=employee_id,
        assignment_id=assignment.id,
    )
    await session.flush()
    return assignment, attempt


class TestRetryOnIncorrect:
    @pytest.mark.asyncio
    async def test_retry_replaces_incorrect_answer(self, session, organization, admin):
        from app.users.models import User

        employee = User(
            organization_id=organization.id,
            email="retry-user@test.local",
            first_name="Ret",
            last_name="Ryer",
            status="active",
            role_code="employee",
        )
        session.add(employee)
        await session.flush()

        lesson, version = await _make_lesson_with_retry(
            session, organization_id=organization.id, actor_id=admin.id, retry_on_incorrect=True
        )
        _, attempt = await _start_attempt(
            session,
            organization_id=organization.id,
            admin_id=admin.id,
            employee_id=employee.id,
            lesson=lesson,
            version=version,
        )

        # Answer incorrectly
        block = (
            await session.execute(
                select(__import__("app.lessons.models", fromlist=["Block"]).Block).where(
                    __import__("app.lessons.models", fromlist=["Block"]).Block.lesson_version_id == version.id
                )
            )
        ).scalar_one()

        r1 = await submit_answer(
            session,
            organization_id=organization.id,
            actor_id=employee.id,
            attempt_id=attempt.id,
            block_id=block.id,
            answer_payload={"option_key": "b"},
            idempotency_key="k1",
        )
        assert r1["is_correct"] is False
        assert r1["retried"] is False

        # Re-answer correctly with a new idempotency key
        r2 = await submit_answer(
            session,
            organization_id=organization.id,
            actor_id=employee.id,
            attempt_id=attempt.id,
            block_id=block.id,
            answer_payload={"option_key": "a"},
            idempotency_key="k2",
        )
        assert r2["is_correct"] is True
        assert r2["retried"] is True
        assert r2["duplicate"] is False

        # Score reflects the final state
        completed = await complete_attempt(
            session,
            organization_id=organization.id,
            actor_id=employee.id,
            attempt_id=attempt.id,
        )
        assert completed.score_percent == 100

    @pytest.mark.asyncio
    async def test_retry_disabled_rejects_re_answer(self, session, organization, admin):
        from app.api.errors import ConflictError
        from app.users.models import User

        employee = User(
            organization_id=organization.id,
            email="strict-user@test.local",
            first_name="Str",
            last_name="Ict",
            status="active",
            role_code="employee",
        )
        session.add(employee)
        await session.flush()

        lesson, version = await _make_lesson_with_retry(
            session, organization_id=organization.id, actor_id=admin.id, retry_on_incorrect=False
        )
        _, attempt = await _start_attempt(
            session,
            organization_id=organization.id,
            admin_id=admin.id,
            employee_id=employee.id,
            lesson=lesson,
            version=version,
        )

        from app.lessons.models import Block

        block = (
            await session.execute(
                select(Block).where(Block.lesson_version_id == version.id)
            )
        ).scalar_one()

        await submit_answer(
            session,
            organization_id=organization.id,
            actor_id=employee.id,
            attempt_id=attempt.id,
            block_id=block.id,
            answer_payload={"option_key": "b"},
            idempotency_key="k1",
        )

        # Re-answer should be rejected
        with pytest.raises(ConflictError):
            await submit_answer(
                session,
                organization_id=organization.id,
                actor_id=employee.id,
                attempt_id=attempt.id,
                block_id=block.id,
                answer_payload={"option_key": "a"},
                idempotency_key="k2",
            )

    @pytest.mark.asyncio
    async def test_correct_answer_cannot_be_retried(self, session, organization, admin):
        from app.api.errors import ConflictError
        from app.lessons.models import Block
        from app.users.models import User

        employee = User(
            organization_id=organization.id,
            email="correct-noretry@test.local",
            first_name="Cor",
            last_name="Rect",
            status="active",
            role_code="employee",
        )
        session.add(employee)
        await session.flush()

        lesson, version = await _make_lesson_with_retry(
            session, organization_id=organization.id, actor_id=admin.id, retry_on_incorrect=True
        )
        _, attempt = await _start_attempt(
            session,
            organization_id=organization.id,
            admin_id=admin.id,
            employee_id=employee.id,
            lesson=lesson,
            version=version,
        )

        block = (
            await session.execute(
                select(Block).where(Block.lesson_version_id == version.id)
            )
        ).scalar_one()

        # Answer correctly first
        await submit_answer(
            session,
            organization_id=organization.id,
            actor_id=employee.id,
            attempt_id=attempt.id,
            block_id=block.id,
            answer_payload={"option_key": "a"},
            idempotency_key="k1",
        )

        # Trying to re-answer a correct answer is rejected even with retry on
        with pytest.raises(ConflictError):
            await submit_answer(
                session,
                organization_id=organization.id,
                actor_id=employee.id,
                attempt_id=attempt.id,
                block_id=block.id,
                answer_payload={"option_key": "b"},
                idempotency_key="k2",
            )

    @pytest.mark.asyncio
    async def test_next_block_returns_incorrect_block_for_retry(self, session, organization, admin):
        from app.lessons.models import Block
        from app.users.models import User

        employee = User(
            organization_id=organization.id,
            email="nextblock-retry@test.local",
            first_name="Next",
            last_name="Blk",
            status="active",
            role_code="employee",
        )
        session.add(employee)
        await session.flush()

        lesson, version = await _make_lesson_with_retry(
            session, organization_id=organization.id, actor_id=admin.id, retry_on_incorrect=True
        )
        _, attempt = await _start_attempt(
            session,
            organization_id=organization.id,
            admin_id=admin.id,
            employee_id=employee.id,
            lesson=lesson,
            version=version,
        )

        block = (
            await session.execute(
                select(Block).where(Block.lesson_version_id == version.id)
            )
        ).scalar_one()

        # Answer incorrectly
        await submit_answer(
            session,
            organization_id=organization.id,
            actor_id=employee.id,
            attempt_id=attempt.id,
            block_id=block.id,
            answer_payload={"option_key": "b"},
            idempotency_key="k1",
        )

        # next_block should return the same incorrect block (retry opportunity)
        nb = await get_next_block(
            session,
            organization_id=organization.id,
            actor_id=employee.id,
            attempt_id=attempt.id,
        )
        assert nb is not None
        assert nb["block_id"] == str(block.id)

    @pytest.mark.asyncio
    async def test_next_block_ready_to_complete_when_all_correct(self, session, organization, admin):
        from app.lessons.models import Block
        from app.users.models import User

        employee = User(
            organization_id=organization.id,
            email="ready-complete@test.local",
            first_name="Read",
            last_name="Y",
            status="active",
            role_code="employee",
        )
        session.add(employee)
        await session.flush()

        lesson, version = await _make_lesson_with_retry(
            session, organization_id=organization.id, actor_id=admin.id, retry_on_incorrect=True
        )
        _, attempt = await _start_attempt(
            session,
            organization_id=organization.id,
            admin_id=admin.id,
            employee_id=employee.id,
            lesson=lesson,
            version=version,
        )

        block = (
            await session.execute(
                select(Block).where(Block.lesson_version_id == version.id)
            )
        ).scalar_one()

        # Answer correctly
        await submit_answer(
            session,
            organization_id=organization.id,
            actor_id=employee.id,
            attempt_id=attempt.id,
            block_id=block.id,
            answer_payload={"option_key": "a"},
            idempotency_key="k1",
        )

        # next_block returns None (ready_to_complete)
        nb = await get_next_block(
            session,
            organization_id=organization.id,
            actor_id=employee.id,
            attempt_id=attempt.id,
        )
        assert nb is None

    @pytest.mark.asyncio
    async def test_retry_idempotent_duplicate(self, session, organization, admin):
        """Re-sending the same retry payload+key returns duplicate."""
        from app.lessons.models import Block
        from app.users.models import User

        employee = User(
            organization_id=organization.id,
            email="idempotent-retry@test.local",
            first_name="Idem",
            last_name="Pot",
            status="active",
            role_code="employee",
        )
        session.add(employee)
        await session.flush()

        lesson, version = await _make_lesson_with_retry(
            session, organization_id=organization.id, actor_id=admin.id, retry_on_incorrect=True
        )
        _, attempt = await _start_attempt(
            session,
            organization_id=organization.id,
            admin_id=admin.id,
            employee_id=employee.id,
            lesson=lesson,
            version=version,
        )

        block = (
            await session.execute(
                select(Block).where(Block.lesson_version_id == version.id)
            )
        ).scalar_one()

        # First answer wrong
        await submit_answer(
            session,
            organization_id=organization.id,
            actor_id=employee.id,
            attempt_id=attempt.id,
            block_id=block.id,
            answer_payload={"option_key": "b"},
            idempotency_key="k1",
        )
        # Retry with correct
        r = await submit_answer(
            session,
            organization_id=organization.id,
            actor_id=employee.id,
            attempt_id=attempt.id,
            block_id=block.id,
            answer_payload={"option_key": "a"},
            idempotency_key="k2",
        )
        assert r["retried"] is True
        # Duplicate of the retry: same key, same block, same payload
        r2 = await submit_answer(
            session,
            organization_id=organization.id,
            actor_id=employee.id,
            attempt_id=attempt.id,
            block_id=block.id,
            answer_payload={"option_key": "a"},
            idempotency_key="k2",
        )
        assert r2["duplicate"] is True
        assert r2["is_correct"] is True

    @pytest.mark.asyncio
    async def test_retry_version_pinned_not_affected_by_later_edit(self, session, organization, admin):
        """A new lesson version's retry setting does not change an in-progress
        attempt pinned to an older version."""
        from app.api.errors import ConflictError
        from app.lessons.models import Block
        from app.lessons.service import update_lesson
        from app.users.models import User

        employee = User(
            organization_id=organization.id,
            email="pinned-retry@test.local",
            first_name="Pin",
            last_name="Ned",
            status="active",
            role_code="employee",
        )
        session.add(employee)
        await session.flush()

        # v1: retry enabled
        lesson, version = await _make_lesson_with_retry(
            session, organization_id=organization.id, actor_id=admin.id, retry_on_incorrect=True
        )
        _, attempt = await _start_attempt(
            session,
            organization_id=organization.id,
            admin_id=admin.id,
            employee_id=employee.id,
            lesson=lesson,
            version=version,
        )

        # Disable retry on the lesson (creates a new draft, does NOT change v1)
        await update_lesson(
            session,
            organization_id=organization.id,
            actor_id=admin.id,
            lesson_id=lesson.id,
            fields={"retry_on_incorrect": False},
        )

        block = (
            await session.execute(
                select(Block).where(Block.lesson_version_id == version.id)
            )
        ).scalar_one()

        # Answer wrong, then retry — still allowed because v1 had retry=True
        r1 = await submit_answer(
            session,
            organization_id=organization.id,
            actor_id=employee.id,
            attempt_id=attempt.id,
            block_id=block.id,
            answer_payload={"option_key": "b"},
            idempotency_key="k1",
        )
        assert r1["is_correct"] is False
        r2 = await submit_answer(
            session,
            organization_id=organization.id,
            actor_id=employee.id,
            attempt_id=attempt.id,
            block_id=block.id,
            answer_payload={"option_key": "a"},
            idempotency_key="k2",
        )
        assert r2["retried"] is True
        assert r2["is_correct"] is True
