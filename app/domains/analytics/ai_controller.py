"""Admin analytics of the AI assistant and agent (company scope), computed in ClickHouse."""

from datetime import UTC, date, datetime, timedelta
from typing import Annotated

from litestar import Controller, Response, get
from litestar.datastructures import State
from litestar.params import Parameter
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.core.audit import record_action
from app.core.auth import admin_guard
from app.core.errors import ValidationError
from app.core.permissions import CurrentUser
from app.domains.analytics.ai_repository import Period, Scope
from app.domains.analytics.ai_schemas import (
    AIFailures,
    AIModels,
    AIScenarios,
    AISummary,
    AITimeseries,
    AIUsers,
)
from app.domains.analytics.ai_store import get_ai_analytics, store_errors
from app.domains.audit.controller import decode_cursor

SURFACES = ("chat", "kb_edit", "agent")
GRANULARITIES = ("day", "hour")
DEFAULT_DAYS = 30
MAX_DAYS = 366

DateFrom = Annotated[
    date | None, Parameter(description="First day of the period (inclusive); default: 29 days before date_to")
]
DateTo = Annotated[date | None, Parameter(description="Last day of the period (inclusive); default: today")]
Surface = Annotated[str | None, Parameter(description="Filter by surface: chat | kb_edit | agent")]


def _scope(
    current_user: CurrentUser, date_from: date | None, date_to: date | None, surface: str | None
) -> Scope:
    offset = get_settings().ai_quota_utc_offset_hours
    today = (datetime.now(UTC) + timedelta(hours=offset)).date()
    end = date_to or today
    start = date_from or end - timedelta(days=DEFAULT_DAYS - 1)
    if start > end:
        raise ValidationError.single("date_from", "INVALID_RANGE", "date_from must not be after date_to")
    if (end - start).days + 1 > MAX_DAYS:
        raise ValidationError.single(
            "date_from", "RANGE_TOO_LONG", f"The period is limited to {MAX_DAYS} days"
        )
    if surface is not None and surface not in SURFACES:
        raise ValidationError.single("surface", "UNKNOWN_SURFACE", f"surface: {', '.join(SURFACES)}")
    return Scope(
        organization_id=current_user.organization_id,
        period=Period(date_from=start, date_to=end, offset_hours=offset),
        surface=surface,
    )


class AIAnalyticsController(Controller):
    path = "/ai/analytics"
    tags = ["AI analytics"]
    guards = [admin_guard]

    @get(
        "/summary",
        summary="AI usage KPIs for the period: requests, users, response time, SLA, tokens, ratings",
    )
    async def summary(
        self,
        state: State,
        current_user: CurrentUser,
        date_from: DateFrom = None,
        date_to: DateTo = None,
        surface: Surface = None,
    ) -> AISummary:
        scope = _scope(current_user, date_from, date_to, surface)
        service = await get_ai_analytics(state)
        async with store_errors():
            return await service.summary(scope, get_settings().ai_response_sla_ms)

    @get("/timeseries", summary="AI requests, users, failures, p95 response time and tokens per day or hour")
    async def timeseries(
        self,
        state: State,
        current_user: CurrentUser,
        date_from: DateFrom = None,
        date_to: DateTo = None,
        surface: Surface = None,
        granularity: Annotated[str, Parameter(description="Bucket size: day | hour")] = "day",
    ) -> AITimeseries:
        if granularity not in GRANULARITIES:
            raise ValidationError.single("granularity", "UNKNOWN_GRANULARITY", "granularity: day, hour")
        scope = _scope(current_user, date_from, date_to, surface)
        service = await get_ai_analytics(state)
        async with store_errors():
            return await service.timeseries(scope, granularity)

    @get("/models", summary="Usage, tokens, latency and error rate per model")
    async def models(
        self,
        state: State,
        current_user: CurrentUser,
        date_from: DateFrom = None,
        date_to: DateTo = None,
        surface: Surface = None,
    ) -> AIModels:
        scope = _scope(current_user, date_from, date_to, surface)
        service = await get_ai_analytics(state)
        async with store_errors():
            return await service.models(scope)

    @get("/scenarios", summary="Usage, latency and error rate per surface and scenario")
    async def scenarios(
        self,
        state: State,
        current_user: CurrentUser,
        date_from: DateFrom = None,
        date_to: DateTo = None,
        surface: Surface = None,
    ) -> AIScenarios:
        scope = _scope(current_user, date_from, date_to, surface)
        service = await get_ai_analytics(state)
        async with store_errors():
            return await service.scenarios(scope)

    @get("/users", summary="Most active AI users of the company with their request and token counts")
    async def users(
        self,
        state: State,
        db_session: AsyncSession,
        current_user: CurrentUser,
        date_from: DateFrom = None,
        date_to: DateTo = None,
        surface: Surface = None,
        limit: Annotated[int, Parameter(ge=1, le=100, description="Number of users (1..100)")] = 10,
    ) -> AIUsers:
        scope = _scope(current_user, date_from, date_to, surface)
        service = await get_ai_analytics(state)
        async with store_errors():
            return await service.users(scope, limit, db_session)

    @get(
        "/failures", summary="Failed, timed out and cancelled AI requests with per-call details, newest first"
    )
    async def failures(
        self,
        state: State,
        current_user: CurrentUser,
        date_from: DateFrom = None,
        date_to: DateTo = None,
        surface: Surface = None,
        limit: Annotated[int, Parameter(ge=1, le=200, description="Page size (1..200)")] = 50,
        cursor: Annotated[
            str | None, Parameter(max_length=200, description="next_cursor of the previous page")
        ] = None,
    ) -> AIFailures:
        scope = _scope(current_user, date_from, date_to, surface)
        before = decode_cursor(cursor) if cursor else None
        service = await get_ai_analytics(state)
        async with store_errors():
            return await service.failures(scope, limit, before)

    @get(
        "/export", media_type="text/csv", summary="CSV of every AI request in the period for KPI calculations"
    )
    async def export(
        self,
        state: State,
        db_session: AsyncSession,
        current_user: CurrentUser,
        date_from: DateFrom = None,
        date_to: DateTo = None,
        surface: Surface = None,
    ) -> Response[str]:
        scope = _scope(current_user, date_from, date_to, surface)
        service = await get_ai_analytics(state)
        async with store_errors():
            content, rows = await service.export_csv(scope)
        filename = f"ai-requests-{scope.period.date_from}-{scope.period.date_to}.csv"
        record_action(
            db_session,
            organization_id=current_user.organization_id,
            actor_id=current_user.id,
            action="data.exported",
            target_type="report",
            target_id="ai-requests-report",
            metadata={
                "rows": rows,
                "date_from": scope.period.date_from.isoformat(),
                "date_to": scope.period.date_to.isoformat(),
            },
        )
        return Response(
            content=content,
            media_type="text/csv; charset=utf-8",
            headers={"Content-Disposition": f"attachment; filename={filename}"},
        )
