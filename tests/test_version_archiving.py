"""Tests for lesson version archiving on re-publish."""

from __future__ import annotations

import pytest
from sqlalchemy import select

from app.lessons.models import LessonVersion
from app.lessons.service import (
    add_block,
    create_lesson,
    list_versions,
    publish_lesson,
    update_lesson,
)


async def _make_lesson(session, *, organization_id, actor_id, title="Archive Test"):
    lesson = await create_lesson(
        session, organization_id=organization_id, actor_id=actor_id, title=title
    )
    await session.flush()
    await add_block(
        session, organization_id=organization_id, actor_id=actor_id,
        lesson_id=lesson.id, block_type="text", payload={"content": "v1"},
    )
    return lesson


class TestVersionArchiving:
    @pytest.mark.asyncio
    async def test_first_publish_no_archiving(self, session, organization, admin):
        """First publish should not try to archive anything."""
        lesson = await _make_lesson(
            session, organization_id=organization.id, actor_id=admin.id
        )
        v1 = await publish_lesson(
            session, organization_id=organization.id, actor_id=admin.id,
            lesson_id=lesson.id,
        )
        assert v1.status == "published"
        assert v1.version_number == 1

        versions = await list_versions(
            session, organization_id=organization.id, lesson_id=lesson.id
        )
        assert len(versions) == 1
        assert versions[0].status == "published"

    @pytest.mark.asyncio
    async def test_re_publish_archives_previous(self, session, organization, admin):
        """Publishing v2 archives v1 — only one published version at a time."""
        lesson = await _make_lesson(
            session, organization_id=organization.id, actor_id=admin.id
        )
        v1 = await publish_lesson(
            session, organization_id=organization.id, actor_id=admin.id,
            lesson_id=lesson.id,
        )
        assert v1.status == "published"

        # Edit and add another block → creates draft v2
        await add_block(
            session, organization_id=organization.id, actor_id=admin.id,
            lesson_id=lesson.id, block_type="text", payload={"content": "v2"},
        )

        v2 = await publish_lesson(
            session, organization_id=organization.id, actor_id=admin.id,
            lesson_id=lesson.id,
        )
        assert v2.status == "published"
        assert v2.version_number == 2

        # v1 should now be archived
        await session.flush()
        v1_fresh = await session.get(LessonVersion, v1.id)
        assert v1_fresh.status == "archived"

        # Only one published version
        versions = await list_versions(
            session, organization_id=organization.id, lesson_id=lesson.id
        )
        published = [v for v in versions if v.status == "published"]
        archived = [v for v in versions if v.status == "archived"]
        assert len(published) == 1
        assert len(archived) == 1
        assert published[0].version_number == 2
        assert archived[0].version_number == 1

    @pytest.mark.asyncio
    async def test_publish_v3_archives_v2(self, session, organization, admin):
        """Third publish archives v2, v1 stays archived."""
        lesson = await _make_lesson(
            session, organization_id=organization.id, actor_id=admin.id
        )
        await publish_lesson(
            session, organization_id=organization.id, actor_id=admin.id,
            lesson_id=lesson.id,
        )
        await add_block(
            session, organization_id=organization.id, actor_id=admin.id,
            lesson_id=lesson.id, block_type="text", payload={"content": "v2"},
        )
        await publish_lesson(
            session, organization_id=organization.id, actor_id=admin.id,
            lesson_id=lesson.id,
        )
        await add_block(
            session, organization_id=organization.id, actor_id=admin.id,
            lesson_id=lesson.id, block_type="text", payload={"content": "v3"},
        )
        v3 = await publish_lesson(
            session, organization_id=organization.id, actor_id=admin.id,
            lesson_id=lesson.id,
        )

        assert v3.status == "published"
        assert v3.version_number == 3

        versions = await list_versions(
            session, organization_id=organization.id, lesson_id=lesson.id
        )
        published = [v for v in versions if v.status == "published"]
        archived = [v for v in versions if v.status == "archived"]
        assert len(published) == 1
        assert len(archived) == 2

    @pytest.mark.asyncio
    async def test_idempotent_publish_no_extra_archive(
        self, session, organization, admin
    ):
        """Re-publishing without edits returns current version — no spurious archiving."""
        lesson = await _make_lesson(
            session, organization_id=organization.id, actor_id=admin.id
        )
        v1 = await publish_lesson(
            session, organization_id=organization.id, actor_id=admin.id,
            lesson_id=lesson.id,
        )

        # Publish again without any edits
        v1_again = await publish_lesson(
            session, organization_id=organization.id, actor_id=admin.id,
            lesson_id=lesson.id,
        )

        assert v1_again.id == v1.id
        assert v1_again.status == "published"

        versions = await list_versions(
            session, organization_id=organization.id, lesson_id=lesson.id
        )
        assert len(versions) == 1
        assert versions[0].status == "published"

    @pytest.mark.asyncio
    async def test_current_version_id_points_to_published(
        self, session, organization, admin
    ):
        """lesson.current_version_id always points to the published version."""
        lesson = await _make_lesson(
            session, organization_id=organization.id, actor_id=admin.id
        )
        v1 = await publish_lesson(
            session, organization_id=organization.id, actor_id=admin.id,
            lesson_id=lesson.id,
        )
        assert lesson.current_version_id == v1.id

        await add_block(
            session, organization_id=organization.id, actor_id=admin.id,
            lesson_id=lesson.id, block_type="text", payload={"content": "v2"},
        )
        v2 = await publish_lesson(
            session, organization_id=organization.id, actor_id=admin.id,
            lesson_id=lesson.id,
        )
        assert lesson.current_version_id == v2.id

        # v1 is archived but current_version_id points to v2 (published)
        v1_fresh = await session.get(LessonVersion, v1.id)
        assert v1_fresh.status == "archived"
        v2_fresh = await session.get(LessonVersion, v2.id)
        assert v2_fresh.status == "published"
