"""Page content: stores coming from the collab service, server-side replacements, versions."""

import uuid
from dataclasses import dataclass
from datetime import timedelta

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import undefer

from app.config import get_settings
from app.core.errors import NotFoundError, PayloadTooLargeError
from app.db.base import KBVersionReason, utcnow
from app.db.models import KBDocument, KBDocumentContent, KBDocumentVersion, User
from app.domains.knowledge_base import links
from app.domains.knowledge_base.content import render
from app.domains.knowledge_base.content.schema import JSON, Node, normalize_doc
from app.domains.knowledge_base.tracking import track


def check_size(raw_size: int) -> None:
    if raw_size > get_settings().kb_content_max_bytes:
        raise PayloadTooLargeError("Document content is too large", code="CONTENT_TOO_LARGE")


async def get_content(
    session: AsyncSession, document_id: uuid.UUID, *, with_state: bool = False
) -> KBDocumentContent:
    stmt = select(KBDocumentContent).where(KBDocumentContent.document_id == document_id)
    if with_state:
        stmt = stmt.options(undefer(KBDocumentContent.ydoc_state))
    content = await session.scalar(stmt)
    if content is None:
        raise NotFoundError("Document has no content")
    return content


async def latest_version(session: AsyncSession, document_id: uuid.UUID) -> KBDocumentVersion | None:
    return await session.scalar(
        select(KBDocumentVersion)
        .options(undefer(KBDocumentVersion.content_json))
        .where(KBDocumentVersion.document_id == document_id)
        .order_by(KBDocumentVersion.number.desc())
        .limit(1)
    )


async def add_version(
    session: AsyncSession,
    document: KBDocument,
    doc: Node,
    *,
    revision: int,
    reason: KBVersionReason,
    author_ids: list[uuid.UUID],
    created_by: uuid.UUID | None,
    proposal_id: uuid.UUID | None = None,
) -> KBDocumentVersion:
    """A new immutable snapshot. The caller holds the row lock of the document (version numbering)."""
    number = (
        await session.scalar(
            select(func.max(KBDocumentVersion.number)).where(KBDocumentVersion.document_id == document.id)
        )
        or 0
    ) + 1
    version = KBDocumentVersion(
        id=uuid.uuid4(),
        organization_id=document.organization_id,
        document_id=document.id,
        number=number,
        title=document.title,
        content_json=dict(doc),
        revision=revision,
        reason=reason,
        author_ids=[str(a) for a in dict.fromkeys(author_ids)],
        created_by=created_by,
        proposal_id=proposal_id,
    )
    session.add(version)
    await session.flush()
    track(
        session,
        organization_id=document.organization_id,
        actor_id=created_by,
        action="kb.document.content_checkpointed",
        target_type="kb_document",
        target_id=document.id,
        payload={
            "document_id": document.id,
            "space_id": document.space_id,
            "version_id": version.id,
            "version_number": number,
            "reason": str(reason.value),
            "author_ids": version.author_ids,
        },
        audit=False,
    )
    return version


async def lock_document(session: AsyncSession, document_id: uuid.UUID) -> KBDocument:
    document = await session.scalar(select(KBDocument).where(KBDocument.id == document_id).with_for_update())
    if document is None:
        raise NotFoundError("Document not found")
    return document


async def checkpoint(
    session: AsyncSession, document: KBDocument, *, actor_id: uuid.UUID | None, reason: KBVersionReason
) -> KBDocumentVersion | None:
    """Snapshot the stored content unless the latest version already has it."""
    content = await get_content(session, document.id)
    latest = await latest_version(session, document.id)
    if latest is not None and latest.content_json == content.content_json:
        return None
    return await add_version(
        session,
        document,
        content.content_json,
        revision=content.revision,
        reason=reason,
        author_ids=[content.updated_by] if content.updated_by else [],
        created_by=actor_id,
    )


@dataclass(frozen=True, slots=True)
class Stored:
    revision: int
    version_number: int | None


def _apply(content: KBDocumentContent, document: KBDocument, doc: Node, actor_id: uuid.UUID | None) -> None:
    content.content_json = dict(doc)
    content.plain_text = render.plain_text(doc)
    content.revision += 1
    content.updated_at = utcnow()
    content.updated_by = actor_id
    document.content_updated_at = content.updated_at
    if actor_id:
        document.updated_by = actor_id


async def store_state(
    session: AsyncSession,
    document_id: uuid.UUID,
    *,
    ydoc_state: bytes,
    content_json: JSON,
    editor_ids: list[uuid.UUID],
    checkpoint_now: bool,
) -> Stored:
    """Persist what the collab service holds. A version is cut on checkpoint (last editor left) or when the
    latest version is older than KB_VERSION_INTERVAL_MINUTES, and only if the content changed."""
    document = await lock_document(session, document_id)
    content = await get_content(session, document_id, with_state=True)
    doc = normalize_doc(content_json)
    if editor_ids:
        known = set(
            await session.scalars(
                select(User.id).where(
                    User.id.in_(editor_ids), User.organization_id == document.organization_id
                )
            )
        )
        editor_ids = [e for e in editor_ids if e in known]
    actor = editor_ids[0] if editor_ids else None
    changed = content.content_json != doc
    content.ydoc_state = ydoc_state
    if changed:
        _apply(content, document, doc, actor)
        await links.rebuild_content_links(session, document, doc)
    latest = await latest_version(session, document_id)
    interval = timedelta(minutes=get_settings().kb_version_interval_minutes)
    due = checkpoint_now or latest is None or latest.created_at <= utcnow() - interval
    version = None
    if due and (latest is None or latest.content_json != doc):
        version = await add_version(
            session,
            document,
            doc,
            revision=content.revision,
            reason=KBVersionReason.checkpoint if checkpoint_now else KBVersionReason.autosave,
            author_ids=editor_ids,
            created_by=actor,
        )
    await session.flush()
    return Stored(revision=content.revision, version_number=version.number if version else None)


async def set_content(
    session: AsyncSession,
    document: KBDocument,
    doc: Node,
    *,
    actor_id: uuid.UUID | None,
    reason: KBVersionReason | None,
) -> KBDocumentVersion | None:
    """Replace a page's content outside of the collab service (new page, import, conversion). The Yjs state
    is dropped so that the collab service seeds the next session from this JSON. `reason` None: no version."""
    content = await session.get(KBDocumentContent, document.id)
    if content is None:
        content = KBDocumentContent(document_id=document.id, content_json={}, plain_text="", revision=0)
        session.add(content)
    content.ydoc_state = None
    _apply(content, document, doc, actor_id)
    await session.flush()
    await links.rebuild_content_links(session, document, doc)
    if reason is None:
        return None
    return await add_version(
        session,
        document,
        doc,
        revision=content.revision,
        reason=reason,
        author_ids=[actor_id] if actor_id else [],
        created_by=actor_id,
    )
