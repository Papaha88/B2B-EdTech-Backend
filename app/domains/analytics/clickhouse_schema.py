"""ClickHouse schema of the analytics store: the raw event stream plus typed AI tables fed by
materialized views over it. Every statement is idempotent and runs when the analytics consumer starts."""

import uuid

from clickhouse_connect.driver.asyncclient import AsyncClient

AI_REQUEST_EVENT = "ai.request_finished"
AI_FEEDBACK_EVENT = "ai.feedback_submitted"
AI_TABLES_WITH_USERS = ("ai_requests", "ai_llm_calls", "ai_feedback")


def _statements(db: str) -> list[str]:
    return [
        f"CREATE DATABASE IF NOT EXISTS {db}",
        f"""
        CREATE TABLE IF NOT EXISTS {db}.events (
            event_id UUID,
            event_type LowCardinality(String),
            event_version UInt8,
            occurred_at DateTime64(3, 'UTC'),
            actor_id Nullable(UUID),
            organization_id Nullable(UUID),
            workspace_id Nullable(UUID),
            department_id Nullable(UUID),
            aggregate_type LowCardinality(String),
            aggregate_id UUID,
            payload String
        ) ENGINE = ReplacingMergeTree()
        PARTITION BY toYYYYMM(occurred_at)
        ORDER BY event_id
        """,
        f"""
        CREATE TABLE IF NOT EXISTS {db}.ai_requests (
            event_id UUID,
            occurred_at DateTime64(3, 'UTC'),
            organization_id UUID,
            user_id Nullable(UUID),
            request_id UUID,
            surface LowCardinality(String),
            action_type LowCardinality(String),
            conversation_id Nullable(UUID),
            message_id Nullable(UUID),
            run_id Nullable(UUID),
            provider_type LowCardinality(String),
            model LowCardinality(String),
            status LowCardinality(String),
            error_kind LowCardinality(Nullable(String)),
            latency_ms UInt32,
            ttft_ms Nullable(UInt32),
            queue_wait_ms Nullable(UInt32),
            llm_calls UInt16,
            tool_calls UInt16,
            prompt_tokens UInt32,
            completion_tokens UInt32,
            is_from_kb Nullable(Bool),
            origin LowCardinality(Nullable(String)),
            calls String
        ) ENGINE = ReplacingMergeTree()
        PARTITION BY toYYYYMM(occurred_at)
        ORDER BY (organization_id, toDate(occurred_at), event_id)
        """,
        f"""
        CREATE MATERIALIZED VIEW IF NOT EXISTS {db}.ai_requests_mv TO {db}.ai_requests AS
        SELECT
            event_id,
            occurred_at,
            assumeNotNull(organization_id) AS organization_id,
            actor_id AS user_id,
            toUUID(JSONExtractString(payload, 'request_id')) AS request_id,
            JSONExtractString(payload, 'surface') AS surface,
            JSONExtractString(payload, 'action_type') AS action_type,
            toUUIDOrNull(JSONExtract(payload, 'conversation_id', 'Nullable(String)')) AS conversation_id,
            toUUIDOrNull(JSONExtract(payload, 'message_id', 'Nullable(String)')) AS message_id,
            toUUIDOrNull(JSONExtract(payload, 'run_id', 'Nullable(String)')) AS run_id,
            JSONExtractString(payload, 'provider_type') AS provider_type,
            JSONExtractString(payload, 'model') AS model,
            JSONExtractString(payload, 'status') AS status,
            JSONExtract(payload, 'error_kind', 'Nullable(String)') AS error_kind,
            JSONExtract(payload, 'latency_ms', 'UInt32') AS latency_ms,
            JSONExtract(payload, 'ttft_ms', 'Nullable(UInt32)') AS ttft_ms,
            JSONExtract(payload, 'queue_wait_ms', 'Nullable(UInt32)') AS queue_wait_ms,
            JSONExtract(payload, 'llm_calls', 'UInt16') AS llm_calls,
            JSONExtract(payload, 'tool_calls', 'UInt16') AS tool_calls,
            JSONExtract(payload, 'prompt_tokens', 'UInt32') AS prompt_tokens,
            JSONExtract(payload, 'completion_tokens', 'UInt32') AS completion_tokens,
            JSONExtract(payload, 'is_from_kb', 'Nullable(Bool)') AS is_from_kb,
            JSONExtract(payload, 'origin', 'Nullable(String)') AS origin,
            JSONExtractRaw(payload, 'calls') AS calls
        FROM (
            SELECT * FROM {db}.events
            WHERE event_type = '{AI_REQUEST_EVENT}' AND organization_id IS NOT NULL
        )
        """,
        f"""
        CREATE TABLE IF NOT EXISTS {db}.ai_llm_calls (
            event_id UUID,
            call_index UInt16,
            occurred_at DateTime64(3, 'UTC'),
            organization_id UUID,
            user_id Nullable(UUID),
            request_id UUID,
            surface LowCardinality(String),
            action_type LowCardinality(String),
            provider_type LowCardinality(String),
            model LowCardinality(String),
            status LowCardinality(String),
            error_kind LowCardinality(Nullable(String)),
            latency_ms UInt32,
            ttft_ms Nullable(UInt32),
            prompt_tokens UInt32,
            completion_tokens UInt32,
            tool_calls UInt16
        ) ENGINE = ReplacingMergeTree()
        PARTITION BY toYYYYMM(occurred_at)
        ORDER BY (organization_id, toDate(occurred_at), event_id, call_index)
        """,
        f"""
        CREATE MATERIALIZED VIEW IF NOT EXISTS {db}.ai_llm_calls_mv TO {db}.ai_llm_calls AS
        SELECT
            event_id,
            toUInt16(call_index) AS call_index,
            occurred_at,
            assumeNotNull(organization_id) AS organization_id,
            actor_id AS user_id,
            toUUID(JSONExtractString(payload, 'request_id')) AS request_id,
            JSONExtractString(payload, 'surface') AS surface,
            JSONExtractString(payload, 'action_type') AS action_type,
            JSONExtractString(payload, 'provider_type') AS provider_type,
            JSONExtractString(call, 'model') AS model,
            JSONExtractString(call, 'status') AS status,
            JSONExtract(call, 'error_kind', 'Nullable(String)') AS error_kind,
            JSONExtract(call, 'latency_ms', 'UInt32') AS latency_ms,
            JSONExtract(call, 'ttft_ms', 'Nullable(UInt32)') AS ttft_ms,
            JSONExtract(call, 'prompt_tokens', 'UInt32') AS prompt_tokens,
            JSONExtract(call, 'completion_tokens', 'UInt32') AS completion_tokens,
            JSONExtract(call, 'tool_calls', 'UInt16') AS tool_calls
        FROM (
            SELECT * FROM {db}.events
            WHERE event_type = '{AI_REQUEST_EVENT}' AND organization_id IS NOT NULL
        )
        ARRAY JOIN
            JSONExtractArrayRaw(payload, 'calls') AS call,
            arrayEnumerate(JSONExtractArrayRaw(payload, 'calls')) AS call_index
        """,
        f"""
        CREATE TABLE IF NOT EXISTS {db}.ai_feedback (
            organization_id UUID,
            message_id UUID,
            user_id Nullable(UUID),
            rating Nullable(Int8),
            occurred_at DateTime64(3, 'UTC')
        ) ENGINE = ReplacingMergeTree(occurred_at)
        ORDER BY (organization_id, message_id)
        """,
        f"""
        CREATE MATERIALIZED VIEW IF NOT EXISTS {db}.ai_feedback_mv TO {db}.ai_feedback AS
        SELECT
            assumeNotNull(organization_id) AS organization_id,
            toUUID(JSONExtractString(payload, 'message_id')) AS message_id,
            actor_id AS user_id,
            JSONExtract(payload, 'rating', 'Nullable(Int8)') AS rating,
            occurred_at
        FROM (
            SELECT * FROM {db}.events
            WHERE event_type = '{AI_FEEDBACK_EVENT}' AND organization_id IS NOT NULL
        )
        """,
    ]


async def ensure_schema(client: AsyncClient, database: str) -> None:
    for statement in _statements(database):
        await client.command(statement)


async def anonymize_user(client: AsyncClient, database: str, user_id: uuid.UUID) -> None:
    """Typed AI tables keep no text, only the user reference: clearing it keeps the KPI counts intact."""
    for table in AI_TABLES_WITH_USERS:
        if await client.command(f"EXISTS TABLE {database}.{table}"):
            await client.command(
                f"ALTER TABLE {database}.{table} UPDATE user_id = NULL WHERE user_id = toUUID(%(user_id)s)",
                parameters={"user_id": str(user_id)},
                settings={"mutations_sync": 2},
            )
