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

from sqlalchemy import and_, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.core.permissions import CurrentUser
from app.db.models import KBChunk, LessonDocument
from app.domains.assistant.knowledge import access_scope
from app.domains.assistant.providers import uses_custom_provider
from app.domains.kb import embeddings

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
    byok = await uses_custom_provider(session, user.organization_id)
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
