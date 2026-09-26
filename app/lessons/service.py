"""Lesson lifecycle: drafts, blocks, versions, publishing."""

from __future__ import annotations

import uuid
from typing import Any

from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.api.errors import ConflictError, NotFoundError, ValidationError
from app.events.outbox import emit_event
from app.lessons.models import Asset, Block, Course, Lesson, LessonVersion
from app.lessons.storage import image_metadata, store_image
from app.lessons.validation import estimate_duration, validate_block_payload
from app.organizations.service import get_workspace_access, list_workspaces

BLOCK_TYPES = {"text", "image", "video_link", "question_single", "definition_card"}


async def upload_lesson_image(
    session: AsyncSession,
    *,
    organization_id: uuid.UUID,
    actor_id: uuid.UUID,
    lesson_id: uuid.UUID,
    content: bytes,
) -> Asset:
    lesson = await _get_lesson_scoped(session, organization_id=organization_id, lesson_id=lesson_id)
    if lesson.organization_id != organization_id:
        if lesson.workspace_id is None:
            raise NotFoundError("Lesson not found")
        await get_workspace_access(
            session,
            organization_id=organization_id,
            workspace_id=lesson.workspace_id,
            permission="can_write",
        )

    storage_key, mime_type, checksum = image_metadata(content)
    await store_image(storage_key, content)
    asset = Asset(
        organization_id=organization_id,
        storage_key=storage_key,
        mime_type=mime_type,
        size_bytes=len(content),
        checksum=checksum,
        uploaded_by=actor_id,
    )
    try:
        session.add(asset)
        await session.flush()
        await emit_event(
            session,
            event_type="lesson.image_uploaded",
            aggregate_type="lesson",
            aggregate_id=lesson.id,
            actor_id=actor_id,
            organization_id=organization_id,
            workspace_id=lesson.workspace_id,
            payload={"asset_id": str(asset.id), "mime_type": mime_type, "size_bytes": len(content)},
        )
    except Exception:
        from app.lessons.storage import delete_image

        await delete_image(storage_key)
        raise
    return asset


async def get_lesson_image(
    session: AsyncSession, *, organization_id: uuid.UUID, asset_id: uuid.UUID
) -> Asset:
    asset = await session.get(Asset, asset_id)
    if asset is None or asset.organization_id != organization_id:
        raise NotFoundError("Image not found")
    return asset


async def _get_lesson_scoped(
    session: AsyncSession, *, organization_id: uuid.UUID, lesson_id: uuid.UUID
) -> Lesson:
    lesson = await session.get(Lesson, lesson_id)
    if lesson is None:
        raise NotFoundError("Lesson not found")
    if lesson.organization_id == organization_id:
        return lesson
    if lesson.workspace_id is not None:
        await get_workspace_access(
            session,
            organization_id=organization_id,
            workspace_id=lesson.workspace_id,
            permission="can_read",
        )
        return lesson
    raise NotFoundError("Lesson not found")


async def _get_or_create_draft_version(session: AsyncSession, lesson: Lesson) -> LessonVersion:
    """Editing a published lesson creates a new draft from the latest version."""
    result = await session.execute(
        select(LessonVersion)
        .where(LessonVersion.lesson_id == lesson.id, LessonVersion.status == "draft")
        .order_by(LessonVersion.version_number.desc())
        .limit(1)
    )
    draft = result.scalar_one_or_none()
    if draft is not None:
        return draft

    latest = await session.execute(
        select(LessonVersion)
        .where(LessonVersion.lesson_id == lesson.id)
        .order_by(LessonVersion.version_number.desc())
        .limit(1)
    )
    latest_version = latest.scalar_one_or_none()
    next_number = (latest_version.version_number + 1) if latest_version else 1

    draft = LessonVersion(
        lesson_id=lesson.id,
        version_number=next_number,
        status="draft",
        title=latest_version.title if latest_version else lesson.title,
        description=latest_version.description if latest_version else lesson.description,
    )
    session.add(draft)
    await session.flush()

    # Copy blocks from the latest published version into the new draft
    if latest_version is not None:
        blocks_result = await session.execute(
            select(Block).where(Block.lesson_version_id == latest_version.id)
        )
        for block in blocks_result.scalars():
            session.add(
                Block(
                    lesson_version_id=draft.id,
                    type=block.type,
                    position=block.position,
                    payload=dict(block.payload),
                )
            )
        await session.flush()
    return draft


async def create_lesson(
    session: AsyncSession,
    *,
    organization_id: uuid.UUID,
    actor_id: uuid.UUID,
    course_id: uuid.UUID,
    title: str,
    description: str | None = None,
    tags: list[str] | None = None,
    workspace_id: uuid.UUID | None = None,
) -> Lesson:
    course = await session.get(Course, course_id)
    if course is None:
        raise NotFoundError("Course not found")
    if course.organization_id == organization_id:
        pass
    elif course.workspace_id is not None:
        await get_workspace_access(
            session,
            organization_id=organization_id,
            workspace_id=course.workspace_id,
            permission="can_write",
        )
    else:
        raise NotFoundError("Course not found")

    if workspace_id is not None and course.workspace_id is not None and workspace_id != course.workspace_id:
        raise NotFoundError("Course not found")
    if workspace_id is not None:
        await get_workspace_access(
            session,
            organization_id=organization_id,
            workspace_id=workspace_id,
            permission="can_write",
        )

    lesson = Lesson(
        organization_id=organization_id,
        workspace_id=course.workspace_id or workspace_id,
        course_id=course_id,
        title=title,
        description=description,
        tags=[t.strip().lower() for t in (tags or []) if t.strip()],
        status="draft",
        created_by=actor_id,
    )
    session.add(lesson)
    await session.flush()
    session.add(
        LessonVersion(
            lesson_id=lesson.id,
            version_number=1,
            status="draft",
            title=title,
            description=description,
        )
    )
    await emit_event(
        session,
        event_type="lesson.created",
        aggregate_type="lesson",
        aggregate_id=lesson.id,
        actor_id=actor_id,
        organization_id=organization_id,
        workspace_id=lesson.workspace_id,
        payload={"title": title, "course_id": str(course_id)},
    )
    return lesson


async def list_lessons(
    session: AsyncSession,
    *,
    organization_id: uuid.UUID,
    limit: int,
    offset: int,
    include_drafts: bool = True,
) -> tuple[list[Lesson], int]:
    """List lessons in tenant context. Drafts are admin-only content (AC-04)."""
    visible_workspaces = await list_workspaces(session, organization_id=organization_id)
    workspace_ids = [ws.id for ws in visible_workspaces]
    if workspace_ids:
        conditions = [
            or_(
                Lesson.organization_id == organization_id,
                Lesson.workspace_id.in_(workspace_ids),
            )
        ]
    else:
        conditions = [Lesson.organization_id == organization_id]
    if not include_drafts:
        conditions.append(Lesson.status == "published")
    total_result = await session.execute(
        select(func.count()).select_from(Lesson).where(*conditions)
    )
    total = total_result.scalar_one()
    result = await session.execute(
        select(Lesson)
        .where(*conditions)
        .order_by(Lesson.created_at, Lesson.id)
        .limit(limit)
        .offset(offset)
    )
    return list(result.scalars()), total


async def get_lesson(
    session: AsyncSession, *, organization_id: uuid.UUID, lesson_id: uuid.UUID
) -> Lesson:
    return await _get_lesson_scoped(session, organization_id=organization_id, lesson_id=lesson_id)


async def update_lesson(
    session: AsyncSession,
    *,
    organization_id: uuid.UUID,
    actor_id: uuid.UUID,
    lesson_id: uuid.UUID,
    fields: dict[str, Any],
) -> Lesson:
    lesson = await _get_lesson_scoped(session, organization_id=organization_id, lesson_id=lesson_id)
    allowed = {"title", "description", "tags"}
    for key, value in fields.items():
        if key in allowed and value is not None:
            if key == "tags":
                value = [t.strip().lower() for t in value if t.strip()]
            setattr(lesson, key, value)
    # Keep the draft version metadata in sync: publish_lesson copies the
    # draft title/description back onto the lesson, so a stale draft would
    # silently revert these edits on the next publish.
    draft = await _get_or_create_draft_version(session, lesson)
    if fields.get("title"):
        draft.title = lesson.title
    if fields.get("description") is not None:
        draft.description = lesson.description
    await emit_event(
        session,
        event_type="lesson.updated",
        aggregate_type="lesson",
        aggregate_id=lesson.id,
        actor_id=actor_id,
        organization_id=organization_id,
        workspace_id=lesson.workspace_id,
        payload={"fields": sorted(k for k in fields if k in allowed)},
    )
    return lesson


async def add_block(
    session: AsyncSession,
    *,
    organization_id: uuid.UUID,
    actor_id: uuid.UUID,
    lesson_id: uuid.UUID,
    block_type: str,
    payload: dict[str, Any],
) -> Block:
    if block_type not in BLOCK_TYPES:
        raise ValidationError(
            "Unsupported block type",
            errors=[{"field": "type", "code": "UNSUPPORTED_BLOCK_TYPE"}],
        )
    lesson = await _get_lesson_scoped(session, organization_id=organization_id, lesson_id=lesson_id)
    draft = await _get_or_create_draft_version(session, lesson)

    max_pos = await session.execute(
        select(func.max(Block.position)).where(Block.lesson_version_id == draft.id)
    )
    next_position = (max_pos.scalar_one() or 0) + 1

    block = Block(
        lesson_version_id=draft.id,
        type=block_type,
        position=next_position,
        payload=validate_block_payload(block_type, payload),
    )
    session.add(block)
    await session.flush()
    await emit_event(
        session,
        event_type="lesson.updated",
        aggregate_type="lesson",
        aggregate_id=lesson.id,
        actor_id=actor_id,
        organization_id=organization_id,
        workspace_id=lesson.workspace_id,
        payload={"change": "block_added", "block_type": block_type},
    )
    return block


async def delete_block(
    session: AsyncSession,
    *,
    organization_id: uuid.UUID,
    actor_id: uuid.UUID,
    lesson_id: uuid.UUID,
    block_id: uuid.UUID,
) -> None:
    lesson = await _get_lesson_scoped(session, organization_id=organization_id, lesson_id=lesson_id)
    draft = await _get_or_create_draft_version(session, lesson)
    block = await session.get(Block, block_id)
    if block is None or block.lesson_version_id != draft.id:
        raise NotFoundError("Block not found")
    await session.delete(block)
    await session.flush()
    # Re-sequence positions to keep them dense
    blocks_result = await session.execute(
        select(Block)
        .where(Block.lesson_version_id == draft.id)
        .order_by(Block.position)
    )
    for index, remaining in enumerate(blocks_result.scalars(), start=1):
        remaining.position = index
    await session.flush()
    await emit_event(
        session,
        event_type="lesson.updated",
        aggregate_type="lesson",
        aggregate_id=lesson.id,
        actor_id=actor_id,
        organization_id=organization_id,
        workspace_id=lesson.workspace_id,
        payload={"change": "block_deleted", "block_id": str(block_id)},
    )


async def delete_lesson(
    session: AsyncSession,
    *,
    organization_id: uuid.UUID,
    actor_id: uuid.UUID,
    lesson_id: uuid.UUID,
) -> None:
    lesson = await _get_lesson_scoped(session, organization_id=organization_id, lesson_id=lesson_id)
    title = lesson.title
    await session.delete(lesson)
    await session.flush()
    await emit_event(
        session,
        event_type="lesson.deleted",
        aggregate_type="lesson",
        aggregate_id=lesson_id,
        actor_id=actor_id,
        organization_id=organization_id,
        workspace_id=lesson.workspace_id,
        payload={"title": title},
    )


async def publish_lesson(
    session: AsyncSession,
    *,
    organization_id: uuid.UUID,
    actor_id: uuid.UUID,
    lesson_id: uuid.UUID,
) -> LessonVersion:
    """Validate content and freeze an immutable published version."""
    lesson = await _get_lesson_scoped(session, organization_id=organization_id, lesson_id=lesson_id)

    # Look for an explicit draft first. If none exists, the latest version
    # is already published and immutable: publishing again without edits
    # must return it as-is instead of creating a spurious new version.
    draft_result = await session.execute(
        select(LessonVersion)
        .where(LessonVersion.lesson_id == lesson.id, LessonVersion.status == "draft")
        .order_by(LessonVersion.version_number.desc())
        .limit(1)
    )
    draft = draft_result.scalar_one_or_none()
    if draft is None:
        if lesson.current_version_id is not None:
            current = await session.get(LessonVersion, lesson.current_version_id)
            if current is not None and current.status == "published":
                return current
        draft = await _get_or_create_draft_version(session, lesson)

    if draft.status == "published":
        # Defensive guard: a published version is immutable (AC-04).
        return draft

    blocks_result = await session.execute(
        select(Block).where(Block.lesson_version_id == draft.id).order_by(Block.position)
    )
    blocks = list(blocks_result.scalars())
    if not blocks:
        raise ValidationError(
            "Cannot publish a lesson without blocks",
            errors=[{"field": "blocks", "code": "EMPTY_LESSON"}],
        )
    if not draft.title or not draft.title.strip():
        raise ValidationError(
            "Cannot publish a lesson without a title",
            errors=[{"field": "title", "code": "REQUIRED_FIELD_MISSING"}],
        )

    from app.infrastructure.db.base import utcnow

    draft.status = "published"
    draft.published_at = utcnow()
    draft.duration_seconds = lesson.duration_seconds or estimate_duration(
        [{"type": b.type, "payload": b.payload} for b in blocks]
    )

    lesson.status = "published"
    lesson.current_version_id = draft.id
    # Keep lesson metadata in sync with the published version
    lesson.title = draft.title
    if draft.description is not None:
        lesson.description = draft.description

    await emit_event(
        session,
        event_type="lesson.published",
        aggregate_type="lesson",
        aggregate_id=lesson.id,
        actor_id=actor_id,
        organization_id=organization_id,
        workspace_id=lesson.workspace_id,
        payload={"version_number": draft.version_number},
    )
    return draft


async def list_versions(
    session: AsyncSession, *, organization_id: uuid.UUID, lesson_id: uuid.UUID
) -> list[LessonVersion]:
    lesson = await _get_lesson_scoped(session, organization_id=organization_id, lesson_id=lesson_id)
    result = await session.execute(
        select(LessonVersion)
        .where(LessonVersion.lesson_id == lesson.id)
        .order_by(LessonVersion.version_number)
    )
    return list(result.scalars())


async def get_version(
    session: AsyncSession,
    *,
    organization_id: uuid.UUID,
    lesson_id: uuid.UUID,
    version_number: int,
) -> LessonVersion:
    lesson = await _get_lesson_scoped(session, organization_id=organization_id, lesson_id=lesson_id)
    result = await session.execute(
        select(LessonVersion)
        .where(
            LessonVersion.lesson_id == lesson.id,
            LessonVersion.version_number == version_number,
        )
        .options(selectinload(LessonVersion.blocks))
    )
    version = result.scalar_one_or_none()
    if version is None:
        raise NotFoundError("Version not found")
    return version
