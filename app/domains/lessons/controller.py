"""Lessons, versions, blocks, images and semi-anonymous reviews."""

import uuid
from datetime import datetime
from typing import Annotated, Any

import anyio
import msgspec
from litestar import Controller, Request, Response, delete, get, patch, post
from litestar.datastructures import UploadFile
from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import ConflictError, ForbiddenError, NotFoundError, field_error
from app.core.events import emit_event
from app.core.permissions import CurrentUser
from app.core.schemas import Limit, NonEmptyStr255, Offset, OptText5000, Page, Schema
from app.db.base import AttemptStatus, LessonStatus, utcnow
from app.db.models import Assignment, Attempt, Block, Lesson, LessonReview, LessonVersion
from app.domains.courses.controller import content_read_filter
from app.domains.lessons import service
from app.domains.lessons.blocks import strip_answer_keys

Tag = Annotated[str, msgspec.Meta(max_length=64)]
Text5000 = Annotated[str, msgspec.Meta(max_length=5000)]


class LessonResponse(Schema, kw_only=True):
    id: uuid.UUID
    course_id: uuid.UUID | None
    workspace_id: uuid.UUID | None
    title: str
    description: str | None
    status: LessonStatus
    tags: list[str]
    duration_seconds: int | None
    retry_on_incorrect: bool
    current_version_id: uuid.UUID | None


class LessonCreate(Schema, kw_only=True):
    title: NonEmptyStr255
    course_id: uuid.UUID | None = None
    workspace_id: uuid.UUID | None = None
    description: OptText5000 = None
    tags: Annotated[list[Tag], msgspec.Meta(max_length=20)] = []
    retry_on_incorrect: bool = False
    duration_seconds: Annotated[int, msgspec.Meta(ge=1, le=86400)] | None = None


class LessonUpdate(Schema, kw_only=True):
    title: NonEmptyStr255 | None = None
    description: Text5000 | None | msgspec.UnsetType = msgspec.UNSET
    tags: Annotated[list[Tag], msgspec.Meta(max_length=20)] | None = None
    retry_on_incorrect: bool | None = None
    duration_seconds: Annotated[int, msgspec.Meta(ge=1, le=86400)] | None | msgspec.UnsetType = msgspec.UNSET


class BlockCreate(Schema, kw_only=True):
    type: Annotated[str, msgspec.Meta(min_length=1, max_length=32)]
    payload: dict[str, Any]


class BlockUpdate(Schema, kw_only=True):
    payload: dict[str, Any]


class BlockResponse(Schema, kw_only=True):
    id: uuid.UUID
    type: str
    position: int
    payload: dict[str, Any]


class BlockOrder(Schema, kw_only=True):
    block_ids: Annotated[list[uuid.UUID], msgspec.Meta(max_length=500)]
    expected_version: Annotated[int, msgspec.Meta(ge=1)]


class BlockOrderResponse(Schema, kw_only=True):
    blocks: list[BlockResponse]
    version: int


class ImageResponse(Schema, kw_only=True):
    id: uuid.UUID
    mime_type: str
    size_bytes: int
    checksum: str
    url: str


class LessonVersionResponse(Schema, kw_only=True):
    id: uuid.UUID
    version_number: int
    status: LessonStatus
    title: str
    published_at: datetime | None
    draft_revision: int
    retry_on_incorrect: bool


class LessonVersionDetail(LessonVersionResponse, kw_only=True):
    blocks: list[BlockResponse]


class ReviewCreate(Schema, kw_only=True):
    rating: Annotated[int, msgspec.Meta(ge=1, le=5)]
    comment: Text5000 | None = None


class ReviewResponse(Schema, forbid_unknown_fields=True, kw_only=True):
    """Semi-anonymous: author is never selected nor serialized."""

    id: uuid.UUID
    rating: int
    comment: str | None
    created_at: datetime
    updated_at: datetime


class ReviewSummary(Schema, kw_only=True):
    lesson_id: uuid.UUID
    average_rating: float | None
    total_reviews: int
    distribution: dict[str, int]


def to_lesson(lesson: Lesson) -> LessonResponse:
    return LessonResponse(
        id=lesson.id,
        course_id=lesson.course_id,
        workspace_id=lesson.workspace_id,
        title=lesson.title,
        description=lesson.description,
        status=lesson.status,
        tags=list(lesson.tags or []),
        duration_seconds=lesson.duration_seconds,
        retry_on_incorrect=lesson.retry_on_incorrect,
        current_version_id=lesson.current_version_id,
    )


def to_block(block: Block, *, with_keys: bool) -> BlockResponse:
    payload = dict(block.payload) if with_keys else strip_answer_keys(block.payload)
    return BlockResponse(id=block.id, type=block.type, position=block.position, payload=payload)


def to_version(v: LessonVersion) -> LessonVersionResponse:
    return LessonVersionResponse(
        id=v.id,
        version_number=v.version_number,
        status=v.status,
        title=v.title,
        published_at=v.published_at,
        draft_revision=v.draft_revision,
        retry_on_incorrect=v.retry_on_incorrect,
    )


def _present(data: Schema) -> dict[str, Any]:
    return {f: getattr(data, f) for f in data.__struct_fields__ if getattr(data, f) is not msgspec.UNSET}


async def _read_upload(request: Request[Any, Any, Any]) -> bytes | None:
    form = await request.form()
    upload = form.get("file")
    if isinstance(upload, UploadFile):
        return await upload.read()
    return None


class LessonController(Controller):
    path = "/lessons"
    tags = ["Lessons"]

    @get("/")
    async def list_lessons(
        self, db_session: AsyncSession, current_user: CurrentUser, limit: Limit = 20, offset: Offset = 0
    ) -> Page[LessonResponse]:
        if current_user.is_content_manager:
            stmt = select(Lesson).where(await content_read_filter(db_session, current_user, Lesson))
        elif current_user.is_plain_employee:
            assigned = select(Assignment.lesson_id).where(
                Assignment.employee_id == current_user.id,
                Assignment.organization_id == current_user.organization_id,
            )
            stmt = select(Lesson).where(Lesson.id.in_(assigned), Lesson.status == LessonStatus.published)
        else:
            clause = await content_read_filter(db_session, current_user, Lesson)
            stmt = select(Lesson).where(clause, Lesson.status == LessonStatus.published)
        total = await db_session.scalar(select(func.count()).select_from(stmt.subquery()))
        rows = await db_session.scalars(
            stmt.order_by(Lesson.created_at, Lesson.id).limit(limit).offset(offset)
        )
        return Page(
            items=[to_lesson(lesson) for lesson in rows], total=total or 0, limit=limit, offset=offset
        )

    @post("/")
    async def create(
        self, db_session: AsyncSession, current_user: CurrentUser, data: LessonCreate
    ) -> LessonResponse:
        lesson, _ = await service.create_lesson(db_session, current_user, data)
        return to_lesson(lesson)

    @get("/{lesson_id:uuid}")
    async def get_lesson(
        self, db_session: AsyncSession, current_user: CurrentUser, lesson_id: uuid.UUID
    ) -> LessonResponse:
        return to_lesson(await service.get_visible_lesson(db_session, current_user, lesson_id))

    @patch("/{lesson_id:uuid}")
    async def update(
        self, db_session: AsyncSession, current_user: CurrentUser, lesson_id: uuid.UUID, data: LessonUpdate
    ) -> LessonResponse:
        return to_lesson(await service.update_lesson(db_session, current_user, lesson_id, _present(data)))

    @delete("/{lesson_id:uuid}")
    async def remove(self, db_session: AsyncSession, current_user: CurrentUser, lesson_id: uuid.UUID) -> None:
        await service.delete_lesson(db_session, current_user, lesson_id)

    # ------------------------------------------------------------- blocks

    @post("/{lesson_id:uuid}/blocks")
    async def add_block(
        self, db_session: AsyncSession, current_user: CurrentUser, lesson_id: uuid.UUID, data: BlockCreate
    ) -> BlockResponse:
        block = await service.add_block(db_session, current_user, lesson_id, data.type, data.payload)
        return to_block(block, with_keys=True)

    @patch("/{lesson_id:uuid}/blocks/order")
    async def reorder(
        self, db_session: AsyncSession, current_user: CurrentUser, lesson_id: uuid.UUID, data: BlockOrder
    ) -> BlockOrderResponse:
        blocks, revision = await service.reorder_blocks(
            db_session, current_user, lesson_id, data.block_ids, data.expected_version
        )
        return BlockOrderResponse(blocks=[to_block(b, with_keys=True) for b in blocks], version=revision)

    @patch("/{lesson_id:uuid}/blocks/{block_id:uuid}")
    async def update_block(
        self,
        db_session: AsyncSession,
        current_user: CurrentUser,
        lesson_id: uuid.UUID,
        block_id: uuid.UUID,
        data: BlockUpdate,
    ) -> BlockResponse:
        """Replace the payload of a block in the draft (the type stays the same)."""
        block = await service.update_block(db_session, current_user, lesson_id, block_id, data.payload)
        return to_block(block, with_keys=True)

    @delete("/{lesson_id:uuid}/blocks/{block_id:uuid}")
    async def delete_block(
        self, db_session: AsyncSession, current_user: CurrentUser, lesson_id: uuid.UUID, block_id: uuid.UUID
    ) -> None:
        await service.delete_block(db_session, current_user, lesson_id, block_id)

    # ------------------------------------------------------------- images

    @post("/{lesson_id:uuid}/images")
    async def upload_image(
        self,
        db_session: AsyncSession,
        current_user: CurrentUser,
        lesson_id: uuid.UUID,
        request: Request[Any, Any, Any],
    ) -> ImageResponse:
        content = await _read_upload(request)
        asset = await service.upload_image(db_session, current_user, lesson_id, content)
        return ImageResponse(
            id=asset.id,
            mime_type=asset.mime_type,
            size_bytes=asset.size_bytes,
            checksum=asset.checksum,
            url=f"/api/v1/lessons/images/{asset.id}",
        )

    @get("/images/{asset_id:uuid}", media_type="application/octet-stream")
    async def get_image(
        self,
        db_session: AsyncSession,
        current_user: CurrentUser,
        asset_id: uuid.UUID,
        request: Request[Any, Any, Any],
    ) -> Response[bytes]:
        asset = await service.get_image_for(db_session, current_user, asset_id)
        etag = f'"{asset.checksum}"'
        headers = {"ETag": etag, "Cache-Control": "private, max-age=31536000, immutable"}
        if request.headers.get("if-none-match") == etag:
            return Response(content=b"", status_code=304, headers=headers)
        path = anyio.Path(service.storage_root() / asset.storage_key)
        if not await path.exists():
            raise NotFoundError("Image not found")
        return Response(content=await path.read_bytes(), media_type=asset.mime_type, headers=headers)

    # ------------------------------------------------------------- versions

    @post("/{lesson_id:uuid}/publish", status_code=200)
    async def publish(
        self, db_session: AsyncSession, current_user: CurrentUser, lesson_id: uuid.UUID
    ) -> LessonVersionResponse:
        return to_version(await service.publish_lesson(db_session, current_user, lesson_id))

    @get("/{lesson_id:uuid}/versions")
    async def versions(
        self, db_session: AsyncSession, current_user: CurrentUser, lesson_id: uuid.UUID
    ) -> list[LessonVersionResponse]:
        lesson = await db_session.get(Lesson, lesson_id)
        if lesson is None or not await service.can_view(db_session, current_user, lesson):
            raise NotFoundError(service.LESSON_NOT_FOUND)
        if not (current_user.is_content_manager or service.can_manage_lessons(current_user, lesson)):
            raise ForbiddenError("Insufficient permissions")
        rows = await db_session.scalars(
            select(LessonVersion)
            .where(LessonVersion.lesson_id == lesson.id)
            .order_by(LessonVersion.version_number)
        )
        return [to_version(v) for v in rows]

    @get("/{lesson_id:uuid}/versions/{version_number:int}")
    async def version_detail(
        self, db_session: AsyncSession, current_user: CurrentUser, lesson_id: uuid.UUID, version_number: int
    ) -> LessonVersionDetail:
        lesson = await db_session.get(Lesson, lesson_id)
        if lesson is None:
            raise NotFoundError(service.LESSON_NOT_FOUND)
        version = await db_session.scalar(
            select(LessonVersion).where(
                LessonVersion.lesson_id == lesson.id, LessonVersion.version_number == version_number
            )
        )
        if version is None:
            raise NotFoundError("Lesson version not found")
        manager = current_user.is_content_manager or service.can_manage_lessons(current_user, lesson)
        if manager:
            if not await service.can_view(db_session, current_user, lesson):
                raise NotFoundError(service.LESSON_NOT_FOUND)
        elif version.status == LessonStatus.draft:
            raise NotFoundError("Lesson version not found")
        elif current_user.is_plain_employee:
            assigned = await db_session.scalar(
                select(Assignment.id).where(
                    Assignment.employee_id == current_user.id,
                    Assignment.lesson_id == lesson.id,
                    Assignment.lesson_version_id == version.id,
                )
            )
            if assigned is None:
                raise NotFoundError("Lesson version not found")
        elif not await service.can_view(db_session, current_user, lesson):
            raise NotFoundError(service.LESSON_NOT_FOUND)
        with_keys = service.sees_answer_keys(current_user, lesson)
        blocks = await service.version_blocks(db_session, version.id)
        base = to_version(version)
        return LessonVersionDetail(
            **{f: getattr(base, f) for f in base.__struct_fields__},
            blocks=[to_block(b, with_keys=with_keys) for b in blocks],
        )

    # ------------------------------------------------------------- reviews

    @post("/{lesson_id:uuid}/review", status_code=200)
    async def submit_review(
        self, db_session: AsyncSession, current_user: CurrentUser, lesson_id: uuid.UUID, data: ReviewCreate
    ) -> ReviewResponse:
        lesson = await db_session.get(Lesson, lesson_id)
        if (
            lesson is None
            or lesson.organization_id != current_user.organization_id
            and not await service.can_view(db_session, current_user, lesson)
        ):
            raise NotFoundError(service.LESSON_NOT_FOUND)
        if lesson.status != LessonStatus.published:
            raise NotFoundError(service.LESSON_NOT_FOUND)
        completed_version = await db_session.scalar(
            select(Attempt.lesson_version_id)
            .join(Assignment, Assignment.id == Attempt.assignment_id)
            .where(
                Assignment.lesson_id == lesson.id,
                Attempt.employee_id == current_user.id,
                Attempt.status == AttemptStatus.completed,
            )
            .order_by(Attempt.completed_at.desc())
            .limit(1)
        )
        if completed_version is None:
            raise ConflictError(
                "Complete the lesson before reviewing it",
                errors=[field_error("lesson_id", "LESSON_NOT_COMPLETED")],
            )
        comment = (data.comment or "").strip() or None
        now = utcnow()
        stmt = (
            insert(LessonReview)
            .values(
                id=uuid.uuid4(),
                organization_id=current_user.organization_id,
                lesson_id=lesson.id,
                lesson_version_id=completed_version,
                employee_id=current_user.id,
                rating=data.rating,
                comment=comment,
                created_at=now,
                updated_at=now,
            )
            .on_conflict_do_update(
                index_elements=["lesson_id", "employee_id"],
                set_={
                    "rating": data.rating,
                    "comment": comment,
                    "lesson_version_id": completed_version,
                    "updated_at": now,
                },
            )
            .returning(
                LessonReview.id,
                LessonReview.rating,
                LessonReview.comment,
                LessonReview.created_at,
                LessonReview.updated_at,
            )
        )
        row = (await db_session.execute(stmt)).one()
        emit_event(
            db_session,
            "lesson.review_submitted",
            aggregate_type="lesson",
            aggregate_id=lesson.id,
            actor_id=current_user.id,
            organization_id=current_user.organization_id,
            workspace_id=lesson.workspace_id,
            payload={"lesson_id": lesson.id, "rating": data.rating, "has_comment": comment is not None},
        )
        return ReviewResponse(
            id=row.id,
            rating=row.rating,
            comment=row.comment,
            created_at=row.created_at,
            updated_at=row.updated_at,
        )

    async def _reviewable(self, session: AsyncSession, user: CurrentUser, lesson_id: uuid.UUID) -> Lesson:
        lesson = await session.get(Lesson, lesson_id)
        if lesson is None or lesson.organization_id != user.organization_id:
            raise NotFoundError(service.LESSON_NOT_FOUND)
        if lesson.status != LessonStatus.published and not user.is_content_manager:
            raise NotFoundError(service.LESSON_NOT_FOUND)
        return lesson

    @get("/{lesson_id:uuid}/reviews")
    async def reviews(
        self,
        db_session: AsyncSession,
        current_user: CurrentUser,
        lesson_id: uuid.UUID,
        limit: Limit = 20,
        offset: Offset = 0,
    ) -> Page[ReviewResponse]:
        lesson = await self._reviewable(db_session, current_user, lesson_id)
        base = select(
            LessonReview.id,
            LessonReview.rating,
            LessonReview.comment,
            LessonReview.created_at,
            LessonReview.updated_at,
        ).where(
            LessonReview.lesson_id == lesson.id, LessonReview.organization_id == current_user.organization_id
        )
        total = await db_session.scalar(select(func.count()).select_from(base.subquery()))
        rows = (
            await db_session.execute(
                base.order_by(LessonReview.created_at.desc(), LessonReview.id.desc())
                .limit(limit)
                .offset(offset)
            )
        ).all()
        return Page(
            items=[
                ReviewResponse(
                    id=r.id,
                    rating=r.rating,
                    comment=r.comment,
                    created_at=r.created_at,
                    updated_at=r.updated_at,
                )
                for r in rows
            ],
            total=total or 0,
            limit=limit,
            offset=offset,
        )

    @get("/{lesson_id:uuid}/reviews/summary")
    async def reviews_summary(
        self, db_session: AsyncSession, current_user: CurrentUser, lesson_id: uuid.UUID
    ) -> ReviewSummary:
        lesson = await self._reviewable(db_session, current_user, lesson_id)
        rows = (
            await db_session.execute(
                select(LessonReview.rating, func.count())
                .where(
                    LessonReview.lesson_id == lesson.id,
                    LessonReview.organization_id == current_user.organization_id,
                )
                .group_by(LessonReview.rating)
            )
        ).all()
        distribution = {str(i): 0 for i in range(1, 6)}
        total = 0
        weighted = 0
        for rating, count in rows:
            distribution[str(rating)] = count
            total += count
            weighted += rating * count
        return ReviewSummary(
            lesson_id=lesson.id,
            average_rating=round(weighted / total, 2) if total else None,
            total_reviews=total,
            distribution=distribution,
        )
