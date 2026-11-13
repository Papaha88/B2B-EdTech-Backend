"""Domain event creation via transactional outbox."""

from __future__ import annotations

import uuid
from datetime import datetime, timezone
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from app.events.models import OutboxEvent

# Allowed event types (contract)
EVENT_TYPES = {
    "organization.created",
    "user.invited",
    "user.activated",
    "user.updated",
    "user.deleted",
    "user.department_changed",
    "csv_import.started",
    "csv_import.completed",
    "department.created",
    "department.updated",
    "department.moved",
    "department.archived",
    "department.deleted",
    "course.created",
    "course.updated",
    "course.deleted",
    "course.assigned",
    "lesson.created",
    "lesson.updated",
    "lesson.deleted",
    "lesson.published",
    "lesson.image_uploaded",
    "lesson.block_order_changed",
    "notification_template.updated",
    "audit.action_recorded",
    "user.role_assigned",
    "user.role_revoked",

    "assignment.created",
    "assignment.revoked",
    "attempt.started",
    "attempt.answer_submitted",
    "attempt.completed",
    "achievement.earned",
    "notification.requested",
    "subscription.viewed",
    "workspace.created",
    "workspace.member_added",
    "workspace.member_updated",
    "workspace.deleted",
    "workspace.invited",
    "lesson.review_submitted",
    "ai.session.started",
    "ai.session.completed",
    "ai.proposal.created",
    "ai.proposal.applied",
    "ai.proposal.rejected",
    "ai.practice.completed",
    "ai.index.rebuild_requested",
    "ai.escalation.created",
    "calendar.event_created",
    "calendar.event_updated",
    "calendar.event_cancelled",
    "calendar.rsvp_responded",
}


async def emit_event(
    session: AsyncSession,
    *,
    event_type: str,
    aggregate_type: str,
    aggregate_id: uuid.UUID,
    actor_id: uuid.UUID | None = None,
    organization_id: uuid.UUID | None = None,
    workspace_id: uuid.UUID | None = None,
    department_id: uuid.UUID | None = None,
    payload: dict[str, Any] | None = None,
    event_version: int = 1,
) -> OutboxEvent:
    """Persist an outbox event in the same transaction as the state change."""
    if event_type not in EVENT_TYPES:
        raise ValueError(f"Unknown event type: {event_type}")
    event = OutboxEvent(
        event_id=uuid.uuid4(),
        event_type=event_type,
        event_version=event_version,
        occurred_at=datetime.now(timezone.utc),
        actor_id=actor_id,
        organization_id=organization_id,
        workspace_id=workspace_id,
        department_id=department_id,
        aggregate_type=aggregate_type,
        aggregate_id=aggregate_id,
        payload=payload or {},
    )
    session.add(event)
    if event_type.startswith(("lesson.", "assignment.")):
        # Same transaction as the change: the knowledge-base index must follow it.
        from app.ai.rag.indexer import maybe_enqueue_for_event

        await maybe_enqueue_for_event(
            session,
            event_type=event_type,
            aggregate_type=aggregate_type,
            aggregate_id=aggregate_id,
            organization_id=organization_id,
            payload=payload or {},
        )
    return event
