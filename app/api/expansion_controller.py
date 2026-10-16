"""Tenant notification-template and audit APIs."""
from __future__ import annotations

import uuid
from datetime import datetime
import base64
from typing import Annotated

from litestar import Controller, delete, get, post, put
from litestar.connection import Request
from litestar.di import Provide
from litestar.params import Body, Parameter
from pydantic import BaseModel, Field
from sqlalchemy import select, cast
from sqlalchemy.dialects.postgresql import ARRAY, TEXT
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.errors import NotFoundError
from app.auth.guards import load_user, require_admin, require_notification_template_management
from app.auth.permissions import check_permission, effective_roles
from app.audit.models import AuditRecord
from app.infrastructure.db.engine import get_db_session
from app.notifications.templates import DEFAULTS, VARIABLES, list_templates, put_template, render, _validate
from app.api.dtos import AssignRoleRequest
from app.departments.models import Department
from app.auth.permissions import check_department_scope
from app.organizations.models import Workspace, WorkspaceMember
from app.users.models import User, UserRoleAssignment


class TemplateRequest(BaseModel):
    subject_template: str = Field(min_length=1, max_length=255)
    body_text_template: str = Field(min_length=1, max_length=20000)
    body_html_template: str | None = Field(default=None, max_length=20000)
    enabled: bool = True
    expected_version: int | None = Field(default=None, ge=0)


class PreviewRequest(BaseModel):
    subject_template: str = Field(min_length=1, max_length=255)
    body_text_template: str = Field(min_length=1, max_length=20000)
    body_html_template: str | None = Field(default=None, max_length=20000)


class NotificationTemplatesController(Controller):
    path = "/notification-templates"
    dependencies = {"session": Provide(get_db_session), "user": Provide(load_user), "_admin": Provide(require_notification_template_management)}
    tags = ["notification-templates"]

    @get()
    async def list(self, session: AsyncSession, user: User, _admin: None = None) -> list[dict]:
        return await list_templates(session, user.organization_id)

    @get("/{template_key:str}")
    async def detail(self, session: AsyncSession, user: User, template_key: str, _admin: None = None) -> dict:
        rows = await list_templates(session, user.organization_id)
        for row in rows:
            if row["template_key"] == template_key:
                return row
        raise NotFoundError("Template not found")

    @put("/{template_key:str}")
    async def update(self, session: AsyncSession, user: User, template_key: str, data: Annotated[TemplateRequest, Body()], _admin: None = None) -> dict:
        row = await put_template(session, organization_id=user.organization_id, actor_id=user.id, key=template_key, subject=data.subject_template, text=data.body_text_template, html=data.body_html_template, enabled=data.enabled, expected_version=data.expected_version)
        return {"template_key": row.template_key, "subject_template": row.subject_template, "body_text_template": row.body_text_template, "body_html_template": row.body_html_template, "enabled": row.enabled, "version": row.version, "updated_by": row.updated_by, "updated_at": row.updated_at}

    @post("/{template_key:str}/preview")
    async def preview(self, user: User, template_key: str, data: Annotated[PreviewRequest, Body()], _admin: None = None) -> dict:
        if template_key not in DEFAULTS:
            raise NotFoundError("Template not found")
        _validate(template_key, data.subject_template, data.body_text_template, data.body_html_template, {})
        samples = {key: f"example_{key}" for key in VARIABLES[template_key]}
        return {"subject": render(data.subject_template, samples), "body_text": render(data.body_text_template, samples), "body_html": render(data.body_html_template, samples) if data.body_html_template else None}


class UserRolesController(Controller):
    path = "/employees/{employee_id:uuid}/roles"
    dependencies = {"session": Provide(get_db_session), "user": Provide(load_user), "_admin": Provide(require_admin)}
    tags = ["authorization"]

    @get()
    async def list(self, session: AsyncSession, user: User, employee_id: uuid.UUID, _admin: None = None) -> list[dict]:
        target = await session.get(User, employee_id)
        if target is None or target.organization_id != user.organization_id:
            raise NotFoundError("Employee not found")
        rows = await session.execute(select(UserRoleAssignment).where(UserRoleAssignment.organization_id == user.organization_id, UserRoleAssignment.user_id == employee_id))
        return [{"role_code": row.role_code, "department_id": row.department_id, "workspace_id": row.workspace_id, "permissions": row.permissions} for row in rows.scalars()]

    @post()
    async def assign(self, session: AsyncSession, user: User, employee_id: uuid.UUID, data: Annotated[AssignRoleRequest, Body()], request: Request, _admin: None = None) -> dict:
        target = (await session.execute(select(User).where(User.id == employee_id, User.organization_id == user.organization_id).with_for_update())).scalar_one_or_none()
        if target is None:
            raise NotFoundError("Employee not found")
        if data.role_code == "admin":
            from app.api.errors import ValidationError
            raise ValidationError("Admin access is managed by the organization role", errors=[{"field": "role_code", "code": "ROLE_NOT_ASSIGNABLE"}])
        if data.role_code == "department_manager" and data.department_id is None:
            from app.api.errors import ValidationError
            raise ValidationError("Department managers require a department scope", errors=[{"field": "department_id", "code": "SCOPE_REQUIRED"}])
        if data.role_code == "observer" and (data.workspace_id is None or data.department_id is not None):
            from app.api.errors import ValidationError
            raise ValidationError("Observers require a workspace scope and cannot use department scope", errors=[{"field": "workspace_id", "code": "INVALID_ROLE_SCOPE"}])
        if data.role_code == "employee" and (data.department_id is not None or data.workspace_id is not None):
            from app.api.errors import ValidationError
            raise ValidationError("Employee role does not accept delegated scopes", errors=[{"field": "department_id", "code": "INVALID_ROLE_SCOPE"}])
        role_permissions = {
            "employee": set(),
            "methodist": {"lessons:manage", "courses:manage", "lessons:publish", "notification_templates:manage"},
            "department_manager": {"assignments:create:department", "employees:read:department", "assignments:read:department", "analytics:read:department", "audit:read:department"},
            "observer": {"courses:read", "assignments:read", "analytics:read"},
        }
        permitted = role_permissions[data.role_code]
        if not set(data.permissions).issubset(permitted):
            from app.api.errors import ValidationError
            raise ValidationError("Unknown permission", errors=[{"field": "permissions", "code": "UNKNOWN_PERMISSION"}])
        if data.department_id is not None:
            dept = await session.get(Department, data.department_id)
            if dept is None or dept.organization_id != user.organization_id or dept.status != "active":
                raise NotFoundError("Department not found")
        if data.workspace_id is not None:
            membership = await session.execute(select(WorkspaceMember).where(WorkspaceMember.workspace_id == data.workspace_id, WorkspaceMember.organization_id == user.organization_id, WorkspaceMember.can_read.is_(True)))
            if membership.scalar_one_or_none() is None:
                from app.organizations.models import Workspace
                workspace = await session.get(Workspace, data.workspace_id)
                if workspace is None or workspace.owner_organization_id != user.organization_id:
                    raise NotFoundError("Workspace not found")
        role = (await session.execute(select(UserRoleAssignment).where(UserRoleAssignment.organization_id == user.organization_id, UserRoleAssignment.user_id == employee_id, UserRoleAssignment.role_code == data.role_code, UserRoleAssignment.department_id == data.department_id, UserRoleAssignment.workspace_id == data.workspace_id))).scalar_one_or_none()
        if role is None:
            role = UserRoleAssignment(organization_id=user.organization_id, user_id=employee_id, role_code=data.role_code, department_id=data.department_id, workspace_id=data.workspace_id, permissions=data.permissions)
            session.add(role)
            await session.flush()
            from app.events.outbox import emit_event
            from app.audit.service import record_action
            await record_action(session, organization_id=user.organization_id, actor_id=user.id, action="user.role_assigned", target_type="user", target_id=employee_id, changes={"role_code": data.role_code, "department_id": str(data.department_id) if data.department_id else None}, request_id=request.headers.get("x-request-id"))
            await emit_event(session, event_type="user.role_assigned", aggregate_type="user", aggregate_id=employee_id, actor_id=user.id, organization_id=user.organization_id, department_id=data.department_id, workspace_id=data.workspace_id, payload={"role_code": data.role_code})
        return {"role_code": role.role_code, "department_id": role.department_id, "workspace_id": role.workspace_id, "permissions": role.permissions}

    @delete("/{role_code:str}")
    async def revoke(self, session: AsyncSession, user: User, employee_id: uuid.UUID, role_code: str, request: Request, department_id: uuid.UUID | None = None, workspace_id: uuid.UUID | None = None, _admin: None = None) -> None:
        target = (await session.execute(select(User).where(User.id == employee_id, User.organization_id == user.organization_id).with_for_update())).scalar_one_or_none()
        if target is None:
            raise NotFoundError("Employee not found")
        query = select(UserRoleAssignment).where(UserRoleAssignment.organization_id == user.organization_id, UserRoleAssignment.user_id == employee_id, UserRoleAssignment.role_code == role_code)
        query = query.where(UserRoleAssignment.department_id == department_id if department_id else UserRoleAssignment.department_id.is_(None), UserRoleAssignment.workspace_id == workspace_id if workspace_id else UserRoleAssignment.workspace_id.is_(None))
        role = (await session.execute(query)).scalar_one_or_none()
        if role is None:
            raise NotFoundError("Role assignment not found")
        await session.delete(role)
        from app.events.outbox import emit_event
        from app.audit.service import record_action
        await record_action(session, organization_id=user.organization_id, actor_id=user.id, action="user.role_revoked", target_type="user", target_id=employee_id, changes={"role_code": role_code}, request_id=request.headers.get("x-request-id"))
        await emit_event(session, event_type="user.role_revoked", aggregate_type="user", aggregate_id=employee_id, actor_id=user.id, organization_id=user.organization_id, payload={"role_code": role_code})


class AuditController(Controller):
    path = "/audit-log"
    dependencies = {"session": Provide(get_db_session), "user": Provide(load_user)}
    tags = ["audit"]

    @get()
    async def list(self, session: AsyncSession, user: User, limit: Annotated[int, Parameter(ge=1, le=100)] = 50, cursor: str | None = None, start_at: datetime | None = None, end_at: datetime | None = None, action: str | None = None, target_type: str | None = None, target_id: uuid.UUID | None = None, actor_id: uuid.UUID | None = None, department_id: uuid.UUID | None = None) -> dict:
        roles = await effective_roles(session, user)
        if "admin" not in roles:
            if "department_manager" not in roles or department_id is None:
                from app.api.errors import AuthorizationError
                raise AuthorizationError("Audit access is not granted")
            scope = await check_department_scope(session, user, "audit:read:department", department_id)
            scoped_ids = list((await session.execute(select(Department.id).where(Department.organization_id == user.organization_id, Department.path.like(scope.path + "%")))).scalars())
            scope_match = AuditRecord.department_scope_ids.op("?|")(cast([str(item) for item in scoped_ids], ARRAY(TEXT)))
            query = select(AuditRecord).where(AuditRecord.organization_id == user.organization_id, scope_match)
        else:
            query = select(AuditRecord).where(AuditRecord.organization_id == user.organization_id)
        if start_at is not None:
            query = query.where(AuditRecord.occurred_at >= start_at)
        if end_at is not None:
            query = query.where(AuditRecord.occurred_at <= end_at)
        if cursor:
            try:
                occurred, record_id = base64.urlsafe_b64decode(cursor.encode()).decode().split("|", 1)
                cursor_at = datetime.fromisoformat(occurred)
                cursor_id = uuid.UUID(record_id)
            except (ValueError, UnicodeError):
                from app.api.errors import ValidationError
                raise ValidationError("Invalid audit cursor", errors=[{"field": "cursor", "code": "INVALID_CURSOR"}])
            query = query.where((AuditRecord.occurred_at < cursor_at) | ((AuditRecord.occurred_at == cursor_at) & (AuditRecord.id < cursor_id)))
        if action:
            query = query.where(AuditRecord.action == action)
        if target_type:
            query = query.where(AuditRecord.target_type == target_type)
        if actor_id:
            query = query.where(AuditRecord.actor_user_id == actor_id)
        if target_id:
            query = query.where(AuditRecord.target_id == target_id)
        result = await session.execute(query.order_by(AuditRecord.occurred_at.desc(), AuditRecord.id.desc()).limit(limit + 1))
        rows = list(result.scalars())
        more = len(rows) > limit
        rows = rows[:limit]
        return {"items": [{"id": str(r.id), "actor_user_id": str(r.actor_user_id) if r.actor_user_id else None, "actor_type": r.actor_type, "action": r.action, "target_type": r.target_type, "target_id": str(r.target_id), "occurred_at": r.occurred_at, "request_id": r.request_id, "changes": r.changes, "metadata": r.metadata_json} for r in rows], "next_cursor": base64.urlsafe_b64encode(f"{rows[-1].occurred_at.isoformat()}|{rows[-1].id}".encode()).decode() if more and rows else None}
