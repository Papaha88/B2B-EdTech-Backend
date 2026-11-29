"""Files of knowledge-base documents: originals of uploads and images/attachments inside pages."""

import uuid
from pathlib import Path

import anyio
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.core.errors import NotFoundError, ValidationError
from app.core.permissions import CurrentUser
from app.db.base import KBFileRole
from app.db.models import KBDocument, KBFile
from app.domains.ai import attachments
from app.domains.knowledge_base import access
from app.domains.knowledge_base.access import Level


def root() -> Path:
    return Path(get_settings().kb_file_storage_path)


def check_size(content: bytes) -> None:
    if not content:
        raise ValidationError.single("file", "EMPTY_FILE", "File is empty")
    if len(content) > get_settings().kb_file_max_bytes:
        raise ValidationError.single("file", "FILE_TOO_LARGE", "File is too large")


async def save(
    session: AsyncSession,
    *,
    document: KBDocument,
    filename: str,
    content: bytes,
    role: KBFileRole,
    uploaded_by: uuid.UUID | None,
    detected: attachments.Detected | None = None,
    file_id: uuid.UUID | None = None,
    extracted_text: str | None = None,
    extraction_note: str | None = None,
) -> KBFile:
    kind = detected or attachments.detect(filename, content)
    key, checksum = await attachments.store(document.organization_id, content, kind.file_format, root())
    row = KBFile(
        id=file_id or uuid.uuid4(),
        organization_id=document.organization_id,
        document_id=document.id,
        role=role,
        filename=filename[:255] or f"file.{kind.file_format}",
        mime_type=kind.mime_type,
        file_format=kind.file_format,
        size_bytes=len(content),
        checksum=checksum,
        storage_key=key,
        extracted_text=extracted_text,
        extraction_note=extraction_note[:500] if extraction_note else None,
        uploaded_by=uploaded_by,
    )
    session.add(row)
    try:
        await session.flush()
    except Exception:
        await attachments.remove(key, root())
        raise
    return row


async def source_file(session: AsyncSession, document_id: uuid.UUID) -> KBFile | None:
    return await session.scalar(
        select(KBFile)
        .where(KBFile.document_id == document_id, KBFile.role == KBFileRole.source)
        .order_by(KBFile.created_at.desc())
        .limit(1)
    )


async def get_readable(session: AsyncSession, user: CurrentUser, file_id: uuid.UUID) -> tuple[KBFile, bytes]:
    """A file and its bytes; readable by whoever may view its document (uniform 404 otherwise)."""
    row = await session.scalar(
        select(KBFile).where(KBFile.id == file_id, KBFile.organization_id == user.organization_id)
    )
    if row is None:
        raise NotFoundError("File not found")
    await access.get_document(session, user, row.document_id, Level.view)
    if not await anyio.Path(root() / row.storage_key).exists():
        raise NotFoundError("File not found")
    return row, await attachments.load(row.storage_key, root())


async def extracted_text(session: AsyncSession, file_id: uuid.UUID) -> str:
    return await session.scalar(select(KBFile.extracted_text).where(KBFile.id == file_id)) or ""


async def remove(session: AsyncSession, file_id: uuid.UUID) -> None:
    """Delete a file row and its bytes."""
    row = await session.get(KBFile, file_id)
    if row is None:
        return
    key = row.storage_key
    await session.delete(row)
    await session.flush()
    await attachments.remove(key, root())
