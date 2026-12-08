"""Writes of the background self-update: only rules and skill pages, always as a new version (one-click rollback)."""

import uuid

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.errors import ConflictError
from app.db.base import (
    AGENT_DOCUMENT_KINDS,
    KBDocumentKind,
    KBSpaceKind,
    KBVersionReason,
    UserStatus,
    utcnow,
)
from app.db.models import KBDocument, KBSpace, User
from app.domains.knowledge_base import agent_docs, collab, contents, importer, spaces, versions
from app.domains.knowledge_base.collab import CollabUnavailableError
from app.domains.knowledge_base.content.schema import empty_doc
from app.domains.knowledge_base.tracking import track


async def _insert(
    session: AsyncSession, space: KBSpace, kind: KBDocumentKind, title: str, summary: str | None
) -> KBDocument:
    document_id = uuid.uuid4()
    document = KBDocument(
        id=document_id,
        organization_id=space.organization_id,
        space_id=space.id,
        parent_id=None,
        path=f"/{document_id}/",
        depth=0,
        position=0,
        kind=kind,
        title=title.strip()[:255] or "Без названия",
        summary=summary,
        created_by=space.owner_user_id,
        updated_by=space.owner_user_id,
    )
    session.add(document)
    await session.flush()
    await contents.set_content(session, document, empty_doc(), actor_id=None, reason=None)
    return document


async def rules_document(session: AsyncSession, space: KBSpace) -> KBDocument:
    existing = await agent_docs.rules_of(session, space.id)
    if existing is not None:
        return existing
    return await _insert(session, space, KBDocumentKind.agent_rules, agent_docs.RULES_TITLE, None)


async def skill_document(
    session: AsyncSession, space: KBSpace, skill_id: uuid.UUID | None, title: str, summary: str | None
) -> KBDocument:
    if skill_id is not None:
        existing = await session.scalar(
            select(KBDocument).where(
                KBDocument.id == skill_id,
                KBDocument.space_id == space.id,
                KBDocument.kind == KBDocumentKind.agent_skill,
                KBDocument.archived_at.is_(None),
            )
        )
        if existing is not None:
            if summary:
                existing.summary = summary
            return existing
    return await _insert(session, space, KBDocumentKind.agent_skill, title, summary)


async def write(
    sessionmaker: async_sessionmaker[AsyncSession], document_id: uuid.UUID, markdown: str
) -> None:
    """Replace the page content; open editors receive it live through the collab service when it is up."""
    async with sessionmaker() as session, session.begin():
        document = await contents.lock_document(session, document_id)
        if document.kind not in AGENT_DOCUMENT_KINDS:
            raise ConflictError("The background self-update writes only rules and skills", code="NOT_AGENT")
        target = await importer.markdown_page(session, document.space_id, markdown)
        await contents.checkpoint(session, document, actor_id=None, reason=KBVersionReason.checkpoint)
    since = utcnow()
    try:
        live = await collab.get_client().replace(document_id, target)
    except CollabUnavailableError:
        live = None
    async with sessionmaker() as session, session.begin():
        document = await contents.lock_document(session, document_id)
        if live is None:
            await contents.set_content(
                session, document, target, actor_id=None, reason=KBVersionReason.ai_memory
            )
        else:
            await versions.record_server_edit(
                session, document_id, live, since=since, reason=KBVersionReason.ai_memory, actor_id=None
            )
        document.content_updated_at = utcnow()
        space = await session.get(KBSpace, document.space_id)
        personal = space is not None and space.kind == KBSpaceKind.personal
        notify = [] if personal else [str(u) for u in await spaces.effective_responsibles(session, document)]
        if space is not None and space.kind == KBSpaceKind.organization and not notify:
            notify = [
                str(u)
                for u in await session.scalars(
                    select(User.id).where(
                        User.organization_id == space.organization_id,
                        User.role_code == "admin",
                        User.status == UserStatus.active,
                    )
                )
            ]
        track(
            session,
            organization_id=document.organization_id,
            actor_id=None,
            actor_type="system",
            action="kb.agent_memory.updated",
            target_type="kb_document",
            target_id=document.id,
            payload={
                "document_id": document.id,
                "space_id": document.space_id,
                "kind": str(document.kind.value),
                "document_title": document.title,
                "notify_ids": notify,
            },
            private=personal,
        )
