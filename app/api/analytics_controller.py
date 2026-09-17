"""Dashboard, analytics, leaderboard, subscription and plans endpoints."""

from __future__ import annotations

import uuid
from typing import Annotated

from litestar import Controller, Response, get
from litestar.di import Provide
from litestar.params import Parameter
from sqlalchemy.ext.asyncio import AsyncSession

from app.analytics.service import (
    admin_dashboard,
    department_rollup,
    departments_rollup,
    employee_dashboard,
    employees_report_csv,
    leaderboard,
    lesson_analytics,
)
from app.api.dtos import (
    AdminDashboardResponse,
    LeaderboardEntry,
    PlanResponse,
    SubscriptionResponse,
)
from app.auth.guards import load_user, require_admin
from app.infrastructure.db.engine import get_db_session
from app.subscriptions.service import get_subscription, list_plans
from app.users.models import User


class DashboardController(Controller):
    path = "/dashboard"
    dependencies = {
        "session": Provide(get_db_session),
        "user": Provide(load_user),
        "_admin": Provide(require_admin),
    }
    tags = ["dashboard"]

    @get("/employee")
    async def employee(
        self,
        session: AsyncSession,
        user: User,
        limit: Annotated[int, Parameter(ge=1, le=100)] = 20,
        offset: Annotated[int, Parameter(ge=0)] = 0,
    ) -> dict:
        return await employee_dashboard(
            session,
            organization_id=user.organization_id,
            employee_id=user.id,
            limit=limit,
            offset=offset,
        )

    @get("/admin")
    async def admin(
        self, session: AsyncSession, user: User, _admin: None = None
    ) -> AdminDashboardResponse:
        data = await admin_dashboard(session, organization_id=user.organization_id)
        return AdminDashboardResponse(**data)


class AnalyticsController(Controller):
    path = "/analytics"
    dependencies = {
        "session": Provide(get_db_session),
        "user": Provide(load_user),
        "_admin": Provide(require_admin),
    }
    tags = ["analytics"]

    @get("/lessons/{lesson_id:uuid}")
    async def lesson(
        self, session: AsyncSession, lesson_id: uuid.UUID, user: User, _admin: None = None
    ) -> dict:
        return await lesson_analytics(
            session, organization_id=user.organization_id, lesson_id=lesson_id
        )

    @get("/departments")
    async def departments(
        self, session: AsyncSession, user: User, _admin: None = None
    ) -> dict:
        return await departments_rollup(
            session, organization_id=user.organization_id
        )

    @get("/departments/{department_id:uuid}")
    async def department(
        self,
        session: AsyncSession,
        department_id: uuid.UUID,
        user: User,
        _admin: None = None,
    ) -> dict:
        return await department_rollup(
            session,
            organization_id=user.organization_id,
            department_id=department_id,
        )

    @get("/employees/export")
    async def export(
        self, session: AsyncSession, user: User, _admin: None = None
    ) -> Response:
        csv_content = await employees_report_csv(
            session, organization_id=user.organization_id
        )
        return Response(
            content=csv_content,
            media_type="text/csv",
            headers={"Content-Disposition": "attachment; filename=employees-report.csv"},
        )


class LeaderboardController(Controller):
    path = "/leaderboard"
    dependencies = {
        "session": Provide(get_db_session),
        "user": Provide(load_user),
    }
    tags = ["leaderboard"]

    @get()
    async def leaderboard_endpoint(
        self,
        session: AsyncSession,
        user: User,
        limit: Annotated[int, Parameter(ge=1, le=100)] = 20,
    ) -> list[LeaderboardEntry]:
        entries = await leaderboard(
            session, organization_id=user.organization_id, limit=limit
        )
        return [LeaderboardEntry(**e) for e in entries]


class SubscriptionController(Controller):
    path = "/subscription"
    dependencies = {
        "session": Provide(get_db_session),
        "user": Provide(load_user),
        "_admin": Provide(require_admin),
    }
    tags = ["subscription"]

    @get()
    async def current(
        self, session: AsyncSession, user: User, _admin: None = None
    ) -> SubscriptionResponse:
        data = await get_subscription(
            session, organization_id=user.organization_id, actor_id=user.id
        )
        return SubscriptionResponse(**data)


class PlansController(Controller):
    path = "/plans"
    dependencies = {"session": Provide(get_db_session)}
    tags = ["plans"]

    @get()
    async def list(self, session: AsyncSession) -> list[PlanResponse]:
        plans = await list_plans(session)
        return [PlanResponse.model_validate(p, from_attributes=True) for p in plans]
