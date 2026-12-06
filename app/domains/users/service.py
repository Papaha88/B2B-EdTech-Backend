"""Employees: invitation/onboarding, profile updates, deletion, delegated roles, seat limits."""

import uuid
from datetime import timedelta
from typing import Any, Literal

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.core.audit import record_action
from app.core.errors import ConflictError, NotFoundError, ValidationError, field_error
from app.core.events import emit_event
from app.core.permissions import (
    GRANTABLE_PERMISSIONS,
    CurrentUser,
    get_active_department,
    get_workspace_access,
)
from app.core.security import new_opaque_token
from app.db.base import UserStatus, utcnow
from app.db.models import (
    Department,
    OnboardingToken,
    Organization,
    Plan,
    Subscription,
    User,
    UserRoleAssignment,
)
from app.domains.departments.service import resolve_department_path
from app.domains.notifications.email import enqueue_email


async def get_org_user(session: AsyncSession, organization_id: uuid.UUID, user_id: uuid.UUID) -> User:
    user = await session.scalar(
        select(User).where(User.id == user_id, User.organization_id == organization_id)
    )
    if user is None:
        raise NotFoundError("Employee not found")
    return user


async def ensure_seat_available(session: AsyncSession, organization_id: uuid.UUID, adding: int = 1) -> None:
    """Plan limit (§12.7): non-blocked users must fit into `plans.max_employees`."""
    max_employees = await session.scalar(
        select(Plan.max_employees)
        .join(Subscription, Subscription.plan_code == Plan.code)
        .where(Subscription.organization_id == organization_id)
    )
    if max_employees is None:
        return
    used = await session.scalar(
        select(func.count())
        .select_from(User)
        .where(User.organization_id == organization_id, User.status != UserStatus.blocked)
    )
    if (used or 0) + adding > max_employees:
        raise ConflictError(
            f"Plan limit of {max_employees} employees is reached",
            code="PLAN_LIMIT_REACHED",
            errors=[field_error(None, "PLAN_LIMIT_REACHED")],
        )


async def issue_onboarding_token(session: AsyncSession, user: User) -> str:
    raw, digest = new_opaque_token()
    session.add(
        OnboardingToken(
            id=uuid.uuid4(),
            user_id=user.id,
            token_hash=digest,
            expires_at=utcnow() + timedelta(hours=get_settings().onboarding_token_ttl_hours),
        )
    )
    return raw


async def invite_employee(
    session: AsyncSession,
    *,
    organization_id: uuid.UUID,
    actor_id: uuid.UUID | None,
    email: str,
    first_name: str,
    last_name: str,
    position: str | None = None,
    department_id: uuid.UUID | None = None,
    department_path: str | None = None,
    actor_type: Literal["user", "system"] = "user",
) -> User:
    email = email.strip().lower()
    exists = await session.scalar(
        select(User.id).where(User.organization_id == organization_id, User.email == email)
    )
    if exists:
        raise ConflictError(
            "Employee with this email already exists",
            errors=[field_error("email", "DUPLICATE_EXISTING_USER")],
        )
    department: Department | None = None
    if department_id is not None:
        department = await get_active_department(session, organization_id, department_id)
    elif department_path:
        department = await resolve_department_path(
            session, organization_id, department_path, actor_id=actor_id, actor_type=actor_type
        )
    await ensure_seat_available(session, organization_id)

    user = User(
        id=uuid.uuid4(),
        organization_id=organization_id,
        email=email,
        first_name=first_name.strip(),
        last_name=last_name.strip(),
        position=(position or "").strip() or None,
        department_id=department.id if department else None,
        password_hash=None,
        status=UserStatus.pending,
        role_code="employee",
    )
    session.add(user)
    await session.flush()
    if department is not None:
        from app.domains.departments.memberships import replace_primary_department

        await replace_primary_department(session, user, department.id)
    raw_token = await issue_onboarding_token(session, user)
    org_name = await session.scalar(select(Organization.name).where(Organization.id == organization_id))
    await enqueue_email(
        session,
        recipient=email,
        template="onboarding_invite",
        values={
            "employee_first_name": user.first_name,
            "organization_name": org_name,
            "ttl_hours": get_settings().onboarding_token_ttl_hours,
        },
        secret_values={"token": raw_token},
        organization_id=organization_id,
        actor_id=actor_id,
    )
    record_action(
        session,
        organization_id=organization_id,
        actor_id=actor_id,
        action="user.invited",
        target_type="user",
        target_id=user.id,
        changes={"status": "pending", "role_code": "employee", "department_id": user.department_id},
        department_id=user.department_id,
        actor_type=actor_type,
    )
    emit_event(
        session,
        "user.invited",
        aggregate_type="user",
        aggregate_id=user.id,
        actor_id=actor_id,
        organization_id=organization_id,
        department_id=user.department_id,
        payload={"employee_id": user.id, "email": email},
    )
    return user


PROFILE_FIELDS = ("first_name", "last_name", "position")


def _apply_profile(user: User, data: dict[str, Any]) -> list[str]:
    changed: list[str] = []
    for key in PROFILE_FIELDS:
        if key in data and data[key] is not None:
            value = data[key].strip() if isinstance(data[key], str) else data[key]
            if key == "position":
                value = value or None
            if getattr(user, key) != value:
                setattr(user, key, value)
                changed.append(key)
    return changed


async def update_me(session: AsyncSession, current: CurrentUser, data: dict[str, Any]) -> User:
    user = await get_org_user(session, current.organization_id, current.id)
    changed = _apply_profile(user, data)
    if changed:
        await session.flush()
        emit_event(
            session,
            "user.updated",
            aggregate_type="user",
            aggregate_id=user.id,
            actor_id=current.id,
            organization_id=current.organization_id,
            department_id=user.department_id,
            payload={"employee_id": user.id, "fields": changed},
        )
    return user


async def update_employee(
    session: AsyncSession, current: CurrentUser, employee_id: uuid.UUID, data: dict[str, Any]
) -> User:
    user = await get_org_user(session, current.organization_id, employee_id)
    changed = _apply_profile(user, data)
    changes: dict[str, Any] = {}
    status = data.get("status")
    if status is not None and user.status != status:
        if status != UserStatus.blocked and user.status == UserStatus.blocked:
            await ensure_seat_available(session, current.organization_id)
        changes["status"] = {"before": user.status, "after": status}
        user.status = UserStatus(status)
        changed.append("status")
    old_department_id = user.department_id
    if "department_id" in data:
        new_department_id = data["department_id"]
        if new_department_id != old_department_id:
            from app.domains.departments.memberships import replace_primary_department

            await replace_primary_department(session, user, new_department_id)
            changes["department_id"] = {"before": old_department_id, "after": new_department_id}
            changed.append("department_id")
    if not changed:
        return user
    await session.flush()
    record_action(
        session,
        organization_id=current.organization_id,
        actor_id=current.id,
        action="user.updated",
        target_type="user",
        target_id=user.id,
        changes=changes,
        department_id=user.department_id,
        extra_department_ids=[old_department_id],
        metadata={"fields": changed},
    )
    emit_event(
        session,
        "user.updated",
        aggregate_type="user",
        aggregate_id=user.id,
        actor_id=current.id,
        organization_id=current.organization_id,
        department_id=user.department_id,
        payload={"employee_id": user.id, "fields": changed},
    )
    if "department_id" in changes:
        emit_event(
            session,
            "user.department_changed",
            aggregate_type="user",
            aggregate_id=user.id,
            actor_id=current.id,
            organization_id=current.organization_id,
            department_id=user.department_id,
            payload={
                "employee_id": user.id,
                "old_department_id": old_department_id,
                "new_department_id": user.department_id,
            },
        )
    return user


async def delete_employee(session: AsyncSession, current: CurrentUser, employee_id: uuid.UUID) -> None:
    user = await get_org_user(session, current.organization_id, employee_id)
    if user.id == current.id:
        raise ConflictError("You cannot delete yourself")
    department_id = user.department_id
    await session.delete(user)
    await session.flush()
    record_action(
        session,
        organization_id=current.organization_id,
        actor_id=current.id,
        action="user.deleted",
        target_type="user",
        target_id=employee_id,
        changes={"status": "deleted", "department_id": department_id},
        department_id=department_id,
    )
    emit_event(
        session,
        "user.deleted",
        aggregate_type="user",
        aggregate_id=employee_id,
        actor_id=current.id,
        organization_id=current.organization_id,
        department_id=department_id,
        payload={"employee_id": employee_id},
    )


# ------------------------------------------------------------------ delegated roles


def _role_error(code: str, detail: str, field: str | None = None) -> ValidationError:
    return ValidationError(detail, errors=[field_error(field, code, detail)])


async def assign_role(
    session: AsyncSession,
    current: CurrentUser,
    employee_id: uuid.UUID,
    *,
    role_code: str,
    department_id: uuid.UUID | None,
    workspace_id: uuid.UUID | None,
    permissions: list[str],
) -> UserRoleAssignment:
    user = await get_org_user(session, current.organization_id, employee_id)
    if role_code == "admin":
        raise _role_error(
            "ROLE_NOT_ASSIGNABLE", "Admin role can only be set as the primary role", "role_code"
        )
    if role_code not in GRANTABLE_PERMISSIONS:
        raise _role_error("ROLE_NOT_ASSIGNABLE", "Unknown role", "role_code")
    if role_code == "department_manager" and department_id is None:
        raise _role_error("SCOPE_REQUIRED", "department_manager requires department_id", "department_id")
    if role_code == "observer":
        if workspace_id is None:
            raise _role_error("SCOPE_REQUIRED", "observer requires workspace_id", "workspace_id")
        if department_id is not None:
            raise _role_error(
                "INVALID_ROLE_SCOPE", "observer cannot be scoped to a department", "department_id"
            )
    if role_code == "employee" and (department_id or workspace_id):
        raise _role_error("INVALID_ROLE_SCOPE", "employee role does not accept a scope")
    unknown = sorted(set(permissions) - GRANTABLE_PERMISSIONS[role_code])
    if unknown:
        raise _role_error(
            "UNKNOWN_PERMISSION",
            f"Permissions not allowed for {role_code}: {', '.join(unknown)}",
            "permissions",
        )
    if department_id is not None:
        await get_active_department(session, current.organization_id, department_id)
    if workspace_id is not None:
        await get_workspace_access(session, current.organization_id, workspace_id, "read")

    existing = await session.scalar(
        select(UserRoleAssignment).where(
            UserRoleAssignment.user_id == user.id,
            UserRoleAssignment.role_code == role_code,
            UserRoleAssignment.department_id.is_(None)
            if department_id is None
            else UserRoleAssignment.department_id == department_id,
            UserRoleAssignment.workspace_id.is_(None)
            if workspace_id is None
            else UserRoleAssignment.workspace_id == workspace_id,
        )
    )
    if existing is not None:
        return existing
    grant = UserRoleAssignment(
        id=uuid.uuid4(),
        organization_id=current.organization_id,
        user_id=user.id,
        role_code=role_code,
        department_id=department_id,
        workspace_id=workspace_id,
        permissions=sorted(set(permissions)),
        created_by=current.id,
    )
    session.add(grant)
    await session.flush()
    record_action(
        session,
        organization_id=current.organization_id,
        actor_id=current.id,
        action="user.role_assigned",
        target_type="user",
        target_id=user.id,
        changes={"role_code": role_code, "department_id": department_id},
        department_id=department_id,
        workspace_id=workspace_id,
        metadata={"permissions": grant.permissions},
    )
    emit_event(
        session,
        "user.role_assigned",
        aggregate_type="user",
        aggregate_id=user.id,
        actor_id=current.id,
        organization_id=current.organization_id,
        workspace_id=workspace_id,
        department_id=department_id,
        payload={
            "employee_id": user.id,
            "role_code": role_code,
            "department_id": department_id,
            "workspace_id": workspace_id,
        },
    )
    return grant


async def revoke_role(
    session: AsyncSession,
    current: CurrentUser,
    employee_id: uuid.UUID,
    role_code: str,
    department_id: uuid.UUID | None,
    workspace_id: uuid.UUID | None,
) -> None:
    user = await get_org_user(session, current.organization_id, employee_id)
    grant = await session.scalar(
        select(UserRoleAssignment).where(
            UserRoleAssignment.user_id == user.id,
            UserRoleAssignment.role_code == role_code,
            UserRoleAssignment.department_id.is_(None)
            if department_id is None
            else UserRoleAssignment.department_id == department_id,
            UserRoleAssignment.workspace_id.is_(None)
            if workspace_id is None
            else UserRoleAssignment.workspace_id == workspace_id,
        )
    )
    if grant is None:
        raise NotFoundError("Role assignment not found")
    await session.delete(grant)
    await session.flush()
    record_action(
        session,
        organization_id=current.organization_id,
        actor_id=current.id,
        action="user.role_revoked",
        target_type="user",
        target_id=user.id,
        changes={"role_code": role_code, "department_id": department_id},
        department_id=department_id,
        workspace_id=workspace_id,
    )
    emit_event(
        session,
        "user.role_revoked",
        aggregate_type="user",
        aggregate_id=user.id,
        actor_id=current.id,
        organization_id=current.organization_id,
        workspace_id=workspace_id,
        department_id=department_id,
        payload={
            "employee_id": user.id,
            "role_code": role_code,
            "department_id": department_id,
            "workspace_id": workspace_id,
        },
    )
