"""Uploaded lesson videos: upload, playback tickets and seekable byte-range streaming."""

import uuid
from datetime import datetime
from typing import Annotated, Any

import anyio
from litestar import Controller, Request, get, post
from litestar.datastructures import UploadFile
from litestar.params import Parameter
from litestar.response import Stream
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.core.auth import API_PREFIX
from app.core.byte_range import ByteRange, RangeNotSatisfiableError, parse_range, read_range
from app.core.errors import AppError, NotFoundError
from app.core.permissions import CurrentUser
from app.core.schemas import Schema
from app.domains.lessons import videos

UPLOAD_OVERHEAD_BYTES = 1024 * 1024


class VideoResponse(Schema, kw_only=True):
    id: uuid.UUID
    mime_type: str
    size_bytes: int
    checksum: str


class PlaybackResponse(Schema, kw_only=True):
    url: str
    expires_at: datetime


class LessonVideoController(Controller):
    path = "/lessons"
    tags = ["Lessons"]

    @post(
        "/{lesson_id:uuid}/videos",
        summary="Upload a lesson video",
        description="Multipart field `file`: an MP4 or WebM video detected by its signature.",
        request_max_body_size=get_settings().lesson_video_max_file_size_bytes + UPLOAD_OVERHEAD_BYTES,
    )
    async def upload_video(
        self,
        db_session: AsyncSession,
        current_user: CurrentUser,
        lesson_id: uuid.UUID,
        request: Request[Any, Any, Any],
    ) -> VideoResponse:
        form = await request.form()
        uploads = [value for _, value in form.multi_items() if isinstance(value, UploadFile)]
        file = form.get("file")
        try:
            asset = await videos.upload_video(
                db_session, current_user, lesson_id, file if isinstance(file, UploadFile) else None
            )
        finally:
            for upload in uploads:
                await upload.close()
        return VideoResponse(
            id=asset.id, mime_type=asset.mime_type, size_bytes=asset.size_bytes, checksum=asset.checksum
        )

    @get(
        "/videos/{asset_id:uuid}/playback",
        summary="Get a playback URL for a lesson video",
        description="Returns a short-lived stream URL; a <video> element cannot send the Authorization header.",
    )
    async def playback(
        self, db_session: AsyncSession, current_user: CurrentUser, asset_id: uuid.UUID
    ) -> PlaybackResponse:
        ticket = await videos.issue_playback_ticket(db_session, current_user, asset_id)
        return PlaybackResponse(
            url=f"{API_PREFIX}/lessons/videos/{asset_id}/stream?token={ticket.token}",
            expires_at=ticket.expires_at,
        )

    @get(
        "/videos/{asset_id:uuid}/stream",
        exclude_from_auth=True,
        summary="Stream a lesson video",
        description="Authorised by the playback token. Supports single HTTP byte ranges for seeking.",
    )
    async def stream(
        self,
        db_session: AsyncSession,
        asset_id: uuid.UUID,
        request: Request[Any, Any, Any],
        token: Annotated[str | None, Parameter(description="Playback token from the playback URL")] = None,
    ) -> Stream:
        asset = await videos.get_streamable_video(db_session, asset_id, token)
        path = anyio.Path(videos.video_root() / asset.storage_key)
        if not await path.exists():
            raise NotFoundError(videos.VIDEO_NOT_FOUND)
        size = asset.size_bytes
        headers = {"Accept-Ranges": "bytes", "Cache-Control": "private, max-age=3600"}
        try:
            byte_range = parse_range(request.headers.get("range"), size)
        except RangeNotSatisfiableError:
            raise AppError(
                "Requested range is outside the video",
                code="RANGE_NOT_SATISFIABLE",
                status_code=416,
                headers={**headers, "Content-Range": f"bytes */{size}"},
            ) from None
        status_code = 200 if byte_range is None else 206
        served = byte_range or ByteRange(0, size - 1)
        if byte_range is not None:
            headers["Content-Range"] = byte_range.content_range(size)
        headers["Content-Length"] = str(served.length)
        return Stream(
            content=read_range(path, served),
            status_code=status_code,
            media_type=asset.mime_type,
            headers=headers,
        )
