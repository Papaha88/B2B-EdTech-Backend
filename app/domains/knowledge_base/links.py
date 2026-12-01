"""Links between documents: manual relations (symmetric) and links derived from page content."""

import uuid
from dataclasses import dataclass
from typing import Literal

from sqlalchemy import and_, delete, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import ConflictError, NotFoundError, ValidationError
from app.core.permissions import CurrentUser
from app.db.base import KBLinkOrigin
from app.db.models import KBDocument, KBLink, KBSpace
from app.domains.knowledge_base import access
from app.domains.knowledge_base.access import Level
from app.domains.knowledge_base.content.schema import Node, attr, block_id, top_blocks, walk
from app.domains.knowledge_base.tracking import track


@dataclass(frozen=True, slots=True)
class ContentRef:
    source_block_id: str | None
    target_document_id: uuid.UUID
    target_block_id: str | None


def content_refs(doc: Node) -> list[ContentRef]:
    """Mentions and document cards of a page, with the top-level block they are in."""
    refs: dict[tuple[str | None, uuid.UUID, str | None], ContentRef] = {}
    for top in top_blocks(doc):
        source = block_id(top)
        for node in walk(top):
            if node.get("type") not in ("docMention", "docLink"):
                continue
            try:
                target = uuid.UUID(str(attr(node, "documentId")))
            except ValueError:
                continue
            target_block = attr(node, "blockId")
            ref = ContentRef(source, target, target_block if isinstance(target_block, str) else None)
            refs[(ref.source_block_id, ref.target_document_id, ref.target_block_id)] = ref
    return list(refs.values())


async def rebuild_content_links(session: AsyncSession, document: KBDocument, doc: Node) -> None:
    refs = [r for r in content_refs(doc) if r.target_document_id != document.id]
    await session.execute(
        delete(KBLink).where(KBLink.source_document_id == document.id, KBLink.origin == KBLinkOrigin.content)
    )
    if not refs:
        return
    existing = set(
        await session.scalars(
            select(KBDocument.id).where(
                KBDocument.organization_id == document.organization_id,
                KBDocument.id.in_({r.target_document_id for r in refs}),
            )
        )
    )
    for ref in refs:
        if ref.target_document_id in existing:
            session.add(
                KBLink(
                    id=uuid.uuid4(),
                    organization_id=document.organization_id,
                    source_document_id=document.id,
                    target_document_id=ref.target_document_id,
                    source_block_id=ref.source_block_id,
                    target_block_id=ref.target_block_id,
                    origin=KBLinkOrigin.content,
                )
            )


async def add_relation(
    session: AsyncSession, user: CurrentUser, document: KBDocument, target_id: uuid.UUID
) -> KBDocument:
    """Relate two documents (edit right on the source, view right on the target)."""
    if target_id == document.id:
        raise ValidationError.single("document_id", "SELF_LINK", "A document cannot be related to itself")
    target, _ = await access.get_document(session, user, target_id, Level.view)
    duplicate = await session.scalar(
        select(KBLink.id).where(
            KBLink.origin == KBLinkOrigin.manual,
            or_(
                and_(KBLink.source_document_id == document.id, KBLink.target_document_id == target.id),
                and_(KBLink.source_document_id == target.id, KBLink.target_document_id == document.id),
            ),
        )
    )
    if duplicate is not None:
        raise ConflictError("Documents are already related", code="ALREADY_RELATED")
    session.add(
        KBLink(
            id=uuid.uuid4(),
            organization_id=document.organization_id,
            source_document_id=document.id,
            target_document_id=target.id,
            origin=KBLinkOrigin.manual,
            created_by=user.id,
        )
    )
    await session.flush()
    track(
        session,
        organization_id=document.organization_id,
        actor_id=user.id,
        action="kb.link.added",
        target_type="kb_document",
        target_id=document.id,
        payload={"document_id": document.id, "target_document_id": target.id, "space_id": document.space_id},
    )
    return target


async def remove_relation(
    session: AsyncSession, user: CurrentUser, document: KBDocument, target_id: uuid.UUID
) -> None:
    result = await session.execute(
        delete(KBLink)
        .where(
            KBLink.origin == KBLinkOrigin.manual,
            or_(
                and_(KBLink.source_document_id == document.id, KBLink.target_document_id == target_id),
                and_(KBLink.source_document_id == target_id, KBLink.target_document_id == document.id),
            ),
        )
        .returning(KBLink.id)
    )
    if result.first() is None:
        raise NotFoundError("Relation not found")
    track(
        session,
        organization_id=document.organization_id,
        actor_id=user.id,
        action="kb.link.removed",
        target_type="kb_document",
        target_id=document.id,
        payload={"document_id": document.id, "target_document_id": target_id, "space_id": document.space_id},
    )


@dataclass(frozen=True, slots=True)
class LinkedDocument:
    document_id: uuid.UUID
    title: str
    kind: str
    space_id: uuid.UUID
    space_name: str
    origin: str
    direction: Literal["related", "outgoing", "incoming"]
    source_block_id: str | None
    target_block_id: str | None


async def linked(session: AsyncSession, user: CurrentUser, document: KBDocument) -> list[LinkedDocument]:
    """Related, mentioned and mentioning documents the user may view (others are left out entirely)."""
    who = await access.principal(session, user)
    other = func.coalesce(
        func.nullif(KBLink.target_document_id, document.id), KBLink.source_document_id
    ).label("other_id")
    rows = (
        await session.execute(
            select(KBLink, KBDocument, KBSpace.name)
            .join(KBDocument, KBDocument.id == other)
            .join(KBSpace, KBSpace.id == KBDocument.space_id)
            .where(
                or_(KBLink.source_document_id == document.id, KBLink.target_document_id == document.id),
                KBDocument.archived_at.is_(None),
                KBSpace.archived_at.is_(None),
                who.viewable(KBDocument.space_id, KBDocument.path),
            )
            .order_by(KBDocument.title, KBDocument.id)
        )
    ).all()
    result: list[LinkedDocument] = []
    seen: set[tuple[uuid.UUID, str]] = set()
    for link, target, space_name in rows:
        direction: Literal["related", "outgoing", "incoming"] = "related"
        if link.origin != KBLinkOrigin.manual:
            direction = "outgoing" if link.source_document_id == document.id else "incoming"
        key = (target.id, direction)
        if key in seen:
            continue
        seen.add(key)
        result.append(
            LinkedDocument(
                document_id=target.id,
                title=target.title,
                kind=str(target.kind.value),
                space_id=target.space_id,
                space_name=space_name,
                origin=str(link.origin.value),
                direction=direction,
                source_block_id=link.source_block_id,
                target_block_id=link.target_block_id,
            )
        )
    return result
