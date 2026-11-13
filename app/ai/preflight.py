"""Request-scope checks run before an assistant stream is opened.

Everything that can be rejected with a plain 4xx is rejected here, so the
client never has to interpret a stream error for a bad request.
"""

from __future__ import annotations

import uuid

from sqlalchemy.ext.asyncio import AsyncSession

from app.ai.editor import load_editor_input
from app.ai.learner import get_assigned_lesson
from app.ai.rag.access import resolve_scope
from app.ai.scenarios import (
    EDITOR_ACTIONS,
    ActionType,
    GeneratedBlockType,
    ScenarioContext,
    ScenarioRequestError,
    is_admin_only,
    validate_request,
)
from app.ai.service import load_conversation
from app.api.errors import AuthorizationError, ConflictError, NotFoundError, ValidationError
from app.infrastructure.config import get_settings
from app.users.models import User


async def prepare_scenario(
    session: AsyncSession,
    *,
    user: User,
    action_type: ActionType,
    prompt: str | None,
    lesson_id: uuid.UUID | None,
    block_id: uuid.UUID | None,
    block_type: GeneratedBlockType | None,
    conversation_id: uuid.UUID | None,
    model: str | None,
) -> ScenarioContext:
    """Authorize the request and resolve what the scenario will work on."""
    is_admin = user.role_code == "admin"
    if is_admin_only(action_type) and not is_admin:
        raise AuthorizationError("Only admins can use this assistant action")
    if model is not None and not is_admin:
        raise ValidationError(
            "Only admins can choose the model",
            errors=[{"field": "model", "code": "NOT_ALLOWED"}],
        )

    try:
        validate_request(
            action_type=action_type,
            prompt=prompt,
            lesson_id=lesson_id,
            block_id=block_id,
            block_type=block_type,
            conversation_id=conversation_id,
        )
    except ScenarioRequestError as exc:
        raise ValidationError(str(exc), errors=[{"field": exc.field, "code": exc.code}]) from exc

    settings = get_settings()
    ctx = ScenarioContext(
        action_type=action_type,
        lesson_id=lesson_id,
        block_id=block_id,
        block_type=block_type,
        conversation_id=conversation_id,
    )

    if conversation_id is not None:
        ctx.history, ctx.state = await load_conversation(
            session,
            organization_id=user.organization_id,
            actor_id=user.id,
            conversation_id=conversation_id,
            action_type=action_type.value,
            history_turns=settings.ai_history_turns,
        )

    if action_type is ActionType.PRACTICE and conversation_id is not None:
        if ctx.state is None or ctx.state.get("finished"):
            raise ConflictError("This training is already finished; start a new one")
        ctx.lesson_id = uuid.UUID(ctx.state["lesson_id"])

    # Q&A: the open lesson must be inside what this user may read (employee: assigned
    # and published; admin: own company). Scope comes from the database, not the request.
    if action_type is ActionType.LESSON_QA and ctx.lesson_id is not None:
        scope = await resolve_scope(session, organization_id=user.organization_id, user_id=user.id)
        if not scope.allows(ctx.lesson_id):
            raise NotFoundError("Lesson not found")

    # Other employee scenarios work on lessons assigned to the caller, nothing else.
    elif ctx.lesson_id is not None and not is_admin_only(action_type):
        assigned = await get_assigned_lesson(
            session,
            organization_id=user.organization_id,
            employee_id=user.id,
            lesson_id=ctx.lesson_id,
        )
        if assigned is None:
            raise NotFoundError("Lesson not found")

    if action_type in EDITOR_ACTIONS:
        # Validates tenant access to the lesson and the target block.
        await load_editor_input(
            session,
            organization_id=user.organization_id,
            lesson_id=ctx.lesson_id,
            block_id=ctx.block_id,
        )

    return ctx
