"""Remove an account and record the work needed outside PostgreSQL."""

from sqlalchemy import Text, cast, delete, or_, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import AuthenticationError
from app.core.permissions import CurrentUser
from app.core.security import verify_password
from app.db.base import KBSpaceKind
from app.db.models import (
    AccountErasure,
    AIAttachment,
    AIConversation,
    AIRun,
    AIUsageDaily,
    AuditRecord,
    EmailTask,
    KBAccessRule,
    KBDocument,
    KBFile,
    KBSpace,
    OutboxEvent,
    User,
)

# Coordinate deletion with analytics ingestion so an in-flight batch cannot
# repopulate ClickHouse after the erasure worker has removed the old events.
ANALYTICS_SHARED_LOCK = text("SELECT pg_advisory_xact_lock_shared(24793, 1)")
ANALYTICS_EXCLUSIVE_LOCK = text("SELECT pg_advisory_xact_lock(24793, 1)")


async def erase_account(session: AsyncSession, current: CurrentUser, password: str) -> None:
    user = await session.scalar(
        select(User)
        .where(User.id == current.id, User.organization_id == current.organization_id)
        .with_for_update()
    )
    verified = await verify_password(user.password_hash if user else None, password)
    if user is None or not verified:
        raise AuthenticationError("Invalid credentials")

    await session.execute(ANALYTICS_EXCLUSIVE_LOCK)
    user_id = str(user.id)
    attachment_keys = await session.scalars(
        select(AIAttachment.storage_key)
        .join(AIConversation, AIConversation.id == AIAttachment.conversation_id)
        .where(AIConversation.user_id == user.id)
    )
    run_ids = await session.scalars(select(AIRun.id).where(AIRun.user_id == user.id))
    personal_spaces = select(KBSpace.id).where(
        KBSpace.kind == KBSpaceKind.personal, KBSpace.owner_user_id == user.id
    )
    kb_file_keys = list(
        await session.scalars(
            select(KBFile.storage_key)
            .join(KBDocument, KBDocument.id == KBFile.document_id)
            .where(KBDocument.space_id.in_(personal_spaces))
        )
    )
    session.add(
        AccountErasure(
            id=user.id,
            attachment_keys=list(attachment_keys),
            kb_file_keys=kb_file_keys,
            run_ids=[str(run_id) for run_id in run_ids],
        )
    )
    await session.execute(delete(KBSpace).where(KBSpace.id.in_(personal_spaces)))
    await session.execute(delete(EmailTask).where(EmailTask.recipient_email == user.email))
    await session.execute(delete(AIUsageDaily).where(AIUsageDaily.subject_id == user.id))
    await session.execute(
        delete(KBAccessRule).where(KBAccessRule.subject_type == "user", KBAccessRule.subject_id == user.id)
    )
    await session.execute(
        delete(AuditRecord).where(
            or_(
                AuditRecord.actor_user_id == user.id,
                (AuditRecord.target_type == "user") & (AuditRecord.target_id == user_id),
                cast(AuditRecord.changes, Text).contains(user_id),
                cast(AuditRecord.meta, Text).contains(user_id),
            )
        )
    )
    await session.execute(
        delete(OutboxEvent).where(
            or_(
                OutboxEvent.actor_id == user.id,
                OutboxEvent.aggregate_id == user.id,
                cast(OutboxEvent.payload, Text).contains(user_id),
            )
        )
    )
    await session.delete(user)
    await session.flush()
