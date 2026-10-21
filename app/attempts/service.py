"""Attempt lifecycle: player, answers, server-side progress and scoring."""

from __future__ import annotations

import uuid
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.errors import ConflictError, NotFoundError, ValidationError
from app.assignments.models import Assignment, Attempt, AttemptAnswer
from app.events.outbox import emit_event
from app.lessons.models import Block, LessonVersion
from app.lessons.validation import strip_correct_answers


async def start_or_continue_attempt(
    session: AsyncSession,
    *,
    organization_id: uuid.UUID,
    actor_id: uuid.UUID,
    assignment_id: uuid.UUID,
    actor_is_admin: bool = False,
) -> Attempt:
    """One active attempt per assignment; the attempt pins the lesson version."""
    assignment = await session.get(Assignment, assignment_id)
    if assignment is None or assignment.organization_id != organization_id:
        raise NotFoundError("Assignment not found")
    # The assignment owner starts/continues the attempt; an admin of the same
    # tenant may also act on behalf of the employee (spec: employee/admin).
    if assignment.employee_id != actor_id and actor_is_admin is False:
        raise NotFoundError("Assignment not found")

    result = await session.execute(
        select(Attempt).where(
            Attempt.assignment_id == assignment_id, Attempt.status == "in_progress"
        )
    )
    attempt = result.scalar_one_or_none()
    if attempt is not None:
        return attempt

    # A completed attempt is final: return it instead of creating a new one
    completed_result = await session.execute(
        select(Attempt)
        .where(Attempt.assignment_id == assignment_id, Attempt.status == "completed")
        .order_by(Attempt.completed_at.desc())
        .limit(1)
    )
    completed_attempt = completed_result.scalar_one_or_none()
    if completed_attempt is not None:
        return completed_attempt

    attempt = Attempt(
        assignment_id=assignment_id,
        # The attempt belongs to the assignment owner, even when an admin
        # starts it on behalf of the employee (spec 9.4: employee/admin).
        employee_id=assignment.employee_id,
        lesson_version_id=assignment.lesson_version_id,
        status="in_progress",
    )
    session.add(attempt)
    await session.flush()

    if assignment.status == "assigned":
        assignment.status = "in_progress"

    await emit_event(
        session,
        event_type="attempt.started",
        aggregate_type="attempt",
        aggregate_id=attempt.id,
        actor_id=actor_id,
        organization_id=organization_id,
        payload={"assignment_id": str(assignment_id)},
    )
    return attempt


async def _load_attempt_context(
    session: AsyncSession,
    *,
    organization_id: uuid.UUID,
    actor_id: uuid.UUID,
    attempt_id: uuid.UUID,
    actor_is_admin: bool = False,
) -> tuple[Attempt, Assignment, list[Block]]:
    attempt = (await session.execute(select(Attempt).where(Attempt.id == attempt_id).with_for_update())).scalar_one_or_none()
    if attempt is None:
        raise NotFoundError("Attempt not found")
    assignment = await session.get(Assignment, attempt.assignment_id)
    if assignment is None or assignment.organization_id != organization_id:
        raise NotFoundError("Attempt not found")
    if attempt.employee_id != actor_id and actor_is_admin is False:
        raise NotFoundError("Attempt not found")
    blocks_result = await session.execute(
        select(Block)
        .where(Block.lesson_version_id == attempt.lesson_version_id)
        .order_by(Block.position)
    )
    return attempt, assignment, list(blocks_result.scalars())


async def get_next_block(
    session: AsyncSession,
    *,
    organization_id: uuid.UUID,
    actor_id: uuid.UUID,
    attempt_id: uuid.UUID,
    actor_is_admin: bool = False,
) -> dict[str, Any] | None:
    """Return the first unanswered block, without correct answers.

    When the pinned version has ``retry_on_incorrect`` enabled, the first
    incorrectly answered question block is also returned so the player can
    re-attempt it before advancing. ``None`` means ready to complete.
    """
    attempt, assignment, blocks = await _load_attempt_context(
        session,
        organization_id=organization_id,
        actor_id=actor_id,
        attempt_id=attempt_id,
        actor_is_admin=actor_is_admin,
    )
    if attempt.status != "in_progress":
        raise ConflictError("Attempt is already completed")
    version = await session.get(LessonVersion, attempt.lesson_version_id)
    retry_on = version is not None and version.retry_on_incorrect
    answered_result = await session.execute(
        select(AttemptAnswer.block_id, AttemptAnswer.is_correct).where(
            AttemptAnswer.attempt_id == attempt_id
        )
    )
    answered: dict[uuid.UUID, bool | None] = {row[0]: row[1] for row in answered_result}
    for block in blocks:
        if block.id not in answered:
            return {
                "block_id": str(block.id),
                "type": block.type,
                "position": block.position,
                "payload": strip_correct_answers(block.payload, block.type),
                "total_blocks": len(blocks),
            }
        if (
            retry_on
            and block.type in {"question_single", "question_multiple", "question_matching"}
            and answered[block.id] is False
        ):
            return {
                "block_id": str(block.id),
                "type": block.type,
                "position": block.position,
                "payload": strip_correct_answers(block.payload, block.type),
                "total_blocks": len(blocks),
            }
    return None  # all blocks answered; ready to complete


async def submit_answer(
    session: AsyncSession,
    *,
    organization_id: uuid.UUID,
    actor_id: uuid.UUID,
    attempt_id: uuid.UUID,
    block_id: uuid.UUID,
    answer_payload: dict[str, Any],
    idempotency_key: str,
    actor_is_admin: bool = False,
) -> dict[str, Any]:
    """Validate the answer server-side against the version snapshot.

    When the pinned lesson version has ``retry_on_incorrect`` enabled, an
    incorrectly answered question block may be re-answered while the attempt
    is in progress; the previous answer is replaced in place.
    """
    attempt, assignment, blocks = await _load_attempt_context(
        session,
        organization_id=organization_id,
        actor_id=actor_id,
        attempt_id=attempt_id,
        actor_is_admin=actor_is_admin,
    )
    if attempt.status != "in_progress":
        raise ConflictError("Attempt is already completed")

    # Idempotency: same key returns the stored result without duplicating
    existing = await session.execute(
        select(AttemptAnswer).where(
            AttemptAnswer.attempt_id == attempt_id,
            AttemptAnswer.idempotency_key == idempotency_key,
        )
    )
    existing_answer = existing.scalar_one_or_none()
    if existing_answer is not None:
        if existing_answer.block_id != block_id or existing_answer.answer_payload != answer_payload:
            raise ConflictError("Idempotency key was already used for a different answer")
        return {
            "answer_id": str(existing_answer.id),
            "is_correct": existing_answer.is_correct,
            "duplicate": True,
            "retried": False,
        }

    block = next((b for b in blocks if b.id == block_id), None)
    if block is None:
        raise NotFoundError("Block not found in this attempt's lesson version")

    # A retry re-answers a block that already has an answer. It is allowed
    # only when the pinned version enables retry_on_incorrect, the block is
    # a question and the previous answer was incorrect. New answers must
    # follow the linear order (first unanswered block only).
    block_answer_result = await session.execute(
        select(AttemptAnswer).where(
            AttemptAnswer.attempt_id == attempt_id,
            AttemptAnswer.block_id == block_id,
        )
    )
    block_answer = block_answer_result.scalar_one_or_none()
    retried = block_answer is not None

    if retried:
        version = await session.get(LessonVersion, attempt.lesson_version_id)
        retry_allowed = (
            version is not None
            and version.retry_on_incorrect
            and block.type in {"question_single", "question_multiple", "question_matching"}
            and block_answer.is_correct is False
        )
        if not retry_allowed:
            raise ConflictError("Blocks must be answered in order")
    else:
        # Enforce linear order: only the first unanswered block may be answered
        answered_result = await session.execute(
            select(AttemptAnswer.block_id).where(AttemptAnswer.attempt_id == attempt_id)
        )
        answered = {row[0] for row in answered_result}
        next_block = next((b for b in blocks if b.id not in answered), None)
        if next_block is None or next_block.id != block.id:
            raise ConflictError("Blocks must be answered in order")

    is_correct: bool | None = None
    if block.type == "question_single":
        selected = answer_payload.get("option_key")
        options = block.payload.get("options", {})
        if set(answer_payload) != {"option_key"} or not isinstance(selected, str) or selected not in options:
            raise ValidationError("Answer must be one of the option keys", errors=[{"field": "option_key", "code": "INVALID_OPTION_KEY"}])
        is_correct = selected == block.payload.get("correct_option_key")
    elif block.type == "question_multiple":
        selected = answer_payload.get("option_keys")
        options = block.payload.get("options", {})
        if not isinstance(selected, list) or not selected or not all(isinstance(key, str) for key in selected) or len(selected) != len(set(selected)) or not set(selected).issubset(options) or set(answer_payload) != {"option_keys"}:
            raise ValidationError("Answer must contain unique valid option keys", errors=[{"field": "option_keys", "code": "INVALID_OPTION_KEYS"}])
        is_correct = set(selected) == set(block.payload.get("correct_option_keys", []))
    elif block.type == "question_matching":
        pairs = answer_payload.get("pairs")
        left = {item["key"] for item in block.payload.get("left_items", [])}
        right = {item["key"] for item in block.payload.get("right_items", [])}
        if not isinstance(pairs, list) or len(pairs) != len(left) or set(answer_payload) != {"pairs"}:
            raise ValidationError("Answer must provide every matching pair", errors=[{"field": "pairs", "code": "INVALID_PAIRS"}])
        if not all(isinstance(p, dict) and set(p) == {"left_key", "right_key"} and isinstance(p["left_key"], str) and isinstance(p["right_key"], str) and p["left_key"] in left and p["right_key"] in right for p in pairs):
            raise ValidationError("Answer contains invalid pair keys", errors=[{"field": "pairs", "code": "INVALID_PAIRS"}])
        if len({p["left_key"] for p in pairs}) != len(left) or len({p["right_key"] for p in pairs}) != len(right):
            raise ValidationError("Each matching item must be used exactly once", errors=[{"field": "pairs", "code": "DUPLICATE_PAIR_ITEMS"}])
        is_correct = {p["left_key"]: p["right_key"] for p in pairs} == block.payload.get("correct_pairs")

    if retried:
        from app.infrastructure.db.base import utcnow

        block_answer.answer_payload = answer_payload
        block_answer.is_correct = is_correct
        block_answer.idempotency_key = idempotency_key
        block_answer.answered_at = utcnow()
        answer = block_answer
    else:
        answer = AttemptAnswer(
            attempt_id=attempt_id,
            block_id=block_id,
            answer_payload=answer_payload,
            is_correct=is_correct,
            idempotency_key=idempotency_key,
        )
        session.add(answer)
    await session.flush()

    # Recompute progress server-side (a retry does not change the answered
    # count, but recomputing keeps the value consistent)
    answered_count = (
        await session.execute(
            select(func.count())
            .select_from(AttemptAnswer)
            .where(AttemptAnswer.attempt_id == attempt_id)
        )
    ).scalar_one()
    attempt.progress_percent = int(answered_count / len(blocks) * 100) if blocks else 100

    await emit_event(
        session,
        event_type="attempt.answer_submitted",
        aggregate_type="attempt",
        aggregate_id=attempt.id,
        actor_id=actor_id,
        organization_id=organization_id,
        payload={
            "block_id": str(block_id),
            "block_type": block.type,
            "is_correct": is_correct,
            "retried": retried,
        },
    )
    return {"answer_id": str(answer.id), "is_correct": is_correct, "duplicate": False, "retried": retried}


async def review_attempt(
    session: AsyncSession,
    *,
    organization_id: uuid.UUID,
    actor_id: uuid.UUID,
    attempt_id: uuid.UUID,
    actor_is_admin: bool = False,
) -> dict[str, Any]:
    """Return a completed attempt with all blocks and the user's answers.

    Unlike the player (one block at a time, correct answers stripped), the
    review shows the full picture after completion: every block in order,
    the user's selected answer, whether it was correct, and — for question
    blocks — the correct answer from the pinned lesson version.
    """
    attempt = (
        await session.execute(select(Attempt).where(Attempt.id == attempt_id))
    ).scalar_one_or_none()
    if attempt is None:
        raise NotFoundError("Attempt not found")
    assignment = await session.get(Assignment, attempt.assignment_id)
    if assignment is None or assignment.organization_id != organization_id:
        raise NotFoundError("Attempt not found")
    if attempt.employee_id != actor_id and actor_is_admin is False:
        raise NotFoundError("Attempt not found")

    if attempt.status != "completed":
        raise ConflictError("Only completed attempts can be reviewed")

    blocks_result = await session.execute(
        select(Block)
        .where(Block.lesson_version_id == attempt.lesson_version_id)
        .order_by(Block.position)
    )
    blocks = list(blocks_result.scalars())

    answers_result = await session.execute(
        select(AttemptAnswer).where(AttemptAnswer.attempt_id == attempt_id)
    )
    answers_by_block: dict[uuid.UUID, AttemptAnswer] = {
        a.block_id: a for a in answers_result.scalars()
    }

    return {
        "attempt_id": str(attempt.id),
        "assignment_id": str(attempt.assignment_id),
        "status": attempt.status,
        "score_percent": attempt.score_percent,
        "progress_percent": attempt.progress_percent,
        "started_at": attempt.started_at.isoformat() if attempt.started_at else None,
        "completed_at": attempt.completed_at.isoformat() if attempt.completed_at else None,
        "lesson_version_id": str(attempt.lesson_version_id),
        "blocks": [
            {
                "block_id": str(b.id),
                "type": b.type,
                "position": b.position,
                "payload": b.payload,
                "answer": (
                    {
                        "answer_payload": ans.answer_payload,
                        "is_correct": ans.is_correct,
                        "answered_at": ans.answered_at.isoformat() if ans.answered_at else None,
                    }
                    if (ans := answers_by_block.get(b.id)) is not None
                    else None
                ),
            }
            for b in blocks
        ],
    }


async def complete_attempt(
    session: AsyncSession,
    *,
    organization_id: uuid.UUID,
    actor_id: uuid.UUID,
    attempt_id: uuid.UUID,
    actor_is_admin: bool = False,
) -> Attempt:
    """Server-side completion: all blocks answered, score computed from answers."""
    attempt, assignment, blocks = await _load_attempt_context(
        session,
        organization_id=organization_id,
        actor_id=actor_id,
        attempt_id=attempt_id,
        actor_is_admin=actor_is_admin,
    )
    if attempt.status == "completed":
        return attempt  # idempotent completion

    answers_result = await session.execute(
        select(AttemptAnswer).where(AttemptAnswer.attempt_id == attempt_id)
    )
    answers = list(answers_result.scalars())
    if len(answers) < len(blocks):
        raise ConflictError("Not all blocks have been answered")

    question_answers = [a for a in answers if a.is_correct is not None]
    if question_answers:
        correct = sum(1 for a in question_answers if a.is_correct)
        attempt.score_percent = int(correct / len(question_answers) * 100)
    else:
        attempt.score_percent = None  # no questions: no artificial accuracy

    from app.infrastructure.db.base import utcnow

    attempt.status = "completed"
    attempt.progress_percent = 100
    attempt.completed_at = utcnow()
    assignment.status = "completed"

    await emit_event(
        session,
        event_type="attempt.completed",
        aggregate_type="attempt",
        aggregate_id=attempt.id,
        actor_id=actor_id,
        organization_id=organization_id,
        payload={
            "assignment_id": str(assignment.id),
            "employee_id": str(attempt.employee_id),
            "score_percent": attempt.score_percent,
            "progress_percent": attempt.progress_percent,
        },
    )
    return attempt
