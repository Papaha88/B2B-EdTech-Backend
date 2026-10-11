"""Persist allowlisted audit records in the caller's transaction."""
from __future__ import annotations
import uuid
from contextvars import ContextVar
from typing import Any
from sqlalchemy.ext.asyncio import AsyncSession
from app.audit.models import AuditRecord

_current_request_id: ContextVar[str | None] = ContextVar("audit_request_id", default=None)

def set_request_id(value: str | None):
    return _current_request_id.set(value)

def reset_request_id(token) -> None:
    _current_request_id.reset(token)

async def record_action(session: AsyncSession, *, organization_id: uuid.UUID, actor_id: uuid.UUID | None, action: str, target_type: str, target_id: uuid.UUID, changes: dict[str, Any] | None = None, workspace_id: uuid.UUID | None = None, department_id: uuid.UUID | None = None, request_id: str | None = None, actor_type: str = "user", metadata: dict[str, Any] | None = None) -> AuditRecord:
    request_id = request_id or _current_request_id.get()
    changes = changes or {}
    if department_id is None and target_type == "department":
        department_id = target_id
    if department_id is None and changes.get("department_id"):
        try:
            department_id = uuid.UUID(str(changes["department_id"].get("after") if isinstance(changes["department_id"], dict) else changes["department_id"]))
        except (ValueError, AttributeError):
            department_id = None
    safe_changes = {key: value for key, value in changes.items() if key in {"status", "role_code", "department_id", "name", "parent_id", "version", "enabled", "title"}}
    related_department_ids = {str(department_id)} if department_id else set()
    if target_type == "department":
        related_department_ids.add(str(target_id))
    raw_department_change = changes.get("department_id")
    if isinstance(raw_department_change, dict):
        for value in raw_department_change.values():
            if value:
                try:
                    related_department_ids.add(str(uuid.UUID(str(value))))
                except ValueError:
                    pass
    elif raw_department_change:
        try:
            related_department_ids.add(str(uuid.UUID(str(raw_department_change))))
        except ValueError:
            pass
    raw_parent_change = changes.get("parent_id")
    if isinstance(raw_parent_change, dict):
        for value in raw_parent_change.values():
            if value:
                try:
                    related_department_ids.add(str(uuid.UUID(str(value))))
                except ValueError:
                    pass
    elif raw_parent_change:
        try:
            related_department_ids.add(str(uuid.UUID(str(raw_parent_change))))
        except ValueError:
            pass
    record = AuditRecord(organization_id=organization_id, workspace_id=workspace_id, actor_user_id=actor_id, actor_type=actor_type, action=action, target_type=target_type, target_id=target_id, department_id=department_id, department_scope_ids=sorted(related_department_ids), request_id=request_id, changes=safe_changes, metadata_json=metadata or {})
    session.add(record)
    await session.flush()
    from app.events.outbox import emit_event
    await emit_event(session, event_type="audit.action_recorded", aggregate_type="audit_record", aggregate_id=record.id, actor_id=actor_id, organization_id=organization_id, workspace_id=workspace_id, department_id=department_id, payload={"action": action, "target_type": target_type, "target_id": str(target_id)})
    return record
