"""Lesson documents (PDF/DOCX/... indexed with the lesson) and knowledge-index administration."""

import hashlib
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any

import anyio
from litestar import Controller, Request, Response, delete, get, post
from litestar.datastructures import UploadFile
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.core.audit import record_action
from app.core.auth import admin_guard
from app.core.errors import NotFoundError, ValidationError
from app.core.events import emit_event
from app.core.permissions import CurrentUser
from app.core.schemas import Schema
from app.db.models import KBChunk, KBIndexJob, Lesson, LessonDocument
from app.domains.ai import attachments as files
from app.domains.kb import embeddings, indexer
from app.domains.lessons import service as lessons


class DocumentResponse(Schema):
    id: uuid.UUID
    lesson_id: uuid.UUID
    filename: str
    mime_type: str
    file_format: str
    size_bytes: int
    extraction_note: str | None
    url: str
    created_at: datetime


class IndexStatus(Schema):
    vector_search: bool
    embedding_model: str | None
    lessons_indexed: int
    chunks: int
    chunks_with_embeddings: int
    pending_jobs: int
    failed_jobs: int


class Reindexed(Schema):
    enqueued: int


def _root() -> Path:
    return Path(get_settings().lesson_document_storage_path)


def _view(d: LessonDocument) -> DocumentResponse:
    return DocumentResponse(
        id=d.id,
        lesson_id=d.lesson_id,
        filename=d.filename,
        mime_type=d.mime_type,
        file_format=d.file_format,
        size_bytes=d.size_bytes,
        extraction_note=d.extraction_note,
        url=f"/api/v1/lessons/{d.lesson_id}/documents/{d.id}/file",
        created_at=d.created_at,
    )


async def _document(session: AsyncSession, lesson: Lesson, document_id: uuid.UUID) -> LessonDocument:
    document = await session.scalar(
        select(LessonDocument).where(LessonDocument.id == document_id, LessonDocument.lesson_id == lesson.id)
    )
    if document is None:
        raise NotFoundError("Document not found")
    return document


class LessonDocumentController(Controller):
    path = "/lessons/{lesson_id:uuid}/documents"
    tags = ["Lessons"]

    @get("/")
    async def list_documents(
        self, db_session: AsyncSession, current_user: CurrentUser, lesson_id: uuid.UUID
    ) -> list[DocumentResponse]:
        lesson = await lessons.get_visible_lesson(db_session, current_user, lesson_id)
        rows = await db_session.scalars(
            select(LessonDocument)
            .where(LessonDocument.lesson_id == lesson.id)
            .order_by(LessonDocument.created_at, LessonDocument.id)
        )
        return [_view(d) for d in rows]

    @post("/")
    async def upload(
        self,
        db_session: AsyncSession,
        current_user: CurrentUser,
        lesson_id: uuid.UUID,
        request: Request[Any, Any, Any],
    ) -> DocumentResponse:
        """Attach a document (multipart field `file`): PDF, DOCX, XLSX, PPTX, ODT/ODS/ODP, RTF, TXT/MD/CSV.
        Its text is extracted and indexed for the assistant with the lesson's access rules."""
        settings = get_settings()
        lesson = await lessons.get_manageable_lesson(db_session, current_user, lesson_id)
        upload = (await request.form()).get("file")
        if not isinstance(upload, UploadFile):
            raise ValidationError.single("file", "FILE_REQUIRED", "Document file is required")
        content = await upload.read()
        if not content:
            raise ValidationError.single("file", "EMPTY_FILE", "Document file is empty")
        if len(content) > settings.lesson_document_max_file_size_bytes:
            raise ValidationError.single("file", "FILE_TOO_LARGE", "Document file is too large")
        detected = files.detect(upload.filename or "document", content)
        if detected.kind != "document":
            raise ValidationError.single(
                "file", "UNSUPPORTED_FILE_FORMAT", "Images are uploaded with /lessons/{id}/images"
            )
        text, note = await files.extract_text(detected.file_format, content)
        key = f"{lesson.organization_id}/{uuid.uuid4().hex}.{detected.file_format}"
        target = anyio.Path(_root() / key)
        await target.parent.mkdir(parents=True, exist_ok=True)
        await target.write_bytes(content)
        document = LessonDocument(
            id=uuid.uuid4(),
            organization_id=lesson.organization_id,
            lesson_id=lesson.id,
            filename=(upload.filename or f"document.{detected.file_format}")[:255],
            mime_type=detected.mime_type,
            file_format=detected.file_format,
            size_bytes=len(content),
            checksum=hashlib.sha256(content).hexdigest(),
            storage_key=key,
            extracted_text=text,
            extraction_note=note[:500] if note else None,
            uploaded_by=current_user.id,
        )
        db_session.add(document)
        try:
            await db_session.flush()
        except Exception:
            await target.unlink(missing_ok=True)
            raise
        record_action(
            db_session,
            organization_id=current_user.organization_id,
            actor_id=current_user.id,
            action="lesson.document_added",
            target_type="lesson",
            target_id=lesson.id,
            changes={"title": lesson.title},
            workspace_id=lesson.workspace_id,
            metadata={"document_id": document.id, "filename": document.filename},
        )
        emit_event(
            db_session,
            "lesson.document_added",
            aggregate_type="lesson",
            aggregate_id=lesson.id,
            actor_id=current_user.id,
            organization_id=lesson.organization_id,
            workspace_id=lesson.workspace_id,
            payload={"lesson_id": lesson.id, "document_id": document.id, "size_bytes": document.size_bytes},
        )
        return _view(document)

    @get("/{document_id:uuid}/file", media_type="application/octet-stream")
    async def download(
        self,
        db_session: AsyncSession,
        current_user: CurrentUser,
        lesson_id: uuid.UUID,
        document_id: uuid.UUID,
    ) -> Response[bytes]:
        lesson = await lessons.get_visible_lesson(db_session, current_user, lesson_id)
        document = await _document(db_session, lesson, document_id)
        path = anyio.Path(_root() / document.storage_key)
        if not await path.exists():
            raise NotFoundError("Document not found")
        return Response(
            content=await path.read_bytes(),
            media_type=document.mime_type,
            headers={
                "Content-Disposition": f'attachment; filename="{document.id}.{document.file_format}"',
                "Cache-Control": "private, no-store",
            },
        )

    @delete("/{document_id:uuid}")
    async def remove(
        self,
        db_session: AsyncSession,
        current_user: CurrentUser,
        lesson_id: uuid.UUID,
        document_id: uuid.UUID,
    ) -> None:
        lesson = await lessons.get_manageable_lesson(db_session, current_user, lesson_id)
        document = await _document(db_session, lesson, document_id)
        key = document.storage_key
        await db_session.delete(document)  # its chunks go with it (FK cascade)
        await db_session.flush()
        record_action(
            db_session,
            organization_id=current_user.organization_id,
            actor_id=current_user.id,
            action="lesson.document_deleted",
            target_type="lesson",
            target_id=lesson.id,
            changes={"title": lesson.title},
            workspace_id=lesson.workspace_id,
            metadata={"document_id": document_id, "filename": document.filename},
        )
        emit_event(
            db_session,
            "lesson.document_deleted",
            aggregate_type="lesson",
            aggregate_id=lesson.id,
            actor_id=current_user.id,
            organization_id=lesson.organization_id,
            workspace_id=lesson.workspace_id,
            payload={"lesson_id": lesson.id, "document_id": document_id},
        )
        await db_session.commit()
        await anyio.Path(_root() / key).unlink(missing_ok=True)


class KnowledgeIndexController(Controller):
    path = "/ai/knowledge"
    tags = ["AI assistant"]
    guards = [admin_guard]

    @get("/status")
    async def status(self, db_session: AsyncSession, current_user: CurrentUser) -> IndexStatus:
        org = KBChunk.organization_id == current_user.organization_id
        chunks, embedded, lessons_indexed = (
            await db_session.execute(
                select(
                    func.count(KBChunk.id),
                    func.count(KBChunk.id).filter(KBChunk.embedding.is_not(None)),
                    func.count(func.distinct(KBChunk.lesson_id)),
                ).where(org)
            )
        ).one()
        jobs = dict(
            (
                await db_session.execute(
                    select(KBIndexJob.status, func.count())
                    .where(KBIndexJob.organization_id == current_user.organization_id)
                    .group_by(KBIndexJob.status)
                )
            ).all()
        )
        model = embeddings.active_model()
        return IndexStatus(
            vector_search=model is not None,
            embedding_model=model,
            lessons_indexed=lessons_indexed,
            chunks=chunks,
            chunks_with_embeddings=embedded,
            pending_jobs=jobs.get("pending", 0) + jobs.get("processing", 0),
            failed_jobs=jobs.get("failed", 0),
        )

    @post("/reindex", status_code=202)
    async def reindex(self, db_session: AsyncSession, current_user: CurrentUser) -> Reindexed:
        """Queue every lesson of the company for re-indexing (e.g. after changing the embedding model)."""
        lesson_ids = list(
            await db_session.scalars(
                select(Lesson.id).where(Lesson.organization_id == current_user.organization_id)
            )
        )
        for lesson_id in lesson_ids:
            indexer.enqueue(db_session, current_user.organization_id, lesson_id, "manual_reindex")
        return Reindexed(enqueued=len(lesson_ids))
