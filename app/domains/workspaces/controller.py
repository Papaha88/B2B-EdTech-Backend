"""Workspaces: own + shared (cross-organization) content spaces, membership and invitations."""

import uuid
from datetime import datetime, timedelta
from typing import Annotated

import msgspec
from litestar import Controller, delete, get, post
from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.core.audit import record_action
from app.core.auth import admin_guard
from app.core.errors import ConflictError, NotFoundError, field_error
from app.core.events import emit_event
from app.core.permissions import CurrentUser, get_workspace_access
from app.core.schemas import Email, NonEmptyStr255, Schema
from app.core.security import hash_token, new_opaque_token
from app.db.base import InvitationStatus, WorkspaceKind, WorkspaceStatus, utcnow
from app.db.models import Organization, Workspace, WorkspaceInvitation, WorkspaceMember
from app.domains.notifications.email import enqueue_email


class WorkspaceResponse(Schema, kw_only=True):
    id: uuid.UUID
    kind: WorkspaceKind
    name: str
    owner_organization_id: uuid.UUID
    status: WorkspaceStatus


class WorkspaceCreate(Schema, kw_only=True):
    name: NonEmptyStr255
    kind: WorkspaceKind = WorkspaceKind.cross_organization


class MemberResponse(Schema, kw_only=True):
    id: uuid.UUID
    workspace_id: uuid.UUID
    organization_id: uuid.UUID
    organization_name: str
    can_read: bool
    can_write: bool
    can_assign: bool


class MemberUpsert(Schema, kw_only=True):
    organization_id: uuid.UUID
    can_read: bool = True
    can_write: bool = False
    can_assign: bool = False


class InviteRequest(Schema, kw_only=True):
    email: Email
    organization_slug: Annotated[str, msgspec.Meta(min_length=1, max_length=64)] | None = None
    can_write: bool = False
    can_assign: bool = False


class InvitationResponse(Schema, kw_only=True):
    id: uuid.UUID
    workspace_id: uuid.UUID
    email: str
    invited_by: uuid.UUID | None
    status: InvitationStatus
    expires_at: datetime


class AcceptInvitation(Schema, kw_only=True):
    token: Annotated[str, msgspec.Meta(min_length=1, max_length=256)]


def _ws(w: Workspace) -> WorkspaceResponse:
    return WorkspaceResponse(
        id=w.id, kind=w.kind, name=w.name, owner_organization_id=w.owner_organization_id, status=w.status
    )


async def _owned(session: AsyncSession, user: CurrentUser, workspace_id: uuid.UUID) -> Workspace:
    ws = await session.get(Workspace, workspace_id)
    if ws is None or ws.owner_organization_id != user.organization_id:
        raise NotFoundError("Workspace not found")
    return ws


async def _member_response(session: AsyncSession, m: WorkspaceMember) -> MemberResponse:
    name = await session.scalar(select(Organization.name).where(Organization.id == m.organization_id))
    return MemberResponse(
        id=m.id,
        workspace_id=m.workspace_id,
        organization_id=m.organization_id,
        organization_name=name or "",
        can_read=m.can_read,
        can_write=m.can_write,
        can_assign=m.can_assign,
    )


async def _upsert_member(
    session: AsyncSession,
    user: CurrentUser,
    ws: Workspace,
    organization_id: uuid.UUID,
    can_read: bool,
    can_write: bool,
    can_assign: bool,
) -> WorkspaceMember:
    member = await session.scalar(
        select(WorkspaceMember).where(
            WorkspaceMember.workspace_id == ws.id, WorkspaceMember.organization_id == organization_id
        )
    )
    created = member is None
    if member is None:
        member = WorkspaceMember(id=uuid.uuid4(), workspace_id=ws.id, organization_id=organization_id)
        session.add(member)
    member.can_read, member.can_write, member.can_assign = (
        can_read or can_write or can_assign,
        can_write,
        can_assign,
    )
    await session.flush()
    action = "workspace.member_added" if created else "workspace.member_updated"
    record_action(
        session,
        organization_id=user.organization_id,
        actor_id=user.id,
        action=action,
        target_type="workspace",
        target_id=ws.id,
        workspace_id=ws.id,
        metadata={
            "organization_id": organization_id,
            "can_read": member.can_read,
            "can_write": member.can_write,
            "can_assign": member.can_assign,
        },
    )
    emit_event(
        session,
        action,
        aggregate_type="workspace",
        aggregate_id=ws.id,
        actor_id=user.id,
        organization_id=user.organization_id,
        workspace_id=ws.id,
        payload={
            "member_organization_id": organization_id,
            "can_read": member.can_read,
            "can_write": member.can_write,
            "can_assign": member.can_assign,
        },
    )
    return member


class WorkspaceController(Controller):
    path = "/workspaces"
    tags = ["Workspaces"]
    guards = [admin_guard]

    @get("/")
    async def list_workspaces(
        self, db_session: AsyncSession, current_user: CurrentUser
    ) -> list[WorkspaceResponse]:
        rows = await db_session.scalars(
            select(Workspace)
            .outerjoin(
                WorkspaceMember,
                (WorkspaceMember.workspace_id == Workspace.id)
                & (WorkspaceMember.organization_id == current_user.organization_id),
            )
            .where(
                or_(
                    Workspace.owner_organization_id == current_user.organization_id,
                    WorkspaceMember.can_read.is_(True),
                )
            )
            .order_by(Workspace.created_at, Workspace.id)
        )
        return [_ws(w) for w in rows]

    @post("/")
    async def create(
        self, db_session: AsyncSession, current_user: CurrentUser, data: WorkspaceCreate
    ) -> WorkspaceResponse:
        name = data.name.strip()
        if await db_session.scalar(
            select(Workspace.id).where(
                Workspace.owner_organization_id == current_user.organization_id, Workspace.name == name
            )
        ):
            raise ConflictError(
                "Workspace with this name already exists", errors=[field_error("name", "DUPLICATE")]
            )
        ws = Workspace(
            id=uuid.uuid4(), kind=data.kind, name=name, owner_organization_id=current_user.organization_id
        )
        db_session.add(ws)
        await db_session.flush()
        db_session.add(
            WorkspaceMember(
                id=uuid.uuid4(),
                workspace_id=ws.id,
                organization_id=current_user.organization_id,
                can_read=True,
                can_write=True,
                can_assign=True,
            )
        )
        record_action(
            db_session,
            organization_id=current_user.organization_id,
            actor_id=current_user.id,
            action="workspace.created",
            target_type="workspace",
            target_id=ws.id,
            changes={"name": name},
            workspace_id=ws.id,
        )
        emit_event(
            db_session,
            "workspace.created",
            aggregate_type="workspace",
            aggregate_id=ws.id,
            actor_id=current_user.id,
            organization_id=current_user.organization_id,
            workspace_id=ws.id,
            payload={"workspace_id": ws.id, "kind": ws.kind},
        )
        return _ws(ws)

    @delete("/{workspace_id:uuid}")
    async def remove(
        self, db_session: AsyncSession, current_user: CurrentUser, workspace_id: uuid.UUID
    ) -> None:
        ws = await _owned(db_session, current_user, workspace_id)
        if ws.kind == WorkspaceKind.organization:
            raise ConflictError("The default organization workspace cannot be deleted")
        await db_session.delete(ws)
        await db_session.flush()
        record_action(
            db_session,
            organization_id=current_user.organization_id,
            actor_id=current_user.id,
            action="workspace.deleted",
            target_type="workspace",
            target_id=workspace_id,
            changes={"name": ws.name},
        )
        emit_event(
            db_session,
            "workspace.deleted",
            aggregate_type="workspace",
            aggregate_id=workspace_id,
            actor_id=current_user.id,
            organization_id=current_user.organization_id,
            payload={"workspace_id": workspace_id},
        )

    @get("/{workspace_id:uuid}/members")
    async def members(
        self, db_session: AsyncSession, current_user: CurrentUser, workspace_id: uuid.UUID
    ) -> list[MemberResponse]:
        await get_workspace_access(db_session, current_user.organization_id, workspace_id, "read")
        rows = (
            await db_session.execute(
                select(WorkspaceMember, Organization.name)
                .join(Organization, Organization.id == WorkspaceMember.organization_id)
                .where(WorkspaceMember.workspace_id == workspace_id)
                .order_by(WorkspaceMember.created_at, WorkspaceMember.id)
            )
        ).all()
        return [
            MemberResponse(
                id=m.id,
                workspace_id=m.workspace_id,
                organization_id=m.organization_id,
                organization_name=name,
                can_read=m.can_read,
                can_write=m.can_write,
                can_assign=m.can_assign,
            )
            for m, name in rows
        ]

    @post("/{workspace_id:uuid}/members", status_code=200)
    async def upsert_member(
        self, db_session: AsyncSession, current_user: CurrentUser, workspace_id: uuid.UUID, data: MemberUpsert
    ) -> MemberResponse:
        ws = await _owned(db_session, current_user, workspace_id)
        if not await db_session.get(Organization, data.organization_id):
            raise NotFoundError("Organization not found")
        if data.organization_id == current_user.organization_id:
            raise ConflictError("The owner organization always has full access")
        member = await _upsert_member(
            db_session, current_user, ws, data.organization_id, data.can_read, data.can_write, data.can_assign
        )
        return await _member_response(db_session, member)

    @post("/{workspace_id:uuid}/invite", status_code=201)
    async def invite(
        self,
        db_session: AsyncSession,
        current_user: CurrentUser,
        workspace_id: uuid.UUID,
        data: InviteRequest,
    ) -> InvitationResponse:
        settings = get_settings()
        ws = await _owned(db_session, current_user, workspace_id)
        raw, digest = new_opaque_token()
        invitation = WorkspaceInvitation(
            id=uuid.uuid4(),
            workspace_id=ws.id,
            email=data.email.strip().lower(),
            organization_slug=data.organization_slug.strip().lower() if data.organization_slug else None,
            can_read=True,
            can_write=data.can_write,
            can_assign=data.can_assign,
            invited_by=current_user.id,
            token_hash=digest,
            status=InvitationStatus.pending,
            expires_at=utcnow() + timedelta(hours=settings.workspace_invite_ttl_hours),
        )
        db_session.add(invitation)
        await db_session.flush()
        org_name = await db_session.scalar(
            select(Organization.name).where(Organization.id == current_user.organization_id)
        )
        await enqueue_email(
            db_session,
            recipient=invitation.email,
            template="workspace_invite",
            values={
                "workspace_name": ws.name,
                "organization_name": org_name,
                "ttl_hours": settings.workspace_invite_ttl_hours,
            },
            secret_values={"token": raw},
            organization_id=current_user.organization_id,
            actor_id=current_user.id,
        )
        emit_event(
            db_session,
            "workspace.invited",
            aggregate_type="workspace",
            aggregate_id=ws.id,
            actor_id=current_user.id,
            organization_id=current_user.organization_id,
            workspace_id=ws.id,
            payload={"workspace_id": ws.id, "invitation_id": invitation.id},
        )
        return InvitationResponse(
            id=invitation.id,
            workspace_id=ws.id,
            email=invitation.email,
            invited_by=invitation.invited_by,
            status=invitation.status,
            expires_at=invitation.expires_at,
        )

    @post("/invitations/accept", status_code=200)
    async def accept(
        self, db_session: AsyncSession, current_user: CurrentUser, data: AcceptInvitation
    ) -> MemberResponse:
        invitation = await db_session.scalar(
            select(WorkspaceInvitation)
            .where(WorkspaceInvitation.token_hash == hash_token(data.token))
            .with_for_update()
        )
        invalid = NotFoundError("Invitation is invalid or expired")
        if invitation is None or invitation.status != InvitationStatus.pending:
            raise invalid
        if invitation.expires_at <= utcnow():
            invitation.status = InvitationStatus.expired
            raise invalid
        ws = await db_session.get(Workspace, invitation.workspace_id)
        if ws is None:
            raise invalid
        if invitation.organization_slug:
            slug = await db_session.scalar(
                select(Organization.slug).where(Organization.id == current_user.organization_id)
            )
            if slug != invitation.organization_slug:
                raise invalid
        if ws.owner_organization_id == current_user.organization_id:
            raise ConflictError("Your organization already owns this workspace")
        invitation.status = InvitationStatus.accepted
        invitation.accepted_at = utcnow()
        invitation.accepted_organization_id = current_user.organization_id
        member = await _upsert_member(
            db_session,
            current_user,
            ws,
            current_user.organization_id,
            True,
            invitation.can_write,
            invitation.can_assign,
        )
        emit_event(
            db_session,
            "workspace.invitation_accepted",
            aggregate_type="workspace",
            aggregate_id=ws.id,
            actor_id=current_user.id,
            organization_id=current_user.organization_id,
            workspace_id=ws.id,
            payload={"invitation_id": invitation.id, "workspace_id": ws.id},
        )
        return await _member_response(db_session, member)
