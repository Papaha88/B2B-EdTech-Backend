"""Searching the knowledge base on behalf of one user.

Order of operations (each step narrows, none widens):

1. the user's scope is resolved from the database (``access.resolve_scope``);
2. the question is embedded and the vector store is asked for candidates inside
   that tenant, those lessons and those exact versions;
3. every candidate is re-read from PostgreSQL and kept only if it is *still*
   served to this user: same tenant, lesson and version in scope, index built by
   the current embedding model, and — for drafts — not older than the draft;
4. what survives becomes numbered sources built from database rows, so titles
   and links never come from the model.

Nothing in this module logs question text or chunk text.
"""

from __future__ import annotations

import logging
import uuid
from dataclasses import dataclass, field

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.ai.models import AiChunk, AiIndexState
from app.ai.rag.access import Scope
from app.ai.rag.embeddings import Embedder
from app.ai.rag.store import QdrantStore
from app.lessons.models import LessonVersion

logger = logging.getLogger(__name__)


@dataclass
class Hit:
    chunk_id: uuid.UUID
    lesson_id: uuid.UUID
    version_id: uuid.UUID
    text: str
    score: float


@dataclass
class Source:
    """One lesson put in front of the model; ``number`` is what the model cites."""

    number: int
    lesson_id: uuid.UUID
    title: str
    version_id: uuid.UUID
    version_number: int
    version_status: str
    texts: list[str] = field(default_factory=list)


async def search(
    session: AsyncSession,
    *,
    scope: Scope,
    query: str,
    store: QdrantStore,
    embedder: Embedder,
    limit: int,
    min_score: float,
    exclude_lessons: set[uuid.UUID] | None = None,
) -> list[Hit]:
    """Best chunks the user may read for ``query`` (possibly empty)."""
    allowed = {k: v for k, v in scope.versions.items() if k not in (exclude_lessons or set())}
    if not allowed or not query.strip():
        return []

    (vector,) = await embedder.embed([query])
    candidates = await store.search(
        vector,
        organization_id=scope.organization_id,
        lesson_ids=list(allowed),
        version_ids=list(allowed.values()),
        limit=limit * 3,
    )
    candidates = [(cid, score) for cid, score in candidates if score >= min_score]
    if not candidates:
        return []

    rows = (
        await session.execute(
            select(AiChunk, AiIndexState, LessonVersion)
            .join(AiIndexState, AiIndexState.lesson_version_id == AiChunk.lesson_version_id)
            .join(LessonVersion, LessonVersion.id == AiChunk.lesson_version_id)
            .where(
                AiChunk.id.in_([cid for cid, _ in candidates]),
                AiChunk.organization_id == scope.organization_id,
            )
        )
    ).all()
    by_id = {chunk.id: (chunk, state, version) for chunk, state, version in rows}

    hits: list[Hit] = []
    dropped = 0
    for chunk_id, score in candidates:
        found = by_id.get(chunk_id)
        if found is None:
            dropped += 1  # vector without a row: orphan from an interrupted write
            continue
        chunk, state, version = found
        if (
            allowed.get(chunk.lesson_id) != chunk.lesson_version_id
            or state.embedding_signature != embedder.signature
            or (version.status == "draft" and state.draft_revision != version.draft_revision)
        ):
            dropped += 1
            continue
        hits.append(Hit(chunk.id, chunk.lesson_id, chunk.lesson_version_id, chunk.text, score))
        if len(hits) >= limit:
            break
    logger.info(
        "rag.search org=%s user=%s candidates=%d hits=%d dropped=%d",
        scope.organization_id, scope.user_id, len(candidates), len(hits), dropped,
    )
    return hits


def build_sources(
    scope: Scope,
    hits: list[Hit],
    *,
    current_lesson_id: uuid.UUID | None,
    current_text: str | None,
    max_sources: int,
) -> list[Source]:
    """Number the lessons shown to the model: the open lesson first, then by relevance."""

    def make(number: int, lesson_id: uuid.UUID) -> Source:
        version_id = scope.versions[lesson_id]
        return Source(
            number=number,
            lesson_id=lesson_id,
            title=scope.titles.get(lesson_id, ""),
            version_id=version_id,
            version_number=scope.version_number.get(version_id, 0),
            version_status=scope.version_status.get(version_id, ""),
        )

    sources: list[Source] = []
    if current_lesson_id is not None and current_text and scope.allows(current_lesson_id):
        current = make(1, current_lesson_id)
        current.texts.append(current_text)
        sources.append(current)

    by_lesson = {s.lesson_id: s for s in sources}
    for hit in hits:  # already best-first
        if not scope.allows(hit.lesson_id, hit.version_id):
            continue
        source = by_lesson.get(hit.lesson_id)
        if source is None:
            if len(sources) >= max_sources:
                continue
            source = make(len(sources) + 1, hit.lesson_id)
            sources.append(source)
            by_lesson[hit.lesson_id] = source
        source.texts.append(hit.text)
    return sources


def source_payload(source: Source, url_template: str) -> dict[str, object]:
    """Client-facing source: all values come from database rows."""
    return {
        "id": source.number,
        "lesson_id": str(source.lesson_id),
        "title": source.title,
        "url": url_template.format(lesson_id=source.lesson_id),
        "lesson_version": source.version_number,
        "version_status": source.version_status,
    }
