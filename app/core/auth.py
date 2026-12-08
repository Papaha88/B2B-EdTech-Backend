"""JWT authentication backend, current-user loading and route guards."""

import uuid
from typing import Any

from litestar.connection import ASGIConnection
from litestar.exceptions import NotAuthorizedException
from litestar.handlers.base import BaseRouteHandler
from litestar.security.jwt import JWTAuth, Token
from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.config import Settings
from app.core.errors import ForbiddenError
from app.core.permissions import CurrentUser, Grant, check_permission
from app.db.base import OrganizationStatus, UserStatus
from app.db.models import Department, Organization, User, Workspace, WorkspaceMember
from app.db.session import get_sessionmaker

API_PREFIX = "/api/v1"

PUBLIC_PATHS = [
    rf"^{API_PREFIX}/health$",
    rf"^{API_PREFIX}/version$",
    rf"^{API_PREFIX}/plans$",
    rf"^{API_PREFIX}/auth/(register|login|activate|organization|refresh|resume-registration|resend-verification)$",
    rf"^{API_PREFIX}/auth/verify-email$",
    rf"^{API_PREFIX}/schema",
    # called by the collab service with a shared secret (guarded by the controller)
    rf"^{API_PREFIX}/internal/kb/",
]


async def load_current_user(
    session: AsyncSession, organization_id: uuid.UUID, user_id: uuid.UUID
) -> CurrentUser | None:
    user = await session.scalar(
        select(User)
        .join(Organization, Organization.id == User.organization_id)
        .options(selectinload(User.grants))
        .where(
            User.id == user_id,
            User.organization_id == organization_id,
            User.status == UserStatus.active,
            Organization.status == OrganizationStatus.active,
        )
    )
    if user is None:
        return None
    grants: list[Grant] = []
    if user.grants:
        dept_ids = {g.department_id for g in user.grants if g.department_id}
        paths: dict[uuid.UUID, str] = {}
        if dept_ids:
            paths = dict(
                (
                    await session.execute(
                        select(Department.id, Department.path).where(Department.id.in_(dept_ids))
                    )
                ).all()
            )
        ws_ids = {g.workspace_id for g in user.grants if g.workspace_id}
        readable: set[uuid.UUID] = set()
        if ws_ids:
            readable = set(
                await session.scalars(
                    select(Workspace.id)
                    .outerjoin(
                        WorkspaceMember,
                        (WorkspaceMember.workspace_id == Workspace.id)
                        & (WorkspaceMember.organization_id == organization_id),
                    )
                    .where(
                        Workspace.id.in_(ws_ids),
                        or_(
                            Workspace.owner_organization_id == organization_id,
                            WorkspaceMember.can_read.is_(True),
                        ),
                    )
                )
            )
        for g in user.grants:
            if g.workspace_id and g.workspace_id not in readable:
                continue  # membership was revoked: the grant is inert
            if g.department_id and g.department_id not in paths:
                continue
            grants.append(
                Grant(
                    role_code=g.role_code,
                    department_id=g.department_id,
                    department_path=paths.get(g.department_id) if g.department_id else None,
                    workspace_id=g.workspace_id,
                    permissions=frozenset(g.permissions or []),
                )
            )
    return CurrentUser(
        id=user.id,
        organization_id=user.organization_id,
        email=user.email,
        first_name=user.first_name,
        last_name=user.last_name,
        role_code=user.role_code,
        department_id=user.department_id,
        grants=tuple(grants),
    )


async def retrieve_user_handler(
    token: Token, connection: ASGIConnection[Any, Any, Any, Any]
) -> CurrentUser | None:
    """Every request re-reads the user: must exist, belong to `sub` org and be active."""
    extras = token.extras or {}
    if extras.get("token_type") != "access":
        return None
    try:
        organization_id = uuid.UUID(token.sub)
        user_id = uuid.UUID(str(extras.get("user_id")))
    except ValueError:
        return None
    async with get_sessionmaker()() as session:
        return await load_current_user(session, organization_id, user_id)


def build_jwt_auth(settings: Settings) -> JWTAuth[CurrentUser, Token]:
    return JWTAuth[CurrentUser, Token](
        retrieve_user_handler=retrieve_user_handler,
        token_secret=settings.jwt_secret,
        algorithm=settings.jwt_algorithm,
        exclude=PUBLIC_PATHS,
        exclude_http_methods=["OPTIONS"],
        openapi_security_scheme_name="BearerToken",
        description="JWT access token (Authorization: Bearer <token>)",
    )


# ------------------------------------------------------------------ guards


def _user(connection: ASGIConnection[Any, Any, Any, Any]) -> CurrentUser:
    user = connection.scope.get("user")
    if not isinstance(user, CurrentUser):
        raise NotAuthorizedException("Authentication required")
    return user


def admin_guard(connection: ASGIConnection[Any, Any, Any, Any], _: BaseRouteHandler) -> None:
    if not _user(connection).is_admin:
        raise ForbiddenError("Administrator role required")


def permission_guard(permission: str):  # noqa: ANN201
    """Guard for unscoped permissions (grant without department/workspace)."""

    def guard(connection: ASGIConnection[Any, Any, Any, Any], _: BaseRouteHandler) -> None:
        if not check_permission(_user(connection), permission):
            raise ForbiddenError("Insufficient permissions")

    return guard


def any_permission_guard(*permissions: str):  # noqa: ANN201
    """Admin, or at least one grant/base role carrying any of the permissions (scope checked later)."""

    def guard(connection: ASGIConnection[Any, Any, Any, Any], _: BaseRouteHandler) -> None:
        user = _user(connection)
        if user.is_admin:
            return
        for perm in permissions:
            if check_permission(user, perm) or user.grants_with(perm):
                return
        raise ForbiddenError("Insufficient permissions")

    return guard
