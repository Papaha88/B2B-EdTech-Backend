"""Lesson endpoints."""

from __future__ import annotations

import uuid
from typing import Annotated

from litestar import Controller, delete, get, patch, post
from litestar.connection import Request
from litestar.response import Response
from litestar.di import Provide
from litestar.params import Body, Parameter
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.dtos import (
    BlockRequest,
    BlockOrderRequest,
    BlockOrderResponse,
    BlockResponse,
    CreateLessonRequest,
    LessonResponse,
    LessonImageResponse,
    LessonVersionResponse,
    PaginatedLessons,
    PaginatedReviews,
    ReviewResponse,
    ReviewSummaryResponse,
    SubmitReviewRequest,
    UpdateLessonRequest,
)
from app.auth.guards import load_user
from app.auth.permissions import check_permission, effective_roles, grants_for, ROLE_PERMISSIONS
from app.infrastructure.db.engine import get_db_session
from app.lessons.models import Lesson, LessonVersion, Block
from app.lessons.service import (
    add_block,
    create_lesson,
    delete_block,
    delete_lesson,
    get_lesson,
    get_lesson_image,
    get_version,
    list_lessons,
    list_assigned_lessons,
    list_versions,
    publish_lesson,
    reorder_blocks,
    update_lesson,
    upload_lesson_image,
)
from app.infrastructure.config import get_settings
from app.lessons.storage import read_image
from app.lessons.validation import strip_correct_answers
from app.users.models import User


def _lesson_dto(lesson: Lesson) -> LessonResponse:
    return LessonResponse(
        id=lesson.id,
        course_id=lesson.course_id,
        workspace_id=lesson.workspace_id,
        title=lesson.title,
        description=lesson.description,
        status=lesson.status,
        tags=lesson.tags or [],
        duration_seconds=lesson.duration_seconds,
        retry_on_incorrect=lesson.retry_on_incorrect,
        current_version_id=lesson.current_version_id,
    )


class LessonsController(Controller):
    path = "/lessons"
    dependencies = {
        "session": Provide(get_db_session),
        "user": Provide(load_user),
    }
    tags = ["lessons"]

    @get()
    async def list(
        self,
        session: AsyncSession,
        user: User,
        limit: Annotated[int, Parameter(ge=1, le=100)] = 20,
        offset: Annotated[int, Parameter(ge=0)] = 0,
    ) -> PaginatedLessons:
        roles = await effective_roles(session, user)
        scoped_workspaces = None
        include_drafts = "admin" in roles or "methodist" in roles
        if "admin" not in roles and "methodist" not in roles and user.role_code == "employee":
            lessons, total = await list_assigned_lessons(session, organization_id=user.organization_id, employee_id=user.id, limit=limit, offset=offset)
            return PaginatedLessons(items=[_lesson_dto(lesson) for lesson in lessons], total=total, limit=limit, offset=offset)
        if "admin" not in roles and "methodist" not in roles:
            grants = await grants_for(session, user)
            scoped = [g for g in grants if "courses:read" in (set(g.permissions or ()) | ROLE_PERMISSIONS.get(g.role_code, set()))]
            if not scoped:
                from app.api.errors import AuthorizationError
                raise AuthorizationError("Published course access is not granted")
            scopes = {g.workspace_id for g in scoped}
            scoped_workspaces = [] if None in scopes else list(scopes)
        lessons, total = await list_lessons(session, organization_id=user.organization_id, limit=limit, offset=offset, include_drafts=include_drafts, workspace_ids=scoped_workspaces)
        return PaginatedLessons(
            items=[_lesson_dto(l) for l in lessons], total=total, limit=limit, offset=offset
        )

    @post()
    async def create(
        self,
        session: AsyncSession,
        user: User,
        data: Annotated[CreateLessonRequest, Body()],
    ) -> LessonResponse:
        await check_permission(session, user, "lessons:manage", workspace_id=data.workspace_id)
        lesson = await create_lesson(
            session,
            organization_id=user.organization_id,
            actor_id=user.id,
            course_id=data.course_id,
            title=data.title,
            description=data.description,
            tags=data.tags,
            workspace_id=data.workspace_id,
            retry_on_incorrect=data.retry_on_incorrect,
        )
        return _lesson_dto(lesson)

    @get("/{lesson_id:uuid}")
    async def get_one(
        self, session: AsyncSession, lesson_id: uuid.UUID, user: User
    ) -> LessonResponse:
        lesson = await get_lesson(session, organization_id=user.organization_id, lesson_id=lesson_id)
        if user.role_code == "employee":
            from sqlalchemy import select
            from app.assignments.models import Assignment
            assigned = await session.execute(select(Assignment.id).where(Assignment.organization_id == user.organization_id, Assignment.employee_id == user.id, Assignment.lesson_id == lesson.id).limit(1))
            if assigned.scalar_one_or_none() is None:
                from app.api.errors import NotFoundError
                raise NotFoundError("Lesson not found")
        elif user.role_code not in {"admin", "methodist"}:
            permission = "courses:read" if lesson.status == "published" else "lessons:manage"
            await check_permission(session, user, permission, workspace_id=lesson.workspace_id)
        if lesson.status != "published" and user.role_code not in {"admin", "methodist"}:
            from app.api.errors import NotFoundError
            raise NotFoundError("Lesson not found")
        return _lesson_dto(lesson)

    @patch("/{lesson_id:uuid}")
    async def update(
        self,
        session: AsyncSession,
        lesson_id: uuid.UUID,
        user: User,
        data: Annotated[UpdateLessonRequest, Body()],
    ) -> LessonResponse:
        lesson_scope = await get_lesson(session, organization_id=user.organization_id, lesson_id=lesson_id)
        await check_permission(session, user, "lessons:manage", workspace_id=lesson_scope.workspace_id)
        lesson = await update_lesson(
            session,
            organization_id=user.organization_id,
            actor_id=user.id,
            lesson_id=lesson_id,
            fields=data.model_dump(exclude_unset=True),
        )
        return _lesson_dto(lesson)

    @delete("/{lesson_id:uuid}")
    async def remove(
        self,
        session: AsyncSession,
        lesson_id: uuid.UUID,
        user: User,
    ) -> None:
        lesson_scope = await get_lesson(session, organization_id=user.organization_id, lesson_id=lesson_id)
        await check_permission(session, user, "lessons:manage", workspace_id=lesson_scope.workspace_id)
        await delete_lesson(
            session,
            organization_id=user.organization_id,
            actor_id=user.id,
            lesson_id=lesson_id,
        )

    @post("/{lesson_id:uuid}/blocks")
    async def add_block_endpoint(
        self,
        session: AsyncSession,
        lesson_id: uuid.UUID,
        user: User,
        data: Annotated[BlockRequest, Body()],
    ) -> BlockResponse:
        lesson_scope = await get_lesson(session, organization_id=user.organization_id, lesson_id=lesson_id)
        await check_permission(session, user, "lessons:manage", workspace_id=lesson_scope.workspace_id)
        block = await add_block(
            session,
            organization_id=user.organization_id,
            actor_id=user.id,
            lesson_id=lesson_id,
            block_type=data.type,
            payload=data.payload,
        )
        return BlockResponse.model_validate(block, from_attributes=True)

    @patch("/{lesson_id:uuid}/blocks/order")
    async def reorder_blocks_endpoint(
        self, session: AsyncSession, lesson_id: uuid.UUID, user: User,
        data: Annotated[BlockOrderRequest, Body()],
    ) -> BlockOrderResponse:
        lesson_scope = await get_lesson(session, organization_id=user.organization_id, lesson_id=lesson_id)
        await check_permission(session, user, "lessons:manage", workspace_id=lesson_scope.workspace_id)
        blocks, version = await reorder_blocks(session, organization_id=user.organization_id, actor_id=user.id, lesson_id=lesson_id, block_ids=data.block_ids, expected_version=data.expected_version)
        return BlockOrderResponse(blocks=[BlockResponse.model_validate(block, from_attributes=True) for block in blocks], version=version)

    @post("/{lesson_id:uuid}/images")
    async def upload_image(
        self,
        request: Request,
        session: AsyncSession,
        lesson_id: uuid.UUID,
        user: User,
    ) -> LessonImageResponse:
        lesson_scope = await get_lesson(session, organization_id=user.organization_id, lesson_id=lesson_id)
        await check_permission(session, user, "lessons:manage", workspace_id=lesson_scope.workspace_id)
        form = await request.form()
        upload = form.get("file")
        if upload is None or not hasattr(upload, "read"):
            from app.api.errors import ValidationError

            raise ValidationError(
                "Image file is required", errors=[{"field": "file", "code": "FILE_REQUIRED"}]
            )
        content = await upload.read(get_settings().lesson_image_max_file_size_bytes + 1)
        if not content:
            from app.api.errors import ValidationError

            raise ValidationError(
                "Image file is empty", errors=[{"field": "file", "code": "EMPTY_FILE"}]
            )
        if len(content) > get_settings().lesson_image_max_file_size_bytes:
            from app.api.errors import ValidationError

            raise ValidationError(
                "Image file is too large", errors=[{"field": "file", "code": "FILE_TOO_LARGE"}]
            )
        asset = await upload_lesson_image(
            session,
            organization_id=user.organization_id,
            actor_id=user.id,
            lesson_id=lesson_id,
            content=content,
        )
        return LessonImageResponse(
            id=asset.id,
            mime_type=asset.mime_type,
            size_bytes=asset.size_bytes,
            checksum=asset.checksum,
            url=f"/api/v1/lessons/images/{asset.id}",
        )

    @get("/images/{asset_id:uuid}")
    async def get_image(
        self, request: Request, session: AsyncSession, asset_id: uuid.UUID, user: User
    ) -> Response[bytes]:
        asset = await get_lesson_image(session, organization_id=user.organization_id, asset_id=asset_id)
        if user.role_code != "admin":
            from sqlalchemy import select
            from app.assignments.models import Assignment
            references = list((await session.execute(select(Lesson.id, Lesson.workspace_id).join(LessonVersion, LessonVersion.lesson_id == Lesson.id).join(Block, Block.lesson_version_id == LessonVersion.id).where(Lesson.organization_id == user.organization_id, Lesson.status == "published", LessonVersion.status.in_(("published", "archived")), Block.payload["asset_id"].as_string() == str(asset_id)))).all())
            allowed = False
            for referenced_lesson_id, workspace_id in references:
                if user.role_code == "employee":
                    assigned = await session.execute(select(Assignment.id).where(Assignment.organization_id == user.organization_id, Assignment.employee_id == user.id, Assignment.lesson_id == referenced_lesson_id).limit(1))
                    allowed = assigned.scalar_one_or_none() is not None
                elif user.role_code == "methodist":
                    allowed = True
                else:
                    from app.api.errors import AuthorizationError
                    try:
                        await check_permission(session, user, "courses:read", workspace_id=workspace_id)
                    except AuthorizationError:
                        continue
                    allowed = True
                if allowed:
                    break
            if not allowed:
                from app.api.errors import NotFoundError
                raise NotFoundError("Image not found")
        # An asset never changes (new upload = new id), so it is safe to keep for good —
        # the offline cache relies on this. Access was checked above; the checksum is the ETag.
        etag = f'"{asset.checksum}"'
        headers = {
            "Cache-Control": "private, max-age=31536000, immutable",
            "ETag": etag,
            "X-Content-Type-Options": "nosniff",
        }
        sent = [t.strip().removeprefix("W/") for t in request.headers.get("if-none-match", "").split(",")]
        if etag in sent:
            return Response(content=None, status_code=304, headers=headers)
        return Response(
            content=await read_image(asset.storage_key),
            media_type=asset.mime_type,
            headers=headers,
        )

    @delete("/{lesson_id:uuid}/blocks/{block_id:uuid}")
    async def remove_block(
        self,
        session: AsyncSession,
        lesson_id: uuid.UUID,
        block_id: uuid.UUID,
        user: User,
    ) -> None:
        lesson_scope = await get_lesson(session, organization_id=user.organization_id, lesson_id=lesson_id)
        await check_permission(session, user, "lessons:manage", workspace_id=lesson_scope.workspace_id)
        await delete_block(
            session,
            organization_id=user.organization_id,
            actor_id=user.id,
            lesson_id=lesson_id,
            block_id=block_id,
        )

    @post("/{lesson_id:uuid}/publish")
    async def publish(
        self, session: AsyncSession, lesson_id: uuid.UUID, user: User
    ) -> LessonVersionResponse:
        lesson_scope = await get_lesson(session, organization_id=user.organization_id, lesson_id=lesson_id)
        await check_permission(session, user, "lessons:publish", workspace_id=lesson_scope.workspace_id)
        version = await publish_lesson(
            session,
            organization_id=user.organization_id,
            actor_id=user.id,
            lesson_id=lesson_id,
        )
        return LessonVersionResponse.model_validate(version, from_attributes=True)

    @get("/{lesson_id:uuid}/versions")
    async def versions(
        self, session: AsyncSession, lesson_id: uuid.UUID, user: User
    ) -> list[LessonVersionResponse]:
        lesson = await get_lesson(session, organization_id=user.organization_id, lesson_id=lesson_id)
        if user.role_code not in {"admin", "methodist"}:
            await check_permission(session, user, "lessons:manage", workspace_id=lesson.workspace_id)
        versions = await list_versions(
            session, organization_id=user.organization_id, lesson_id=lesson_id
        )
        return [LessonVersionResponse.model_validate(v, from_attributes=True) for v in versions]

    @get("/{lesson_id:uuid}/versions/{version_number:int}")
    async def get_version_endpoint(
        self,
        session: AsyncSession,
        lesson_id: uuid.UUID,
        version_number: int,
        user: User,
    ) -> dict:
        version = await get_version(
            session,
            organization_id=user.organization_id,
            lesson_id=lesson_id,
            version_number=version_number,
        )
        user_is_admin = user.role_code == "admin"
        if user.role_code == "employee":
            from sqlalchemy import select
            from app.assignments.models import Assignment
            assigned = await session.execute(select(Assignment.id).where(Assignment.organization_id == user.organization_id, Assignment.employee_id == user.id, Assignment.lesson_version_id == version.id).limit(1))
            if assigned.scalar_one_or_none() is None:
                from app.api.errors import NotFoundError
                raise NotFoundError("Version not found")
        elif user.role_code not in {"admin", "methodist"}:
            permission = "lessons:manage" if version.status == "draft" else "courses:read"
            lesson = await get_lesson(session, organization_id=user.organization_id, lesson_id=lesson_id)
            await check_permission(session, user, permission, workspace_id=lesson.workspace_id)
        # Draft snapshots remain unavailable to learners; archived versions are
        # accessible to employees who have assignments pinned to them.
        if version.status == "draft" and user.role_code not in {"admin", "methodist"}:
            from app.api.errors import NotFoundError

            raise NotFoundError("Version not found")
        return {
            "id": str(version.id),
            "version_number": version.version_number,
            "draft_revision": version.draft_revision,
            "status": version.status,
            "title": version.title,
            "published_at": version.published_at.isoformat() if version.published_at else None,
            "retry_on_incorrect": version.retry_on_incorrect,
            "blocks": [
                {
                    "id": str(b.id),
                    "type": b.type,
                    "position": b.position,
                    "payload": b.payload
                    if user_is_admin
                    else strip_correct_answers(b.payload, b.type),
                }
                for b in version.blocks
            ],
        }

    # --- Reviews ---

    @post("/{lesson_id:uuid}/review")
    async def submit_review_endpoint(
        self,
        session: AsyncSession,
        lesson_id: uuid.UUID,
        user: User,
        data: Annotated[SubmitReviewRequest, Body()],
    ) -> ReviewResponse:
        from app.reviews.service import submit_review

        review = await submit_review(
            session,
            organization_id=user.organization_id,
            employee_id=user.id,
            lesson_id=lesson_id,
            rating=data.rating,
            comment=data.comment,
        )
        return ReviewResponse(
            id=str(review.id),
            rating=review.rating,
            comment=review.comment,
            created_at=review.created_at.isoformat() if review.created_at else None,
            updated_at=review.updated_at.isoformat() if review.updated_at else None,
        )

    @get("/{lesson_id:uuid}/reviews")
    async def list_reviews(
        self,
        session: AsyncSession,
        lesson_id: uuid.UUID,
        user: User,
        limit: Annotated[int, Parameter(ge=1, le=100)] = 20,
        offset: Annotated[int, Parameter(ge=0)] = 0,
    ) -> PaginatedReviews:
        from app.reviews.service import list_lesson_reviews

        # Reviews are only visible for published lessons (or to admin/methodist).
        lesson = await get_lesson(session, organization_id=user.organization_id, lesson_id=lesson_id)
        if lesson.status != "published" and user.role_code not in {"admin", "methodist"}:
            from app.api.errors import NotFoundError
            raise NotFoundError("Lesson not found")

        items, total = await list_lesson_reviews(
            session,
            organization_id=user.organization_id,
            lesson_id=lesson_id,
            limit=limit,
            offset=offset,
        )
        return PaginatedReviews(
            items=[ReviewResponse(**item) for item in items],
            total=total,
            limit=limit,
            offset=offset,
        )

    @get("/{lesson_id:uuid}/reviews/summary")
    async def review_summary(
        self,
        session: AsyncSession,
        lesson_id: uuid.UUID,
        user: User,
    ) -> ReviewSummaryResponse:
        from app.reviews.service import get_review_summary

        lesson = await get_lesson(session, organization_id=user.organization_id, lesson_id=lesson_id)
        if lesson.status != "published" and user.role_code not in {"admin", "methodist"}:
            from app.api.errors import NotFoundError
            raise NotFoundError("Lesson not found")

        summary = await get_review_summary(
            session,
            organization_id=user.organization_id,
            lesson_id=lesson_id,
        )
        return ReviewSummaryResponse(**summary)
