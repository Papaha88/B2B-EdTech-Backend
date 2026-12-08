"""Access-filtered hybrid search over the knowledge index.

The filter is applied inside the SQL query, before anything reaches the model:
- company: `organization_id` of the authenticated user (never a request parameter);
- lessons/versions: exactly what `access_scope` allows right now — for an employee the published versions
  of lessons currently assigned to them, for an author the lessons of their company including drafts.
Because the scope is computed from live data on every search, a revoked assignment or a superseded
version disappears from results immediately, even before the indexer deletes the stale chunks.
Lessons shared from another company's workspace are not searched (they are available as the open lesson).
"""

import re
import uuid
from dataclasses import dataclass

from sqlalchemy import ColumnElement, and_, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.core.permissions import CurrentUser
from app.db.base import CONTENT_DOCUMENT_KINDS
from app.db.models import KBChunk, KBDocument, LessonDocument
from app.domains.assistant.knowledge import access_scope
from app.domains.assistant.providers import uses_custom_provider
from app.domains.kb import embeddings
from app.domains.knowledge_base import access as kb_access

CANDIDATES = 20
RRF_K = 60
_WORD = re.compile(r"[^\W_]{2,}", re.UNICODE)


@dataclass(frozen=True, slots=True)
class Hit:
    chunk_id: uuid.UUID
    lesson_id: uuid.UUID
    lesson_title: str
    content: str
    document_name: str | None
    score: float


def _or_query(text: str) -> str | None:
    words = list(dict.fromkeys(w.lower() for w in _WORD.findall(text)))[:40]
    return " | ".join(words) if words else None


async def rank_chunks(
    session: AsyncSession, organization_id: uuid.UUID, allowed: ColumnElement[bool], query: str
) -> dict[uuid.UUID, float]:
    """Hybrid ranking (full-text + vectors, reciprocal rank fusion) of the chunks matching `allowed`."""
    settings = get_settings()
    ranked: dict[uuid.UUID, float] = {}
    tsquery_text = _or_query(query)
    if tsquery_text:
        tsquery = func.to_tsquery("russian", tsquery_text)
        lexical = await session.scalars(
            select(KBChunk.id)
            .where(allowed, KBChunk.tsv.op("@@")(tsquery))
            .order_by(func.ts_rank_cd(KBChunk.tsv, tsquery).desc(), KBChunk.id)
            .limit(CANDIDATES)
        )
        for rank, chunk_id in enumerate(lexical):
            ranked[chunk_id] = ranked.get(chunk_id, 0.0) + 1 / (RRF_K + rank)

    # A company on its own provider (BYOK) does not send text to the platform's embeddings API.
    byok = await uses_custom_provider(session, organization_id)
    embedded = (
        None
        if byok
        else await embeddings.embed_texts([query], max_seconds=settings.ai_embedding_timeout_seconds)
    )
    if embedded is not None:
        vectors, model = embedded
        semantic = await session.scalars(
            select(KBChunk.id)
            .where(allowed, KBChunk.embedding.is_not(None), KBChunk.embedding_model == model)
            .order_by(KBChunk.embedding.cosine_distance(vectors[0]), KBChunk.id)
            .limit(CANDIDATES)
        )
        for rank, chunk_id in enumerate(semantic):
            ranked[chunk_id] = ranked.get(chunk_id, 0.0) + 1 / (RRF_K + rank)
    return ranked


async def search(
    session: AsyncSession,
    user: CurrentUser,
    query: str,
    *,
    limit: int | None = None,
    exclude_lesson_ids: set[uuid.UUID] | None = None,
    prefer_lesson_id: uuid.UUID | None = None,
) -> list[Hit]:
    settings = get_settings()
    limit = limit or settings.kb_search_top_k
    scope = await access_scope(session, user)
    for lesson_id in exclude_lesson_ids or ():
        scope.pop(lesson_id, None)
    if not scope or not query.strip():
        return []
    allowed = and_(
        KBChunk.organization_id == user.organization_id,
        or_(
            KBChunk.lesson_version_id.in_(list(scope.values())),
            and_(KBChunk.document_id.is_not(None), KBChunk.lesson_id.in_(list(scope))),
        ),
    )

    ranked = await rank_chunks(session, user.organization_id, allowed, query)
    if not ranked:
        return []
    rows = (
        await session.execute(
            select(KBChunk, LessonDocument.filename)
            .outerjoin(LessonDocument, LessonDocument.id == KBChunk.document_id)
            .where(allowed, KBChunk.id.in_(list(ranked)))  # the access filter is applied again on the fetch
        )
    ).all()
    hits = [
        Hit(
            chunk_id=chunk.id,
            lesson_id=chunk.lesson_id,
            lesson_title=chunk.lesson_title,
            content=chunk.content,
            document_name=filename,
            score=ranked[chunk.id] + (0.01 if chunk.lesson_id == prefer_lesson_id else 0.0),
        )
        for chunk, filename in rows
    ]
    hits.sort(key=lambda h: (-h.score, str(h.chunk_id)))
    return hits[:limit]


# ------------------------------------------------------------------ knowledge-base documents


@dataclass(frozen=True, slots=True)
class DocumentHit:
    chunk_id: uuid.UUID
    document_id: uuid.UUID
    space_id: uuid.UUID
    title: str
    content: str
    block_ids: list[str]
    score: float


async def search_documents(
    session: AsyncSession,
    user: CurrentUser,
    query: str,
    *,
    limit: int | None = None,
    space_id: uuid.UUID | None = None,
    exclude_document_ids: set[uuid.UUID] | None = None,
) -> list[DocumentHit]:
    """Chunks of knowledge-base documents the user may view right now (rights checked inside SQL)."""
    if not query.strip():
        return []
    who = await kb_access.principal(session, user)
    viewable = select(KBDocument.id).where(
        KBDocument.organization_id == user.organization_id,
        KBDocument.archived_at.is_(None),
        KBDocument.kind.in_(CONTENT_DOCUMENT_KINDS),
        who.viewable(KBDocument.space_id, KBDocument.path),
    )
    if space_id is not None:
        viewable = viewable.where(KBDocument.space_id == space_id)
    if exclude_document_ids:
        viewable = viewable.where(KBDocument.id.not_in(list(exclude_document_ids)))
    allowed = and_(KBChunk.organization_id == user.organization_id, KBChunk.kb_document_id.in_(viewable))
    ranked = await rank_chunks(session, user.organization_id, allowed, query)
    if not ranked:
        return []
    rows = await session.scalars(select(KBChunk).where(allowed, KBChunk.id.in_(list(ranked))))
    hits = [
        DocumentHit(
            chunk_id=chunk.id,
            document_id=chunk.kb_document_id,
            space_id=chunk.kb_space_id or chunk.kb_document_id,
            title=chunk.lesson_title,
            content=chunk.content,
            block_ids=list(chunk.block_ids or []),
            score=ranked[chunk.id],
        )
        for chunk in rows
        if chunk.kb_document_id is not None
    ]
    hits.sort(key=lambda h: (-h.score, str(h.chunk_id)))
    return hits[: limit or get_settings().kb_search_top_k]
