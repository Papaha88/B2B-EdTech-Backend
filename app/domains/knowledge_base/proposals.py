"""Proposed changes of a page: block-level operations that nobody applies without the `approve` level.

Operation: {id, op: replace|insert_after|insert_before|delete, block_id, before, after, status}.
`before` is the block as it was when the change was proposed: the collab service applies an operation only
if the block is still exactly that (otherwise the operation is a `conflict`).
"""

import uuid
from dataclasses import dataclass
from typing import Literal

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import ConflictError, ForbiddenError, NotFoundError, ValidationError
from app.core.permissions import CurrentUser
from app.db.base import (
    EDITABLE_DOCUMENT_KINDS,
    KBAccessLevel,
    KBProposalStatus,
    KBSubjectType,
    KBVersionReason,
    utcnow,
)
from app.db.models import KBAccessRule, KBChangeProposal, KBDocument, KBSpace, Project, ProjectMember
from app.domains.knowledge_base import access, collab, contents, documents, spaces, special_spaces, versions
from app.domains.knowledge_base.access import Level
from app.domains.knowledge_base.content import markdown
from app.domains.knowledge_base.content.schema import Node, block_id, doc_from_blocks, top_blocks
from app.domains.knowledge_base.tracking import track

OPS = ("replace", "insert_after", "insert_before", "delete")
MAX_OPERATIONS = 50

type Operation = dict[str, object]


@dataclass(frozen=True, slots=True)
class Draft:
    """An operation as written by the AI (new content in Markdown)."""

    op: str
    block_id: str
    markdown: str = ""


def _after_blocks(
    text: str, resolve: markdown.TitleResolver, keep_id: str | None, before: Node | None
) -> list[Node]:
    if not text.strip():
        return []
    blocks = top_blocks(doc_from_blocks(markdown.parse_blocks(text, resolve)))
    if keep_id and before is not None and blocks and blocks[0].get("type") == before.get("type"):
        attrs = blocks[0].get("attrs")
        if isinstance(attrs, dict):
            attrs["id"] = keep_id
    return blocks


async def build_operations(
    session: AsyncSession, document: KBDocument, drafts: list[Draft]
) -> tuple[list[Operation], int]:
    """Validated operations against the stored content; returns them with the content revision."""
    if not drafts:
        raise ValidationError.single("operations", "NO_OPERATIONS", "Nothing to change")
    if len(drafts) > MAX_OPERATIONS:
        raise ValidationError.single("operations", "TOO_MANY_OPERATIONS", "Too many operations")
    content = await contents.get_content(session, document.id)
    blocks = {block_id(b): b for b in top_blocks(content.content_json)}
    titles: set[str] = set()
    for draft in drafts:
        titles |= markdown.wiki_titles(draft.markdown)
    resolved = await documents.resolve_titles(session, document.space_id, titles)
    operations: list[Operation] = []
    touched: set[str] = set()
    for index, draft in enumerate(drafts):
        field = f"operations[{index}]"
        if draft.op not in OPS:
            raise ValidationError.single(field, "UNKNOWN_OPERATION", f"Unknown operation {draft.op}")
        anchor = blocks.get(draft.block_id)
        if anchor is None:
            raise ValidationError.single(field, "UNKNOWN_BLOCK", f"Block {draft.block_id} is not in the page")
        if draft.op in ("replace", "delete"):
            if draft.block_id in touched:
                raise ValidationError.single(field, "BLOCK_CHANGED_TWICE", "A block may be changed only once")
            touched.add(draft.block_id)
        after: list[Node] = []
        if draft.op != "delete":
            after = _after_blocks(
                draft.markdown,
                lambda t: resolved.get(t.lower()),
                draft.block_id if draft.op == "replace" else None,
                anchor,
            )
            if not after:
                raise ValidationError.single(field, "EMPTY_CONTENT", "New content is empty")
        operations.append(
            {
                "id": str(uuid.uuid4()),
                "op": draft.op,
                "block_id": draft.block_id,
                "before": dict(anchor),
                "after": [dict(b) for b in after],
                "status": "pending",
            }
        )
    return operations, content.revision


async def _notify_ids(session: AsyncSession, document: KBDocument, requester: uuid.UUID) -> list[str]:
    ids = await spaces.effective_responsibles(session, document)
    project_id = await session.scalar(select(KBSpace.project_id).where(KBSpace.id == document.space_id))
    if project_id is not None:
        project_responsibles = list(
            await session.scalars(
                select(ProjectMember.user_id)
                .join(Project, Project.id == ProjectMember.project_id)
                .where(
                    ProjectMember.project_id == project_id,
                    ProjectMember.access_level == "responsible",
                    Project.archived_at.is_(None),
                )
            )
        )
        manager_id = await session.scalar(select(Project.manager_id).where(Project.id == project_id))
        ids = [*ids, *project_responsibles, manager_id]
    if not ids:
        ids = list(
            await session.scalars(
                select(KBAccessRule.subject_id).where(
                    KBAccessRule.space_id == document.space_id,
                    KBAccessRule.document_id.is_(None),
                    KBAccessRule.subject_type == KBSubjectType.user,
                    KBAccessRule.level == KBAccessLevel.manage,
                )
            )
        )
    return [str(i) for i in dict.fromkeys(ids) if i and i != requester]


async def create(
    session: AsyncSession,
    user: CurrentUser,
    document: KBDocument,
    *,
    summary: str,
    drafts: list[Draft],
    author_type: Literal["ai", "user"],
    source: str,
    chat_message_id: uuid.UUID | None = None,
) -> KBChangeProposal:
    if document.kind not in EDITABLE_DOCUMENT_KINDS:
        raise ConflictError("Only pages can be changed", code="NOT_A_PAGE")
    operations, revision = await build_operations(session, document, drafts)
    proposal = KBChangeProposal(
        id=uuid.uuid4(),
        organization_id=document.organization_id,
        space_id=document.space_id,
        document_id=document.id,
        author_type=author_type,
        source=source,
        requested_by=user.id,
        chat_message_id=chat_message_id,
        summary=summary.strip()[:5000] or "Изменения документа",
        base_revision=revision,
        operations=[dict(o) for o in operations],
        status=KBProposalStatus.pending,
    )
    session.add(proposal)
    await session.flush()
    may_approve = (await access.principal(session, user)).permits(
        document.space_id, Level.approve, document.path
    )
    notify = [] if may_approve else await _notify_ids(session, document, user.id)
    track(
        session,
        organization_id=document.organization_id,
        actor_id=user.id,
        action="kb.proposal.created",
        target_type="kb_proposal",
        target_id=proposal.id,
        payload={
            "proposal_id": proposal.id,
            "document_id": document.id,
            "space_id": document.space_id,
            "document_title": document.title,
            "author_type": author_type,
            "operations": len(operations),
            "notify_ids": notify,
        },
        private=await special_spaces.is_personal(session, document.space_id),
    )
    return proposal


async def get(
    session: AsyncSession, user: CurrentUser, proposal_id: uuid.UUID, *, lock: bool = False
) -> tuple[KBChangeProposal, KBDocument, Level]:
    stmt = select(KBChangeProposal).where(
        KBChangeProposal.id == proposal_id, KBChangeProposal.organization_id == user.organization_id
    )
    if lock:
        stmt = stmt.with_for_update()
    proposal = await session.scalar(stmt)
    if proposal is None:
        raise NotFoundError("Proposal not found")
    try:
        document, level = await access.get_document(session, user, proposal.document_id)
    except NotFoundError:
        raise NotFoundError("Proposal not found") from None
    return proposal, document, level


async def list_for_document(
    session: AsyncSession, document: KBDocument, *, pending_only: bool
) -> list[KBChangeProposal]:
    stmt = select(KBChangeProposal).where(KBChangeProposal.document_id == document.id)
    if pending_only:
        stmt = stmt.where(KBChangeProposal.status == KBProposalStatus.pending)
    return list(await session.scalars(stmt.order_by(KBChangeProposal.created_at.desc()).limit(100)))


def _operations(proposal: KBChangeProposal) -> list[Operation]:
    return [dict(o) for o in proposal.operations]


async def apply(
    session: AsyncSession, user: CurrentUser, proposal_id: uuid.UUID, operation_ids: list[str] | None
) -> KBChangeProposal:
    proposal, document, level = await get(session, user, proposal_id, lock=True)
    if not (await access.principal(session, user)).permits(document.space_id, Level.approve, document.path):
        raise ForbiddenError("Applying changes requires the approve level")
    if proposal.status != KBProposalStatus.pending:
        raise ConflictError("The proposal has already been decided", code="PROPOSAL_DECIDED")
    operations = _operations(proposal)
    chosen = {str(o["id"]) for o in operations} if operation_ids is None else set(operation_ids)
    selected = [
        o for o in operations if str(o["id"]) in chosen and o.get("status") in ("pending", "conflict")
    ]
    if not selected:
        raise ValidationError.single("operation_ids", "NOTHING_SELECTED", "No operations selected")
    document_id, proposal_id = document.id, proposal.id
    locked = await contents.lock_document(session, document_id)
    await contents.checkpoint(session, locked, actor_id=user.id, reason=KBVersionReason.checkpoint)
    await session.commit()
    since = utcnow()
    result = await collab.get_client().apply(
        document_id,
        [{k: o[k] for k in ("id", "op", "block_id", "before", "after")} for o in selected],
    )
    proposal, document, _ = await get(session, user, proposal_id, lock=True)
    operations = _operations(proposal)
    applied = 0
    for operation in operations:
        op_id = str(operation["id"])
        if op_id in chosen:
            status = result.statuses.get(op_id, "conflict")
            operation["status"] = status
            applied += status == "applied"
        elif operation.get("status") == "pending":
            operation["status"] = "rejected"
    proposal.operations = [dict(o) for o in operations]
    if applied == 0:
        await session.flush()
        await session.commit()
        raise ConflictError("The page has changed since the proposal was made", code="PROPOSAL_CONFLICT")
    version = await versions.record_server_edit(
        session,
        document_id,
        result.content,
        since=since,
        reason=KBVersionReason.proposal,
        actor_id=user.id,
        proposal_id=proposal_id,
    )
    everything = all(o.get("status") == "applied" for o in operations)
    proposal.status = KBProposalStatus.applied if everything else KBProposalStatus.partially_applied
    proposal.decided_by = user.id
    proposal.decided_at = utcnow()
    proposal.applied_version_id = version.id
    await session.flush()
    track(
        session,
        organization_id=proposal.organization_id,
        actor_id=user.id,
        action="kb.proposal.applied",
        target_type="kb_proposal",
        target_id=proposal.id,
        payload={
            "proposal_id": proposal.id,
            "document_id": document_id,
            "space_id": proposal.space_id,
            "version_id": version.id,
            "applied": applied,
            "changed_block_ids": [str(o["block_id"]) for o in operations if o.get("status") == "applied"],
        },
    )
    return proposal


async def reject(session: AsyncSession, user: CurrentUser, proposal_id: uuid.UUID) -> KBChangeProposal:
    proposal, document, level = await get(session, user, proposal_id, lock=True)
    if (
        not (await access.principal(session, user)).permits(document.space_id, Level.approve, document.path)
        and proposal.requested_by != user.id
    ):
        raise ForbiddenError("Only an approver or the author can reject a proposal")
    if proposal.status != KBProposalStatus.pending:
        raise ConflictError("The proposal has already been decided", code="PROPOSAL_DECIDED")
    operations = _operations(proposal)
    for operation in operations:
        if operation.get("status") in ("pending", "conflict"):
            operation["status"] = "rejected"
    proposal.operations = [dict(o) for o in operations]
    proposal.status = KBProposalStatus.rejected
    proposal.decided_by = user.id
    proposal.decided_at = utcnow()
    await session.flush()
    track(
        session,
        organization_id=proposal.organization_id,
        actor_id=user.id,
        action="kb.proposal.rejected",
        target_type="kb_proposal",
        target_id=proposal.id,
        payload={
            "proposal_id": proposal.id,
            "document_id": proposal.document_id,
            "space_id": proposal.space_id,
        },
    )
    return proposal
