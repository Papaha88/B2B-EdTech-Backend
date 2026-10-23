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

BLOCK_TYPES = {"text", "image", "video_link", "question_single", "question_multiple", "question_matching", "definition_card"}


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
    lesson = (await session.execute(select(Lesson).where(Lesson.id == lesson.id).with_for_update())).scalar_one()
    result = await session.execute(
        select(LessonVersion)
        .where(LessonVersion.lesson_id == lesson.id, LessonVersion.status == "draft")
        .order_by(LessonVersion.version_number.desc())
        .limit(1)
        .with_for_update()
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
        retry_on_incorrect=latest_version.retry_on_incorrect if latest_version else lesson.retry_on_incorrect,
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
    title: str,
    course_id: uuid.UUID | None = None,
    description: str | None = None,
    tags: list[str] | None = None,
    workspace_id: uuid.UUID | None = None,
    retry_on_incorrect: bool = False,
) -> Lesson:
    resolved_workspace_id = workspace_id

    if course_id is not None:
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
        # Inherit the course workspace when the caller did not pass one.
        resolved_workspace_id = course.workspace_id or workspace_id
    else:
        # Standalone lesson (no course): still validate workspace access if one was given.
        if workspace_id is not None:
            await get_workspace_access(
                session,
                organization_id=organization_id,
                workspace_id=workspace_id,
                permission="can_write",
            )

    lesson = Lesson(
        organization_id=organization_id,
        workspace_id=resolved_workspace_id,
        course_id=course_id,
        title=title,
        description=description,
        tags=[t.strip().lower() for t in (tags or []) if t.strip()],
        status="draft",
        created_by=actor_id,
        retry_on_incorrect=retry_on_incorrect,
    )
    session.add(lesson)
    await session.flush()
    from app.audit.service import record_action
    await record_action(session, organization_id=organization_id, actor_id=actor_id, action="lesson.created", target_type="lesson", target_id=lesson.id, workspace_id=lesson.workspace_id, changes={"title": title})
    session.add(
        LessonVersion(
            lesson_id=lesson.id,
            version_number=1,
            status="draft",
            title=title,
            description=description,
            retry_on_incorrect=retry_on_incorrect,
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
    workspace_ids: list[uuid.UUID] | None = None,
) -> tuple[list[Lesson], int]:
    """List tenant lessons within the caller's explicitly selected workspaces."""
    scoped_workspace_ids = workspace_ids
    visible_workspaces = await list_workspaces(session, organization_id=organization_id)
    visible_workspace_ids = [ws.id for ws in visible_workspaces]
    if scoped_workspace_ids is not None:
        visibility = [Lesson.organization_id == organization_id] if not scoped_workspace_ids else [Lesson.workspace_id.in_(scoped_workspace_ids)]
        conditions = [or_(*visibility)]
    else:
        visibility = [Lesson.organization_id == organization_id]
        if visible_workspace_ids:
            visibility.append(Lesson.workspace_id.in_(visible_workspace_ids))
        conditions = [or_(*visibility)]
    if not include_drafts:
        conditions.append(Lesson.status == "published")
    total = (await session.execute(select(func.count()).select_from(Lesson).where(*conditions))).scalar_one()
    result = await session.execute(select(Lesson).where(*conditions).order_by(Lesson.created_at, Lesson.id).limit(limit).offset(offset))
    return list(result.scalars()), total

async def list_assigned_lessons(
    session: AsyncSession, *, organization_id: uuid.UUID, employee_id: uuid.UUID, limit: int, offset: int
) -> tuple[list[Lesson], int]:
    from app.assignments.models import Assignment
    conditions = [Assignment.organization_id == organization_id, Assignment.employee_id == employee_id, Lesson.organization_id == organization_id, Lesson.status == "published"]
    count = (await session.execute(select(func.count(func.distinct(Lesson.id))).select_from(Assignment).join(Lesson, Assignment.lesson_id == Lesson.id).where(*conditions))).scalar_one()
    result = await session.execute(select(Lesson).join(Assignment, Assignment.lesson_id == Lesson.id).where(*conditions).group_by(Lesson.id).order_by(Lesson.created_at, Lesson.id).limit(limit).offset(offset))
    return list(result.scalars()), count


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
    allowed = {"title", "description", "tags", "retry_on_incorrect"}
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
    if fields.get("retry_on_incorrect") is not None:
        draft.retry_on_incorrect = lesson.retry_on_incorrect
    draft.draft_revision += 1
    from app.audit.service import record_action
    await record_action(session, organization_id=organization_id, actor_id=actor_id, action="lesson.updated", target_type="lesson", target_id=lesson.id, workspace_id=lesson.workspace_id, changes={"title": lesson.title} if "title" in fields else {})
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
    draft.draft_revision += 1
    await session.flush()
    from app.audit.service import record_action
    await record_action(session, organization_id=organization_id, actor_id=actor_id, action="lesson.block_added", target_type="lesson", target_id=lesson.id, workspace_id=lesson.workspace_id, changes={"version": draft.draft_revision})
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


async def update_block(
    session: AsyncSession,
    *,
    organization_id: uuid.UUID,
    actor_id: uuid.UUID,
    lesson_id: uuid.UUID,
    block_id: uuid.UUID,
    payload: dict[str, Any],
    expected_payload: dict[str, Any] | None = None,
) -> Block:
    """Replace a block's payload in the lesson draft (block type is kept).

    ``block_id`` may belong to any version of the lesson (the editor often
    looks at the published one); it is mapped to the draft block at the same
    position. ``expected_payload`` rejects the change when the block no longer
    holds the content the caller based its edit on.
    """
    lesson = await _get_lesson_scoped(session, organization_id=organization_id, lesson_id=lesson_id)
    source = await session.get(Block, block_id)
    source_version = await session.get(LessonVersion, source.lesson_version_id) if source else None
    if source is None or source_version is None or source_version.lesson_id != lesson.id:
        raise NotFoundError("Block not found")

    draft = await _get_or_create_draft_version(session, lesson)
    if source.lesson_version_id == draft.id:
        target = source
    else:
        target = (
            await session.execute(
                select(Block).where(
                    Block.lesson_version_id == draft.id, Block.position == source.position
                )
            )
        ).scalar_one_or_none()
        if target is None or target.type != source.type:
            raise ConflictError("Block no longer exists in the draft")
    if expected_payload is not None and target.payload != expected_payload:
        raise ConflictError("Block changed since it was read")

    target.payload = validate_block_payload(target.type, payload)
    draft.draft_revision += 1
    await session.flush()
    from app.audit.service import record_action
    await record_action(session, organization_id=organization_id, actor_id=actor_id, action="lesson.block_updated", target_type="lesson", target_id=lesson.id, workspace_id=lesson.workspace_id, changes={"version": draft.draft_revision})
    await emit_event(
        session,
        event_type="lesson.updated",
        aggregate_type="lesson",
        aggregate_id=lesson.id,
        actor_id=actor_id,
        organization_id=organization_id,
        workspace_id=lesson.workspace_id,
        payload={"change": "block_updated", "block_id": str(target.id)},
    )
    return target


async def reorder_blocks(
    session: AsyncSession, *, organization_id: uuid.UUID, actor_id: uuid.UUID,
    lesson_id: uuid.UUID, block_ids: list[uuid.UUID], expected_version: int,
) -> tuple[list[Block], int]:
    lesson = await _get_lesson_scoped(session, organization_id=organization_id, lesson_id=lesson_id)
    draft = await _get_or_create_draft_version(session, lesson)
    draft = (await session.execute(select(LessonVersion).where(LessonVersion.id == draft.id).with_for_update())).scalar_one()
    if draft.draft_revision != expected_version:
        raise ConflictError("Draft version is stale")
    result = await session.execute(select(Block).where(Block.lesson_version_id == draft.id).order_by(Block.position))
    blocks = list(result.scalars())
    current_ids = {block.id for block in blocks}
    if len(block_ids) != len(set(block_ids)) or set(block_ids) != current_ids:
        raise ValidationError("block_ids must contain every draft block exactly once", errors=[{"field": "block_ids", "code": "INVALID_BLOCK_ORDER"}])
    by_id = {block.id: block for block in blocks}
    for index, block in enumerate(blocks, start=1):
        block.position = len(blocks) + index
    await session.flush()
    for position, block_id in enumerate(block_ids, start=1):
        by_id[block_id].position = position
    draft.draft_revision += 1
    await session.flush()
    from app.audit.service import record_action
    await record_action(session, organization_id=organization_id, actor_id=actor_id, action="lesson.block_order_changed", target_type="lesson", target_id=lesson.id, workspace_id=lesson.workspace_id, changes={"version": draft.draft_revision})
    await emit_event(session, event_type="lesson.block_order_changed", aggregate_type="lesson", aggregate_id=lesson.id, actor_id=actor_id, organization_id=organization_id, workspace_id=lesson.workspace_id, payload={"version_number": draft.version_number, "block_ids": [str(i) for i in block_ids]})
    return [by_id[block_id] for block_id in block_ids], draft.draft_revision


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
    draft.draft_revision += 1
    await session.flush()
    from app.audit.service import record_action
    await record_action(session, organization_id=organization_id, actor_id=actor_id, action="lesson.block_deleted", target_type="lesson", target_id=lesson.id, workspace_id=lesson.workspace_id, changes={"version": draft.draft_revision})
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

    # Guard: cannot delete a lesson with active assignments (cascade would
    # destroy employee progress). Revoking assignments first is required.
    from app.assignments.models import Assignment

    active_count = (
        await session.execute(
            select(func.count())
            .select_from(Assignment)
            .where(
                Assignment.lesson_id == lesson_id,
                Assignment.organization_id == organization_id,
                Assignment.status.in_(["assigned", "in_progress"]),
            )
        )
    ).scalar_one()
    if active_count > 0:
        raise ConflictError(
            f"Cannot delete a lesson with {active_count} active assignment(s); "
            "revoke them first",
            errors=[{"field": "lesson_id", "code": "ACTIVE_ASSIGNMENTS"}],
        )

    title = lesson.title
    await session.delete(lesson)
    await session.flush()
    from app.audit.service import record_action
    await record_action(session, organization_id=organization_id, actor_id=actor_id, action="lesson.deleted", target_type="lesson", target_id=lesson_id, workspace_id=lesson.workspace_id, changes={"title": title})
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
    lesson = (await session.execute(select(Lesson).where(Lesson.id == lesson.id).with_for_update())).scalar_one()

    # Look for an explicit draft first. If none exists, the latest version
    # is already published and immutable: publishing again without edits
    # must return it as-is instead of creating a spurious new version.
    draft_result = await session.execute(
        select(LessonVersion)
        .where(LessonVersion.lesson_id == lesson.id, LessonVersion.status == "draft")
        .order_by(LessonVersion.version_number.desc())
        .limit(1)
        .with_for_update()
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

    # Archive the previously published version (if any) so that only one
    # version per lesson has status='published' at any time.
    if lesson.current_version_id is not None:
        previous = await session.get(LessonVersion, lesson.current_version_id)
        if previous is not None and previous.status == "published" and previous.id != draft.id:
            previous.status = "archived"
            # Flush the archiving BEFORE setting the new version to 'published',
            # so the partial unique index (uq_lesson_version_one_published) is
            # not violated by two concurrent 'published' rows.
            await session.flush()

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
    lesson.retry_on_incorrect = draft.retry_on_incorrect

    from app.audit.service import record_action
    await record_action(session, organization_id=organization_id, actor_id=actor_id, action="lesson.published", target_type="lesson", target_id=lesson.id, workspace_id=lesson.workspace_id, changes={"version": draft.version_number, "title": lesson.title})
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
