"""Workspaces endpoints for organization-owned and cross-organization collaboration."""

from __future__ import annotations

import uuid
from typing import Annotated

from litestar import Controller, delete, get, post
from litestar.di import Provide
from litestar.params import Body
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.dtos import (
    InviteWorkspaceOrganizationRequest,
    InviteWorkspaceByEmailRequest,
    WorkspaceMemberResponse,
    WorkspaceResponse,
    WorkspaceInvitationResponse,
    CreateWorkspaceRequest,
)
from app.auth.guards import load_user, require_admin
from app.infrastructure.db.engine import get_db_session
from app.organizations.service import (
    add_organization_to_workspace,
    create_workspace,
    delete_workspace,
    get_organization,
    list_workspaces,
    list_workspace_members,
    invite_organization_by_email,
)
from app.users.models import User


class WorkspacesController(Controller):
    path = "/workspaces"
    dependencies = {
        "session": Provide(get_db_session),
        "user": Provide(load_user),
        "_admin": Provide(require_admin),
    }
    tags = ["workspaces"]

    @get()
    async def list(
        self,
        session: AsyncSession,
        user: User,
        _admin: None = None,
    ) -> list[WorkspaceResponse]:
        workspaces = await list_workspaces(session, organization_id=user.organization_id)
        return [WorkspaceResponse.model_validate(w, from_attributes=True) for w in workspaces]

    @post()
    async def create(
        self,
        session: AsyncSession,
        user: User,
        data: Annotated[CreateWorkspaceRequest, Body()],
        _admin: None = None,
    ) -> WorkspaceResponse:
        workspace = await create_workspace(
            session,
            organization_id=user.organization_id,
            actor_id=user.id,
            name=data.name,
            kind=data.kind,
        )
        return WorkspaceResponse.model_validate(workspace, from_attributes=True)

    @delete("/{workspace_id:uuid}")
    async def remove(
        self,
        workspace_id: uuid.UUID,
        session: AsyncSession,
        user: User,
        _admin: None = None,
    ) -> None:
        await delete_workspace(
            session,
            organization_id=user.organization_id,
            actor_id=user.id,
            workspace_id=workspace_id,
        )

    @get("/{workspace_id:uuid}/members")
    async def members(
        self,
        workspace_id: uuid.UUID,
        session: AsyncSession,
        user: User,
        _admin: None = None,
    ) -> list[WorkspaceMemberResponse]:
        members = await list_workspace_members(
            session,
            organization_id=user.organization_id,
            workspace_id=workspace_id,
        )
        return [
            WorkspaceMemberResponse.model_validate(
                {**member.__dict__, "organization_name": organization_name}
            )
            for member, organization_name in members
        ]

    @post("/{workspace_id:uuid}/members")
    async def add_member(
        self,
        workspace_id: uuid.UUID,
        session: AsyncSession,
        user: User,
        data: Annotated[InviteWorkspaceOrganizationRequest, Body()],
        _admin: None = None,
    ) -> WorkspaceMemberResponse:
        member = await add_organization_to_workspace(
            session,
            organization_id=user.organization_id,
            actor_id=user.id,
            workspace_id=workspace_id,
            target_organization_id=data.organization_id,
            can_read=data.can_read,
            can_write=data.can_write,
            can_assign=data.can_assign,
        )
        organization = await get_organization(session, member.organization_id)
        return WorkspaceMemberResponse.model_validate(
            {**member.__dict__, "organization_name": organization.name}
        )

    @post("/{workspace_id:uuid}/invite")
    async def invite_by_email(
        self,
        workspace_id: uuid.UUID,
        session: AsyncSession,
        user: User,
        data: Annotated[InviteWorkspaceByEmailRequest, Body()],
        _admin: None = None,
    ) -> WorkspaceInvitationResponse:
        invitation = await invite_organization_by_email(
            session,
            workspace_id=workspace_id,
            email=data.email,
            invited_by=user.id,
            organization_slug=data.organization_slug,
        )
        return WorkspaceInvitationResponse.model_validate(invitation, from_attributes=True)
