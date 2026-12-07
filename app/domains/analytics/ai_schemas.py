"""Wire contracts of the AI analytics admin API."""

import uuid
from datetime import date, datetime

from app.core.schemas import Schema


class LatencyStats(Schema, kw_only=True):
    avg: float | None
    p50: float | None
    p95: float | None
    max: int | None


class TtftStats(Schema, kw_only=True):
    avg: float | None
    p50: float | None
    p95: float | None


class FeedbackStats(Schema, kw_only=True):
    positive: int
    negative: int
    rated: int
    positive_rate: float | None


class AISummary(Schema, kw_only=True):
    date_from: date
    date_to: date
    requests: int
    model_requests: int
    active_users: int
    succeeded: int
    refused: int
    failed: int
    timed_out: int
    cancelled: int
    awaiting_input: int
    error_rate: float
    latency_ms: LatencyStats
    ttft_ms: TtftStats
    sla_threshold_ms: int
    within_sla_rate: float | None
    prompt_tokens: int
    completion_tokens: int
    total_tokens: int
    kb_answer_rate: float | None
    feedback: FeedbackStats
    note: str


class TimeseriesPoint(Schema, kw_only=True):
    bucket: datetime
    requests: int
    active_users: int
    failed: int
    latency_p95_ms: float | None
    prompt_tokens: int
    completion_tokens: int


class AITimeseries(Schema, kw_only=True):
    granularity: str
    points: list[TimeseriesPoint]
    note: str


class ModelUsage(Schema, kw_only=True):
    model: str
    provider_type: str
    requests: int
    llm_calls: int
    prompt_tokens: int
    completion_tokens: int
    latency_p50_ms: float | None
    latency_p95_ms: float | None
    ttft_p50_ms: float | None
    error_rate: float


class AIModels(Schema, kw_only=True):
    items: list[ModelUsage]
    note: str


class ScenarioUsage(Schema, kw_only=True):
    surface: str
    action_type: str
    requests: int
    active_users: int
    latency_p50_ms: float | None
    latency_p95_ms: float | None
    error_rate: float
    prompt_tokens: int
    completion_tokens: int


class AIScenarios(Schema, kw_only=True):
    items: list[ScenarioUsage]
    note: str


class UserUsage(Schema, kw_only=True):
    user_id: uuid.UUID
    full_name: str | None
    email: str | None
    requests: int
    prompt_tokens: int
    completion_tokens: int
    last_request_at: datetime


class AIUsers(Schema, kw_only=True):
    items: list[UserUsage]
    note: str


class CallTrace(Schema, kw_only=True):
    model: str
    status: str
    error_kind: str | None = None
    latency_ms: int
    ttft_ms: int | None = None
    prompt_tokens: int = 0
    completion_tokens: int = 0
    tool_calls: int = 0


class FailedRequest(Schema, kw_only=True):
    request_id: uuid.UUID
    occurred_at: datetime
    surface: str
    action_type: str
    model: str
    provider_type: str
    status: str
    error_kind: str | None
    latency_ms: int
    llm_calls: int
    user_id: uuid.UUID | None
    conversation_id: uuid.UUID | None
    run_id: uuid.UUID | None
    calls: list[CallTrace]


class AIFailures(Schema, kw_only=True):
    items: list[FailedRequest]
    next_cursor: str | None
