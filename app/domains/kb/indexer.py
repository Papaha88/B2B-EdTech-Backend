"""Knowledge index maintenance: enqueue on content/assignment events, rebuild a lesson asynchronously.

What is indexed for a lesson:
- every *live* version: the draft (authors only), the current published version and versions still pinned
  by access-granting assignments (an employee studies the version they were assigned);
- text of documents attached to the lesson (PDF, DOCX, ...).
Chunks of versions that are no longer live are deleted, so outdated content cannot be retrieved.
Chunk text never contains answer keys; external videos contribute nothing but the lesson title/description.
"""

import hashlib
import logging
import uuid
from typing import Any

from sqlalchemy import delete, select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.config import get_settings
from app.core.events import register_hook
from app.db.base import LessonStatus, utcnow
from app.db.models import (
    Assignment,
    Block,
    KBChunk,
    KBIndexJob,
    Lesson,
    LessonDocument,
    LessonVersion,
    OutboxEvent,
)
from app.domains.assistant.knowledge import ACCESS_GRANTING_STATUSES, plain, render_block
from app.domains.assistant.providers import uses_custom_provider
from app.domains.kb import embeddings, kb_documents
from app.domains.kb.chunking import build_chunks, estimate_tokens

logger = logging.getLogger("app.kb.indexer")

INDEX_VERSION = "v1"
KB_DOCUMENT_EVENTS = frozenset(
    {
        "kb.document.created",
        "kb.document.updated",
        "kb.document.converted",
        "kb.document.content_checkpointed",
        "kb.document.restored",
    }
)
INDEX_EVENTS = frozenset(
    {
        "lesson.created",
        "lesson.updated",
        "lesson.published",
        "lesson.block_order_changed",
        "lesson.document_added",
        "lesson.document_deleted",
        "assignment.created",
        "assignment.revoked",
        "assignment.expired",
    }
)


# ------------------------------------------------------------------ enqueueing


def enqueue(session: AsyncSession, organization_id: uuid.UUID, lesson_id: uuid.UUID, reason: str) -> None:
    """Add an index job to the current transaction (once per lesson per transaction)."""
    seen: set[uuid.UUID] = session.info.setdefault("kb_enqueued", set())
    if lesson_id in seen:
        return
    seen.add(lesson_id)
    session.add(
        KBIndexJob(id=uuid.uuid4(), organization_id=organization_id, lesson_id=lesson_id, reason=reason[:64])
    )


def enqueue_document(
    session: AsyncSession, organization_id: uuid.UUID, document_id: uuid.UUID, reason: str
) -> None:
    """Add an index job for a knowledge-base document (once per document per transaction)."""
    seen: set[uuid.UUID] = session.info.setdefault("kb_documents_enqueued", set())
    if document_id in seen:
        return
    seen.add(document_id)
    session.add(
        KBIndexJob(
            id=uuid.uuid4(), organization_id=organization_id, kb_document_id=document_id, reason=reason[:64]
        )
    )


def _on_event(session: AsyncSession, event: OutboxEvent) -> None:
    if event.organization_id is None:
        return
    if event.event_type in KB_DOCUMENT_EVENTS:
        try:
            document_id = uuid.UUID(str((event.payload or {}).get("document_id") or event.aggregate_id))
        except TypeError, ValueError:
            return
        enqueue_document(session, event.organization_id, document_id, event.event_type)
        return
    if event.event_type not in INDEX_EVENTS:
        return
    raw = (event.payload or {}).get("lesson_id") or (
        event.aggregate_id if event.aggregate_type == "lesson" else None
    )
    try:
        lesson_id = uuid.UUID(str(raw))
    except TypeError, ValueError:
        return
    enqueue(session, event.organization_id, lesson_id, event.event_type)


register_hook(_on_event)


# ------------------------------------------------------------------ content


def _hash(parts: list[str], *extra: Any) -> str:
    digest = hashlib.sha256()
    for item in (INDEX_VERSION, *extra, *parts):
        digest.update(str(item).encode())
        digest.update(b"\x00")
    return digest.hexdigest()


async def _live_versions(session: AsyncSession, lesson: Lesson) -> dict[uuid.UUID, LessonVersion]:
    versions = list(await session.scalars(select(LessonVersion).where(LessonVersion.lesson_id == lesson.id)))
    pinned = set(
        await session.scalars(
            select(Assignment.lesson_version_id)
            .where(Assignment.lesson_id == lesson.id, Assignment.status.in_(ACCESS_GRANTING_STATUSES))
            .distinct()
        )
    )
    live: dict[uuid.UUID, LessonVersion] = {}
    for version in versions:
        if (
            version.status == LessonStatus.draft
            or version.id == lesson.current_version_id
            or (version.id in pinned and version.status != LessonStatus.draft)
        ):
            live[version.id] = version
    return live


async def _version_units(session: AsyncSession, lesson: Lesson, version: LessonVersion) -> list[str]:
    blocks = await session.scalars(
        select(Block).where(Block.lesson_version_id == version.id).order_by(Block.position, Block.id)
    )
    header = f"Урок: {version.title or lesson.title}"
    if version.description:
        header += f"\n{plain(version.description)}"
    if lesson.tags:
        header += f"\nТеги: {', '.join(lesson.tags)}"
    units = [header]
    for block in blocks:
        block_type = str(block.type.value if hasattr(block.type, "value") else block.type)
        if block_type in ("video_link", "video_file"):
            continue  # no transcript: the video itself is not indexed
        text = render_block(block_type, dict(block.payload), with_keys=False)
        if text:
            units.append(text)
    return units


async def _replace_chunks(
    session: AsyncSession,
    *,
    lesson: Lesson,
    title: str,
    units: list[str],
    source_hash: str,
    version: LessonVersion | None = None,
    document: LessonDocument | None = None,
) -> int:
    settings = get_settings()
    scope = KBChunk.lesson_version_id == version.id if version else KBChunk.document_id == document.id  # type: ignore[union-attr]
    current = (
        await session.execute(select(KBChunk.source_hash, KBChunk.embedding_model).where(scope).limit(1))
    ).first()
    # companies on their own AI provider (BYOK) are indexed for full-text search only
    byok = await uses_custom_provider(session, lesson.organization_id)
    wanted_model = None if byok else embeddings.active_model()
    if (
        current is not None
        and current[0] == source_hash
        and (wanted_model is None or current[1] == wanted_model)
    ):
        return 0  # nothing changed
    chunks = build_chunks(
        units,
        target_tokens=settings.kb_chunk_target_tokens,
        max_tokens=settings.kb_chunk_max_tokens,
        overlap_tokens=settings.kb_chunk_overlap_tokens,
    )
    embedded = (
        await embeddings.embed_texts([f"{title}\n{c}" for c in chunks]) if chunks and not byok else None
    )
    vectors, model = embedded if embedded else ([None] * len(chunks), None)
    await session.execute(delete(KBChunk).where(scope))
    for index, (content, vector) in enumerate(zip(chunks, vectors, strict=True)):
        session.add(
            KBChunk(
                id=uuid.uuid4(),
                organization_id=lesson.organization_id,
                lesson_id=lesson.id,
                lesson_version_id=version.id if version else None,
                document_id=document.id if document else None,
                lesson_version_number=version.version_number if version else None,
                lesson_title=title[:255],
                tags=list(lesson.tags or []),
                chunk_index=index,
                content=content,
                token_count=estimate_tokens(content),
                source_hash=source_hash,
                embedding=vector,
                embedding_model=model,
            )
        )
    return len(chunks)


async def reindex_lesson(session: AsyncSession, lesson_id: uuid.UUID) -> int:
    """Bring the index of one lesson in line with the database. Returns the number of chunks written."""
    lesson = await session.get(Lesson, lesson_id)
    if lesson is None:
        await session.execute(
            delete(KBChunk).where(KBChunk.lesson_id == lesson_id)
        )  # normally done by the FK
        return 0
    live = await _live_versions(session, lesson)
    stale = delete(KBChunk).where(KBChunk.lesson_id == lesson.id, KBChunk.lesson_version_id.is_not(None))
    if live:
        stale = stale.where(KBChunk.lesson_version_id.not_in(list(live)))
    await session.execute(stale)

    written = 0
    for version in live.values():
        units = await _version_units(session, lesson, version)
        title = version.title or lesson.title
        written += await _replace_chunks(
            session,
            lesson=lesson,
            title=title,
            units=units,
            source_hash=_hash(units, title, lesson.tags),
            version=version,
        )
    documents = list(
        await session.scalars(select(LessonDocument).where(LessonDocument.lesson_id == lesson.id))
    )
    for document in documents:
        text = await session.scalar(
            select(LessonDocument.extracted_text).where(LessonDocument.id == document.id)
        )
        if not (text or "").strip():
            await session.execute(delete(KBChunk).where(KBChunk.document_id == document.id))
            continue
        units = [
            f"Документ «{document.filename}» к уроку «{lesson.title}»",
            *[p for p in text.split("\n\n") if p.strip()],
        ]
        written += await _replace_chunks(
            session,
            lesson=lesson,
            title=lesson.title,
            units=units,
            source_hash=_hash([document.checksum], lesson.title, lesson.tags),
            document=document,
        )
    await session.flush()
    return written


# ------------------------------------------------------------------ worker


async def process_next_job(sessionmaker: async_sessionmaker[AsyncSession]) -> bool:
    """Claim and run one pending job. Returns False when the queue is empty."""
    settings = get_settings()
    async with sessionmaker() as session, session.begin():
        job = await session.scalar(
            select(KBIndexJob)
            .where(KBIndexJob.status == "pending")
            .order_by(KBIndexJob.created_at, KBIndexJob.id)
            .limit(1)
            .with_for_update(skip_locked=True)
        )
        if job is None:
            return False
        job.status = "processing"
        job.attempts += 1
        job.started_at = utcnow()
        # jobs for the same source committed before this point are covered by this run
        same_source = (
            KBIndexJob.lesson_id == job.lesson_id
            if job.lesson_id is not None
            else KBIndexJob.kb_document_id == job.kb_document_id
        )
        await session.execute(
            update(KBIndexJob)
            .where(same_source, KBIndexJob.status == "pending", KBIndexJob.id != job.id)
            .values(status="done", finished_at=utcnow(), error="superseded")
        )
        job_id, lesson_id, document_id = job.id, job.lesson_id, job.kb_document_id

    error: str | None = None
    source = f"lesson {lesson_id}" if lesson_id is not None else f"kb document {document_id}"
    try:
        async with sessionmaker() as session, session.begin():
            if lesson_id is not None:
                written = await reindex_lesson(session, lesson_id)
            elif document_id is not None:
                written = await kb_documents.reindex_document(session, document_id)
            else:
                written = 0
        logger.info("indexed %s: %s chunks written", source, written)
    except Exception as exc:
        logger.exception("indexing %s failed", source)
        error = f"{type(exc).__name__}: {exc}"[:2000]

    async with sessionmaker() as session, session.begin():
        job = await session.get(KBIndexJob, job_id, with_for_update=True)
        if job is None:
            return True
        if error is None:
            job.status, job.error = "done", None
        elif job.attempts >= settings.kb_index_max_attempts:
            job.status, job.error = "failed", error
        else:
            job.status, job.error = "pending", error
        job.finished_at = utcnow()
    return True


async def drain(sessionmaker: async_sessionmaker[AsyncSession], limit: int = 1000) -> int:
    """Run pending jobs until the queue is empty (tests, one-off backfills)."""
    done = 0
    while done < limit and await process_next_job(sessionmaker):
        done += 1
    return done
