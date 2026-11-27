"""Daily request quotas of the standard AI provider, by tariff.

A request is reserved atomically *before* the model is called (one UPSERT guarded by the limit, so
parallel requests cannot overspend) in its own short transaction, and given back if the request did not
actually use the provider: a server-side refusal, a deterministic reply or any error.
Custom providers (BYOK) are not limited here.
"""

import uuid
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from typing import Any

from sqlalchemy import select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.config import get_settings
from app.core.errors import AppError
from app.core.permissions import CurrentUser
from app.db.base import utcnow
from app.db.models import AIUsageDaily


class QuotaExceededError(AppError):
    status_code = 429
    code = "RATE_LIMIT_EXCEEDED"
    title = "AI request quota exceeded"


@dataclass(frozen=True, slots=True)
class Limit:
    """Who shares the counter and how many requests a day it allows (None = unlimited)."""

    per_day: int | None
    per_employee: bool


def quota_day(now: datetime | None = None) -> date:
    offset = timedelta(hours=get_settings().ai_quota_utc_offset_hours)
    return ((now or utcnow()) + offset).date()


def reset_at(now: datetime | None = None) -> datetime:
    """The moment the current quota day ends, in UTC."""
    offset = timedelta(hours=get_settings().ai_quota_utc_offset_hours)
    tomorrow = quota_day(now) + timedelta(days=1)
    return datetime(tomorrow.year, tomorrow.month, tomorrow.day, tzinfo=UTC) - offset


def _subject(user: CurrentUser, limit: Limit) -> uuid.UUID:
    return user.id if limit.per_employee else user.organization_id


def view(limit: Limit, used: int) -> dict[str, Any] | None:
    if limit.per_day is None:
        return None
    return {"remaining_today": max(0, limit.per_day - used), "limit_today": limit.per_day}


async def status(session: AsyncSession, user: CurrentUser, limit: Limit) -> dict[str, Any] | None:
    if limit.per_day is None:
        return None
    used = await session.scalar(
        select(AIUsageDaily.requests).where(
            AIUsageDaily.organization_id == user.organization_id,
            AIUsageDaily.subject_id == _subject(user, limit),
            AIUsageDaily.day == quota_day(),
        )
    )
    return view(limit, used or 0)


async def reserve(
    sessionmaker: async_sessionmaker[AsyncSession], user: CurrentUser, limit: Limit
) -> dict[str, Any] | None:
    """Take one request from today's quota or raise QuotaExceededError. Returns the quota after it."""
    if limit.per_day is None:
        return None
    day = quota_day()
    statement = (
        insert(AIUsageDaily)
        .values(
            id=uuid.uuid4(),
            organization_id=user.organization_id,
            subject_id=_subject(user, limit),
            day=day,
            requests=1,
        )
        .on_conflict_do_update(
            index_elements=["organization_id", "subject_id", "day"],
            set_={"requests": AIUsageDaily.requests + 1, "updated_at": utcnow()},
            where=AIUsageDaily.requests < limit.per_day,
        )
        .returning(AIUsageDaily.requests)
    )
    async with sessionmaker() as session, session.begin():
        used = await session.scalar(statement) if limit.per_day > 0 else None
    if used is None:
        scope = "сотрудника" if limit.per_employee else "компанию"
        raise QuotaExceededError(
            f"Дневной лимит запросов к ИИ исчерпан ({limit.per_day} на {scope}). Лимит обновится завтра.",
            extra={
                "retryable": False,
                "reason": "quota_exceeded",
                "quota": {"remaining_today": 0, "limit_today": limit.per_day},
                "quota_scope": "employee" if limit.per_employee else "company",
                "reset_at": reset_at().isoformat(),
            },
        )
    return view(limit, used)


async def refund(
    sessionmaker: async_sessionmaker[AsyncSession], user: CurrentUser, limit: Limit
) -> dict[str, Any] | None:
    """Give back a reserved request that did not reach the provider or failed."""
    if limit.per_day is None:
        return None
    async with sessionmaker() as session, session.begin():
        used = await session.scalar(
            update(AIUsageDaily)
            .where(
                AIUsageDaily.organization_id == user.organization_id,
                AIUsageDaily.subject_id == _subject(user, limit),
                AIUsageDaily.day == quota_day(),
                AIUsageDaily.requests > 0,
            )
            .values(requests=AIUsageDaily.requests - 1, updated_at=utcnow())
            .returning(AIUsageDaily.requests)
        )
    return view(limit, used or 0)
