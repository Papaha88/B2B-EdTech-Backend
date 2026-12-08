"""Transactional outbox: domain events are written in the same transaction as the state change."""

import uuid
from collections.abc import Callable
from datetime import datetime
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from app.db.base import utcnow
from app.db.models import OutboxEvent

EVENT_TYPES: frozenset[str] = frozenset(
    {
        # organizations / workspaces
        "organization.created",
        "workspace.created",
        "workspace.member_added",
        "workspace.member_updated",
        "workspace.deleted",
        "workspace.invited",
        "workspace.invitation_accepted",
        # users
        "user.invited",
        "user.activated",
        "user.email_verified",
        "user.updated",
        "user.deleted",
        "user.department_changed",
        "user.role_assigned",
        "user.role_revoked",
        # csv
        "csv_import.started",
        "csv_import.completed",
        # departments
        "department.created",
        "department.updated",
        "department.moved",
        "department.archived",
        "department.deleted",
        # courses
        "course.created",
        "course.updated",
        "course.deleted",
        "course.assigned",
        # lessons
        "lesson.created",
        "lesson.updated",
        "lesson.deleted",
        "lesson.published",
        "lesson.image_uploaded",
        "lesson.video_uploaded",
        "lesson.block_order_changed",
        "lesson.review_submitted",
        "lesson.document_added",
        "lesson.document_deleted",
        # learning
        "assignment.created",
        "assignment.revoked",
        "assignment.expired",
        "attempt.started",
        "attempt.answer_submitted",
        "attempt.completed",
        "achievement.earned",
        # misc
        "notification.requested",
        "notification_template.updated",
        "audit.action_recorded",
        "subscription.viewed",
        # admin AI agent
        "ai.request_submitted",
        "ai.run_completed",
        "ai.run_failed",
        "ai.confirmation_required",
        "ai.rollback_performed",
        "ai.chat_message",
        "ai.escalation_created",
        "ai.feedback_submitted",
        "ai.request_finished",
        "ai.pii_masking_blocked",
        "ai_provider.updated",
        # knowledge base
        "kb.space.created",
        "kb.space.updated",
        "kb.space.archived",
        "kb.space.access_changed",
        "kb.document.created",
        "kb.document.updated",
        "kb.document.moved",
        "kb.document.archived",
        "kb.document.converted",
        "kb.document.content_checkpointed",
        "kb.document.restored",
        "kb.document.access_changed",
        "kb.link.added",
        "kb.link.removed",
        "kb.file.uploaded",
        "kb.proposal.created",
        "kb.proposal.applied",
        "kb.proposal.rejected",
        "kb.document.transferred",
        "kb.personal_space.exported",
        "kb.agent_memory.updated",
        # corporate calendar
        "calendar.event_created",
        "calendar.event_updated",
        "calendar.event_cancelled",
        "calendar.rsvp_changed",
        "calendar.google_connected",
        "calendar.google_disconnected",
        "calendar.google_reconnect_required",
        "calendar.google_imported",
    }
)


def _json_safe(value: Any) -> Any:
    if isinstance(value, uuid.UUID):
        return str(value)
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, dict):
        return {str(k): _json_safe(v) for k, v in value.items()}
    if isinstance(value, (list, tuple, set, frozenset)):
        return [_json_safe(v) for v in value]
    if hasattr(value, "value") and isinstance(value.value, str):  # StrEnum
        return value.value
    return value


EventHook = Callable[[AsyncSession, OutboxEvent], None]
_hooks: list[EventHook] = []


def register_hook(hook: EventHook) -> None:
    """Run `hook` inside the emitting transaction for every event (used to enqueue derived work)."""
    if hook not in _hooks:
        _hooks.append(hook)


def emit_event(
    session: AsyncSession,
    event_type: str,
    *,
    aggregate_type: str,
    aggregate_id: uuid.UUID,
    actor_id: uuid.UUID | None = None,
    organization_id: uuid.UUID | None = None,
    workspace_id: uuid.UUID | None = None,
    department_id: uuid.UUID | None = None,
    payload: dict[str, Any] | None = None,
    event_version: int = 1,
) -> OutboxEvent:
    if event_type not in EVENT_TYPES:
        raise ValueError(f"Unknown event type: {event_type}")
    event = OutboxEvent(
        id=uuid.uuid4(),
        event_id=uuid.uuid4(),
        event_type=event_type,
        event_version=event_version,
        occurred_at=utcnow(),
        actor_id=actor_id,
        organization_id=organization_id,
        workspace_id=workspace_id,
        department_id=department_id,
        aggregate_type=aggregate_type,
        aggregate_id=aggregate_id,
        payload=_json_safe(payload or {}),
    )
    session.add(event)
    for hook in _hooks:
        hook(session, event)
    return event


def envelope(event: OutboxEvent) -> dict[str, Any]:
    """Kafka message value (JSON-serialisable)."""

    def s(v: uuid.UUID | None) -> str | None:
        return str(v) if v else None

    return {
        "event_id": str(event.event_id),
        "event_type": event.event_type,
        "event_version": event.event_version,
        "occurred_at": event.occurred_at.isoformat(),
        "actor_id": s(event.actor_id),
        "organization_id": s(event.organization_id),
        "workspace_id": s(event.workspace_id),
        "department_id": s(event.department_id),
        "aggregate_type": event.aggregate_type,
        "aggregate_id": str(event.aggregate_id),
        "payload": event.payload or {},
    }
