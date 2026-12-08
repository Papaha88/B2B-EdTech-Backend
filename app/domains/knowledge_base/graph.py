"""Link graph of the knowledge base: the whole space, or the neighbourhood of one document.

Only documents the user may view become nodes, and an edge is shown only when both ends are visible, so the
graph never reveals that a hidden document exists. Mentions of the same target from several blocks collapse
into one edge with a count.
"""

import uuid
from dataclasses import dataclass, field
from typing import Literal

from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.permissions import CurrentUser
from app.db.base import CONTENT_DOCUMENT_KINDS, KBLinkOrigin
from app.db.models import KBDocument, KBLink, KBSpace
from app.domains.knowledge_base import access

MAX_NODES = 400


@dataclass(slots=True)
class GraphNode:
    id: uuid.UUID
    title: str
    kind: str
    space_id: uuid.UUID
    space_name: str
    degree: int = 0


@dataclass(frozen=True, slots=True)
class GraphEdge:
    source: uuid.UUID
    target: uuid.UUID
    origin: Literal["manual", "content"]
    count: int


@dataclass(slots=True)
class Graph:
    nodes: list[GraphNode] = field(default_factory=list)
    edges: list[GraphEdge] = field(default_factory=list)
    truncated: bool = False


async def _visible(
    session: AsyncSession, user: CurrentUser, ids: set[uuid.UUID] | None, space_id: uuid.UUID | None
) -> dict[uuid.UUID, GraphNode]:
    who = await access.principal(session, user)
    stmt = (
        select(KBDocument, KBSpace.name)
        .join(KBSpace, KBSpace.id == KBDocument.space_id)
        .where(
            KBDocument.organization_id == user.organization_id,
            KBDocument.archived_at.is_(None),
            KBSpace.archived_at.is_(None),
            KBDocument.kind.in_(CONTENT_DOCUMENT_KINDS),
            who.viewable(KBDocument.space_id, KBDocument.path),
        )
    )
    if ids is not None:
        stmt = stmt.where(KBDocument.id.in_(ids))
    if space_id is not None:
        stmt = stmt.where(KBDocument.space_id == space_id)
    rows = await session.execute(stmt.order_by(KBDocument.created_at).limit(MAX_NODES + 1))
    return {
        d.id: GraphNode(id=d.id, title=d.title, kind=str(d.kind.value), space_id=d.space_id, space_name=name)
        for d, name in rows.all()
    }


async def _links_touching(
    session: AsyncSession, organization_id: uuid.UUID, ids: set[uuid.UUID]
) -> list[KBLink]:
    if not ids:
        return []
    return list(
        await session.scalars(
            select(KBLink).where(
                KBLink.organization_id == organization_id,
                or_(KBLink.source_document_id.in_(ids), KBLink.target_document_id.in_(ids)),
            )
        )
    )


def _build(nodes: dict[uuid.UUID, GraphNode], links: list[KBLink], truncated: bool) -> Graph:
    counts: dict[tuple[uuid.UUID, uuid.UUID, Literal["manual", "content"]], int] = {}
    for link in links:
        if link.source_document_id not in nodes or link.target_document_id not in nodes:
            continue
        manual = link.origin == KBLinkOrigin.manual
        source, target = link.source_document_id, link.target_document_id
        if manual and str(target) < str(source):
            source, target = target, source
        key = (source, target, "manual" if manual else "content")
        counts[key] = counts.get(key, 0) + 1
    edges = [GraphEdge(source=s, target=t, origin=o, count=c) for (s, t, o), c in counts.items()]
    for edge in edges:
        nodes[edge.source].degree += 1
        nodes[edge.target].degree += 1
    return Graph(nodes=list(nodes.values()), edges=edges, truncated=truncated)


async def space_graph(session: AsyncSession, user: CurrentUser, space_id: uuid.UUID) -> Graph:
    nodes = await _visible(session, user, None, space_id)
    truncated = len(nodes) > MAX_NODES
    if truncated:
        nodes = dict(list(nodes.items())[:MAX_NODES])
    return _build(nodes, await _links_touching(session, user.organization_id, set(nodes)), truncated)


async def document_graph(
    session: AsyncSession, user: CurrentUser, document_id: uuid.UUID, depth: int
) -> Graph:
    """The document and every visible document within `depth` links of it (in either direction)."""
    nodes = await _visible(session, user, {document_id}, None)
    frontier = set(nodes)
    links: dict[uuid.UUID, KBLink] = {}
    for _ in range(depth):
        found = await _links_touching(session, user.organization_id, frontier)
        candidates = {i for link in found for i in (link.source_document_id, link.target_document_id)} - set(
            nodes
        )
        for link in found:
            links[link.id] = link
        added = await _visible(session, user, candidates, None) if candidates else {}
        nodes.update(added)
        frontier = set(added)
        if not frontier or len(nodes) >= MAX_NODES:
            break
    if frontier:
        for link in await _links_touching(session, user.organization_id, frontier):
            links[link.id] = link
    return _build(nodes, list(links.values()), len(nodes) >= MAX_NODES)
