from __future__ import annotations

import uuid
from types import SimpleNamespace

import pytest

from app.api.dtos import InviteWorkspaceByEmailRequest
from app.events.outbox import EVENT_TYPES
from app.notifications import service as notifications_service
from app.organizations.models import WorkspaceInvitation
from app.organizations.service import invite_organization_by_email


class _FakeSession:
    def __init__(self):
        self.added = []
        self.deleted = None

    def add(self, obj):
        self.added.append(obj)

    async def delete(self, obj):
        self.deleted = obj

    async def flush(self):
        return None


def test_workspace_invite_template_exists() -> None:
    assert "workspace_invite" in notifications_service.TEMPLATES
    assert "{accept_url}" in notifications_service.TEMPLATES["workspace_invite"]
    assert "{ttl_hours}" in notifications_service.TEMPLATES["workspace_invite"]


def test_workspace_invited_event_registered() -> None:
    assert "workspace.invited" in EVENT_TYPES
    assert "workspace.deleted" in EVENT_TYPES


def test_invite_dto_validates_email() -> None:
    dto = InviteWorkspaceByEmailRequest(email="admin@example.com")
    assert dto.email == "admin@example.com"


@pytest.mark.asyncio
async def test_invite_organization_by_email_creates_invitation_and_emits_event(monkeypatch) -> None:
    session = _FakeSession()
    captured = {}
    workspace_id = uuid.uuid4()
    invited_by = uuid.uuid4()

    async def fake_enqueue_email(session_obj, *, recipient_email, template, payload, organization_id=None):
        captured["enqueue_email"] = {
            "recipient_email": recipient_email,
            "template": template,
            "payload": payload,
            "organization_id": organization_id,
        }
        return SimpleNamespace(id=uuid.uuid4())

    async def fake_emit_event(session_obj, *, event_type, aggregate_type, aggregate_id, actor_id, organization_id, workspace_id, payload):
        captured["event"] = {
            "event_type": event_type,
            "aggregate_type": aggregate_type,
            "aggregate_id": aggregate_id,
            "actor_id": actor_id,
            "organization_id": organization_id,
            "workspace_id": workspace_id,
            "payload": payload,
        }
        return SimpleNamespace(id=uuid.uuid4())

    monkeypatch.setattr("app.notifications.service.enqueue_email", fake_enqueue_email)
    monkeypatch.setattr("app.organizations.service.emit_event", fake_emit_event)
    monkeypatch.setattr(
        "app.organizations.service.get_settings",
        lambda: SimpleNamespace(public_base_url="https://example.com"),
    )

    invitation = await invite_organization_by_email(
        session,
        workspace_id=workspace_id,
        email="partner@example.com",
        invited_by=invited_by,
    )

    assert isinstance(invitation, WorkspaceInvitation)
    assert invitation.email == "partner@example.com"
    assert invitation.status == "pending"
    assert invitation.token
    assert any(isinstance(obj, WorkspaceInvitation) for obj in session.added)
    assert captured["enqueue_email"]["template"] == "workspace_invite"
    assert captured["enqueue_email"]["payload"]["accept_url"].startswith("https://example.com")
    assert captured["event"]["event_type"] == "workspace.invited"
    assert captured["event"]["payload"]["email"] == "partner@example.com"


@pytest.mark.asyncio
async def test_delete_employee_emits_user_deleted_event(monkeypatch) -> None:
    user = SimpleNamespace(id=uuid.uuid4(), organization_id=uuid.uuid4(), email="john@example.com")
    session = _FakeSession()
    captured = {}

    async def fake_emit_event(session_obj, *, event_type, aggregate_type, aggregate_id, actor_id, organization_id, payload):
        captured.update({
            "event_type": event_type,
            "aggregate_type": aggregate_type,
            "aggregate_id": aggregate_id,
            "actor_id": actor_id,
            "organization_id": organization_id,
            "payload": payload,
        })
        return SimpleNamespace(id=uuid.uuid4())

    async def fake_get_employee(session_obj, *, organization_id, employee_id):
        assert organization_id == user.organization_id
        assert employee_id == user.id
        return user

    monkeypatch.setattr("app.users.service.emit_event", fake_emit_event)
    monkeypatch.setattr("app.users.service.get_employee", fake_get_employee)

    from app.users.service import delete_employee

    await delete_employee(
        session,
        organization_id=user.organization_id,
        actor_id=uuid.uuid4(),
        employee_id=user.id,
    )

    assert captured["event_type"] == "user.deleted"
    assert captured["payload"]["email"] == "john@example.com"
