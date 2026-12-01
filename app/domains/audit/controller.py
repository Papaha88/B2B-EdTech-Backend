"""Audit log with keyset (cursor) pagination."""

import base64
import binascii
import uuid
from datetime import datetime
from typing import Annotated, Any

from litestar import Controller, get
from litestar.params import Parameter
from sqlalchemy import Text, select, tuple_
from sqlalchemy.dialects.postgresql import array
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import ForbiddenError, ValidationError
from app.core.permissions import CurrentUser, get_department, require_permission
from app.core.schemas import Schema
from app.db.models import AuditRecord, Department


class AuditItem(Schema, kw_only=True):
    id: uuid.UUID
    actor_user_id: uuid.UUID | None
    actor_type: str
    action: str
    target_type: str
    target_id: str | None
    occurred_at: datetime
    request_id: str | None
    changes: dict[str, Any]
    metadata: dict[str, Any]


class AuditPage(Schema, kw_only=True):
    items: list[AuditItem]
    next_cursor: str | None


def encode_cursor(occurred_at: datetime, record_id: uuid.UUID) -> str:
    return base64.urlsafe_b64encode(f"{occurred_at.isoformat()}|{record_id}".encode()).decode().rstrip("=")


def decode_cursor(cursor: str) -> tuple[datetime, uuid.UUID]:
    try:
        raw = base64.urlsafe_b64decode(cursor + "=" * (-len(cursor) % 4)).decode()
        ts, rid = raw.split("|", 1)
        parsed = datetime.fromisoformat(ts)
        if parsed.tzinfo is None:
            raise ValueError("naive timestamp")
        return parsed, uuid.UUID(rid)
    except ValueError, binascii.Error, UnicodeDecodeError:
        raise ValidationError.single("cursor", "INVALID_CURSOR", "Cursor is invalid") from None


class AuditController(Controller):
    path = "/audit-log"
    tags = ["Audit"]

    @get("/")
    async def list_audit(
        self,
        db_session: AsyncSession,
        current_user: CurrentUser,
        limit: Annotated[int, Parameter(ge=1, le=100)] = 50,
        cursor: Annotated[str | None, Parameter(max_length=200)] = None,
        start_at: datetime | None = None,
        end_at: datetime | None = None,
        action: Annotated[str | None, Parameter(max_length=64)] = None,
        target_type: Annotated[str | None, Parameter(max_length=64)] = None,
        target_id: Annotated[str | None, Parameter(max_length=64)] = None,
        actor_id: uuid.UUID | None = None,
        department_id: uuid.UUID | None = None,
    ) -> AuditPage:
        org_id = current_user.organization_id
        stmt = select(AuditRecord).where(AuditRecord.organization_id == org_id)
        if not current_user.is_admin:
            if department_id is None:
                raise ForbiddenError("department_id is required for scoped access")
            await require_permission(
                db_session, current_user, "audit:read:department", department_id=department_id
            )
        if department_id is not None:
            dept = await get_department(db_session, org_id, department_id)
            subtree_ids = [
                str(i)
                for i in await db_session.scalars(
                    select(Department.id).where(
                        Department.organization_id == org_id, Department.path.startswith(dept.path)
                    )
                )
            ]
            stmt = stmt.where(AuditRecord.department_scope_ids.has_any(array(subtree_ids, type_=Text)))
        if start_at:
            stmt = stmt.where(AuditRecord.occurred_at >= start_at)
        if end_at:
            stmt = stmt.where(AuditRecord.occurred_at < end_at)
        if action:
            stmt = stmt.where(AuditRecord.action == action)
        if target_type:
            stmt = stmt.where(AuditRecord.target_type == target_type)
        if target_id:
            stmt = stmt.where(AuditRecord.target_id == target_id)
        if actor_id:
            stmt = stmt.where(AuditRecord.actor_user_id == actor_id)
        if cursor:
            ts, rid = decode_cursor(cursor)
            stmt = stmt.where(tuple_(AuditRecord.occurred_at, AuditRecord.id) < tuple_(ts, rid))
        rows = list(
            await db_session.scalars(
                stmt.order_by(AuditRecord.occurred_at.desc(), AuditRecord.id.desc()).limit(limit + 1)
            )
        )
        has_more = len(rows) > limit
        rows = rows[:limit]
        return AuditPage(
            items=[
                AuditItem(
                    id=r.id,
                    actor_user_id=r.actor_user_id,
                    actor_type=r.actor_type,
                    action=r.action,
                    target_type=r.target_type,
                    target_id=r.target_id,
                    occurred_at=r.occurred_at,
                    request_id=r.request_id,
                    changes=r.changes or {},
                    metadata=r.meta or {},
                )
                for r in rows
            ],
            next_cursor=encode_cursor(rows[-1].occurred_at, rows[-1].id) if has_more and rows else None,
        )
