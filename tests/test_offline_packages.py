"""Offline lesson packages (docs/AGENTS.md §23)."""

from __future__ import annotations

import hashlib
import json
import uuid
from datetime import datetime, timedelta, timezone

import pytest
from litestar.testing import AsyncTestClient
from sqlalchemy import delete

from app.assignments.models import Assignment
from app.auth.jwt_auth import create_access_token
from app.infrastructure.db.engine import dispose_engine, get_session_factory
from app.lessons.models import Asset
from app.lessons.service import add_block, create_lesson, publish_lesson
from app.offline.service import (
    get_offline_package,
    list_offline_lessons,
    video_provider,
)
from app.api.errors import NotFoundError
from app.organizations.models import Organization
from app.users.models import User

PNG = b"\x89PNG\r\n\x1a\n" + b"0" * 64


async def _asset(session, organization, admin, content=PNG) -> Asset:
    asset = Asset(
        organization_id=organization.id,
        storage_key=f"{uuid.uuid4().hex}.png",
        mime_type="image/png",
        size_bytes=len(content),
        checksum=hashlib.sha256(content).hexdigest(),
        uploaded_by=admin.id,
    )
    session.add(asset)
    await session.flush()
    return asset


async def _employee(session, organization, name="Emp"):
    user = User(
        organization_id=organization.id,
        email=f"{name.lower()}-{uuid.uuid4().hex[:8]}@test.local",
        first_name=name,
        last_name="Worker",
        status="active",
        role_code="employee",
    )
    session.add(user)
    await session.flush()
    return user


async def _lesson(session, organization, admin, *, title="Safety", blocks=None):
    lesson = await create_lesson(
        session, organization_id=organization.id, actor_id=admin.id, title=title
    )
    await session.flush()
    for block_type, payload in blocks or [("text", {"content": "<p>Read this</p>"})]:
        await add_block(
            session, organization_id=organization.id, actor_id=admin.id,
            lesson_id=lesson.id, block_type=block_type, payload=payload,
        )
    version = await publish_lesson(
        session, organization_id=organization.id, actor_id=admin.id, lesson_id=lesson.id
    )
    return lesson, version


async def _assign(session, organization, admin, employee, lesson, version, **kw):
    assignment = Assignment(
        organization_id=organization.id, employee_id=employee.id, lesson_id=lesson.id,
        lesson_version_id=version.id, assigned_by=admin.id,
        is_required=kw.pop("required", True), status=kw.pop("status", "assigned"), **kw,
    )
    session.add(assignment)
    await session.flush()
    return assignment


QUESTION = (
    "question_single",
    {"prompt": "Which?", "options": {"a": "SECRET-RIGHT", "b": "wrong"}, "correct_option_key": "a"},
)
MULTI = (
    "question_multiple",
    {"prompt": "Pick", "options": {"a": "x", "b": "y", "c": "z"}, "correct_option_keys": ["a", "c"]},
)
MATCH = (
    "question_matching",
    {
        "prompt": "Match",
        "left_items": [{"key": "l1", "label": "A"}, {"key": "l2", "label": "B"}],
        "right_items": [{"key": "r1", "label": "1"}, {"key": "r2", "label": "2"}],
        "correct_pairs": {"l1": "r2", "l2": "r1"},
    },
)


class TestPackageContent:
    async def test_text_and_all_question_types_without_answer_keys(
        self, session, organization, admin
    ):
        emp = await _employee(session, organization)
        lesson, version = await _lesson(
            session, organization, admin,
            blocks=[
                ("text", {"content": "<p>Intro</p>"}),
                ("definition_card", {"term": "Term", "definition": "Meaning"}),
                QUESTION, MULTI, MATCH,
            ],
        )
        a = await _assign(session, organization, admin, emp, lesson, version)
        pkg = await get_offline_package(
            session, organization_id=organization.id, employee_id=emp.id, assignment_id=a.id
        )
        assert [b["type"] for b in pkg["blocks"]] == [
            "text", "definition_card", "question_single", "question_multiple", "question_matching",
        ]
        assert [b["position"] for b in pkg["blocks"]] == [1, 2, 3, 4, 5]
        blob = json.dumps(pkg)
        assert "correct_" not in blob  # no correct_option_key(s) / correct_pairs anywhere
        single = pkg["blocks"][2]["payload"]
        assert single["options"] == {"a": "SECRET-RIGHT", "b": "wrong"}  # options yes, key no
        assert pkg["limitations"] == [] and pkg["resources"] == []
        assert pkg["version"]["id"] == str(version.id)
        assert pkg["lesson"]["title"] == "Safety" and pkg["assignment"]["is_required"] is True

    async def test_images_are_resources_with_size_and_checksum(self, session, organization, admin):
        emp = await _employee(session, organization)
        asset = await _asset(session, organization, admin)
        lesson, version = await _lesson(
            session, organization, admin,
            blocks=[("image", {"asset_id": str(asset.id), "alt": "scheme"})],
        )
        a = await _assign(session, organization, admin, emp, lesson, version)
        pkg = await get_offline_package(
            session, organization_id=organization.id, employee_id=emp.id, assignment_id=a.id
        )
        (res,) = pkg["resources"]
        assert res["kind"] == "image" and res["offline_available"] is True
        assert res["url"] == f"/api/v1/lessons/images/{asset.id}"
        assert res["mime_type"] == "image/png" and res["size_bytes"] == len(PNG)
        assert res["checksum_sha256"] == hashlib.sha256(PNG).hexdigest()
        assert res["block_id"] == pkg["blocks"][0]["id"]
        assert pkg["resources_bytes"] == len(PNG)
        assert pkg["total_bytes"] == pkg["json_bytes"] + len(PNG)
        assert pkg["limitations"] == []

    async def test_external_video_is_a_placeholder_not_a_download(self, session, organization, admin):
        emp = await _employee(session, organization)
        lesson, version = await _lesson(
            session, organization, admin,
            blocks=[
                ("text", {"content": "<p>Watch</p>"}),
                ("video_link", {"url": "https://www.youtube.com/watch?v=abc"}),
                ("video_link", {"url": "https://rutube.ru/video/xyz/"}),
                ("video_link", {"url": "https://vimeo.com/123"}),
            ],
        )
        a = await _assign(session, organization, admin, emp, lesson, version)
        pkg = await get_offline_package(
            session, organization_id=organization.id, employee_id=emp.id, assignment_id=a.id
        )
        videos = pkg["resources"]
        assert [v["provider"] for v in videos] == ["youtube", "rutube", "vimeo"]
        assert all(
            v["kind"] == "external_video" and not v["offline_available"]
            and v["reason"] == "external_provider" and v["size_bytes"] is None
            for v in videos
        )
        assert pkg["limitations"] == ["external_video"]
        assert pkg["resources_bytes"] == 0

    async def test_missing_or_foreign_image_is_flagged_not_hidden(
        self, session, organization, other_organization, admin
    ):
        emp = await _employee(session, organization)
        foreign_admin = User(
            organization_id=other_organization.id, email="fa@test.local", first_name="F",
            last_name="A", status="active", role_code="admin",
        )
        session.add(foreign_admin)
        await session.flush()
        foreign_asset = await _asset(session, other_organization, foreign_admin)
        lesson, version = await _lesson(
            session, organization, admin,
            blocks=[
                ("image", {"asset_id": str(foreign_asset.id), "alt": "x"}),
                ("image", {"asset_id": str(uuid.uuid4()), "alt": "y"}),
            ],
        )
        a = await _assign(session, organization, admin, emp, lesson, version)
        pkg = await get_offline_package(
            session, organization_id=organization.id, employee_id=emp.id, assignment_id=a.id
        )
        assert [r["offline_available"] for r in pkg["resources"]] == [False, False]
        assert {r["reason"] for r in pkg["resources"]} == {"missing"}
        assert all(r["url"] is None for r in pkg["resources"])
        assert pkg["limitations"] == ["missing_resource"]

    async def test_package_version_tracks_content_not_assignment_state(
        self, session, organization, admin
    ):
        emp = await _employee(session, organization)
        lesson, version = await _lesson(session, organization, admin)
        a = await _assign(session, organization, admin, emp, lesson, version)
        first = await get_offline_package(
            session, organization_id=organization.id, employee_id=emp.id, assignment_id=a.id
        )
        a.status = "in_progress"
        a.due_at = datetime.now(timezone.utc) + timedelta(days=3)
        await session.flush()
        second = await get_offline_package(
            session, organization_id=organization.id, employee_id=emp.id, assignment_id=a.id
        )
        assert first["package_version"] == second["package_version"]
        assert second["assignment"]["status"] == "in_progress"

        other_lesson, other_version = await _lesson(
            session, organization, admin, blocks=[("text", {"content": "<p>Different</p>"})]
        )
        b = await _assign(session, organization, admin, emp, other_lesson, other_version)
        third = await get_offline_package(
            session, organization_id=organization.id, employee_id=emp.id, assignment_id=b.id
        )
        assert third["package_version"] != first["package_version"]

    def test_video_provider_detection(self):
        assert video_provider("https://youtu.be/x") == "youtube"
        assert video_provider("https://m.youtube.com/watch?v=1") == "youtube"
        assert video_provider("https://player.vimeo.com/video/1") == "vimeo"
        assert video_provider("https://rutube.ru/video/1") == "rutube"
        assert video_provider("https://example.com/v.mp4") == "external"


class TestScope:
    async def test_only_own_open_assignments_are_offered(self, session, organization, admin):
        emp = await _employee(session, organization)
        other = await _employee(session, organization, "Other")
        titles = {}
        for status in ("assigned", "in_progress", "completed", "expired", "revoked"):
            lesson, version = await _lesson(session, organization, admin, title=f"L-{status}")
            titles[status] = (await _assign(session, organization, admin, emp, lesson, version, status=status)).id
        foreign_lesson, foreign_version = await _lesson(session, organization, admin, title="Not mine")
        foreign = await _assign(session, organization, admin, other, foreign_lesson, foreign_version)

        items, total = await list_offline_lessons(
            session, organization_id=organization.id, employee_id=emp.id, limit=50, offset=0
        )
        assert total == 2
        assert {i["title"] for i in items} == {"L-assigned", "L-in_progress"}
        for status in ("completed", "expired", "revoked"):
            with pytest.raises(NotFoundError):
                await get_offline_package(
                    session, organization_id=organization.id, employee_id=emp.id,
                    assignment_id=titles[status],
                )
        with pytest.raises(NotFoundError):  # someone else's assignment: uniform 404
            await get_offline_package(
                session, organization_id=organization.id, employee_id=emp.id, assignment_id=foreign.id
            )

    async def test_unpublished_lesson_is_not_offered(self, session, organization, admin):
        emp = await _employee(session, organization)
        lesson, version = await _lesson(session, organization, admin)
        a = await _assign(session, organization, admin, emp, lesson, version)
        lesson.status = "archived"
        await session.flush()
        items, total = await list_offline_lessons(
            session, organization_id=organization.id, employee_id=emp.id, limit=50, offset=0
        )
        assert total == 0 and items == []
        with pytest.raises(NotFoundError):
            await get_offline_package(
                session, organization_id=organization.id, employee_id=emp.id, assignment_id=a.id
            )

    async def test_manifest_is_ordered_by_deadline_and_paginated(self, session, organization, admin):
        emp = await _employee(session, organization)
        now = datetime.now(timezone.utc)
        for title, due in (("late", now + timedelta(days=9)), ("soon", now + timedelta(days=1)), ("none", None)):
            lesson, version = await _lesson(session, organization, admin, title=title)
            await _assign(session, organization, admin, emp, lesson, version, due_at=due)
        items, total = await list_offline_lessons(
            session, organization_id=organization.id, employee_id=emp.id, limit=2, offset=0
        )
        assert total == 3 and [i["title"] for i in items] == ["soon", "late"]
        rest, _ = await list_offline_lessons(
            session, organization_id=organization.id, employee_id=emp.id, limit=2, offset=2
        )
        assert [i["title"] for i in rest] == ["none"]

    async def test_manifest_item_summarises_the_package(self, session, organization, admin):
        emp = await _employee(session, organization)
        asset = await _asset(session, organization, admin)
        lesson, version = await _lesson(
            session, organization, admin,
            blocks=[
                ("image", {"asset_id": str(asset.id), "alt": "i"}),
                ("video_link", {"url": "https://vimeo.com/1"}),
                QUESTION,
            ],
        )
        a = await _assign(session, organization, admin, emp, lesson, version)
        (item,), _ = await list_offline_lessons(
            session, organization_id=organization.id, employee_id=emp.id, limit=50, offset=0
        )
        pkg = await get_offline_package(
            session, organization_id=organization.id, employee_id=emp.id, assignment_id=a.id
        )
        assert item["package_version"] == pkg["package_version"]
        assert item["package_url"] == f"/api/v1/offline/lessons/{a.id}"
        assert (item["blocks_count"], item["resources_count"], item["downloadable_resources_count"]) == (3, 2, 1)
        assert item["limitations"] == ["external_video"]
        assert item["total_bytes"] == pkg["total_bytes"] == item["json_bytes"] + len(PNG)
        assert "blocks" not in item


# --------------------------------------------------------------------------
# HTTP level (committed data; images, auth, ETag)
# --------------------------------------------------------------------------


@pytest.fixture
async def world(migrated_db, tmp_path, monkeypatch):
    from app.infrastructure.config import get_settings

    monkeypatch.setattr(get_settings(), "lesson_image_storage_path", str(tmp_path))
    factory = get_session_factory()
    async with factory() as s:
        org = Organization(name="Off Org", slug=f"off-{uuid.uuid4().hex[:10]}", status="active")
        s.add(org)
        await s.flush()
        admin = User(organization_id=org.id, email="a@off.local", first_name="A", last_name="Admin",
                     status="active", role_code="admin")
        emp = User(organization_id=org.id, email="e@off.local", first_name="E", last_name="Emp",
                   status="active", role_code="employee")
        stranger = User(organization_id=org.id, email="s@off.local", first_name="S", last_name="Str",
                        status="active", role_code="employee")
        s.add_all([admin, emp, stranger])
        await s.flush()
        asset = await _asset(s, org, admin)
        (tmp_path / asset.storage_key).write_bytes(PNG)
        lesson, version = await _lesson(
            s, org, admin,
            blocks=[
                ("text", {"content": "<p>Hello</p>"}),
                ("image", {"asset_id": str(asset.id), "alt": "pic"}),
                QUESTION,
            ],
        )
        assignment = await _assign(s, org, admin, emp, lesson, version)
        await s.commit()
        data = dict(org=org.id, emp=emp, stranger=stranger, admin=admin,
                    asset=asset.id, assignment=assignment.id)
    await dispose_engine()
    yield data
    await dispose_engine()
    async with get_session_factory()() as s:
        await s.execute(delete(Organization).where(Organization.id == data["org"]))
        await s.commit()


@pytest.fixture
async def client(world):
    from main import create_app

    async with AsyncTestClient(app=create_app()) as c:
        yield c


def _auth(user):
    return {"Authorization": "Bearer " + create_access_token(
        user_id=user.id, organization_id=user.organization_id,
        role_code=user.role_code, email=user.email,
    )}


class TestHttp:
    async def test_requires_authentication(self, client, world):
        assert (await client.get("/api/v1/offline/lessons")).status_code == 401
        r = await client.get(f"/api/v1/offline/lessons/{world['assignment']}")
        assert r.status_code == 401

    async def test_manifest_then_package_then_resource_end_to_end(self, client, world):
        emp = _auth(world["emp"])
        manifest = (await client.get("/api/v1/offline/lessons", headers=emp)).json()
        (item,) = manifest["items"]
        assert manifest["total"] == 1 and manifest["generated_at"]

        r = await client.get(item["package_url"], headers=emp)
        assert r.status_code == 200
        assert r.headers["etag"] == f'"{item["package_version"]}"'
        assert r.headers["cache-control"] == "private, no-cache"
        pkg = r.json()
        assert pkg["package_version"] == item["package_version"]
        assert "correct_option_key" not in r.text
        (resource,) = pkg["resources"]

        img = await client.get(resource["url"], headers=emp)
        assert img.status_code == 200 and img.content == PNG
        assert hashlib.sha256(img.content).hexdigest() == resource["checksum_sha256"]
        assert len(img.content) == resource["size_bytes"]
        assert img.headers["content-type"] == "image/png"
        assert img.headers["cache-control"] == "private, max-age=31536000, immutable"

    async def test_conditional_requests(self, client, world):
        emp = _auth(world["emp"])
        pkg = await client.get(f"/api/v1/offline/lessons/{world['assignment']}", headers=emp)
        again = await client.get(
            f"/api/v1/offline/lessons/{world['assignment']}",
            headers={**emp, "If-None-Match": pkg.headers["etag"]},
        )
        assert again.status_code == 304 and again.content == b""

        url = f"/api/v1/lessons/images/{world['asset']}"
        first = await client.get(url, headers=emp)
        revalidated = await client.get(url, headers={**emp, "If-None-Match": first.headers["etag"]})
        assert revalidated.status_code == 304
        # a 304 is never a way around authorization
        anon = await client.get(url, headers={"If-None-Match": first.headers["etag"]})
        assert anon.status_code == 401

    async def test_other_users_get_404_not_the_package_or_the_file(self, client, world):
        stranger = _auth(world["stranger"])
        r = await client.get(f"/api/v1/offline/lessons/{world['assignment']}", headers=stranger)
        assert r.status_code == 404
        # not assigned to the lesson that uses the image either
        assert (await client.get(f"/api/v1/lessons/images/{world['asset']}", headers=stranger)).status_code == 404
        # admins get their own (empty) list, not the employee's
        admin = _auth(world["admin"])
        assert (await client.get(f"/api/v1/offline/lessons/{world['assignment']}", headers=admin)).status_code == 404
        assert (await client.get("/api/v1/offline/lessons", headers=admin)).json()["total"] == 0
