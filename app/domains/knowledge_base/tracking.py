"""Audit record + domain event for every knowledge-base change (same transaction as the change)."""

import uuid
from typing import Literal

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.audit import record_action
from app.core.events import emit_event

type Payload = dict[str, str | int | bool | None | list[str] | uuid.UUID]

_PRIVATE_KEYS = frozenset({"title", "name", "summary", "filename", "document_title"})


def track(
    session: AsyncSession,
    *,
    organization_id: uuid.UUID,
    actor_id: uuid.UUID | None,
    action: str,
    target_type: Literal["kb_space", "kb_document", "kb_proposal"],
    target_id: uuid.UUID,
    payload: Payload,
    changes: Payload | None = None,
    actor_type: Literal["user", "system"] = "user",
    audit: bool = True,
    private: bool = False,
) -> None:
    """`private` marks a change inside a personal space: titles never leave it through audit or events."""
    if private:
        changes = None
        payload = {k: v for k, v in payload.items() if k not in _PRIVATE_KEYS}
    if audit:
        record_action(
            session,
            organization_id=organization_id,
            actor_id=actor_id,
            action=action,
            target_type=target_type,
            target_id=target_id,
            changes=dict(changes or {}),
            actor_type=actor_type,
            metadata=dict(payload),
        )
    emit_event(
        session,
        action,
        aggregate_type=target_type,
        aggregate_id=target_id,
        actor_id=actor_id,
        organization_id=organization_id,
        payload=dict(payload),
    )
