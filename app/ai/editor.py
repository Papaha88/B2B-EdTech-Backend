"""AI lesson editor: reading context and the proposal lifecycle.

The editor never writes lesson content on its own. A run stores an
``AiProposal`` (pending); only ``apply_proposal`` — called when the author
confirms — changes the lesson, through the regular lessons service so the
draft version, audit record and outbox event are produced as for any edit.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.ai.learner import html_to_text
from app.ai.models import AiProposal
from app.api.errors import ConflictError, NotFoundError, ValidationError
from app.audit.service import record_action
from app.events.outbox import emit_event
from app.infrastructure.db.base import utcnow
from app.infrastructure.db.engine import get_session_factory
from app.lessons.models import Block, LessonVersion
from app.lessons.service import add_block, get_lesson, update_block

OUTLINE_BLOCKS = 20
OUTLINE_CHARS = 200


@dataclass
class EditorInput:
    lesson_title: str
    lesson_description: str | None
    outline: list[str]
    block_payload: dict[str, Any] | None = None  # the text block being rewritten


async def load_editor_input(
    session: AsyncSession,
    *,
    organization_id: uuid.UUID,
    lesson_id: uuid.UUID,
    block_id: uuid.UUID | None,
) -> EditorInput:
    """Read what the editor prompt needs; 404/422 for bad lesson or block."""
    lesson = await get_lesson(session, organization_id=organization_id, lesson_id=lesson_id)

    version = (
        await session.execute(
            select(LessonVersion)
            .where(LessonVersion.lesson_id == lesson.id)
            .order_by(LessonVersion.version_number.desc())
            .limit(1)
        )
    ).scalar_one_or_none()
    outline: list[str] = []
    if version is not None:
        blocks = await session.execute(
            select(Block)
            .where(Block.lesson_version_id == version.id)
            .order_by(Block.position)
            .limit(OUTLINE_BLOCKS)
        )
        for block in blocks.scalars():
            p = block.payload
            if block.type == "text":
                outline.append(html_to_text(str(p.get("content", "")))[:OUTLINE_CHARS])
            elif block.type == "definition_card":
                outline.append(f"Definition: {html_to_text(str(p.get('term', '')))}")
            elif block.type.startswith("question_"):
                outline.append(f"Question: {html_to_text(str(p.get('prompt', '')))[:OUTLINE_CHARS]}")

    block_payload = None
    if block_id is not None:
        block = await session.get(Block, block_id)
        owner = await session.get(LessonVersion, block.lesson_version_id) if block else None
        if block is None or owner is None or owner.lesson_id != lesson.id:
            raise NotFoundError("Block not found")
        if block.type != "text":
            raise ValidationError(
                "Only text blocks can be improved or shortened",
                errors=[{"field": "block_id", "code": "UNSUPPORTED_BLOCK_TYPE"}],
            )
        block_payload = dict(block.payload)

    return EditorInput(
        lesson_title=lesson.title,
        lesson_description=lesson.description,
        outline=outline,
        block_payload=block_payload,
    )


async def _record_proposal(
    session: AsyncSession, proposal: AiProposal, outcome: str, *, actor_id: uuid.UUID | None
) -> None:
    """Audit record + outbox event for a proposal lifecycle step (ids only, no content)."""
    details = {
        "lesson_id": str(proposal.lesson_id),
        "action_type": proposal.action_type,
        "operation": proposal.operation,
        "block_type": proposal.block_type,
    }
    await emit_event(
        session,
        event_type=f"ai.proposal.{outcome}",
        aggregate_type="ai_proposal",
        aggregate_id=proposal.id,
        actor_id=actor_id,
        organization_id=proposal.organization_id,
        payload={"session_id": str(proposal.session_id), **details},
    )
    await record_action(
        session,
        organization_id=proposal.organization_id,
        actor_id=actor_id,
        action=f"ai.proposal.{outcome}",
        target_type="ai_proposal",
        target_id=proposal.id,
        metadata=details,
    )


def proposal_to_dict(proposal: AiProposal) -> dict[str, Any]:
    return {
        "proposal_id": str(proposal.id),
        "session_id": str(proposal.session_id),
        "lesson_id": str(proposal.lesson_id),
        "action_type": proposal.action_type,
        "operation": proposal.operation,
        "block_id": str(proposal.block_id) if proposal.block_id else None,
        "block_type": proposal.block_type,
        "before": proposal.before,
        "payload": proposal.payload,
        "status": proposal.status,
        "created_at": proposal.created_at.isoformat() if proposal.created_at else None,
        "resolved_at": proposal.resolved_at.isoformat() if proposal.resolved_at else None,
    }


async def create_proposal(
    *,
    organization_id: uuid.UUID,
    actor_id: uuid.UUID,
    session_id: uuid.UUID,
    lesson_id: uuid.UUID,
    action_type: str,
    operation: str,
    block_type: str,
    payload: dict[str, Any],
    block_id: uuid.UUID | None = None,
    before: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Store a pending proposal (own transaction — called from the SSE generator)."""
    factory = get_session_factory()
    async with factory() as session:
        proposal = AiProposal(
            organization_id=organization_id,
            session_id=session_id,
            actor_id=actor_id,
            lesson_id=lesson_id,
            action_type=action_type,
            operation=operation,
            block_id=block_id,
            block_type=block_type,
            before=before,
            payload=payload,
            status="pending",
        )
        session.add(proposal)
        await session.flush()
        await _record_proposal(session, proposal, "created", actor_id=actor_id)
        await session.commit()
        return proposal_to_dict(proposal)


async def get_proposal(
    session: AsyncSession, *, organization_id: uuid.UUID, proposal_id: uuid.UUID
) -> AiProposal:
    proposal = await session.get(AiProposal, proposal_id)
    if proposal is None or proposal.organization_id != organization_id:
        raise NotFoundError("Proposal not found")
    return proposal


async def _get_pending(
    session: AsyncSession, *, organization_id: uuid.UUID, proposal_id: uuid.UUID
) -> AiProposal:
    # Row lock: two concurrent "apply" clicks must not both write the block.
    proposal = (
        await session.execute(
            select(AiProposal).where(AiProposal.id == proposal_id).with_for_update()
        )
    ).scalar_one_or_none()
    if proposal is None or proposal.organization_id != organization_id:
        raise NotFoundError("Proposal not found")
    if proposal.status != "pending":
        raise ConflictError(f"Proposal is already {proposal.status}")
    return proposal


async def apply_proposal(
    session: AsyncSession,
    *,
    organization_id: uuid.UUID,
    actor_id: uuid.UUID,
    proposal_id: uuid.UUID,
) -> dict[str, Any]:
    """The author confirmed: write the change to the lesson draft."""
    proposal = await _get_pending(session, organization_id=organization_id, proposal_id=proposal_id)

    if proposal.operation == "replace_block":
        block = await update_block(
            session,
            organization_id=organization_id,
            actor_id=actor_id,
            lesson_id=proposal.lesson_id,
            block_id=proposal.block_id,
            payload=proposal.payload,
            expected_payload=proposal.before,
        )
    else:
        block = await add_block(
            session,
            organization_id=organization_id,
            actor_id=actor_id,
            lesson_id=proposal.lesson_id,
            block_type=proposal.block_type,
            payload=proposal.payload,
        )
    proposal.status = "applied"
    proposal.resolved_at = utcnow()
    await _record_proposal(session, proposal, "applied", actor_id=actor_id)
    await session.flush()
    draft = await session.get(LessonVersion, block.lesson_version_id)
    return {
        "proposal": proposal_to_dict(proposal),
        "block": {"id": str(block.id), "type": block.type, "position": block.position},
        "draft_revision": draft.draft_revision if draft else None,
    }


async def reject_proposal(
    session: AsyncSession,
    *,
    organization_id: uuid.UUID,
    actor_id: uuid.UUID,
    proposal_id: uuid.UUID,
) -> dict[str, Any]:
    """The author discarded the suggestion; the lesson is untouched."""
    proposal = await _get_pending(session, organization_id=organization_id, proposal_id=proposal_id)
    proposal.status = "rejected"
    proposal.resolved_at = utcnow()
    await _record_proposal(session, proposal, "rejected", actor_id=actor_id)
    await session.flush()
    return proposal_to_dict(proposal)
