"""Background loops: outbox publisher, Kafka consumers, email delivery, CSV import, cleanup, expiry."""

import asyncio
import contextlib
import json
import logging
import re
import uuid
from collections.abc import Awaitable, Callable
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import delete, select
from sqlalchemy.exc import InterfaceError, OperationalError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.config import Settings
from app.core.events import envelope
from app.db.base import EmailStatus, OutboxStatus, utcnow
from app.db.models import AccountErasure, EmailTask, Notification, OutboxEvent
from app.domains.assignments.service import expire_overdue
from app.domains.calendar import mail as calendar_mail
from app.domains.notifications.email import build_message, send_message
from app.domains.notifications.rules import handle_event
from app.domains.users.csv_import import process_next_job
from app.domains.users.erasure import ANALYTICS_SHARED_LOCK

logger = logging.getLogger("app.workers")

SessionMaker = async_sessionmaker[AsyncSession]


async def _forever(name: str, stop: asyncio.Event, step: Callable[[], Awaitable[float]]) -> None:
    """Run `step` until stopped; `step` returns the delay before the next iteration. Errors back off."""
    backoff = 1.0
    while not stop.is_set():
        try:
            delay = await step()
            backoff = 1.0
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("%s iteration failed", name)
            delay = backoff
            backoff = min(backoff * 2, 60)
        if delay > 0:
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(stop.wait(), timeout=delay)


# ------------------------------------------------------------------ outbox -> kafka


async def publish_outbox_batch(
    sessionmaker: SessionMaker, settings: Settings, send: Callable[..., Awaitable[Any]]
) -> int:
    async with sessionmaker() as session, session.begin():
        events = list(
            await session.scalars(
                select(OutboxEvent)
                .where(OutboxEvent.status == OutboxStatus.pending)
                .order_by(OutboxEvent.created_at, OutboxEvent.id)
                .limit(settings.kafka_outbox_batch_size)
                .with_for_update(skip_locked=True)
            )
        )
        published = 0
        for event in events:
            key = str(event.organization_id or event.aggregate_id).encode()
            try:
                await send(
                    settings.kafka_topic_domain_events, value=json.dumps(envelope(event)).encode(), key=key
                )
            except Exception as exc:
                # Stop the batch: publishing later events now would break per-tenant ordering.
                event.attempts += 1
                event.last_error = str(exc)[:2000]
                if event.attempts >= settings.kafka_outbox_max_attempts:
                    event.status = OutboxStatus.failed
                    logger.error(
                        "outbox event %s moved to failed after %s attempts", event.event_id, event.attempts
                    )
                else:
                    logger.warning("outbox publish failed for %s: %s", event.event_id, exc)
                break
            event.status = OutboxStatus.published
            event.published_at = utcnow()
            published += 1
        return published


async def outbox_publisher_loop(sessionmaker: SessionMaker, settings: Settings, stop: asyncio.Event) -> None:
    from aiokafka import AIOKafkaProducer

    producer: AIOKafkaProducer | None = None

    async def step() -> float:
        nonlocal producer
        if producer is None:
            await ensure_topic(settings)
            candidate = AIOKafkaProducer(
                bootstrap_servers=settings.kafka_bootstrap_servers, acks="all", enable_idempotence=True
            )
            await candidate.start()
            producer = candidate
        count = await publish_outbox_batch(sessionmaker, settings, producer.send_and_wait)
        return 0 if count >= settings.kafka_outbox_batch_size else settings.kafka_outbox_poll_interval

    try:
        await _forever("outbox_publisher", stop, step)
    finally:
        if producer is not None:
            await producer.stop()


# ------------------------------------------------------------------ kafka consumers


async def ensure_topic(settings: Settings) -> None:
    """Create the domain-events topic explicitly (clusters often disable auto-creation)."""
    from aiokafka.admin import AIOKafkaAdminClient, NewTopic
    from aiokafka.errors import TopicAlreadyExistsError

    admin = AIOKafkaAdminClient(bootstrap_servers=settings.kafka_bootstrap_servers)
    await admin.start()
    try:
        if settings.kafka_topic_domain_events in await admin.list_topics():
            return
        with contextlib.suppress(TopicAlreadyExistsError):
            await admin.create_topics(
                [
                    NewTopic(
                        name=settings.kafka_topic_domain_events,
                        num_partitions=settings.kafka_topic_partitions,
                        replication_factor=settings.kafka_topic_replication_factor,
                    )
                ]
            )
        logger.info("created kafka topic %s", settings.kafka_topic_domain_events)
    finally:
        await admin.close()


async def consume_batch(
    consumer: Any, name: str, handle_batch: Callable[[list[dict[str, Any]]], Awaitable[None]]
) -> int:
    """One poll -> handle -> commit cycle with at-least-once semantics.

    `getmany` advances the in-memory fetch position. If handling fails we must seek back to the
    first offset of the batch, otherwise the next poll silently skips the failed messages.
    """
    batches = await consumer.getmany(timeout_ms=1000, max_records=500)
    if not batches:
        return 0
    envelopes: list[dict[str, Any]] = []
    for records in batches.values():
        for record in records:
            try:
                envelopes.append(json.loads(record.value))
            except ValueError, TypeError:
                logger.warning("%s: skipping malformed message at offset %s", name, record.offset)
    try:
        if envelopes:
            await handle_batch(envelopes)
    except Exception:
        for tp, records in batches.items():
            if records:
                consumer.seek(tp, records[0].offset)
        raise
    await consumer.commit()  # only after the whole batch is processed
    return len(envelopes)


async def _consume(
    name: str,
    group_id: str,
    settings: Settings,
    stop: asyncio.Event,
    handle_batch: Callable[[list[dict[str, Any]]], Awaitable[None]],
    on_start: Callable[[], Awaitable[None]] | None = None,
) -> None:
    from aiokafka import AIOKafkaConsumer

    consumer: AIOKafkaConsumer | None = None

    async def step() -> float:
        nonlocal consumer
        if consumer is None:
            await ensure_topic(settings)
            if on_start is not None:
                await on_start()
            candidate = AIOKafkaConsumer(
                settings.kafka_topic_domain_events,
                bootstrap_servers=settings.kafka_bootstrap_servers,
                group_id=group_id,
                enable_auto_commit=False,
                auto_offset_reset="earliest",
            )
            await candidate.start()
            consumer = candidate
        await consume_batch(consumer, name, handle_batch)
        return 0

    try:
        await _forever(name, stop, step)
    finally:
        if consumer is not None:
            await consumer.stop()


CLICKHOUSE_COLUMNS = [
    "event_id",
    "event_type",
    "event_version",
    "occurred_at",
    "actor_id",
    "organization_id",
    "workspace_id",
    "department_id",
    "aggregate_type",
    "aggregate_id",
    "payload",
]


def _opt_uuid(value: Any) -> uuid.UUID | None:
    try:
        return uuid.UUID(value) if value else None
    except ValueError, TypeError:
        return None


def clickhouse_row(env: dict[str, Any]) -> list[Any] | None:
    try:
        return [
            uuid.UUID(env["event_id"]),
            str(env["event_type"]),
            int(env.get("event_version") or 1),
            datetime.fromisoformat(env["occurred_at"]),
            _opt_uuid(env.get("actor_id")),
            _opt_uuid(env.get("organization_id")),
            _opt_uuid(env.get("workspace_id")),
            _opt_uuid(env.get("department_id")),
            str(env.get("aggregate_type") or ""),
            uuid.UUID(env["aggregate_id"]),
            json.dumps(env.get("payload") or {}, ensure_ascii=False),
        ]
    except KeyError, ValueError, TypeError:
        return None


_UUID_PATTERN = re.compile(r"[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}", re.IGNORECASE)


_ACTOR_ID = CLICKHOUSE_COLUMNS.index("actor_id")
_AGGREGATE_ID = CLICKHOUSE_COLUMNS.index("aggregate_id")
_PAYLOAD = CLICKHOUSE_COLUMNS.index("payload")


def _analytics_user_references(row: list[Any]) -> set[uuid.UUID]:
    references = {uuid.UUID(value) for value in _UUID_PATTERN.findall(row[_PAYLOAD])}
    references.add(row[_AGGREGATE_ID])
    if row[_ACTOR_ID] is not None:
        references.add(row[_ACTOR_ID])
    return references


async def analytics_consumer_loop(sessionmaker: SessionMaker, settings: Settings, stop: asyncio.Event) -> None:
    import clickhouse_connect

    client: Any = None
    db = settings.clickhouse_database

    async def ensure_client() -> None:
        nonlocal client
        client = await clickhouse_connect.get_async_client(
            host=settings.clickhouse_host,
            port=settings.clickhouse_port,
            username=settings.clickhouse_user,
            password=settings.clickhouse_password,
        )
        await client.command(f"CREATE DATABASE IF NOT EXISTS {db}")
        await client.command(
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
            """
        )

    async def handle(envelopes: list[dict[str, Any]]) -> None:
        rows = [r for r in (clickhouse_row(e) for e in envelopes) if r is not None]
        if not rows:
            return
        references = [_analytics_user_references(row) for row in rows]
        async with sessionmaker() as session, session.begin():
            await session.execute(ANALYTICS_SHARED_LOCK)
            erased = set(
                await session.scalars(
                    select(AccountErasure.id).where(AccountErasure.id.in_(set().union(*references)))
                )
            )
            retained = [row for row, ids in zip(rows, references, strict=True) if ids.isdisjoint(erased)]
            for start in range(0, len(retained), settings.clickhouse_batch_size):
                try:
                    await client.insert(
                        "events",
                        retained[start : start + settings.clickhouse_batch_size],
                        column_names=CLICKHOUSE_COLUMNS,
                        database=db,
                    )
                except Exception:
                    await asyncio.sleep(settings.clickhouse_batch_interval)
                    raise

    await _consume("analytics_consumer", "edtech-analytics", settings, stop, handle, on_start=ensure_client)


async def in_app_notifications_consumer_loop(
    sessionmaker: SessionMaker, settings: Settings, stop: asyncio.Event
) -> None:
    async def handle(envelopes: list[dict[str, Any]]) -> None:
        for env in envelopes:
            try:
                async with sessionmaker() as session, session.begin():
                    await handle_event(session, env)
            except OperationalError, InterfaceError, OSError:
                raise  # infrastructure problem: do not commit offsets, retry the batch
            except Exception:
                logger.exception("in-app rules failed for event %s; skipping", env.get("event_id"))

    await _consume("in_app_notifications", "edtech-in-app-notifications", settings, stop, handle)


async def notifications_consumer_loop(
    sessionmaker: SessionMaker, settings: Settings, stop: asyncio.Event
) -> None:
    async def handle(envelopes: list[dict[str, Any]]) -> None:
        for env in envelopes:
            if env.get("event_type") != "notification.requested":
                continue
            task_id = _opt_uuid((env.get("payload") or {}).get("email_task_id"))
            if task_id:
                await deliver_email_task(sessionmaker, settings, task_id)

    await _consume("notifications_consumer", "edtech-notifications", settings, stop, handle)


# ------------------------------------------------------------------ email


async def _deliver(
    task: EmailTask,
    settings: Settings,
    sender: Callable[..., Awaitable[None]],
    session: AsyncSession | None = None,
) -> None:
    guard = (task.payload or {}).get("guard")
    if guard and session is not None and await calendar_mail.is_stale(session, guard):
        # a reminder for a meeting that was cancelled, moved or declined meanwhile
        task.status = EmailStatus.suppressed
        task.last_error = "stale"
        return
    task.attempts += 1
    try:
        await sender(build_message(task))
    except Exception as exc:
        task.last_error = str(exc)[:2000]
        if task.attempts >= settings.email_max_retries:
            task.status = EmailStatus.failed
        else:
            delay = settings.email_retry_backoff_seconds * 2 ** (task.attempts - 1)
            task.next_attempt_at = utcnow() + timedelta(seconds=delay)
        logger.warning("email task %s failed (attempt %s): %s", task.id, task.attempts, exc)
        return
    task.status = EmailStatus.sent
    task.sent_at = utcnow()
    task.last_error = None


async def deliver_email_task(
    sessionmaker: SessionMaker,
    settings: Settings,
    task_id: uuid.UUID,
    sender: Callable[..., Awaitable[None]] = send_message,
) -> bool:
    async with sessionmaker() as session, session.begin():
        task = await session.scalar(
            select(EmailTask)
            .where(
                EmailTask.id == task_id,
                EmailTask.status == EmailStatus.pending,
                EmailTask.next_attempt_at <= utcnow(),
            )
            .with_for_update(skip_locked=True)
        )
        if task is None:
            return False
        await _deliver(task, settings, sender, session)
        return task.status == EmailStatus.sent


async def deliver_pending_emails(
    sessionmaker: SessionMaker, settings: Settings, sender: Callable[..., Awaitable[None]] = send_message
) -> int:
    async with sessionmaker() as session, session.begin():
        tasks = list(
            await session.scalars(
                select(EmailTask)
                .where(EmailTask.status == EmailStatus.pending, EmailTask.next_attempt_at <= utcnow())
                .order_by(EmailTask.next_attempt_at, EmailTask.id)
                .limit(20)
                .with_for_update(skip_locked=True)
            )
        )
        for task in tasks:
            await _deliver(task, settings, sender, session)
        return len(tasks)


async def email_worker_loop(sessionmaker: SessionMaker, settings: Settings, stop: asyncio.Event) -> None:
    async def step() -> float:
        count = await deliver_pending_emails(sessionmaker, settings)
        return 0 if count >= 20 else settings.worker_poll_interval

    await _forever("email_worker", stop, step)


# ------------------------------------------------------------------ misc pollers


async def csv_import_worker_loop(sessionmaker: SessionMaker, settings: Settings, stop: asyncio.Event) -> None:
    async def step() -> float:
        return 0 if await process_next_job(sessionmaker) else settings.worker_poll_interval

    await _forever("csv_import_worker", stop, step)


async def cleanup_notifications(sessionmaker: SessionMaker, settings: Settings) -> int:
    async with sessionmaker() as session, session.begin():
        result = await session.execute(
            delete(Notification).where(
                Notification.read_at.is_not(None),
                Notification.created_at < utcnow() - timedelta(days=settings.notification_retention_days),
            )
        )
        return result.rowcount or 0


async def cleanup_outbox(sessionmaker: SessionMaker, settings: Settings) -> int:
    async with sessionmaker() as session, session.begin():
        result = await session.execute(
            delete(OutboxEvent).where(
                OutboxEvent.status == OutboxStatus.published,
                OutboxEvent.published_at < utcnow() - timedelta(days=settings.outbox_retention_days),
            )
        )
        return result.rowcount or 0


async def notification_cleanup_loop(
    sessionmaker: SessionMaker, settings: Settings, stop: asyncio.Event
) -> None:
    async def step() -> float:
        removed = await cleanup_notifications(sessionmaker, settings)
        if removed:
            logger.info("removed %s old read notifications", removed)
        purged = await cleanup_outbox(sessionmaker, settings)
        if purged:
            logger.info("purged %s published outbox events", purged)
        return 3600

    await _forever("notification_cleanup", stop, step)


async def assignment_expiry_loop(sessionmaker: SessionMaker, settings: Settings, stop: asyncio.Event) -> None:
    async def step() -> float:
        async with sessionmaker() as session, session.begin():
            expired = await expire_overdue(session)
        return 0 if expired >= 500 else 60

    if settings.assignments_expire_overdue:
        await _forever("assignment_expiry", stop, step)
