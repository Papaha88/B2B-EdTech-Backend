"""Keeping the knowledge-base index in step with lessons and assignments.

Every change that can alter what the assistant may read queues a *lesson*
re-index task in the same transaction (see ``events.outbox.emit_event``). The
worker then reconciles that lesson with the database:

- wanted versions: the current draft (admins), the published version, and any
  version still pinned by a live assignment (employees keep reading what they
  were given, even after a newer version is published);
- a wanted version is (re)indexed when its content, the chunking parameters or
  the embedding model changed; an unchanged one is skipped;
- anything else — retired versions, revoked-and-unpinned versions, a deleted
  lesson — is removed from PostgreSQL and the vector store.

Reconciling is idempotent, so redelivery, retries and overlapping tasks are safe.
"""

from __future__ import annotations

import logging
import uuid
from dataclasses import dataclass
from datetime import timedelta
from typing import Any

from sqlalchemy import delete, func, select, text, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.ai.models import AiChunk, AiIndexState, AiIndexTask
from app.ai.rag.chunking import chunk_text, content_hash, estimate_tokens, render_document
from app.ai.rag.embeddings import Embedder, get_embedder
from app.ai.rag.store import QdrantStore, VectorPoint, get_vector_store, rag_enabled
from app.assignments.models import Assignment
from app.infrastructure.config import get_settings
from app.infrastructure.db.base import utcnow
from app.infrastructure.db.engine import get_session_factory
from app.lessons.models import Block, Lesson, LessonVersion

logger = logging.getLogger(__name__)

MAX_ATTEMPTS = 5
STALE_PROCESSING = timedelta(minutes=10)
BATCH = 5

# Domain events after which a lesson's index may be out of date.
LESSON_EVENTS = {
    "lesson.created",
    "lesson.updated",
    "lesson.published",
    "lesson.deleted",
    "lesson.block_order_changed",
}
ASSIGNMENT_EVENTS = {"assignment.created", "assignment.revoked"}


async def enqueue_index_task(
    session: AsyncSession, *, organization_id: uuid.UUID, lesson_id: uuid.UUID, reason: str
) -> None:
    """Queue a re-index of one lesson (no-op if one is already waiting)."""
    now = utcnow()
    await session.execute(
        pg_insert(AiIndexTask)
        .values(
            id=uuid.uuid4(),
            organization_id=organization_id,
            lesson_id=lesson_id,
            reason=reason,
            status="pending",
            attempts=0,
            created_at=now,
            updated_at=now,
        )
        .on_conflict_do_nothing(
            index_elements=["lesson_id"], index_where=text("status = 'pending'")
        )
    )


async def maybe_enqueue_for_event(
    session: AsyncSession,
    *,
    event_type: str,
    aggregate_type: str,
    aggregate_id: uuid.UUID,
    organization_id: uuid.UUID | None,
    payload: dict[str, Any],
) -> None:
    """Called from ``emit_event``: queue indexing when the event can change what is readable."""
    if organization_id is None or not rag_enabled():
        return
    if event_type in LESSON_EVENTS and aggregate_type == "lesson":
        lesson_id: Any = aggregate_id
    elif event_type in ASSIGNMENT_EVENTS:
        lesson_id = payload.get("lesson_id")
    else:
        return
    try:
        lesson_uuid = uuid.UUID(str(lesson_id))
    except (ValueError, TypeError):
        return
    await enqueue_index_task(
        session, organization_id=organization_id, lesson_id=lesson_uuid, reason=event_type
    )


@dataclass
class _Plan:
    version: LessonVersion
    document: str
    digest: str
    chunks: list[str]


async def _wanted_versions(session: AsyncSession, lesson: Lesson) -> list[LessonVersion]:
    versions = (
        await session.execute(
            select(LessonVersion)
            .where(LessonVersion.lesson_id == lesson.id)
            .order_by(LessonVersion.version_number)
        )
    ).scalars().all()
    pinned = set(
        (
            await session.execute(
                select(Assignment.lesson_version_id).where(
                    Assignment.lesson_id == lesson.id, Assignment.status != "revoked"
                )
            )
        ).scalars()
    )
    drafts = [v for v in versions if v.status == "draft"]
    wanted = [v for v in versions if v.status == "published" or v.id in pinned]
    if drafts:
        wanted.append(drafts[-1])
    return wanted


async def reconcile_lesson(
    *,
    lesson_id: uuid.UUID,
    store: QdrantStore | None = None,
    embedder: Embedder | None = None,
) -> dict[str, int]:
    """Bring the index of one lesson in line with the database. Returns counts."""
    store = store or get_vector_store()
    embedder = embedder or get_embedder()
    if store is None:
        return {"skipped": 1}
    settings = get_settings()
    factory = get_session_factory()
    signature = embedder.signature
    stats = {"indexed": 0, "unchanged": 0, "removed": 0}

    # 1. Read what is wanted and what is already indexed.
    plans: list[_Plan] = []
    async with factory() as session:
        lesson = await session.get(Lesson, lesson_id)
        if lesson is None:
            await store.delete_lesson(lesson_id)
            await session.execute(delete(AiChunk).where(AiChunk.lesson_id == lesson_id))
            await session.commit()
            stats["removed"] += 1
            return stats

        wanted = await _wanted_versions(session, lesson)
        states = {
            s.lesson_version_id: s
            for s in (
                await session.execute(
                    select(AiIndexState).where(AiIndexState.lesson_id == lesson_id)
                )
            ).scalars()
        }
        retired = [vid for vid in states if vid not in {v.id for v in wanted}]
        tags = list(lesson.tags or [])
        for version in wanted:
            blocks = (
                await session.execute(
                    select(Block).where(Block.lesson_version_id == version.id).order_by(Block.position)
                )
            ).scalars().all()
            document = render_document(
                title=version.title,
                description=version.description,
                blocks=[(b.type, b.payload) for b in blocks],
            )
            digest = content_hash(
                document,
                signature=signature,
                target=settings.ai_rag_chunk_tokens,
                overlap=settings.ai_rag_overlap_tokens,
            )
            state = states.get(version.id)
            if (
                state is not None
                and state.content_hash == digest
                and state.embedding_signature == signature
            ):
                if state.draft_revision != version.draft_revision:  # same text, new revision
                    plans.append(_Plan(version, document, digest, []))  # marker: refresh state only
                stats["unchanged"] += 1
                continue
            plans.append(
                _Plan(
                    version,
                    document,
                    digest,
                    chunk_text(
                        document,
                        target=settings.ai_rag_chunk_tokens,
                        overlap=settings.ai_rag_overlap_tokens,
                    ),
                )
            )
        organization_id = lesson.organization_id

    # 2. Embed outside any transaction (network).
    vectors: dict[uuid.UUID, list[list[float]]] = {}
    for plan in plans:
        if plan.chunks:
            vectors[plan.version.id] = await embedder.embed(plan.chunks)

    # 3. Write rows, then vectors, then commit; old data is dropped last so
    #    a failure never leaves a version with nothing to search.
    stale_ids: list[uuid.UUID] = []
    async with factory() as session:
        points: list[VectorPoint] = []
        for plan in plans:
            version = plan.version
            if plan.chunks:
                old = (
                    await session.execute(
                        select(AiChunk.id).where(AiChunk.lesson_version_id == version.id)
                    )
                ).scalars().all()
                stale_ids += list(old)
                await session.execute(delete(AiChunk).where(AiChunk.lesson_version_id == version.id))
                for ordinal, (text, vector) in enumerate(zip(plan.chunks, vectors[version.id])):
                    chunk = AiChunk(
                        id=uuid.uuid4(),
                        organization_id=organization_id,
                        lesson_id=lesson_id,
                        lesson_version_id=version.id,
                        version_number=version.version_number,
                        ordinal=ordinal,
                        text=text,
                        token_count=estimate_tokens(text),
                        lesson_title=version.title,
                        tags=tags,
                    )
                    session.add(chunk)
                    points.append(
                        VectorPoint(chunk.id, vector, organization_id, lesson_id, version.id)
                    )
                stats["indexed"] += 1
            existing = await session.get(AiIndexState, version.id)
            if existing is None:
                existing = AiIndexState(lesson_version_id=version.id)
                session.add(existing)
            existing.organization_id = organization_id
            existing.lesson_id = lesson_id
            existing.content_hash = plan.digest
            existing.draft_revision = version.draft_revision
            existing.embedding_signature = signature
            existing.chunk_count = len(plan.chunks) if plan.chunks else existing.chunk_count or 0
            existing.indexed_at = utcnow()

        if retired:
            stale_ids += list(
                (
                    await session.execute(
                        select(AiChunk.id).where(AiChunk.lesson_version_id.in_(retired))
                    )
                ).scalars()
            )
            await session.execute(delete(AiChunk).where(AiChunk.lesson_version_id.in_(retired)))
            await session.execute(
                delete(AiIndexState).where(AiIndexState.lesson_version_id.in_(retired))
            )
            stats["removed"] += len(retired)

        await store.upsert(points)
        await session.commit()

    # 4. Only now remove the superseded vectors.
    await store.delete_ids(stale_ids)
    logger.info(
        "rag.reconcile lesson=%s indexed=%d unchanged=%d removed=%d",
        lesson_id, stats["indexed"], stats["unchanged"], stats["removed"],
    )
    return stats


async def process_index_tasks(*, limit: int = BATCH, store: QdrantStore | None = None,
                              embedder: Embedder | None = None, debounce: float | None = None) -> int:
    """Claim and run pending tasks; returns how many were handled."""
    settings = get_settings()
    wait = settings.ai_rag_index_debounce_seconds if debounce is None else debounce
    factory = get_session_factory()
    now = utcnow()
    async with factory() as session:
        await session.execute(  # recover tasks abandoned by a crashed worker
            update(AiIndexTask)
            .where(AiIndexTask.status == "processing", AiIndexTask.updated_at < now - STALE_PROCESSING)
            .values(status="pending")
        )
        # A lesson already waiting again keeps its newer task; drop the stale duplicate.
        claimed = (
            await session.execute(
                select(AiIndexTask)
                .where(AiIndexTask.status == "pending", AiIndexTask.created_at <= now - timedelta(seconds=wait))
                .order_by(AiIndexTask.created_at)
                .limit(limit)
                .with_for_update(skip_locked=True)
            )
        ).scalars().all()
        for task in claimed:
            task.status = "processing"
            task.updated_at = now
        tasks = [(t.id, t.lesson_id) for t in claimed]
        await session.commit()

    for task_id, lesson_id in tasks:
        try:
            await reconcile_lesson(lesson_id=lesson_id, store=store, embedder=embedder)
        except Exception as exc:  # noqa: BLE001
            logger.exception("rag.reconcile failed lesson=%s", lesson_id)
            async with factory() as session:
                task = await session.get(AiIndexTask, task_id)
                if task is not None:
                    task.attempts += 1
                    task.last_error = str(exc)[:500]
                    task.updated_at = utcnow()
                    task.status = "failed" if task.attempts >= MAX_ATTEMPTS else "pending"
                    if task.status == "pending":
                        # let the retry wait, and never collide with a newer pending task
                        clash = await session.execute(
                            select(func.count()).select_from(AiIndexTask).where(
                                AiIndexTask.lesson_id == lesson_id,
                                AiIndexTask.status == "pending",
                                AiIndexTask.id != task_id,
                            )
                        )
                        if clash.scalar_one():
                            await session.delete(task)
                    await session.commit()
        else:
            async with factory() as session:
                await session.execute(delete(AiIndexTask).where(AiIndexTask.id == task_id))
                await session.commit()
    return len(tasks)


async def enqueue_rebuild(session: AsyncSession, *, organization_id: uuid.UUID) -> int:
    """Queue every lesson of a company for re-indexing (initial load / model change)."""
    ids = (
        await session.execute(select(Lesson.id).where(Lesson.organization_id == organization_id))
    ).scalars().all()
    for lesson_id in ids:
        await enqueue_index_task(
            session, organization_id=organization_id, lesson_id=lesson_id, reason="rebuild"
        )
    return len(ids)


async def index_status(session: AsyncSession, *, organization_id: uuid.UUID) -> dict[str, Any]:
    """Counters for the admin status endpoint (tenant-scoped)."""

    async def count(stmt) -> int:
        return (await session.execute(stmt)).scalar_one()

    tasks = dict(
        (
            await session.execute(
                select(AiIndexTask.status, func.count())
                .where(AiIndexTask.organization_id == organization_id)
                .group_by(AiIndexTask.status)
            )
        ).all()
    )
    return {
        "enabled": rag_enabled(),
        "embedding": get_embedder().signature,
        "lessons": await count(
            select(func.count()).select_from(Lesson).where(Lesson.organization_id == organization_id)
        ),
        "versions_indexed": await count(
            select(func.count()).select_from(AiIndexState).where(AiIndexState.organization_id == organization_id)
        ),
        "chunks": await count(
            select(func.count()).select_from(AiChunk).where(AiChunk.organization_id == organization_id)
        ),
        "tasks_pending": tasks.get("pending", 0) + tasks.get("processing", 0),
        "tasks_failed": tasks.get("failed", 0),
    }
