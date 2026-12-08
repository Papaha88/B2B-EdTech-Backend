"""Uploaded lesson videos: chunked upload to disk, access checks and playback tickets."""

import hashlib
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path

import anyio
from litestar.datastructures import UploadFile
from litestar.exceptions import NotAuthorizedException
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.core.byte_range import CHUNK_SIZE
from app.core.errors import NotFoundError, ValidationError
from app.core.permissions import CurrentUser
from app.core.security import create_video_ticket, decode_video_ticket
from app.db.base import BlockType, utcnow
from app.db.models import Asset
from app.domains.lessons.service import get_block_asset_for, get_manageable_lesson, lesson_event

VIDEO_NOT_FOUND = "Video not found"
EBML_MAGIC = b"\x1a\x45\xdf\xa3"


@dataclass(frozen=True, slots=True)
class PlaybackTicket:
    token: str
    expires_at: datetime


def video_root() -> Path:
    return Path(get_settings().lesson_video_storage_path)


def sniff_video(head: bytes) -> tuple[str, str] | None:
    if len(head) >= 8 and head[4:8] == b"ftyp":
        return "video/mp4", ".mp4"
    if head.startswith(EBML_MAGIC) and b"webm" in head[:4096]:
        return "video/webm", ".webm"
    return None


async def upload_video(
    session: AsyncSession, user: CurrentUser, lesson_id: uuid.UUID, upload: UploadFile | None
) -> Asset:
    """Stream the upload to disk in chunks: videos are too large to hold in memory."""
    limit = get_settings().lesson_video_max_file_size_bytes
    lesson = await get_manageable_lesson(session, user, lesson_id)
    if upload is None:
        raise ValidationError.single("file", "FILE_REQUIRED", "Video file is required")
    head = await upload.read(CHUNK_SIZE)
    if not head:
        raise ValidationError.single("file", "EMPTY_FILE", "Video file is empty")
    sniffed = sniff_video(head)
    if sniffed is None:
        raise ValidationError.single(
            "file", "UNSUPPORTED_VIDEO_TYPE", "Only MP4 and WebM videos are supported"
        )
    mime, ext = sniffed
    key = f"{uuid.uuid4().hex}{ext}"
    root = anyio.Path(video_root())
    await root.mkdir(parents=True, exist_ok=True)
    target = root / key
    digest = hashlib.sha256()
    size = 0
    try:
        async with await anyio.open_file(target, "wb") as out:
            chunk = head
            while chunk:
                size += len(chunk)
                if size > limit:
                    raise ValidationError.single("file", "FILE_TOO_LARGE", "Video file is too large")
                digest.update(chunk)
                await out.write(chunk)
                chunk = await upload.read(CHUNK_SIZE)
        asset = Asset(
            id=uuid.uuid4(),
            organization_id=lesson.organization_id,
            storage_key=key,
            mime_type=mime,
            size_bytes=size,
            checksum=digest.hexdigest(),
            uploaded_by=user.id,
        )
        session.add(asset)
        await session.flush()
    except BaseException:
        await target.unlink(missing_ok=True)
        raise
    lesson_event(session, user, lesson, "lesson.video_uploaded", {"asset_id": asset.id, "size_bytes": size})
    return asset


async def issue_playback_ticket(
    session: AsyncSession, user: CurrentUser, asset_id: uuid.UUID
) -> PlaybackTicket:
    asset = await get_block_asset_for(session, user, asset_id, BlockType.video_file)
    if asset is None or not asset.mime_type.startswith("video/"):
        raise NotFoundError(VIDEO_NOT_FOUND)
    ttl = timedelta(minutes=get_settings().lesson_video_ticket_ttl_minutes)
    token = create_video_ticket(
        user_id=user.id, organization_id=user.organization_id, asset_id=asset.id, ttl=ttl
    )
    return PlaybackTicket(token=token, expires_at=utcnow() + ttl)


async def get_streamable_video(session: AsyncSession, asset_id: uuid.UUID, token: str | None) -> Asset:
    """Authorise a stream request by its ticket alone: access was checked when the ticket was issued."""
    if not token:
        raise NotAuthorizedException("Playback token required")
    organization_id, _user_id, ticket_asset = decode_video_ticket(token)
    if ticket_asset != asset_id:
        raise NotAuthorizedException("The playback token belongs to another video")
    asset = await session.get(Asset, asset_id)
    if asset is None or asset.organization_id != organization_id or not asset.mime_type.startswith("video/"):
        raise NotFoundError(VIDEO_NOT_FOUND)
    return asset
