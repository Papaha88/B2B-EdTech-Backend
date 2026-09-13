"""Subscription projection: plans and current limits."""

from __future__ import annotations

import uuid

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.errors import NotFoundError
from app.events.outbox import emit_event
from app.organizations.models import Plan, Subscription


async def list_plans(session: AsyncSession) -> list[Plan]:
    result = await session.execute(
        select(Plan).where(Plan.is_active).order_by(Plan.price_monthly_usd)
    )
    return list(result.scalars())


async def get_subscription(
    session: AsyncSession,
    *,
    organization_id: uuid.UUID,
    actor_id: uuid.UUID,
) -> dict:
    subscription = await session.execute(
        select(Subscription).where(Subscription.organization_id == organization_id)
    )
    sub = subscription.scalar_one_or_none()
    if sub is None:
        raise NotFoundError("Subscription not found")
    plan_result = await session.execute(select(Plan).where(Plan.code == sub.plan_code))
    plan = plan_result.scalar_one_or_none()
    await emit_event(
        session,
        event_type="subscription.viewed",
        aggregate_type="subscription",
        aggregate_id=sub.id,
        actor_id=actor_id,
        organization_id=organization_id,
        payload={"plan_code": sub.plan_code},
    )
    return {
        "plan_code": sub.plan_code,
        "plan_name": plan.name if plan else sub.plan_code,
        "status": sub.status,
        "max_employees": plan.max_employees if plan else None,
        "started_at": sub.started_at.isoformat(),
        "expires_at": sub.expires_at.isoformat() if sub.expires_at else None,
    }
