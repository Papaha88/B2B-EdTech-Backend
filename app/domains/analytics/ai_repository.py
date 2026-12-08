"""Read side of AI analytics over the typed ClickHouse tables (`ai_requests`, `ai_llm_calls`, `ai_feedback`).
Every query is parameterized and scoped to one organization and period."""

import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta

from clickhouse_connect.driver.asyncclient import AsyncClient

ANSWERED = "status = 'ok' AND llm_calls > 0"
FAILED = "status IN ('error', 'timeout')"

type Row = Mapping[str, object]
type Params = dict[str, object]


@dataclass(frozen=True, slots=True)
class Period:
    date_from: date
    date_to: date
    offset_hours: int

    @property
    def start(self) -> datetime:
        return datetime.combine(self.date_from, datetime.min.time(), UTC) - timedelta(hours=self.offset_hours)

    @property
    def end(self) -> datetime:
        return self.start + timedelta(days=(self.date_to - self.date_from).days + 1)


@dataclass(frozen=True, slots=True)
class Scope:
    organization_id: uuid.UUID
    period: Period
    surface: str | None


def _millis(value: datetime) -> int:
    return round(value.timestamp() * 1000)


def as_utc(value: datetime) -> datetime:
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


class AIAnalyticsRepository:
    def __init__(self, client: AsyncClient, database: str) -> None:
        self._client = client
        self._db = database

    def _where(self, scope: Scope) -> tuple[str, Params]:
        clause = (
            "organization_id = {org:UUID}"
            " AND occurred_at >= fromUnixTimestamp64Milli({start:Int64}, 'UTC')"
            " AND occurred_at < fromUnixTimestamp64Milli({end:Int64}, 'UTC')"
            " AND ({surface:String} = '' OR surface = {surface:String})"
        )
        params: Params = {
            "org": str(scope.organization_id),
            "start": _millis(scope.period.start),
            "end": _millis(scope.period.end),
            "surface": scope.surface or "",
        }
        return clause, params

    async def _rows(self, sql: str, params: Params) -> list[Row]:
        result = await self._client.query(sql, parameters=params)
        return list(result.named_results())

    async def summary(self, scope: Scope, sla_ms: int) -> Row:
        where, params = self._where(scope)
        rows = await self._rows(
            f"""
            SELECT
                count() AS requests,
                countIf(llm_calls > 0) AS model_requests,
                uniqExact(user_id) AS active_users,
                countIf(status = 'ok') AS succeeded,
                countIf(status = 'refused') AS refused,
                countIf(status = 'error') AS failed,
                countIf(status = 'timeout') AS timed_out,
                countIf(status = 'cancelled') AS cancelled,
                countIf(status = 'awaiting_input') AS awaiting_input,
                countIf({ANSWERED}) AS answered,
                countIf({ANSWERED} AND latency_ms <= {{sla:UInt32}}) AS within_sla,
                avgIf(latency_ms, {ANSWERED}) AS latency_avg,
                quantilesExactInclusiveIf(0.5, 0.95)(latency_ms, {ANSWERED}) AS latency_q,
                maxIf(latency_ms, {ANSWERED}) AS latency_max,
                countIf({ANSWERED} AND ttft_ms IS NOT NULL) AS ttft_count,
                avgIf(assumeNotNull(ttft_ms), {ANSWERED} AND ttft_ms IS NOT NULL) AS ttft_avg,
                quantilesExactInclusiveIf(0.5, 0.95)(assumeNotNull(ttft_ms), {ANSWERED} AND ttft_ms IS NOT NULL)
                    AS ttft_q,
                sum(prompt_tokens) AS prompt_tokens,
                sum(completion_tokens) AS completion_tokens,
                countIf(status = 'ok' AND surface = 'chat') AS chat_ok,
                countIf(status = 'ok' AND surface = 'chat' AND is_from_kb) AS chat_kb
            FROM {self._db}.ai_requests FINAL
            WHERE {where}
            """,
            {**params, "sla": sla_ms},
        )
        return rows[0]

    async def feedback(self, scope: Scope) -> Row:
        where, params = self._where(scope)
        rows = await self._rows(
            f"""
            SELECT countIf(rating = 1) AS positive, countIf(rating = -1) AS negative
            FROM {self._db}.ai_feedback FINAL
            WHERE organization_id = {{org:UUID}} AND message_id IN (
                SELECT assumeNotNull(message_id) FROM {self._db}.ai_requests FINAL
                WHERE {where} AND message_id IS NOT NULL
            )
            """,
            params,
        )
        return rows[0]

    async def timeseries(self, scope: Scope, granularity: str) -> list[Row]:
        where, params = self._where(scope)
        bucket = (
            "toStartOfHour(occurred_at)"
            if granularity == "hour"
            else "subtractHours(toStartOfDay(addHours(occurred_at, {offset:Int32})), {offset:Int32})"
        )
        return await self._rows(
            f"""
            SELECT
                toDateTime({bucket}, 'UTC') AS bucket,
                count() AS requests,
                uniqExact(user_id) AS active_users,
                countIf({FAILED}) AS failed,
                countIf({ANSWERED}) AS answered,
                quantileExactInclusiveIf(0.95)(latency_ms, {ANSWERED}) AS latency_p95,
                sum(prompt_tokens) AS prompt_tokens,
                sum(completion_tokens) AS completion_tokens
            FROM {self._db}.ai_requests FINAL
            WHERE {where}
            GROUP BY bucket
            ORDER BY bucket
            """,
            {**params, "offset": scope.period.offset_hours},
        )

    async def models(self, scope: Scope) -> list[Row]:
        where, params = self._where(scope)
        return await self._rows(
            f"""
            SELECT
                model,
                provider_type,
                uniqExact(request_id) AS requests,
                count() AS llm_calls,
                sum(prompt_tokens) AS prompt_tokens,
                sum(completion_tokens) AS completion_tokens,
                countIf(status = 'ok') AS ok_calls,
                countIf(status = 'error') AS failed_calls,
                quantilesExactInclusiveIf(0.5, 0.95)(latency_ms, status = 'ok') AS latency_q,
                countIf(status = 'ok' AND ttft_ms IS NOT NULL) AS ttft_count,
                quantileExactInclusiveIf(0.5)(assumeNotNull(ttft_ms), status = 'ok' AND ttft_ms IS NOT NULL)
                    AS ttft_p50
            FROM {self._db}.ai_llm_calls FINAL
            WHERE {where}
            GROUP BY model, provider_type
            ORDER BY llm_calls DESC, model
            """,
            params,
        )

    async def scenarios(self, scope: Scope) -> list[Row]:
        where, params = self._where(scope)
        return await self._rows(
            f"""
            SELECT
                surface,
                action_type,
                count() AS requests,
                uniqExact(user_id) AS active_users,
                countIf({ANSWERED}) AS answered,
                quantilesExactInclusiveIf(0.5, 0.95)(latency_ms, {ANSWERED}) AS latency_q,
                countIf({FAILED}) AS failed,
                sum(prompt_tokens) AS prompt_tokens,
                sum(completion_tokens) AS completion_tokens
            FROM {self._db}.ai_requests FINAL
            WHERE {where}
            GROUP BY surface, action_type
            ORDER BY requests DESC, surface, action_type
            """,
            params,
        )

    async def top_users(self, scope: Scope, limit: int) -> list[Row]:
        where, params = self._where(scope)
        return await self._rows(
            f"""
            SELECT
                user_id,
                count() AS requests,
                sum(prompt_tokens) AS prompt_tokens,
                sum(completion_tokens) AS completion_tokens,
                max(occurred_at) AS last_request_at
            FROM {self._db}.ai_requests FINAL
            WHERE {where} AND user_id IS NOT NULL
            GROUP BY user_id
            ORDER BY requests DESC, user_id
            LIMIT {{limit:UInt32}}
            """,
            {**params, "limit": limit},
        )

    async def failures(
        self, scope: Scope, limit: int, before: tuple[datetime, uuid.UUID] | None
    ) -> list[Row]:
        where, params = self._where(scope)
        keyset = ""
        if before is not None:
            keyset = (
                " AND (occurred_at, event_id)"
                " < (fromUnixTimestamp64Milli({before_at:Int64}, 'UTC'), {before_id:UUID})"
            )
            params = {**params, "before_at": _millis(before[0]), "before_id": str(before[1])}
        return await self._rows(
            f"""
            SELECT
                event_id, request_id, occurred_at, surface, action_type, model, provider_type, status,
                error_kind, latency_ms, llm_calls, user_id, conversation_id, run_id, calls
            FROM {self._db}.ai_requests FINAL
            WHERE {where} AND status IN ('error', 'timeout', 'cancelled'){keyset}
            ORDER BY occurred_at DESC, event_id DESC
            LIMIT {{limit:UInt32}}
            """,
            {**params, "limit": limit},
        )

    async def requests(self, scope: Scope) -> list[Row]:
        where, params = self._where(scope)
        return await self._rows(
            f"""
            SELECT
                request_id, occurred_at, user_id, surface, action_type, conversation_id, message_id, run_id,
                provider_type, model, status, error_kind, latency_ms, ttft_ms, queue_wait_ms, llm_calls,
                tool_calls, prompt_tokens, completion_tokens, is_from_kb, origin
            FROM {self._db}.ai_requests FINAL
            WHERE {where}
            ORDER BY occurred_at, event_id
            """,
            params,
        )


def quantile_pair(row: Row, key: str, count_key: str) -> tuple[float | None, float | None]:
    count = row.get(count_key)
    values = row.get(key)
    if not isinstance(count, int) or count == 0 or not isinstance(values, Sequence) or len(values) < 2:
        return None, None
    return float(values[0]), float(values[1])
