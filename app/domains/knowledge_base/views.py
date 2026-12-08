"""Models → API responses."""

import uuid

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.permissions import ROLE_NAMES, CurrentUser
from app.db.base import EDITABLE_DOCUMENT_KINDS, KBProposalStatus, KBSubjectType
from app.db.models import (
    Department,
    KBAccessRule,
    KBChangeProposal,
    KBDocument,
    KBDocumentVersion,
    KBFile,
    KBSpace,
    User,
)
from app.domains.knowledge_base import contents, documents, files, links, spaces
from app.domains.knowledge_base.access import Level, principal
from app.domains.knowledge_base.schemas import (
    Crumb,
    DocumentResponse,
    FileResponse,
    LinkResponse,
    ProposalResponse,
    RuleResponse,
    SpaceResponse,
    UserBrief,
    VersionDetail,
    VersionResponse,
)


def space(item: spaces.SpaceItem) -> SpaceResponse:
    return SpaceResponse(
        id=item.space.id,
        kind=item.space.kind.value,
        name=item.space.name,
        description=item.space.description,
        level=item.level.code,
        capabilities=item.capabilities,
        documents=item.documents,
        created_at=item.space.created_at,
        project_id=item.space.project_id,
    )


def user(row: User) -> UserBrief:
    return UserBrief(id=row.id, name=row.full_name or row.email, email=row.email)


def file(row: KBFile) -> FileResponse:
    return FileResponse(
        id=row.id,
        filename=row.filename,
        mime_type=row.mime_type,
        file_format=row.file_format,
        size_bytes=row.size_bytes,
        url=f"/api/v1/kb/files/{row.id}",
        extraction_note=row.extraction_note,
    )


async def rules(session: AsyncSession, rows: list[KBAccessRule]) -> list[RuleResponse]:
    user_ids = {r.subject_id for r in rows if r.subject_type == KBSubjectType.user and r.subject_id}
    department_ids = {
        r.subject_id for r in rows if r.subject_type == KBSubjectType.department and r.subject_id
    }
    names: dict[uuid.UUID, str] = {}
    if user_ids:
        for row in await session.scalars(select(User).where(User.id.in_(user_ids))):
            names[row.id] = row.full_name or row.email
    if department_ids:
        names.update(
            dict(
                (
                    await session.execute(
                        select(Department.id, Department.name).where(Department.id.in_(department_ids))
                    )
                ).all()
            )
        )
    result = []
    for rule in rows:
        if rule.subject_type == KBSubjectType.all:
            name: str | None = "Все сотрудники"
        elif rule.subject_type == KBSubjectType.role:
            name = ROLE_NAMES.get(rule.subject_role or "", rule.subject_role)
        else:
            name = names.get(rule.subject_id) if rule.subject_id else None
        result.append(
            RuleResponse(
                id=rule.id,
                subject_type=rule.subject_type,
                subject_id=rule.subject_id,
                subject_role=rule.subject_role,
                subject_name=name,
                level=rule.level,
            )
        )
    return result


async def document(
    session: AsyncSession, current_user: CurrentUser, row: KBDocument, level: Level
) -> DocumentResponse:
    space_row = await session.get(KBSpace, row.space_id)
    content = None
    revision = None
    if row.kind in EDITABLE_DOCUMENT_KINDS:
        stored = await contents.get_content(session, row.id)
        content, revision = dict(stored.content_json), stored.revision
    source = await files.source_file(session, row.id)
    responsible_ids = await spaces.effective_responsibles(session, row)
    responsible_users = (
        list(await session.scalars(select(User).where(User.id.in_(responsible_ids))))
        if responsible_ids
        else []
    )
    pending = await session.scalar(
        select(func.count())
        .select_from(KBChangeProposal)
        .where(KBChangeProposal.document_id == row.id, KBChangeProposal.status == KBProposalStatus.pending)
    )
    crumbs = await documents.breadcrumbs(session, current_user, row)
    return DocumentResponse(
        id=row.id,
        space_id=row.space_id,
        space_name=space_row.name if space_row else "",
        parent_id=row.parent_id,
        kind=str(row.kind.value),
        title=row.title,
        summary=row.summary,
        level=level.code,
        capabilities=(await principal(session, current_user)).capabilities(row.space_id, row.path),
        content=content,
        revision=revision,
        source_file=file(source) if source else None,
        cover_url=f"/api/v1/kb/files/{row.cover_file_id}" if row.cover_file_id else None,
        breadcrumbs=[Crumb(id=c.id, title=c.title) for c in crumbs],
        responsibles=[user(u) for u in responsible_users],
        pending_proposals=pending or 0,
        created_at=row.created_at,
        updated_at=row.updated_at,
        content_updated_at=row.content_updated_at,
    )


def link(item: links.LinkedDocument) -> LinkResponse:
    return LinkResponse(
        document_id=item.document_id,
        title=item.title,
        kind=item.kind,
        space_id=item.space_id,
        space_name=item.space_name,
        origin=item.origin,
        direction=item.direction,
        source_block_id=item.source_block_id,
        target_block_id=item.target_block_id,
    )


def version(row: KBDocumentVersion) -> VersionResponse:
    return VersionResponse(
        id=row.id,
        number=row.number,
        title=row.title,
        reason=str(row.reason.value),
        revision=row.revision,
        author_ids=list(row.author_ids or []),
        created_by=row.created_by,
        proposal_id=row.proposal_id,
        created_at=row.created_at,
    )


def version_detail(row: KBDocumentVersion) -> VersionDetail:
    base = version(row)
    return VersionDetail(
        **{f: getattr(base, f) for f in base.__struct_fields__}, content=dict(row.content_json)
    )


def proposal(row: KBChangeProposal, level: Level, *, can_approve: bool | None = None) -> ProposalResponse:
    return ProposalResponse(
        id=row.id,
        document_id=row.document_id,
        summary=row.summary,
        status=str(row.status.value),
        author_type=row.author_type,
        source=row.source,
        requested_by=row.requested_by,
        base_revision=row.base_revision,
        operations=[dict(o) for o in row.operations],
        decided_by=row.decided_by,
        decided_at=row.decided_at,
        applied_version_id=row.applied_version_id,
        created_at=row.created_at,
        can_apply=(level >= Level.approve if can_approve is None else can_approve)
        and row.status == KBProposalStatus.pending,
    )
