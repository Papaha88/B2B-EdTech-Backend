"""The document tree of a space: create, rename, move, archive, look up."""

import uuid
from dataclasses import dataclass

from sqlalchemy import delete, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.core.errors import ConflictError, ValidationError
from app.core.permissions import CurrentUser
from app.db.base import (
    AGENT_DOCUMENT_KINDS,
    CONTENT_DOCUMENT_KINDS,
    KBDocumentKind,
    KBFileRole,
    KBSpaceKind,
    KBVersionReason,
    utcnow,
)
from app.db.models import KBChunk, KBDocument, KBSpace
from app.domains.knowledge_base import access, contents, files, special_spaces
from app.domains.knowledge_base.access import Level
from app.domains.knowledge_base.content.schema import Node, empty_doc
from app.domains.knowledge_base.tracking import track
from app.domains.lessons.service import sniff_image


def _escape_like(value: str) -> str:
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


async def parent_for_create(
    session: AsyncSession, user: CurrentUser, space: KBSpace, parent_id: uuid.UUID | None
) -> KBDocument | None:
    if parent_id is None:
        await access.get_space(session, user, space.id, Level.edit)
        return None
    parent, _ = await access.get_document(session, user, parent_id, Level.edit)
    if parent.space_id != space.id:
        raise ValidationError.single("parent_id", "OTHER_SPACE", "Parent belongs to another knowledge base")
    if parent.depth + 1 >= get_settings().kb_tree_max_depth:
        raise ValidationError.single("parent_id", "TOO_DEEP", "The tree is too deep")
    return parent


async def next_position(session: AsyncSession, space_id: uuid.UUID, parent_id: uuid.UUID | None) -> int:
    current = await session.scalar(
        select(func.max(KBDocument.position)).where(
            KBDocument.space_id == space_id,
            KBDocument.parent_id.is_(None) if parent_id is None else KBDocument.parent_id == parent_id,
            KBDocument.archived_at.is_(None),
        )
    )
    return (current or 0) + 1


async def create(
    session: AsyncSession,
    user: CurrentUser,
    space: KBSpace,
    *,
    parent_id: uuid.UUID | None,
    title: str,
    kind: KBDocumentKind = KBDocumentKind.page,
    doc: Node | None = None,
    reason: KBVersionReason | None = None,
    event_payload: dict[str, str] | None = None,
    summary: str | None = None,
) -> KBDocument:
    if space.kind == KBSpaceKind.organization and kind not in AGENT_DOCUMENT_KINDS:
        raise special_spaces.conflict(
            "The organization space holds only agent rules and skills", "SYSTEM_SPACE"
        )
    parent = await parent_for_create(session, user, space, parent_id)
    document_id = uuid.uuid4()
    document = KBDocument(
        id=document_id,
        organization_id=space.organization_id,
        space_id=space.id,
        parent_id=parent.id if parent else None,
        path=f"{parent.path if parent else '/'}{document_id}/",
        depth=parent.depth + 1 if parent else 0,
        position=await next_position(session, space.id, parent.id if parent else None),
        kind=kind,
        title=title.strip()[:255] or "Без названия",
        summary=summary,
        created_by=user.id,
        updated_by=user.id,
    )
    session.add(document)
    await session.flush()
    if kind != KBDocumentKind.file:
        await contents.set_content(session, document, doc or empty_doc(), actor_id=user.id, reason=reason)
    track(
        session,
        organization_id=document.organization_id,
        actor_id=user.id,
        action="kb.document.created",
        target_type="kb_document",
        target_id=document.id,
        payload={
            "document_id": document.id,
            "space_id": space.id,
            "parent_id": document.parent_id,
            "kind": str(kind.value),
            **(event_payload or {}),
        },
        changes={"title": document.title},
        private=space.kind == KBSpaceKind.personal,
    )
    return document


@dataclass(frozen=True, slots=True)
class TreeItem:
    id: uuid.UUID
    parent_id: uuid.UUID | None
    title: str
    kind: str
    position: int
    level: str | None
    capabilities: list[str]


async def tree(session: AsyncSession, user: CurrentUser, space: KBSpace) -> list[TreeItem]:
    """Every document of the space the user may view; a subtree granted alone hangs at the root."""
    who = await access.principal(session, user)
    rows = await session.scalars(
        select(KBDocument)
        .where(
            KBDocument.space_id == space.id,
            KBDocument.archived_at.is_(None),
            KBDocument.kind.in_(CONTENT_DOCUMENT_KINDS),
            who.viewable(KBDocument.space_id, KBDocument.path),
        )
        .order_by(KBDocument.depth, KBDocument.position, KBDocument.created_at)
    )
    documents = list(rows)
    visible = {d.id for d in documents}
    return [
        TreeItem(
            id=d.id,
            parent_id=d.parent_id if d.parent_id in visible else None,
            title=d.title,
            kind=str(d.kind.value),
            position=d.position,
            level=who.document_level(d).code,
            capabilities=who.capabilities(space.id, d.path),
        )
        for d in documents
    ]


async def rename(
    session: AsyncSession,
    user: CurrentUser,
    document: KBDocument,
    title: str | None,
    summary: str | None = None,
) -> None:
    before = document.title
    if title is not None:
        document.title = title.strip()[:255] or before
    document.updated_by = user.id
    summary_changed = summary is not None and document.kind == KBDocumentKind.agent_skill
    if summary_changed:
        document.summary = summary.strip() or None
    if document.title == before and not summary_changed:
        return
    await session.flush()
    track(
        session,
        organization_id=document.organization_id,
        actor_id=user.id,
        action="kb.document.updated",
        target_type="kb_document",
        target_id=document.id,
        payload={"document_id": document.id, "space_id": document.space_id},
        changes={"title": {"before": before, "after": document.title}},
        private=await special_spaces.is_personal(session, document.space_id),
    )


async def move(
    session: AsyncSession,
    user: CurrentUser,
    document: KBDocument,
    *,
    parent_id: uuid.UUID | None,
    position: int | None,
) -> None:
    space, _ = await access.get_space(session, user, document.space_id)
    parent = await parent_for_create(session, user, space, parent_id)
    if parent is not None and parent.path.startswith(document.path):
        raise ConflictError("A document cannot be moved into itself", code="MOVE_INTO_SELF")
    old_path = document.path
    new_path = f"{parent.path if parent else '/'}{document.id}/"
    depth_delta = (parent.depth + 1 if parent else 0) - document.depth
    deepest = await session.scalar(
        select(func.max(KBDocument.depth)).where(KBDocument.path.startswith(old_path))
    )
    if (deepest or 0) + depth_delta >= get_settings().kb_tree_max_depth:
        raise ValidationError.single("parent_id", "TOO_DEEP", "The tree is too deep")
    siblings = list(
        await session.scalars(
            select(KBDocument)
            .where(
                KBDocument.space_id == document.space_id,
                KBDocument.parent_id.is_(None) if parent is None else KBDocument.parent_id == parent.id,
                KBDocument.archived_at.is_(None),
                KBDocument.id != document.id,
            )
            .order_by(KBDocument.position, KBDocument.created_at)
        )
    )
    index = len(siblings) if position is None else max(0, min(position, len(siblings)))
    siblings.insert(index, document)
    for number, sibling in enumerate(siblings, start=1):
        sibling.position = number
    if old_path != new_path:
        await session.execute(
            update(KBDocument)
            .where(KBDocument.path.startswith(old_path), KBDocument.id != document.id)
            .values(
                path=func.concat(new_path, func.substr(KBDocument.path, len(old_path) + 1)),
                depth=KBDocument.depth + depth_delta,
            )
            .execution_options(synchronize_session=False)
        )
        document.path = new_path
        document.depth += depth_delta
    previous_parent = document.parent_id
    document.parent_id = parent.id if parent else None
    await session.flush()
    track(
        session,
        organization_id=document.organization_id,
        actor_id=user.id,
        action="kb.document.moved",
        target_type="kb_document",
        target_id=document.id,
        payload={"document_id": document.id, "space_id": document.space_id, "position": index},
        changes={"parent_id": {"before": previous_parent, "after": document.parent_id}},
    )


async def archive(session: AsyncSession, user: CurrentUser, document: KBDocument) -> int:
    """Archive the document with its subtree; their search chunks go away at once."""
    ids = list(
        await session.scalars(
            select(KBDocument.id).where(
                KBDocument.path.startswith(document.path), KBDocument.archived_at.is_(None)
            )
        )
    )
    now = utcnow()
    await session.execute(
        update(KBDocument)
        .where(KBDocument.id.in_(ids))
        .values(archived_at=now, archived_by=user.id)
        .execution_options(synchronize_session=False)
    )
    await session.execute(delete(KBChunk).where(KBChunk.kb_document_id.in_(ids)))
    document.archived_at = now
    track(
        session,
        organization_id=document.organization_id,
        actor_id=user.id,
        action="kb.document.archived",
        target_type="kb_document",
        target_id=document.id,
        payload={"document_id": document.id, "space_id": document.space_id, "archived": len(ids)},
        changes={"title": document.title},
        private=await special_spaces.is_personal(session, document.space_id),
    )
    return len(ids)


async def breadcrumbs(session: AsyncSession, user: CurrentUser, document: KBDocument) -> list[KBDocument]:
    ancestor_ids = [uuid.UUID(p) for p in document.path.strip("/").split("/")[:-1] if p]
    if not ancestor_ids:
        return []
    who = await access.principal(session, user)
    rows = await session.scalars(
        select(KBDocument).where(
            KBDocument.id.in_(ancestor_ids),
            KBDocument.archived_at.is_(None),
            who.viewable(KBDocument.space_id, KBDocument.path),
        )
    )
    by_id = {d.id: d for d in rows}
    return [by_id[i] for i in ancestor_ids if i in by_id]


@dataclass(frozen=True, slots=True)
class Found:
    id: uuid.UUID
    title: str | None
    kind: str | None
    space_id: uuid.UUID | None
    accessible: bool
    archived: bool


async def lookup(session: AsyncSession, user: CurrentUser, ids: list[uuid.UUID]) -> list[Found]:
    """Live titles for mentions; a document the user may not view comes back without any details."""
    who = await access.principal(session, user)
    rows = await session.execute(
        select(KBDocument, KBSpace.archived_at)
        .join(KBSpace, KBSpace.id == KBDocument.space_id)
        .where(KBDocument.organization_id == user.organization_id, KBDocument.id.in_(ids))
    )
    found: dict[uuid.UUID, Found] = {}
    for document, space_archived in rows.all():
        if not who.permits(document.space_id, Level.view, document.path):
            continue
        archived = document.archived_at is not None or space_archived is not None
        found[document.id] = Found(
            id=document.id,
            title=None if archived else document.title,
            kind=str(document.kind.value),
            space_id=document.space_id,
            accessible=not archived,
            archived=archived,
        )
    return [found.get(i) or Found(i, None, None, None, accessible=False, archived=False) for i in ids]


async def find_by_title(
    session: AsyncSession,
    user: CurrentUser,
    query: str,
    *,
    space_id: uuid.UUID | None = None,
    limit: int = 10,
) -> list[tuple[KBDocument, str]]:
    """Viewable documents whose title contains the query (the mention picker, the quick search)."""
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
    if query.strip():
        stmt = stmt.where(KBDocument.title.ilike(f"%{_escape_like(query.strip())}%", escape="\\"))
    if space_id is not None:
        stmt = stmt.where(KBDocument.space_id == space_id)
    rows = await session.execute(
        stmt.order_by(func.length(KBDocument.title), KBDocument.title, KBDocument.id).limit(limit)
    )
    return [(document, name) for document, name in rows.all()]


async def resolve_titles(session: AsyncSession, space_id: uuid.UUID, titles: set[str]) -> dict[str, str]:
    """`[[Title]]` → document id within one space (case-insensitive, first match)."""
    if not titles:
        return {}
    rows = await session.execute(
        select(func.lower(KBDocument.title), KBDocument.id)
        .where(
            KBDocument.space_id == space_id,
            KBDocument.archived_at.is_(None),
            func.lower(KBDocument.title).in_([t.lower() for t in titles]),
        )
        .order_by(KBDocument.created_at)
    )
    result: dict[str, str] = {}
    for title, document_id in rows.all():
        result.setdefault(title, str(document_id))
    return result


async def space_names(session: AsyncSession, ids: set[uuid.UUID]) -> dict[uuid.UUID, str]:
    if not ids:
        return {}
    return dict((await session.execute(select(KBSpace.id, KBSpace.name).where(KBSpace.id.in_(ids)))).all())


def snippet(text: str, query: str, width: int = 240) -> str:
    """A piece of `text` around the first word of the query (or its beginning)."""
    flat = " ".join(text.split())
    lowered = flat.lower()
    positions = [lowered.find(w) for w in query.lower().split() if len(w) > 2 and lowered.find(w) >= 0]
    start = max(0, min(positions) - width // 3) if positions else 0
    piece = flat[start : start + width]
    return ("…" if start else "") + piece + ("…" if start + width < len(flat) else "")


async def set_cover(
    session: AsyncSession, user: CurrentUser, document: KBDocument, *, filename: str, content: bytes
) -> None:
    """Use an uploaded image as the document's cover (the previous custom cover is deleted)."""
    files.check_size(content)
    if sniff_image(content) is None:
        raise ValidationError.single(
            "file", "NOT_AN_IMAGE", "The cover must be a PNG, JPEG, GIF or WEBP image"
        )
    previous = document.cover_file_id
    row = await files.save(
        session,
        document=document,
        filename=filename,
        content=content,
        role=KBFileRole.inline,
        uploaded_by=user.id,
    )
    document.cover_file_id = row.id
    document.updated_by = user.id
    await session.flush()
    if previous:
        await files.remove(session, previous)
    _cover_changed(session, user, document, custom=True)


async def remove_cover(session: AsyncSession, user: CurrentUser, document: KBDocument) -> None:
    """Back to the generated cover."""
    previous = document.cover_file_id
    if previous is None:
        return
    document.cover_file_id = None
    await session.flush()
    await files.remove(session, previous)
    _cover_changed(session, user, document, custom=False)


def _cover_changed(session: AsyncSession, user: CurrentUser, document: KBDocument, *, custom: bool) -> None:
    track(
        session,
        organization_id=document.organization_id,
        actor_id=user.id,
        action="kb.document.updated",
        target_type="kb_document",
        target_id=document.id,
        payload={
            "document_id": document.id,
            "space_id": document.space_id,
            "cover": "custom" if custom else "generated",
        },
    )
