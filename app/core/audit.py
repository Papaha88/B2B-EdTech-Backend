"""Immutable audit log written inside the request transaction."""

import uuid
from typing import Any, Literal

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.events import _json_safe, emit_event
from app.core.request_context import peek_request_id
from app.db.base import utcnow
from app.db.models import AuditRecord

CHANGE_KEYS_ALLOWLIST = frozenset(
    {"status", "role_code", "department_id", "name", "parent_id", "version", "enabled", "title"}
)


def _filter_changes(changes: dict[str, Any] | None) -> dict[str, Any]:
    if not changes:
        return {}
    return {k: _json_safe(v) for k, v in changes.items() if k in CHANGE_KEYS_ALLOWLIST}


def _collect_scope(
    department_id: uuid.UUID | None,
    target_type: str,
    target_id: Any,
    changes: dict[str, Any],
    extra_department_ids: list[uuid.UUID | None] | None,
) -> list[str]:
    ids: set[str] = set()
    if department_id:
        ids.add(str(department_id))
    if target_type == "department" and target_id:
        ids.add(str(target_id))
    for key in ("department_id", "parent_id"):
        value = changes.get(key)
        if isinstance(value, dict):
            for side in ("before", "after", "old", "new"):
                if value.get(side):
                    ids.add(str(value[side]))
        elif value:
            ids.add(str(value))
    for extra in extra_department_ids or []:
        if extra:
            ids.add(str(extra))
    return sorted(ids)


def record_action(
    session: AsyncSession,
    *,
    organization_id: uuid.UUID,
    actor_id: uuid.UUID | None,
    action: str,
    target_type: str,
    target_id: Any,
    changes: dict[str, Any] | None = None,
    workspace_id: uuid.UUID | None = None,
    department_id: uuid.UUID | None = None,
    actor_type: Literal["user", "system"] = "user",
    metadata: dict[str, Any] | None = None,
    extra_department_ids: list[uuid.UUID | None] | None = None,
) -> AuditRecord:
    filtered = _filter_changes(changes)
    record = AuditRecord(
        id=uuid.uuid4(),
        organization_id=organization_id,
        workspace_id=workspace_id,
        department_id=department_id,
        department_scope_ids=_collect_scope(
            department_id, target_type, target_id, filtered, extra_department_ids
        ),
        actor_user_id=actor_id,
        actor_type=actor_type,
        action=action,
        target_type=target_type,
        target_id=str(target_id) if target_id is not None else None,
        changes=filtered,
        meta=_json_safe(metadata or {}),
        request_id=peek_request_id(),
        occurred_at=utcnow(),
    )
    session.add(record)
    emit_event(
        session,
        "audit.action_recorded",
        aggregate_type="audit_record",
        aggregate_id=record.id,
        actor_id=actor_id,
        organization_id=organization_id,
        workspace_id=workspace_id,
        department_id=department_id,
        payload={"action": action, "target_type": target_type, "target_id": record.target_id},
    )
    return record
