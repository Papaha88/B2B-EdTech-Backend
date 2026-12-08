"""Masking state of one dialog for the lifetime of a request or an agent run.

Every failure becomes `PiiMaskingError`: the caller must not send anything to the provider then.
"""

import logging
from datetime import timedelta

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.config import Settings
from app.core.events import emit_event
from app.db.base import AIPiiScopeType, utcnow
from app.domains.ai.pii import store
from app.domains.ai.pii.directory import get_directory
from app.domains.ai.pii.errors import PiiMaskingError
from app.domains.ai.pii.masker import PiiMasker
from app.domains.ai.pii.ner import get_ner
from app.domains.ai.pii.types import JsonValue, Message, PiiScope

logger = logging.getLogger("app.ai.pii")

SAVE_ATTEMPTS = 3
TOUCH_EVERY = timedelta(days=1)
AGGREGATES = {
    AIPiiScopeType.agent_conversation: "ai_conversation",
    AIPiiScopeType.assistant_thread: "ai_chat_thread",
}


def _images(messages: list[Message]) -> int:
    return sum(
        1
        for message in messages
        if isinstance(content := message.get("content"), list)
        for part in content
        if isinstance(part, dict) and part.get("type") == "image_url"
    )


class PiiSession:
    def __init__(
        self, scope: PiiScope, sessionmaker: async_sessionmaker[AsyncSession], settings: Settings
    ) -> None:
        self.scope = scope
        self._sessionmaker = sessionmaker
        self._ttl = timedelta(days=settings.ai_pii_map_ttl_days)
        self._stored: store.StoredMap | None = None
        self._masker: PiiMasker | None = None

    @property
    def masker(self) -> PiiMasker:
        if self._masker is None:
            raise PiiMaskingError("not_masked")
        return self._masker

    async def _persist(self, stored: store.StoredMap) -> bool:
        if stored.vault.dirty:
            version = await store.save(
                self._sessionmaker, self.scope, stored.vault, stored.version, self._ttl
            )
            if version is None:
                return False
            stored.version, stored.vault.dirty = version, False
            stored.expires_at = utcnow() + self._ttl
        elif stored.version is not None and (
            stored.expires_at is None or stored.expires_at - utcnow() < self._ttl - TOUCH_EVERY
        ):
            await store.touch(self._sessionmaker, self.scope, self._ttl)
            stored.expires_at = utcnow() + self._ttl
        return True

    async def _mask(self, messages: list[Message]) -> list[Message]:
        directory = await get_directory(self._sessionmaker, self.scope.organization_id)
        for _ in range(SAVE_ATTEMPTS):
            if self._stored is None:
                self._stored = await store.load(self._sessionmaker, self.scope)
            masker = PiiMasker(self._stored.vault, directory, get_ner())
            masked = await masker.mask_messages(messages)
            if await self._persist(self._stored):
                self._masker = masker
                return masked
            self._stored = None
        raise PiiMaskingError("map_conflict")

    async def mask(self, messages: list[Message]) -> list[Message]:
        try:
            masked = await self._mask(messages)
        except PiiMaskingError as exc:
            await self._blocked(exc.reason)
            raise
        except Exception as exc:
            logger.exception("PII masking failed for %s %s", self.scope.scope_type, self.scope.scope_id)
            await self._blocked(type(exc).__name__)
            raise PiiMaskingError("masking_failed") from exc
        images = _images(messages)
        if images:
            logger.info("PII: %s image(s) sent to the AI provider without masking", images)
        return masked

    async def mask_outbound(self, args: dict[str, JsonValue]) -> dict[str, JsonValue]:
        """Arguments the model wrote for an external service get labels back: the model only ever saw
        labels, so any real value in them came from unmasking and is known to this dialog's map."""
        try:
            directory = await get_directory(self._sessionmaker, self.scope.organization_id)
            if self._stored is None:
                self._stored = await store.load(self._sessionmaker, self.scope)
            masker = PiiMasker(self._stored.vault, directory, None)
            masked: dict[str, JsonValue] = {
                key: masker.mask_outbound(value) if isinstance(value, str) else value
                for key, value in args.items()
            }
            if not await self._persist(self._stored):
                self._stored = None
        except PiiMaskingError:
            raise
        except Exception as exc:
            logger.exception("PII masking of outbound tool arguments failed")
            raise PiiMaskingError("masking_failed") from exc
        return masked

    async def _blocked(self, reason: str) -> None:
        """Audit trail of a blocked request: ids and the reason only, never the content."""
        try:
            async with self._sessionmaker() as session, session.begin():
                emit_event(
                    session,
                    "ai.pii_masking_blocked",
                    aggregate_type=AGGREGATES[self.scope.scope_type],
                    aggregate_id=self.scope.scope_id,
                    actor_id=self.scope.user_id,
                    organization_id=self.scope.organization_id,
                    payload={"reason": reason},
                )
        except Exception:
            logger.exception("could not record a blocked AI request")
