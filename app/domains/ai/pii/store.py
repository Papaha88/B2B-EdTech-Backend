"""Encrypted label maps in `ai_pii_maps`: AES-256-GCM bound to the organisation and the dialog.

Writes are optimistic (`version`): two requests of one dialog never overwrite each other's labels; the
loser reloads and masks again. Rows expire `AI_PII_MAP_TTL_DAYS` after the last use.
"""

import logging
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta

from sqlalchemy import ColumnElement, delete, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.secrets import decrypt, encrypt
from app.db.base import AIPiiScopeType, utcnow
from app.db.models import AIPiiMap
from app.domains.ai.pii.types import PiiScope
from app.domains.ai.pii.vault import PiiVault

logger = logging.getLogger("app.ai.pii")

PURPOSE = "pii"


@dataclass(slots=True)
class StoredMap:
    vault: PiiVault
    version: int | None
    expires_at: datetime | None


def _owner(scope: PiiScope) -> str:
    return f"{scope.organization_id}:{scope.scope_type.value}:{scope.scope_id}"


def _where(scope: PiiScope) -> tuple[ColumnElement[bool], ColumnElement[bool]]:
    return (AIPiiMap.scope_type == scope.scope_type, AIPiiMap.scope_id == scope.scope_id)


async def load(sessionmaker: async_sessionmaker[AsyncSession], scope: PiiScope) -> StoredMap:
    async with sessionmaker() as session:
        row = (
            await session.execute(
                select(AIPiiMap.mapping_enc, AIPiiMap.version, AIPiiMap.expires_at).where(*_where(scope))
            )
        ).one_or_none()
    if row is None:
        return StoredMap(PiiVault(), None, None)
    mapping_enc, version, expires_at = row
    raw = decrypt(mapping_enc, owner=_owner(scope), purpose=PURPOSE)
    if raw is None or expires_at <= utcnow():
        if raw is None:
            logger.warning(
                "PII map of %s %s cannot be decrypted: starting a new one", scope.scope_type, scope.scope_id
            )
        return StoredMap(PiiVault(), version, expires_at)
    return StoredMap(PiiVault.loads(raw), version, expires_at)


async def save(
    sessionmaker: async_sessionmaker[AsyncSession],
    scope: PiiScope,
    vault: PiiVault,
    version: int | None,
    ttl: timedelta,
) -> int | None:
    """The new version, or None when another request changed the map first."""
    sealed = encrypt(vault.dumps(), owner=_owner(scope), purpose=PURPOSE)
    expires_at = utcnow() + ttl
    async with sessionmaker() as session, session.begin():
        if version is None:
            stmt = (
                insert(AIPiiMap)
                .values(
                    id=uuid.uuid4(),
                    organization_id=scope.organization_id,
                    user_id=scope.user_id,
                    scope_type=scope.scope_type,
                    scope_id=scope.scope_id,
                    mapping_enc=sealed,
                    version=1,
                    expires_at=expires_at,
                )
                .on_conflict_do_nothing(index_elements=["scope_type", "scope_id"])
                .returning(AIPiiMap.version)
            )
        else:
            stmt = (
                update(AIPiiMap)
                .where(*_where(scope), AIPiiMap.version == version)
                .values(mapping_enc=sealed, version=version + 1, expires_at=expires_at, updated_at=utcnow())
                .returning(AIPiiMap.version)
            )
        return await session.scalar(stmt)


async def touch(sessionmaker: async_sessionmaker[AsyncSession], scope: PiiScope, ttl: timedelta) -> None:
    async with sessionmaker() as session, session.begin():
        await session.execute(update(AIPiiMap).where(*_where(scope)).values(expires_at=utcnow() + ttl))


async def delete_scope(session: AsyncSession, scope_type: AIPiiScopeType, scope_id: uuid.UUID) -> None:
    """Called in the transaction that deletes the dialog itself."""
    await session.execute(
        delete(AIPiiMap).where(AIPiiMap.scope_type == scope_type, AIPiiMap.scope_id == scope_id)
    )


async def cleanup_expired(sessionmaker: async_sessionmaker[AsyncSession]) -> int:
    """Delete maps whose dialogs were not used for `AI_PII_MAP_TTL_DAYS`."""
    async with sessionmaker() as session, session.begin():
        result = await session.execute(delete(AIPiiMap).where(AIPiiMap.expires_at <= utcnow()))
        return result.rowcount or 0
