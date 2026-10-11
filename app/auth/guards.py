"""Route guards: authentication, role and tenant checks.

Litestar runs guards BEFORE dependencies, so role checks that need the DB-loaded
user are implemented as dependencies (see require_roles). The role checker
declares ``user`` so Litestar resolves the user dependency before the check.
"""

from __future__ import annotations

import uuid

from litestar import Request
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.errors import AuthenticationError, AuthorizationError
from app.assignments.models import Assignment, Attempt
from app.auth.jwt_auth import AuthContext
from app.lessons.models import Lesson
from app.users.models import User, UserRoleAssignment


async def get_current_user(session: AsyncSession, auth: AuthContext) -> User:
    """Re-load user from DB: JWT identity alone is not trusted for status/tenant."""
    user = await session.get(User, auth.user_id)
    if user is None or user.organization_id != auth.organization_id:
        raise AuthenticationError("User not found")
    if user.status != "active":
        raise AuthenticationError("User is not active")
    return user


def require_roles(*roles: str):
    """Dependency factory: requires the authenticated user to have one of the roles.

    Used as a dependency (not a guard) so it runs after the user is loaded.
    The ``user`` parameter is resolved from the ``user`` dependency, which
    therefore executes before this checker.
    """

    async def checker(user: User, session: AsyncSession) -> None:
        if user.role_code not in roles:
            raise AuthorizationError("Insufficient permissions")

    return checker


require_admin = require_roles("admin")
require_template_manager = require_roles("admin")


def require_permissions(*permissions: str):
    async def checker(user: User, session: AsyncSession) -> None:
        if user.role_code == "admin":
            return
        from app.auth.permissions import ROLE_PERMISSIONS
        if (department_id is None and workspace_id is None
                and set(ROLE_PERMISSIONS.get(user.role_code, set())).intersection(permissions)):
            return
        result = await session.execute(select(UserRoleAssignment.permissions, UserRoleAssignment.role_code, UserRoleAssignment.department_id, UserRoleAssignment.workspace_id).where(UserRoleAssignment.organization_id == user.organization_id, UserRoleAssignment.user_id == user.id))
        grants = list(result)
        if not any((set(grant_permissions) | ROLE_PERMISSIONS.get(role_code, set())).intersection(permissions) and department_id is None and workspace_id is None for grant_permissions, role_code, department_id, workspace_id in grants):
            raise AuthorizationError("Insufficient permissions")
    return checker


require_notification_template_management = require_permissions("notification_templates:manage")
require_content_manager = require_permissions("lessons:manage", "courses:manage", "lessons:publish")
require_employee_or_admin = require_roles("employee", "admin")


async def load_user(request: Request, session: AsyncSession) -> User:
    """Dependency: load the fresh DB user for the authenticated principal."""
    auth: AuthContext | None = request.scope.get("user")
    if auth is None:
        raise AuthenticationError("Not authenticated")
    return await get_current_user(session, auth)


async def get_lesson_scoped(
    session: AsyncSession, organization_id: uuid.UUID, lesson_id: uuid.UUID
) -> Lesson:
    """Tenant-scoped lesson fetch; raises uniform 404 for other tenants."""
    lesson = await session.get(Lesson, lesson_id)
    if lesson is None or lesson.organization_id != organization_id:
        from app.api.errors import NotFoundError

        raise NotFoundError("Lesson not found")
    return lesson


async def get_assignment_scoped(
    session: AsyncSession,
    organization_id: uuid.UUID,
    assignment_id: uuid.UUID,
    *,
    employee_id: uuid.UUID | None = None,
) -> Assignment:
    from app.api.errors import NotFoundError

    assignment = await session.get(Assignment, assignment_id)
    if assignment is None or assignment.organization_id != organization_id:
        raise NotFoundError("Assignment not found")
    if employee_id is not None and assignment.employee_id != employee_id:
        raise NotFoundError("Assignment not found")
    return assignment


async def get_attempt_scoped(
    session: AsyncSession,
    organization_id: uuid.UUID,
    attempt_id: uuid.UUID,
    *,
    employee_id: uuid.UUID | None = None,
) -> Attempt:
    from app.api.errors import NotFoundError

    attempt = await session.get(Attempt, attempt_id)
    if attempt is None:
        raise NotFoundError("Attempt not found")
    assignment = await session.get(Assignment, attempt.assignment_id)
    if assignment is None or assignment.organization_id != organization_id:
        raise NotFoundError("Attempt not found")
    if employee_id is not None and attempt.employee_id != employee_id:
        raise NotFoundError("Attempt not found")
    return attempt

require_content_manager = require_permissions('lessons:manage', 'courses:manage', 'lessons:publish')
