"""One search over everything a user may read: lessons (with their materials) and knowledge-base pages."""

import uuid
from typing import Annotated, Literal

from litestar import Controller, get
from litestar.params import Parameter
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.permissions import CurrentUser
from app.core.schemas import Schema
from app.domains.kb import search as kb_search

SNIPPET_CHARS = 1500


class KnowledgeHit(Schema, kw_only=True):
    kind: Literal["lesson", "kb_page"]
    title: str
    url: str
    content: str
    lesson_id: uuid.UUID | None = None
    document_id: uuid.UUID | None = None
    block_id: str | None = None
    material: str | None = None
    score: float


def _lesson_hit(hit: kb_search.Hit) -> KnowledgeHit:
    return KnowledgeHit(
        kind="lesson",
        title=hit.lesson_title,
        url=f"/lessons/{hit.lesson_id}",
        content=hit.content[:SNIPPET_CHARS],
        lesson_id=hit.lesson_id,
        material=hit.document_name,
        score=round(hit.score, 6),
    )


def _page_hit(hit: kb_search.DocumentHit) -> KnowledgeHit:
    block = hit.block_ids[0] if hit.block_ids else None
    return KnowledgeHit(
        kind="kb_page",
        title=hit.title,
        url=f"/kb/d/{hit.document_id}" + (f"#b-{block}" if block else ""),
        content=hit.content[:SNIPPET_CHARS],
        document_id=hit.document_id,
        block_id=block,
        score=round(hit.score, 6),
    )


class KnowledgeSearchController(Controller):
    path = "/search"
    tags = ["Search"]

    @get("/", summary="Search lessons and knowledge-base pages the user may read (fragments with links)")
    async def search(
        self,
        db_session: AsyncSession,
        current_user: CurrentUser,
        q: Annotated[str, Parameter(min_length=1, max_length=300)],
        limit: Annotated[int, Parameter(ge=1, le=20)] = 8,
    ) -> list[KnowledgeHit]:
        """Access is checked inside the queries: assigned lessons for learners, company lessons for authors,
        knowledge-base pages by their access rules."""
        lessons = await kb_search.search(db_session, current_user, q, limit=limit)
        pages = await kb_search.search_documents(db_session, current_user, q, limit=limit)
        hits = [_lesson_hit(h) for h in lessons] + [_page_hit(h) for h in pages]
        hits.sort(key=lambda h: -h.score)
        return hits[:limit]
