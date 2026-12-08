"""Agent rules and skills: special pages of a space that steer the AI agent of everyone who sees the space.

A space has at most one rules page and any number of skills. They are edited like ordinary pages (collab,
versions, proposals) but stay out of the tree, search, graph and the retrieval index: the agent receives them
directly. A skill carries a summary (when to use it); the agent sees only the summaries and loads a skill's
text on demand.
"""

import uuid

from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import ConflictError, NotFoundError, ValidationError
from app.core.permissions import CurrentUser
from app.db.base import AGENT_DOCUMENT_KINDS, KBDocumentKind, KBProposalStatus, KBVersionReason
from app.db.models import KBChangeProposal, KBDocument, KBDocumentContent, KBDocumentVersion, KBSpace
from app.domains.knowledge_base import access, contents, documents, importer, proposals
from app.domains.knowledge_base.access import Level
from app.domains.knowledge_base.content import render
from app.domains.knowledge_base.content.schema import block_id, top_blocks
from app.domains.knowledge_base.proposals import Draft

RULES_TITLE = "Правила ИИ"
SKILL_SOURCE = "ai_memory"


async def _agent_documents(session: AsyncSession, space_id: uuid.UUID) -> list[KBDocument]:
    return list(
        await session.scalars(
            select(KBDocument)
            .where(
                KBDocument.space_id == space_id,
                KBDocument.kind.in_(AGENT_DOCUMENT_KINDS),
                KBDocument.archived_at.is_(None),
            )
            .order_by(KBDocument.kind, KBDocument.title, KBDocument.id)
        )
    )


async def rules_of(session: AsyncSession, space_id: uuid.UUID) -> KBDocument | None:
    return await session.scalar(
        select(KBDocument).where(
            KBDocument.space_id == space_id,
            KBDocument.kind == KBDocumentKind.agent_rules,
            KBDocument.archived_at.is_(None),
        )
    )


async def overview(
    session: AsyncSession, user: CurrentUser, space: KBSpace
) -> tuple[KBDocument | None, list[KBDocument]]:
    await access.get_space(session, user, space.id)
    rows = await _agent_documents(session, space.id)
    rules = next((d for d in rows if d.kind == KBDocumentKind.agent_rules), None)
    skills = [d for d in rows if d.kind == KBDocumentKind.agent_skill]
    hidden = await hidden_drafts(session, [d.id for d in skills])
    return rules, [d for d in skills if d.id not in hidden]


async def hidden_drafts(session: AsyncSession, skill_ids: list[uuid.UUID]) -> set[uuid.UUID]:
    """Skills that exist only as an AI proposal not applied yet: empty content and a pending proposal."""
    if not skill_ids:
        return set()
    empty = set(
        await session.scalars(
            select(KBDocumentContent.document_id).where(
                KBDocumentContent.document_id.in_(skill_ids), KBDocumentContent.plain_text == ""
            )
        )
    )
    if not empty:
        return set()
    return set(
        await session.scalars(
            select(KBChangeProposal.document_id).where(
                KBChangeProposal.document_id.in_(empty),
                KBChangeProposal.status == KBProposalStatus.pending,
                KBChangeProposal.source == SKILL_SOURCE,
            )
        )
    )


async def updated_by_ai(session: AsyncSession, document_ids: list[uuid.UUID]) -> set[uuid.UUID]:
    """Documents whose latest version was written by the background self-update."""
    if not document_ids:
        return set()
    latest = (
        select(KBDocumentVersion.document_id, func.max(KBDocumentVersion.number).label("number"))
        .where(KBDocumentVersion.document_id.in_(document_ids))
        .group_by(KBDocumentVersion.document_id)
        .subquery()
    )
    rows = await session.scalars(
        select(KBDocumentVersion.document_id)
        .join(
            latest,
            (latest.c.document_id == KBDocumentVersion.document_id)
            & (latest.c.number == KBDocumentVersion.number),
        )
        .where(KBDocumentVersion.reason == KBVersionReason.ai_memory)
    )
    return set(rows)


async def ensure_rules(session: AsyncSession, user: CurrentUser, space: KBSpace) -> KBDocument:
    existing = await rules_of(session, space.id)
    if existing is not None:
        return existing
    try:
        async with session.begin_nested():
            return await documents.create(
                session, user, space, parent_id=None, title=RULES_TITLE, kind=KBDocumentKind.agent_rules
            )
    except IntegrityError:
        created = await rules_of(session, space.id)
        if created is None:
            raise
        return created


async def create_skill(
    session: AsyncSession,
    user: CurrentUser,
    space: KBSpace,
    *,
    title: str,
    summary: str,
    markdown: str | None,
) -> KBDocument:
    content = await importer.markdown_page(session, space.id, markdown) if markdown else None
    return await documents.create(
        session,
        user,
        space,
        parent_id=None,
        title=title,
        kind=KBDocumentKind.agent_skill,
        doc=content,
        reason=KBVersionReason.import_ if content is not None else None,
        summary=summary.strip() or None,
    )


async def read_skill(session: AsyncSession, user: CurrentUser, skill_id: uuid.UUID) -> tuple[KBDocument, str]:
    document, _ = await access.get_document(session, user, skill_id)
    if document.kind != KBDocumentKind.agent_skill:
        raise NotFoundError("Skill not found")
    stored = await contents.get_content(session, document.id)
    return document, render.markdown(stored.content_json)


async def as_markdown(session: AsyncSession, document: KBDocument) -> str:
    stored = await contents.get_content(session, document.id)
    return render.markdown(stored.content_json)


async def replacement_drafts(session: AsyncSession, document: KBDocument, markdown: str) -> list[Draft]:
    """Operations that turn the whole page into `markdown`: the first block is replaced, the rest deleted."""
    stored = await contents.get_content(session, document.id)
    ids = [i for i in (block_id(b) for b in top_blocks(stored.content_json)) if i]
    if not ids:
        raise ConflictError("The page has no blocks to replace", code="EMPTY_PAGE")
    return [Draft(op="replace", block_id=ids[0], markdown=markdown)] + [
        Draft(op="delete", block_id=i) for i in ids[1:]
    ]


async def propose(
    session: AsyncSession,
    user: CurrentUser,
    space_id: uuid.UUID,
    *,
    target_id: uuid.UUID | None,
    title: str | None,
    summary: str | None,
    markdown: str,
    reason: str,
) -> tuple[KBChangeProposal, KBDocument, Level]:
    """A pending (never auto-applied) change of the rules or a skill of the space, or a new skill."""
    if not markdown.strip():
        raise ValidationError.single("markdown", "EMPTY_CONTENT", "New content is empty")
    space, _ = await access.get_space(session, user, space_id)
    if target_id is not None:
        document, level = await access.get_document(session, user, target_id)
        if document.space_id != space.id or document.kind not in AGENT_DOCUMENT_KINDS:
            raise ValidationError.single("target_id", "NOT_AN_AGENT_DOCUMENT", "Not a rules or skill page")
    elif title and title.strip():
        document = await create_skill(session, user, space, title=title, summary=summary or "", markdown=None)
        document, level = await access.get_document(session, user, document.id)
    else:
        document = await ensure_rules(session, user, space)
        document, level = await access.get_document(session, user, document.id)
    if summary is not None and document.kind == KBDocumentKind.agent_skill and target_id is not None:
        await access.get_document(session, user, document.id, Level.edit)
        await documents.rename(session, user, document, None, summary)
    proposal = await proposals.create(
        session,
        user,
        document,
        summary=reason,
        drafts=await replacement_drafts(session, document, markdown),
        author_type="ai",
        source=SKILL_SOURCE,
    )
    return proposal, document, level


async def discard_unused_skill(session: AsyncSession, user: CurrentUser, proposal: KBChangeProposal) -> None:
    """A skill created empty only to carry a rejected AI proposal disappears with it."""
    document = await session.get(KBDocument, proposal.document_id)
    if document is None or document.kind != KBDocumentKind.agent_skill or proposal.source != SKILL_SOURCE:
        return
    others = await session.scalar(
        select(func.count())
        .select_from(KBChangeProposal)
        .where(KBChangeProposal.document_id == document.id, KBChangeProposal.id != proposal.id)
    )
    text = await session.scalar(
        select(KBDocumentContent.plain_text).where(KBDocumentContent.document_id == document.id)
    )
    if not others and not (text or "").strip():
        await documents.archive(session, user, document)
