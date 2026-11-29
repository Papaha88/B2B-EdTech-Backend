from datetime import datetime

from litestar import Controller, get
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.core.auth import admin_guard
from app.core.errors import NotFoundError
from app.core.events import emit_event
from app.core.permissions import CurrentUser
from app.core.schemas import Schema
from app.db.base import SubscriptionStatus, utcnow
from app.db.models import Plan, Subscription


class HealthResponse(Schema, kw_only=True):
    status: str


class VersionResponse(Schema, kw_only=True):
    app_version: str
    api_version: str
    min_client_version: str | None
    server_time: datetime


class PlanResponse(Schema, kw_only=True):
    code: str
    name: str
    max_employees: int
    price_monthly_usd: int | None
    price_monthly_rub: int | None
    ai_requests_per_day: int | None
    ai_quota_scope: str  # employee | company
    ai_custom_provider: bool


class SubscriptionResponse(Schema, kw_only=True):
    plan_code: str
    plan_name: str
    status: SubscriptionStatus
    max_employees: int
    started_at: datetime
    expires_at: datetime | None


class SystemController(Controller):
    path = "/"
    tags = ["System"]

    @get("/health", exclude_from_auth=True)
    async def health(self) -> HealthResponse:
        return HealthResponse(status="ok")

    @get("/version", exclude_from_auth=True)
    async def version(self) -> VersionResponse:
        settings = get_settings()
        return VersionResponse(
            app_version=settings.app_version,
            api_version="v1",
            min_client_version=settings.min_client_version or None,
            server_time=utcnow(),
        )

    @get("/plans", exclude_from_auth=True)
    async def plans(self, db_session: AsyncSession) -> list[PlanResponse]:
        rows = await db_session.scalars(
            select(Plan)
            .where(Plan.is_active.is_(True))
            .order_by(Plan.price_monthly_rub.asc().nulls_last(), Plan.max_employees, Plan.code)
        )
        return [
            PlanResponse(
                code=p.code,
                name=p.name,
                max_employees=p.max_employees,
                price_monthly_usd=p.price_monthly_usd,
                price_monthly_rub=p.price_monthly_rub,
                ai_requests_per_day=p.ai_requests_per_day,
                ai_quota_scope="employee" if p.ai_quota_per_employee else "company",
                ai_custom_provider=p.ai_custom_provider,
            )
            for p in rows
        ]

    @get("/subscription", guards=[admin_guard])
    async def subscription(self, db_session: AsyncSession, current_user: CurrentUser) -> SubscriptionResponse:
        row = (
            await db_session.execute(
                select(Subscription, Plan)
                .join(Plan, Plan.code == Subscription.plan_code)
                .where(Subscription.organization_id == current_user.organization_id)
            )
        ).first()
        if row is None:
            raise NotFoundError("Subscription not found")
        sub, plan = row
        emit_event(
            db_session,
            "subscription.viewed",
            aggregate_type="subscription",
            aggregate_id=sub.id,
            actor_id=current_user.id,
            organization_id=current_user.organization_id,
            payload={"plan_code": plan.code},
        )
        return SubscriptionResponse(
            plan_code=plan.code,
            plan_name=plan.name,
            status=sub.status,
            max_employees=plan.max_employees,
            started_at=sub.started_at,
            expires_at=sub.expires_at,
        )
