"""The organisation's own people as a dictionary detector: their names and emails are masked in any text,
including spellings NER misses (lower case, a surname alone, a name at the start of a sentence)."""

import asyncio
import time
import uuid
from dataclasses import dataclass

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.db.models import User
from app.domains.ai.pii.matcher import Matcher, normalize
from app.domains.ai.pii.types import NamePart, PiiKind
from app.domains.ai.pii.vault import PiiVault

TTL_SECONDS = 60.0
MAX_ORGS = 256


@dataclass(frozen=True, slots=True)
class Member:
    first_name: str
    last_name: str
    email: str


class OrgDirectory:
    def __init__(self, members: list[Member]) -> None:
        self._members = members
        refs: dict[str, str] = {}
        for index, member in enumerate(members):
            full = (
                f"{member.first_name} {member.last_name}",
                f"{member.last_name} {member.first_name}",
            )
            for variant in full:
                refs.setdefault(normalize(variant), f"{index}:full")
            refs.setdefault(normalize(member.last_name), f"{index}:last")
            refs.setdefault(normalize(member.email), f"{index}:email")
        self._matcher = Matcher(refs)

    def find(self, text: str, folded: str) -> list[tuple[int, int, str]]:
        return self._matcher.find(text, folded)

    def resolve(self, ref: str, vault: PiiVault) -> str:
        index, what = ref.split(":")
        member = self._members[int(index)]
        if what == "email":
            return vault.token(PiiKind.email, member.email)
        token = vault.person(member.first_name, member.last_name)
        if what == "last" and member.first_name.strip():
            return f"{token[:-1]}.{NamePart.last.value}]"
        return token


_cache: dict[uuid.UUID, tuple[float, OrgDirectory]] = {}
_locks: dict[uuid.UUID, asyncio.Lock] = {}


async def _load(session: AsyncSession, organization_id: uuid.UUID) -> OrgDirectory:
    rows = await session.execute(
        select(User.first_name, User.last_name, User.email).where(User.organization_id == organization_id)
    )
    return OrgDirectory([Member(first or "", last or "", email or "") for first, last, email in rows])


async def get_directory(
    sessionmaker: async_sessionmaker[AsyncSession], organization_id: uuid.UUID
) -> OrgDirectory:
    """Cached for a minute per process: new employees are picked up quickly, a dialog does not query it."""
    cached = _cache.get(organization_id)
    if cached is not None and time.monotonic() - cached[0] < TTL_SECONDS:
        return cached[1]
    lock = _locks.setdefault(organization_id, asyncio.Lock())
    async with lock:
        cached = _cache.get(organization_id)
        if cached is not None and time.monotonic() - cached[0] < TTL_SECONDS:
            return cached[1]
        async with sessionmaker() as session:
            directory = await _load(session, organization_id)
        if len(_cache) >= MAX_ORGS:
            _cache.pop(min(_cache, key=lambda org: _cache[org][0]))
        _cache[organization_id] = (time.monotonic(), directory)
        return directory
