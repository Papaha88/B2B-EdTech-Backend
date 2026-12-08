"""The only way for an organization administrator to read a personal space: an audited Markdown export."""

import io
import re
import uuid
import zipfile

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.audit import record_action
from app.core.errors import ForbiddenError, NotFoundError
from app.core.events import emit_event
from app.core.permissions import CurrentUser
from app.db.base import EDITABLE_DOCUMENT_KINDS, KBFileRole
from app.db.models import KBDocument, KBFile, User
from app.domains.ai import attachments
from app.domains.knowledge_base import contents, files, special_spaces
from app.domains.knowledge_base.content import render

_UNSAFE = re.compile(r"[^\w\- .]+", re.UNICODE)


def _segment(title: str, document_id: uuid.UUID) -> str:
    cleaned = _UNSAFE.sub("_", title).strip(" .") or "page"
    return f"{cleaned[:80]}-{str(document_id)[:8]}"


async def export(session: AsyncSession, admin: CurrentUser, *, user_id: uuid.UUID, reason: str) -> bytes:
    if not admin.is_admin:
        raise ForbiddenError("Only an organization administrator can export a personal space")
    owner = await session.scalar(
        select(User).where(User.id == user_id, User.organization_id == admin.organization_id)
    )
    if owner is None:
        raise NotFoundError("User not found")
    space = await special_spaces.personal_space_of(session, admin.organization_id, owner.id)
    if space is None:
        raise NotFoundError("The user has no personal space")
    rows = list(
        await session.scalars(
            select(KBDocument)
            .where(KBDocument.space_id == space.id, KBDocument.archived_at.is_(None))
            .order_by(KBDocument.depth, KBDocument.position, KBDocument.created_at)
        )
    )
    names = {row.id: _segment(row.title, row.id) for row in rows}
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        for row in rows:
            folder = "/".join(
                names.get(uuid.UUID(part), part) for part in row.path.strip("/").split("/") if part
            )
            if row.kind in EDITABLE_DOCUMENT_KINDS:
                stored = await contents.get_content(session, row.id)
                body = render.markdown(stored.content_json)
                archive.writestr(f"{folder}/{names[row.id]}.md", f"# {row.title}\n\n{body}\n")
                continue
            source = await session.scalar(
                select(KBFile).where(KBFile.document_id == row.id, KBFile.role == KBFileRole.source)
            )
            if source is not None:
                content = await attachments.load(source.storage_key, files.root())
                archive.writestr(f"{folder}/{source.filename}", content)
    record_action(
        session,
        organization_id=admin.organization_id,
        actor_id=admin.id,
        action="kb.personal_space.exported",
        target_type="user",
        target_id=owner.id,
        metadata={"space_id": str(space.id), "documents": len(rows), "reason": reason},
    )
    emit_event(
        session,
        "kb.personal_space.exported",
        aggregate_type="user",
        aggregate_id=owner.id,
        actor_id=admin.id,
        organization_id=admin.organization_id,
        payload={"owner_id": str(owner.id), "reason": reason},
    )
    return buffer.getvalue()
