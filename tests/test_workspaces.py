from __future__ import annotations

import uuid
from types import SimpleNamespace

import pytest

from app.api.dtos import CreateCourseRequest, CreateLessonRequest, CreateWorkspaceRequest
from app.api.errors import NotFoundError
from app.events.outbox import EVENT_TYPES
from app.organizations.models import Workspace, WorkspaceMember
from app.organizations.service import create_workspace, delete_workspace, get_workspace_access


class _FakeResult:
    def __init__(self, value):
        self._value = value

    def scalar_one_or_none(self):
        return self._value


class _FakeSession:
    def __init__(self, *, workspace=None, membership=None):
        self.added = []
        self.deleted = None
        self.workspace = workspace
        self.membership = membership

    def add(self, obj):
        self.added.append(obj)

    async def delete(self, obj):
        self.deleted = obj

    async def flush(self):
        return None

    async def execute(self, stmt):
        if self.membership is not None:
            return _FakeResult(self.membership)
        return _FakeResult(None)

    async def get(self, model, obj_id):
        if model is Workspace and self.workspace is not None and self.workspace.id == obj_id:
            return self.workspace
        return None


def test_workspace_events_are_registered() -> None:
    assert {"workspace.created", "workspace.member_added", "workspace.member_updated"}.issubset(
        EVENT_TYPES
    )


def test_shared_content_requests_accept_workspace_id() -> None:
    course = CreateCourseRequest(title="Shared course", workspace_id=uuid.uuid4())
    assert course.workspace_id is not None

    lesson = CreateLessonRequest(
        course_id=uuid.uuid4(),
        title="Shared lesson",
        workspace_id=uuid.uuid4(),
    )
    assert lesson.workspace_id is not None

    workspace = CreateWorkspaceRequest(name="Partner Lab", kind="cross_organization")
    assert workspace.kind == "cross_organization"


@pytest.mark.asyncio
async def test_create_workspace_adds_owner_membership_and_event(monkeypatch) -> None:
    session = _FakeSession()
    captured = {}

    async def fake_emit_event(session_obj, *, event_type, aggregate_type, aggregate_id, actor_id, organization_id, workspace_id, payload):
        captured.update(
            {
                "event_type": event_type,
                "aggregate_type": aggregate_type,
                "aggregate_id": aggregate_id,
                "actor_id": actor_id,
                "organization_id": organization_id,
                "workspace_id": workspace_id,
                "payload": payload,
            }
        )
        return SimpleNamespace(id=uuid.uuid4())

    monkeypatch.setattr("app.organizations.service.emit_event", fake_emit_event)

    workspace = await create_workspace(
        session,
        organization_id=uuid.uuid4(),
        actor_id=uuid.uuid4(),
        name="Partner workspace",
        kind="cross_organization",
    )

    assert workspace.name == "Partner workspace"
    assert workspace.kind == "cross_organization"
    assert any(isinstance(obj, Workspace) for obj in session.added)
    assert any(isinstance(obj, WorkspaceMember) and obj.can_write is True for obj in session.added)
    assert captured["event_type"] == "workspace.created"
    assert captured["organization_id"] == workspace.owner_organization_id


@pytest.mark.asyncio
async def test_get_workspace_access_allows_owner_and_member_with_required_permission() -> None:
    owner_org_id = uuid.uuid4()
    guest_org_id = uuid.uuid4()
    workspace = Workspace(
        id=uuid.uuid4(),
        kind="cross_organization",
        name="Shared workspace",
        owner_organization_id=owner_org_id,
    )
    membership = WorkspaceMember(
        id=uuid.uuid4(),
        workspace_id=workspace.id,
        organization_id=guest_org_id,
        can_read=True,
        can_write=True,
        can_assign=False,
    )

    owner_session = _FakeSession(workspace=workspace)
    guest_session = _FakeSession(workspace=workspace, membership=membership)

    assert await get_workspace_access(session=owner_session, organization_id=owner_org_id, workspace_id=workspace.id) == workspace
    assert await get_workspace_access(session=guest_session, organization_id=guest_org_id, workspace_id=workspace.id, permission="can_read") == workspace

    with pytest.raises(NotFoundError):
        await get_workspace_access(
            session=guest_session,
            organization_id=guest_org_id,
            workspace_id=workspace.id,
            permission="can_assign",
        )


@pytest.mark.asyncio
async def test_delete_workspace_deletes_and_emits_event(monkeypatch) -> None:
    org_id = uuid.uuid4()
    workspace = Workspace(id=uuid.uuid4(), kind="cross_organization", name="Old workspace", owner_organization_id=org_id)
    session = _FakeSession(workspace=workspace)
    captured = {}

    async def fake_emit_event(session_obj, *, event_type, aggregate_type, aggregate_id, actor_id, organization_id, workspace_id, payload):
        captured.update({
            "event_type": event_type,
            "aggregate_type": aggregate_type,
            "aggregate_id": aggregate_id,
            "actor_id": actor_id,
            "organization_id": organization_id,
            "workspace_id": workspace_id,
            "payload": payload,
        })
        return SimpleNamespace(id=uuid.uuid4())

    monkeypatch.setattr("app.organizations.service.emit_event", fake_emit_event)

    await delete_workspace(
        session,
        organization_id=org_id,
        actor_id=uuid.uuid4(),
        workspace_id=workspace.id,
    )

    assert captured["event_type"] == "workspace.deleted"
    assert captured["payload"]["name"] == "Old workspace"
