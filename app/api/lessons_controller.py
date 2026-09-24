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
    BlockResponse,
    CreateLessonRequest,
    LessonResponse,
    LessonImageResponse,
    LessonVersionResponse,
    PaginatedLessons,
    UpdateLessonRequest,
)
from app.auth.guards import load_user, require_admin
from app.infrastructure.db.engine import get_db_session
from app.lessons.models import Lesson
from app.lessons.service import (
    add_block,
    create_lesson,
    delete_block,
    delete_lesson,
    get_lesson,
    get_lesson_image,
    get_version,
    list_lessons,
    list_versions,
    publish_lesson,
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
        current_version_id=lesson.current_version_id,
    )


class LessonsController(Controller):
    path = "/lessons"
    dependencies = {
        "session": Provide(get_db_session),
        "user": Provide(load_user),
        "_admin": Provide(require_admin),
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
        # Drafts are admin-only content (AC-04): employees see published lessons
        lessons, total = await list_lessons(
            session,
            organization_id=user.organization_id,
            limit=limit,
            offset=offset,
            include_drafts=user.role_code == "admin",
        )
        return PaginatedLessons(
            items=[_lesson_dto(l) for l in lessons], total=total, limit=limit, offset=offset
        )

    @post()
    async def create(
        self,
        session: AsyncSession,
        user: User,
        data: Annotated[CreateLessonRequest, Body()],
        _admin: None = None,
    ) -> LessonResponse:
        lesson = await create_lesson(
            session,
            organization_id=user.organization_id,
            actor_id=user.id,
            course_id=data.course_id,
            title=data.title,
            description=data.description,
            tags=data.tags,
            workspace_id=data.workspace_id,
        )
        return _lesson_dto(lesson)

    @get("/{lesson_id:uuid}")
    async def get_one(
        self, session: AsyncSession, lesson_id: uuid.UUID, user: User
    ) -> LessonResponse:
        lesson = await get_lesson(
            session, organization_id=user.organization_id, lesson_id=lesson_id
        )
        # Drafts are admin-only content (AC-04): employees get a uniform 404
        if lesson.status != "published" and user.role_code != "admin":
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
        _admin: None = None,
    ) -> LessonResponse:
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
        _admin: None = None,
    ) -> None:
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
        _admin: None = None,
    ) -> BlockResponse:
        block = await add_block(
            session,
            organization_id=user.organization_id,
            actor_id=user.id,
            lesson_id=lesson_id,
            block_type=data.type,
            payload=data.payload,
        )
        return BlockResponse.model_validate(block, from_attributes=True)

    @post("/{lesson_id:uuid}/images")
    async def upload_image(
        self,
        request: Request,
        session: AsyncSession,
        lesson_id: uuid.UUID,
        user: User,
        _admin: None = None,
    ) -> LessonImageResponse:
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
        self, session: AsyncSession, asset_id: uuid.UUID, user: User
    ) -> Response[bytes]:
        asset = await get_lesson_image(
            session, organization_id=user.organization_id, asset_id=asset_id
        )
        return Response(
            content=await read_image(asset.storage_key),
            media_type=asset.mime_type,
            headers={"Cache-Control": "private, max-age=3600", "X-Content-Type-Options": "nosniff"},
        )

    @delete("/{lesson_id:uuid}/blocks/{block_id:uuid}")
    async def remove_block(
        self,
        session: AsyncSession,
        lesson_id: uuid.UUID,
        block_id: uuid.UUID,
        user: User,
        _admin: None = None,
    ) -> None:
        await delete_block(
            session,
            organization_id=user.organization_id,
            actor_id=user.id,
            lesson_id=lesson_id,
            block_id=block_id,
        )

    @post("/{lesson_id:uuid}/publish")
    async def publish(
        self, session: AsyncSession, lesson_id: uuid.UUID, user: User, _admin: None = None
    ) -> LessonVersionResponse:
        version = await publish_lesson(
            session,
            organization_id=user.organization_id,
            actor_id=user.id,
            lesson_id=lesson_id,
        )
        return LessonVersionResponse.model_validate(version, from_attributes=True)

    @get("/{lesson_id:uuid}/versions")
    async def versions(
        self, session: AsyncSession, lesson_id: uuid.UUID, user: User, _admin: None = None
    ) -> list[LessonVersionResponse]:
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
        # Draft snapshots are admin-only content (AC-04)
        if version.status != "published" and not user_is_admin:
            from app.api.errors import NotFoundError

            raise NotFoundError("Version not found")
        return {
            "id": str(version.id),
            "version_number": version.version_number,
            "status": version.status,
            "title": version.title,
            "published_at": version.published_at.isoformat() if version.published_at else None,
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
