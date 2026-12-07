"""AI analytics: turns ClickHouse aggregates into the admin panel metrics."""

import csv
import io
import json
import uuid
from datetime import datetime, timedelta

import msgspec
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import User
from app.domains.analytics.ai_repository import AIAnalyticsRepository, Row, Scope, as_utc, quantile_pair
from app.domains.analytics.ai_schemas import (
    AIFailures,
    AIModels,
    AIScenarios,
    AISummary,
    AITimeseries,
    AIUsers,
    CallTrace,
    FailedRequest,
    FeedbackStats,
    LatencyStats,
    ModelUsage,
    ScenarioUsage,
    TimeseriesPoint,
    TtftStats,
    UserUsage,
)
from app.domains.analytics.queries import EVENTUAL_CONSISTENCY_NOTE
from app.domains.audit.controller import encode_cursor

FORMULA_PREFIXES = ("=", "+", "-", "@")
EXPORT_COLUMNS = (
    "request_id",
    "occurred_at",
    "user_id",
    "surface",
    "action_type",
    "conversation_id",
    "message_id",
    "run_id",
    "provider_type",
    "model",
    "status",
    "error_kind",
    "latency_ms",
    "ttft_ms",
    "queue_wait_ms",
    "llm_calls",
    "tool_calls",
    "prompt_tokens",
    "completion_tokens",
    "is_from_kb",
    "origin",
)


def _int(row: Row, key: str) -> int:
    value = row.get(key)
    return int(value) if isinstance(value, int | float) else 0


def _float(row: Row, key: str, count_key: str) -> float | None:
    value = row.get(key)
    if _int(row, count_key) == 0 or not isinstance(value, int | float):
        return None
    return float(value)


def _rate(part: int, whole: int) -> float | None:
    return part / whole if whole else None


def _uuid(value: object) -> uuid.UUID | None:
    return value if isinstance(value, uuid.UUID) else None


def _required_uuid(value: object) -> uuid.UUID:
    if not isinstance(value, uuid.UUID):
        raise TypeError(f"Expected a UUID from ClickHouse, got {type(value).__name__}")
    return value


def _datetime(value: object) -> datetime:
    if not isinstance(value, datetime):
        raise TypeError(f"Expected a datetime from ClickHouse, got {type(value).__name__}")
    return as_utc(value)


class AIAnalyticsService:
    def __init__(self, repository: AIAnalyticsRepository) -> None:
        self._repo = repository

    async def summary(self, scope: Scope, sla_ms: int) -> AISummary:
        row = await self._repo.summary(scope, sla_ms)
        feedback = await self._repo.feedback(scope)
        requests = _int(row, "requests")
        answered = _int(row, "answered")
        latency_p50, latency_p95 = quantile_pair(row, "latency_q", "answered")
        ttft_p50, ttft_p95 = quantile_pair(row, "ttft_q", "ttft_count")
        positive, negative = _int(feedback, "positive"), _int(feedback, "negative")
        prompt_tokens, completion_tokens = _int(row, "prompt_tokens"), _int(row, "completion_tokens")
        return AISummary(
            date_from=scope.period.date_from,
            date_to=scope.period.date_to,
            requests=requests,
            model_requests=_int(row, "model_requests"),
            active_users=_int(row, "active_users"),
            succeeded=_int(row, "succeeded"),
            refused=_int(row, "refused"),
            failed=_int(row, "failed"),
            timed_out=_int(row, "timed_out"),
            cancelled=_int(row, "cancelled"),
            awaiting_input=_int(row, "awaiting_input"),
            error_rate=_rate(_int(row, "failed") + _int(row, "timed_out"), requests) or 0.0,
            latency_ms=LatencyStats(
                avg=_float(row, "latency_avg", "answered"),
                p50=latency_p50,
                p95=latency_p95,
                max=_int(row, "latency_max") if answered else None,
            ),
            ttft_ms=TtftStats(avg=_float(row, "ttft_avg", "ttft_count"), p50=ttft_p50, p95=ttft_p95),
            sla_threshold_ms=sla_ms,
            within_sla_rate=_rate(_int(row, "within_sla"), answered),
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
            total_tokens=prompt_tokens + completion_tokens,
            kb_answer_rate=_rate(_int(row, "chat_kb"), _int(row, "chat_ok")),
            feedback=FeedbackStats(
                positive=positive,
                negative=negative,
                rated=positive + negative,
                positive_rate=_rate(positive, positive + negative),
            ),
            note=EVENTUAL_CONSISTENCY_NOTE,
        )

    async def timeseries(self, scope: Scope, granularity: str) -> AITimeseries:
        rows = {_datetime(row["bucket"]): row for row in await self._repo.timeseries(scope, granularity)}
        step = timedelta(hours=1) if granularity == "hour" else timedelta(days=1)
        points: list[TimeseriesPoint] = []
        bucket = scope.period.start
        while bucket < scope.period.end:
            row = rows.get(bucket, {})
            points.append(
                TimeseriesPoint(
                    bucket=bucket,
                    requests=_int(row, "requests"),
                    active_users=_int(row, "active_users"),
                    failed=_int(row, "failed"),
                    latency_p95_ms=_float(row, "latency_p95", "answered"),
                    prompt_tokens=_int(row, "prompt_tokens"),
                    completion_tokens=_int(row, "completion_tokens"),
                )
            )
            bucket += step
        return AITimeseries(granularity=granularity, points=points, note=EVENTUAL_CONSISTENCY_NOTE)

    async def models(self, scope: Scope) -> AIModels:
        items: list[ModelUsage] = []
        for row in await self._repo.models(scope):
            p50, p95 = quantile_pair(row, "latency_q", "ok_calls")
            calls = _int(row, "llm_calls")
            items.append(
                ModelUsage(
                    model=str(row["model"]),
                    provider_type=str(row["provider_type"]),
                    requests=_int(row, "requests"),
                    llm_calls=calls,
                    prompt_tokens=_int(row, "prompt_tokens"),
                    completion_tokens=_int(row, "completion_tokens"),
                    latency_p50_ms=p50,
                    latency_p95_ms=p95,
                    ttft_p50_ms=_float(row, "ttft_p50", "ttft_count"),
                    error_rate=_rate(_int(row, "failed_calls"), calls) or 0.0,
                )
            )
        return AIModels(items=items, note=EVENTUAL_CONSISTENCY_NOTE)

    async def scenarios(self, scope: Scope) -> AIScenarios:
        items: list[ScenarioUsage] = []
        for row in await self._repo.scenarios(scope):
            p50, p95 = quantile_pair(row, "latency_q", "answered")
            requests = _int(row, "requests")
            items.append(
                ScenarioUsage(
                    surface=str(row["surface"]),
                    action_type=str(row["action_type"]),
                    requests=requests,
                    active_users=_int(row, "active_users"),
                    latency_p50_ms=p50,
                    latency_p95_ms=p95,
                    error_rate=_rate(_int(row, "failed"), requests) or 0.0,
                    prompt_tokens=_int(row, "prompt_tokens"),
                    completion_tokens=_int(row, "completion_tokens"),
                )
            )
        return AIScenarios(items=items, note=EVENTUAL_CONSISTENCY_NOTE)

    async def users(self, scope: Scope, limit: int, db_session: AsyncSession) -> AIUsers:
        rows = await self._repo.top_users(scope, limit)
        ids = [user_id for row in rows if (user_id := _uuid(row["user_id"])) is not None]
        people = {
            user.id: user
            for user in await db_session.scalars(
                select(User).where(User.organization_id == scope.organization_id, User.id.in_(ids))
            )
        }
        items: list[UserUsage] = []
        for row in rows:
            user_id = _uuid(row["user_id"])
            if user_id is None:
                continue
            person = people.get(user_id)
            items.append(
                UserUsage(
                    user_id=user_id,
                    full_name=person.full_name if person else None,
                    email=person.email if person else None,
                    requests=_int(row, "requests"),
                    prompt_tokens=_int(row, "prompt_tokens"),
                    completion_tokens=_int(row, "completion_tokens"),
                    last_request_at=_datetime(row["last_request_at"]),
                )
            )
        return AIUsers(items=items, note=EVENTUAL_CONSISTENCY_NOTE)

    async def failures(
        self, scope: Scope, limit: int, before: tuple[datetime, uuid.UUID] | None
    ) -> AIFailures:
        rows = await self._repo.failures(scope, limit + 1, before)
        page = rows[:limit]
        items = [
            FailedRequest(
                request_id=_required_uuid(row["request_id"]),
                occurred_at=_datetime(row["occurred_at"]),
                surface=str(row["surface"]),
                action_type=str(row["action_type"]),
                model=str(row["model"]),
                provider_type=str(row["provider_type"]),
                status=str(row["status"]),
                error_kind=str(row["error_kind"]) if row["error_kind"] is not None else None,
                latency_ms=_int(row, "latency_ms"),
                llm_calls=_int(row, "llm_calls"),
                user_id=_uuid(row["user_id"]),
                conversation_id=_uuid(row["conversation_id"]),
                run_id=_uuid(row["run_id"]),
                calls=msgspec.json.decode(str(row["calls"] or "[]"), type=list[CallTrace]),
            )
            for row in page
        ]
        next_cursor = None
        if len(rows) > limit and page:
            last = page[-1]
            next_cursor = encode_cursor(_datetime(last["occurred_at"]), _required_uuid(last["event_id"]))
        return AIFailures(items=items, next_cursor=next_cursor)

    async def export_csv(self, scope: Scope) -> tuple[str, int]:
        rows = await self._repo.requests(scope)
        buffer = io.StringIO()
        writer = csv.writer(buffer)
        writer.writerow(EXPORT_COLUMNS)
        for row in rows:
            writer.writerow([_csv_value(row.get(column)) for column in EXPORT_COLUMNS])
        return buffer.getvalue(), len(rows)


def _csv_value(value: object) -> str:
    if value is None:
        return ""
    if isinstance(value, datetime):
        return as_utc(value).isoformat()
    if isinstance(value, bool):
        return json.dumps(value)
    text = str(value)
    return "'" + text if isinstance(value, str) and text[:1] in FORMULA_PREFIXES else text
