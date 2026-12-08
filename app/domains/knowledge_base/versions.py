"""Version history of a page and restoring an old version through the collab service."""

import uuid
from datetime import datetime

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import undefer

from app.core.errors import ConflictError, NotFoundError
from app.core.permissions import CurrentUser
from app.db.base import EDITABLE_DOCUMENT_KINDS, KBVersionReason, utcnow
from app.db.models import KBDocument, KBDocumentVersion
from app.domains.knowledge_base import collab, contents
from app.domains.knowledge_base.content.schema import Node, normalize_doc
from app.domains.knowledge_base.tracking import track


async def list_versions(
    session: AsyncSession, document: KBDocument, limit: int = 200
) -> list[KBDocumentVersion]:
    return list(
        await session.scalars(
            select(KBDocumentVersion)
            .where(KBDocumentVersion.document_id == document.id)
            .order_by(KBDocumentVersion.number.desc())
            .limit(limit)
        )
    )


async def get_version(session: AsyncSession, document: KBDocument, number: int) -> KBDocumentVersion:
    version = await session.scalar(
        select(KBDocumentVersion)
        .options(undefer(KBDocumentVersion.content_json))
        .where(KBDocumentVersion.document_id == document.id, KBDocumentVersion.number == number)
    )
    if version is None:
        raise NotFoundError("Version not found")
    return version


async def record_server_edit(
    session: AsyncSession,
    document_id: uuid.UUID,
    doc: Node,
    *,
    since: datetime,
    reason: KBVersionReason,
    actor_id: uuid.UUID | None,
    proposal_id: uuid.UUID | None = None,
) -> KBDocumentVersion:
    """Version for a change the collab service has just applied. The service stores the result right away,
    which may already have cut a version with this content: that one is labelled instead of duplicated."""
    document = await contents.lock_document(session, document_id)
    latest = await contents.latest_version(session, document_id)
    if latest is not None and latest.created_at >= since and latest.content_json == doc:
        latest.reason = reason
        latest.proposal_id = proposal_id
        latest.created_by = actor_id
        await session.flush()
        return latest
    content = await contents.get_content(session, document_id)
    return await contents.add_version(
        session,
        document,
        doc,
        revision=content.revision,
        reason=reason,
        author_ids=[actor_id] if actor_id else [],
        created_by=actor_id,
        proposal_id=proposal_id,
    )


async def restore(
    session: AsyncSession, user: CurrentUser, document: KBDocument, number: int
) -> KBDocumentVersion:
    if document.kind not in EDITABLE_DOCUMENT_KINDS:
        raise ConflictError("Only pages have versions", code="NOT_A_PAGE")
    version = await get_version(session, document, number)
    target = normalize_doc(version.content_json)
    document_id, space_id = document.id, document.space_id
    locked = await contents.lock_document(session, document_id)
    await contents.checkpoint(session, locked, actor_id=user.id, reason=KBVersionReason.checkpoint)
    # the collab service stores the result through the API: no lock may be held while it works
    await session.commit()
    since = utcnow()
    live = await collab.get_client().replace(document_id, target)
    restored = await record_server_edit(
        session, document_id, live, since=since, reason=KBVersionReason.restore, actor_id=user.id
    )
    track(
        session,
        organization_id=user.organization_id,
        actor_id=user.id,
        action="kb.document.restored",
        target_type="kb_document",
        target_id=document_id,
        payload={
            "document_id": document_id,
            "space_id": space_id,
            "restored_number": number,
            "version_id": restored.id,
        },
        changes={"version": number},
    )
    return restored
