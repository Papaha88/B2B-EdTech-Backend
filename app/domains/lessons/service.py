"""Lessons: immutable published versions, copy-on-write drafts, blocks, images, publishing, access rules."""

import hashlib
import uuid
from pathlib import Path
from typing import Any

import anyio
from sqlalchemy import exists, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.core.audit import record_action
from app.core.errors import ConflictError, NotFoundError, ValidationError, field_error
from app.core.events import emit_event
from app.core.permissions import CurrentUser, check_permission, get_workspace_access, require_permission
from app.db.base import AssignmentStatus, BlockType, LessonStatus, utcnow
from app.db.models import Asset, Assignment, Block, Course, Lesson, LessonVersion
from app.domains.lessons.blocks import estimate_duration, validate_block

LESSON_NOT_FOUND = "Lesson not found"


def normalize_tags(tags: list[str]) -> list[str]:
    seen: list[str] = []
    for tag in tags:
        t = tag.strip().lower()
        if t and t not in seen:
            seen.append(t[:64])
    return seen


# ------------------------------------------------------------------ access


async def _lesson_in_scope(session: AsyncSession, user: CurrentUser, lesson: Lesson, right: str) -> bool:
    if lesson.organization_id == user.organization_id:
        return True
    if lesson.workspace_id is None:
        return False
    try:
        await get_workspace_access(session, user.organization_id, lesson.workspace_id, right)  # type: ignore[arg-type]
    except NotFoundError:
        return False
    return True


async def is_assigned(session: AsyncSession, user: CurrentUser, lesson_id: uuid.UUID) -> bool:
    return bool(
        await session.scalar(
            select(
                exists().where(
                    Assignment.lesson_id == lesson_id,
                    Assignment.employee_id == user.id,
                    Assignment.organization_id == user.organization_id,
                )
            )
        )
    )


def can_manage_lessons(user: CurrentUser, lesson: Lesson) -> bool:
    own = lesson.organization_id == user.organization_id
    return check_permission(
        user,
        "lessons:manage",
        workspace_id=lesson.workspace_id,
        own_workspace=own or lesson.workspace_id is None,
    )


async def can_view(session: AsyncSession, user: CurrentUser, lesson: Lesson) -> bool:
    if not await _lesson_in_scope(session, user, lesson, "read"):
        return False
    if user.is_content_manager:
        return True
    if lesson.status != LessonStatus.published:
        return False
    if user.is_plain_employee:
        return await is_assigned(session, user, lesson.id)
    own = lesson.organization_id == user.organization_id
    return check_permission(
        user,
        "courses:read",
        workspace_id=lesson.workspace_id,
        own_workspace=own or lesson.workspace_id is None,
    ) or await is_assigned(session, user, lesson.id)


async def get_visible_lesson(session: AsyncSession, user: CurrentUser, lesson_id: uuid.UUID) -> Lesson:
    lesson = await session.get(Lesson, lesson_id)
    if lesson is None or not await can_view(session, user, lesson):
        raise NotFoundError(LESSON_NOT_FOUND)
    return lesson


async def get_manageable_lesson(
    session: AsyncSession,
    user: CurrentUser,
    lesson_id: uuid.UUID,
    *,
    permission: str = "lessons:manage",
    lock: bool = False,
) -> Lesson:
    stmt = select(Lesson).where(Lesson.id == lesson_id)
    if lock:
        stmt = stmt.with_for_update()
    lesson = await session.scalar(stmt)
    if lesson is None or not await _lesson_in_scope(session, user, lesson, "write"):
        raise NotFoundError(LESSON_NOT_FOUND)
    await require_permission(session, user, permission, workspace_id=lesson.workspace_id)
    return lesson


def sees_answer_keys(user: CurrentUser, lesson: Lesson) -> bool:
    """Content managers (admin, methodist, lessons:manage) see answer keys in the editor (§12.10)."""
    return user.is_content_manager or can_manage_lessons(user, lesson)


# ------------------------------------------------------------------ versions


async def latest_version(session: AsyncSession, lesson_id: uuid.UUID) -> LessonVersion | None:
    return await session.scalar(
        select(LessonVersion)
        .where(LessonVersion.lesson_id == lesson_id)
        .order_by(LessonVersion.version_number.desc())
        .limit(1)
    )


async def current_draft(session: AsyncSession, lesson_id: uuid.UUID) -> LessonVersion | None:
    return await session.scalar(
        select(LessonVersion)
        .where(LessonVersion.lesson_id == lesson_id, LessonVersion.status == LessonStatus.draft)
        .order_by(LessonVersion.version_number.desc())
        .limit(1)
    )


async def version_blocks(session: AsyncSession, version_id: uuid.UUID) -> list[Block]:
    return list(
        await session.scalars(
            select(Block).where(Block.lesson_version_id == version_id).order_by(Block.position, Block.id)
        )
    )


async def ensure_draft(session: AsyncSession, lesson: Lesson) -> LessonVersion:
    """Return the editable draft; copy the latest version (metadata + blocks) when none exists."""
    draft = await current_draft(session, lesson.id)
    if draft is not None:
        return draft
    source = await latest_version(session, lesson.id)
    number = (source.version_number + 1) if source else 1
    draft = LessonVersion(
        id=uuid.uuid4(),
        lesson_id=lesson.id,
        version_number=number,
        draft_revision=1,
        status=LessonStatus.draft,
        title=lesson.title,
        description=lesson.description,
        duration_seconds=lesson.duration_seconds,
        retry_on_incorrect=lesson.retry_on_incorrect,
    )
    session.add(draft)
    await session.flush()
    if source is not None:
        for block in await version_blocks(session, source.id):
            session.add(
                Block(
                    id=uuid.uuid4(),
                    lesson_version_id=draft.id,
                    type=block.type,
                    position=block.position,
                    payload=dict(block.payload),
                )
            )
        await session.flush()
    return draft


def lesson_event(
    session: AsyncSession, user: CurrentUser, lesson: Lesson, event_type: str, payload: dict[str, Any]
) -> None:
    emit_event(
        session,
        event_type,
        aggregate_type="lesson",
        aggregate_id=lesson.id,
        actor_id=user.id,
        organization_id=user.organization_id,
        workspace_id=lesson.workspace_id,
        payload={"lesson_id": lesson.id, **payload},
    )


def _audit(session: AsyncSession, user: CurrentUser, lesson: Lesson, action: str, **kwargs: Any) -> None:
    record_action(
        session,
        organization_id=user.organization_id,
        actor_id=user.id,
        action=action,
        target_type="lesson",
        target_id=lesson.id,
        workspace_id=lesson.workspace_id,
        **kwargs,
    )


# ------------------------------------------------------------------ CRUD


async def create_lesson(session: AsyncSession, user: CurrentUser, data: Any) -> tuple[Lesson, LessonVersion]:
    workspace_id = data.workspace_id
    course: Course | None = None
    if data.course_id:
        course = await session.get(Course, data.course_id)
        if course is None:
            raise NotFoundError("Course not found")
        if course.organization_id != user.organization_id:
            if course.workspace_id is None:
                raise NotFoundError("Course not found")
            try:
                await get_workspace_access(session, user.organization_id, course.workspace_id, "write")
            except NotFoundError:
                raise NotFoundError("Course not found") from None
        workspace_id = course.workspace_id  # lessons inherit the course workspace
    await require_permission(session, user, "lessons:manage", workspace_id=workspace_id)
    if workspace_id and course is None:
        await get_workspace_access(session, user.organization_id, workspace_id, "write")
    lesson = Lesson(
        id=uuid.uuid4(),
        organization_id=user.organization_id,
        workspace_id=workspace_id,
        course_id=course.id if course else None,
        title=data.title.strip(),
        description=data.description,
        tags=normalize_tags(data.tags),
        retry_on_incorrect=data.retry_on_incorrect,
        duration_seconds=data.duration_seconds,
        status=LessonStatus.draft,
        created_by=user.id,
    )
    session.add(lesson)
    await session.flush()
    version = await ensure_draft(session, lesson)
    lesson.current_version_id = version.id
    await session.flush()
    _audit(session, user, lesson, "lesson.created", changes={"title": lesson.title, "status": "draft"})
    lesson_event(
        session, user, lesson, "lesson.created", {"course_id": lesson.course_id, "version_number": 1}
    )
    return lesson, version


async def update_lesson(
    session: AsyncSession, user: CurrentUser, lesson_id: uuid.UUID, data: dict[str, Any]
) -> Lesson:
    lesson = await get_manageable_lesson(session, user, lesson_id, lock=True)
    draft = await ensure_draft(session, lesson)
    changed: list[str] = []
    for key in ("title", "description", "tags", "retry_on_incorrect", "duration_seconds"):
        if key not in data:
            continue
        value = data[key]
        if key == "title":
            if value is None:
                continue
            value = value.strip()
        if key == "tags":
            if value is None:
                continue
            value = normalize_tags(value)
        if key == "retry_on_incorrect" and value is None:
            continue
        if getattr(lesson, key) != value:
            setattr(lesson, key, value)
            changed.append(key)
        if key != "tags":
            setattr(draft, key, value)
    if changed:
        draft.draft_revision += 1
        await session.flush()
        _audit(
            session,
            user,
            lesson,
            "lesson.updated",
            changes={"title": lesson.title},
            metadata={"fields": changed},
        )
        lesson_event(
            session,
            user,
            lesson,
            "lesson.updated",
            {"fields": changed, "version_number": draft.version_number},
        )
    return lesson


async def delete_lesson(session: AsyncSession, user: CurrentUser, lesson_id: uuid.UUID) -> None:
    lesson = await get_manageable_lesson(session, user, lesson_id, lock=True)
    if lesson.organization_id != user.organization_id:
        raise NotFoundError(LESSON_NOT_FOUND)
    active = await session.scalar(
        select(func.count())
        .select_from(Assignment)
        .where(
            Assignment.lesson_id == lesson.id,
            Assignment.status.in_([AssignmentStatus.assigned, AssignmentStatus.in_progress]),
        )
    )
    if active:
        raise ConflictError(
            "Lesson has active assignments; revoke them first",
            errors=[field_error("lesson_id", "ACTIVE_ASSIGNMENTS")],
        )
    lesson.current_version_id = None
    await session.flush()
    await session.delete(lesson)
    await session.flush()
    _audit(session, user, lesson, "lesson.deleted", changes={"title": lesson.title})
    lesson_event(session, user, lesson, "lesson.deleted", {})


# ------------------------------------------------------------------ blocks


async def add_block(
    session: AsyncSession, user: CurrentUser, lesson_id: uuid.UUID, block_type: str, payload: Any
) -> Block:
    lesson = await get_manageable_lesson(session, user, lesson_id, lock=True)
    kind, normalized = validate_block(block_type, payload)
    if kind == "image":
        asset = await session.get(Asset, uuid.UUID(normalized["asset_id"]))
        if asset is None or asset.organization_id != lesson.organization_id:
            raise ValidationError.single("payload.asset_id", "INVALID_ASSET_ID", "Image asset not found")
    draft = await ensure_draft(session, lesson)
    max_pos = await session.scalar(
        select(func.max(Block.position)).where(Block.lesson_version_id == draft.id)
    )
    block = Block(
        id=uuid.uuid4(),
        lesson_version_id=draft.id,
        type=kind,
        position=(max_pos or 0) + 1,
        payload=normalized,
    )
    session.add(block)
    draft.draft_revision += 1
    await session.flush()
    _audit(
        session,
        user,
        lesson,
        "lesson.block_added",
        changes={"version": draft.version_number},
        metadata={"block_id": block.id, "block_type": kind},
    )
    lesson_event(
        session,
        user,
        lesson,
        "lesson.updated",
        {
            "fields": ["blocks"],
            "block_id": block.id,
            "block_type": kind,
            "version_number": draft.version_number,
        },
    )
    return block


async def reorder_blocks(
    session: AsyncSession,
    user: CurrentUser,
    lesson_id: uuid.UUID,
    block_ids: list[uuid.UUID],
    expected_version: int,
) -> tuple[list[Block], int]:
    lesson = await get_manageable_lesson(session, user, lesson_id, lock=True)
    draft = await ensure_draft(session, lesson)
    if draft.draft_revision != expected_version:
        raise ConflictError(
            "Draft version is stale",
            errors=[field_error("expected_version", "STALE_VERSION")],
            extra={"current_version": draft.draft_revision},
        )
    blocks = await version_blocks(session, draft.id)
    by_id = {b.id: b for b in blocks}
    if len(block_ids) != len(blocks) or set(block_ids) != set(by_id) or len(set(block_ids)) != len(block_ids):
        raise ValidationError(
            "block_ids must list every draft block exactly once",
            errors=[field_error("block_ids", "INVALID_BLOCK_ORDER")],
        )
    await session.execute(
        update(Block).where(Block.lesson_version_id == draft.id).values(position=-Block.position)
    )
    for index, block_id in enumerate(block_ids, start=1):
        await session.execute(update(Block).where(Block.id == block_id).values(position=index))
    draft.draft_revision += 1
    await session.flush()
    for block in blocks:
        await session.refresh(block, ["position"])
    _audit(
        session,
        user,
        lesson,
        "lesson.block_order_changed",
        changes={"version": draft.version_number},
        metadata={"block_ids": block_ids},
    )
    lesson_event(
        session,
        user,
        lesson,
        "lesson.block_order_changed",
        {"version_number": draft.version_number, "block_ids": block_ids},
    )
    return sorted(blocks, key=lambda b: b.position), draft.draft_revision


async def update_block(
    session: AsyncSession, user: CurrentUser, lesson_id: uuid.UUID, block_id: uuid.UUID, payload: Any
) -> Block:
    """Replace the payload of a draft block (same type, same position). Nothing is published."""
    lesson = await get_manageable_lesson(session, user, lesson_id, lock=True)
    draft = await ensure_draft(session, lesson)
    block = await session.scalar(
        select(Block).where(Block.id == block_id, Block.lesson_version_id == draft.id)
    )
    if block is None:
        raise NotFoundError("Block not found")
    kind, normalized = validate_block(block.type, payload)
    if kind == "image":
        asset = await session.get(Asset, uuid.UUID(normalized["asset_id"]))
        if asset is None or asset.organization_id != lesson.organization_id:
            raise ValidationError.single("payload.asset_id", "INVALID_ASSET_ID", "Image asset not found")
    block.payload = normalized
    draft.draft_revision += 1
    await session.flush()
    _audit(
        session,
        user,
        lesson,
        "lesson.block_updated",
        changes={"version": draft.version_number},
        metadata={"block_id": block.id, "block_type": kind},
    )
    lesson_event(
        session,
        user,
        lesson,
        "lesson.updated",
        {
            "fields": ["blocks"],
            "block_id": block.id,
            "block_type": kind,
            "version_number": draft.version_number,
        },
    )
    return block


async def delete_block(
    session: AsyncSession, user: CurrentUser, lesson_id: uuid.UUID, block_id: uuid.UUID
) -> None:
    lesson = await get_manageable_lesson(session, user, lesson_id, lock=True)
    draft = await ensure_draft(session, lesson)
    block = await session.scalar(
        select(Block).where(Block.id == block_id, Block.lesson_version_id == draft.id)
    )
    if block is None:
        raise NotFoundError("Block not found")
    await session.delete(block)
    draft.draft_revision += 1
    await session.flush()
    _audit(
        session,
        user,
        lesson,
        "lesson.block_deleted",
        changes={"version": draft.version_number},
        metadata={"block_id": block_id},
    )
    lesson_event(
        session,
        user,
        lesson,
        "lesson.updated",
        {"fields": ["blocks"], "block_id": block_id, "version_number": draft.version_number},
    )


# ------------------------------------------------------------------ publishing


async def publish_lesson(session: AsyncSession, user: CurrentUser, lesson_id: uuid.UUID) -> LessonVersion:
    lesson = await get_manageable_lesson(session, user, lesson_id, permission="lessons:publish", lock=True)
    draft = await current_draft(session, lesson.id)
    if draft is None:
        current = (
            await session.get(LessonVersion, lesson.current_version_id) if lesson.current_version_id else None
        )
        if current is not None and current.status == LessonStatus.published:
            return current
        raise ConflictError("Lesson has no draft to publish")
    blocks = await version_blocks(session, draft.id)
    if not blocks:
        raise ValidationError("Lesson has no blocks", errors=[field_error("blocks", "EMPTY_LESSON")])
    if not (draft.title or "").strip():
        raise ValidationError(
            "Lesson title is empty", errors=[field_error("title", "REQUIRED_FIELD_MISSING")]
        )
    await session.execute(
        update(LessonVersion)
        .where(LessonVersion.lesson_id == lesson.id, LessonVersion.status == LessonStatus.published)
        .values(status=LessonStatus.archived, updated_at=utcnow())
        .execution_options(synchronize_session="fetch")
    )
    await session.flush()
    draft.status = LessonStatus.published
    draft.published_at = utcnow()
    draft.duration_seconds = lesson.duration_seconds or estimate_duration(
        [(b.type, b.payload) for b in blocks]
    )
    lesson.status = LessonStatus.published
    lesson.current_version_id = draft.id
    lesson.title = draft.title
    lesson.description = draft.description
    lesson.retry_on_incorrect = draft.retry_on_incorrect
    await session.flush()
    _audit(
        session,
        user,
        lesson,
        "lesson.published",
        changes={"version": draft.version_number, "status": "published"},
    )
    lesson_event(
        session,
        user,
        lesson,
        "lesson.published",
        {"version_id": draft.id, "version_number": draft.version_number, "blocks_count": len(blocks)},
    )
    return draft


# ------------------------------------------------------------------ images

IMAGE_SIGNATURES: list[tuple[bytes, str, str]] = [
    (b"\x89PNG\r\n\x1a\n", "image/png", ".png"),
    (b"\xff\xd8\xff", "image/jpeg", ".jpg"),
    (b"GIF87a", "image/gif", ".gif"),
    (b"GIF89a", "image/gif", ".gif"),
]


def sniff_image(content: bytes) -> tuple[str, str] | None:
    for signature, mime, ext in IMAGE_SIGNATURES:
        if content.startswith(signature):
            return mime, ext
    if len(content) >= 12 and content[:4] == b"RIFF" and content[8:12] == b"WEBP":
        return "image/webp", ".webp"
    return None


def storage_root() -> Path:
    return Path(get_settings().lesson_image_storage_path)


async def upload_image(
    session: AsyncSession, user: CurrentUser, lesson_id: uuid.UUID, content: bytes | None
) -> Asset:
    settings = get_settings()
    lesson = await get_manageable_lesson(session, user, lesson_id)
    if content is None:
        raise ValidationError.single("file", "FILE_REQUIRED", "Image file is required")
    if not content:
        raise ValidationError.single("file", "EMPTY_FILE", "Image file is empty")
    if len(content) > settings.lesson_image_max_file_size_bytes:
        raise ValidationError.single("file", "FILE_TOO_LARGE", "Image file is too large")
    sniffed = sniff_image(content)
    if sniffed is None:
        raise ValidationError.single(
            "file", "UNSUPPORTED_IMAGE_FORMAT", "Only PNG, JPEG, GIF and WEBP are supported"
        )
    mime, ext = sniffed
    key = f"{uuid.uuid4().hex}{ext}"
    root = anyio.Path(storage_root())
    await root.mkdir(parents=True, exist_ok=True)
    target = root / key
    await target.write_bytes(content)
    try:
        asset = Asset(
            id=uuid.uuid4(),
            organization_id=lesson.organization_id,
            storage_key=key,
            mime_type=mime,
            size_bytes=len(content),
            checksum=hashlib.sha256(content).hexdigest(),
            uploaded_by=user.id,
        )
        session.add(asset)
        await session.flush()
    except Exception:
        await target.unlink(missing_ok=True)
        raise
    lesson_event(
        session, user, lesson, "lesson.image_uploaded", {"asset_id": asset.id, "size_bytes": len(content)}
    )
    return asset


async def get_image_for(session: AsyncSession, user: CurrentUser, asset_id: uuid.UUID) -> Asset:
    asset = await get_block_asset_for(session, user, asset_id, BlockType.image)
    if asset is None:
        raise NotFoundError("Image not found")
    return asset


async def get_block_asset_for(
    session: AsyncSession, user: CurrentUser, asset_id: uuid.UUID, block_type: BlockType
) -> Asset | None:
    """The asset if the user may see it: managers always, others through a published `block_type` block."""
    asset = await session.get(Asset, asset_id)
    if asset is None or asset.organization_id != user.organization_id:
        return None
    if user.is_admin or user.is_content_manager:
        return asset
    lessons = list(
        await session.scalars(
            select(Lesson)
            .join(LessonVersion, LessonVersion.lesson_id == Lesson.id)
            .join(Block, Block.lesson_version_id == LessonVersion.id)
            .where(
                Block.type == block_type,
                Block.payload["asset_id"].astext == str(asset_id),
                LessonVersion.status.in_([LessonStatus.published, LessonStatus.archived]),
                Lesson.status == LessonStatus.published,
            )
            .distinct()
        )
    )
    for lesson in lessons:
        if await can_view(session, user, lesson):
            return asset
    return None
