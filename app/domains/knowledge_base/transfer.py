"""Moving a page with its subpages out of the owner's personal space into a shared knowledge base."""

import uuid

from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.core.errors import ValidationError
from app.core.permissions import CurrentUser
from app.db.base import AGENT_DOCUMENT_KINDS, KBSpaceKind
from app.db.models import KBChangeProposal, KBChunk, KBDocument, KBSpace
from app.domains.knowledge_base import access, documents, special_spaces
from app.domains.knowledge_base.tracking import track


async def to_shared(
    session: AsyncSession,
    user: CurrentUser,
    document: KBDocument,
    *,
    space_id: uuid.UUID,
    parent_id: uuid.UUID | None,
) -> None:
    source = await session.get(KBSpace, document.space_id)
    if source is None or source.kind != KBSpaceKind.personal or source.owner_user_id != user.id:
        raise special_spaces.conflict(
            "Only pages of your personal space can be transferred", "PERSONAL_SPACE"
        )
    if document.kind in AGENT_DOCUMENT_KINDS:
        raise special_spaces.conflict("Agent rules and skills stay in their space", "AGENT_DOCUMENT")
    target, _ = await access.get_space(session, user, space_id)
    if target.kind != KBSpaceKind.shared:
        raise special_spaces.conflict(
            "Pages can be transferred only into a shared knowledge base", "PERSONAL_SPACE"
        )
    parent = await documents.parent_for_create(session, user, target, parent_id)
    old_path = document.path
    new_path = f"{parent.path if parent else '/'}{document.id}/"
    depth_delta = (parent.depth + 1 if parent else 0) - document.depth
    deepest = await session.scalar(
        select(func.max(KBDocument.depth)).where(
            KBDocument.space_id == source.id, KBDocument.path.startswith(old_path)
        )
    )
    if (deepest or 0) + depth_delta >= get_settings().kb_tree_max_depth:
        raise ValidationError.single("parent_id", "TOO_DEEP", "The tree is too deep")
    subtree = select(KBDocument.id).where(
        KBDocument.space_id == source.id, KBDocument.path.startswith(old_path)
    )
    ids = list(await session.scalars(subtree))
    position = await documents.next_position(session, target.id, parent.id if parent else None)
    await session.execute(
        update(KBDocument)
        .where(KBDocument.id.in_(ids), KBDocument.id != document.id)
        .values(
            space_id=target.id,
            path=func.concat(new_path, func.substr(KBDocument.path, len(old_path) + 1)),
            depth=KBDocument.depth + depth_delta,
        )
        .execution_options(synchronize_session=False)
    )
    await session.execute(
        update(KBChunk)
        .where(KBChunk.kb_document_id.in_(ids))
        .values(kb_space_id=target.id)
        .execution_options(synchronize_session=False)
    )
    await session.execute(
        update(KBChangeProposal)
        .where(KBChangeProposal.document_id.in_(ids))
        .values(space_id=target.id)
        .execution_options(synchronize_session=False)
    )
    document.space_id = target.id
    document.parent_id = parent.id if parent else None
    document.path = new_path
    document.depth += depth_delta
    document.position = position
    document.updated_by = user.id
    await session.flush()
    access.forget(session)
    track(
        session,
        organization_id=document.organization_id,
        actor_id=user.id,
        action="kb.document.transferred",
        target_type="kb_document",
        target_id=document.id,
        payload={"document_id": document.id, "space_id": target.id, "documents": len(ids)},
        changes={"space_id": {"before": None, "after": str(target.id)}},
    )
