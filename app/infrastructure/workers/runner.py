"""Background workers: outbox publisher, email sender, analytics consumer."""

from __future__ import annotations

import asyncio
import json
import logging
from datetime import datetime, timezone
from typing import Any

import aiokafka
from sqlalchemy import select

from app.events.publisher import publish_pending_events
from app.infrastructure.config import get_settings
from app.infrastructure.db.engine import get_session_factory
from app.notifications.service import process_pending_emails
from app.infrastructure.workers.notifications_consumer import notifications_consumer_loop

logger = logging.getLogger(__name__)


_REQUIRED_EVENT_FIELDS = ("event_id", "event_type", "occurred_at", "aggregate_type", "aggregate_id")


def _parse_event_row(event: Any) -> tuple[Any, ...] | None:
    """Convert a Kafka message value into a ClickHouse row.

    Returns None for tombstones (value=None), non-dict payloads or events
    missing required envelope fields — the consumer skips those instead of
    crashing (spec: consumers must tolerate redelivery and bad messages).
    """
    if not isinstance(event, dict):
        return None
    if any(not isinstance(event.get(key), str) or not event[key] for key in _REQUIRED_EVENT_FIELDS):
        return None
    try:
        # clickhouse-driver expects naive UTC datetimes for DateTime64
        occurred_at = datetime.fromisoformat(event["occurred_at"])
        if occurred_at.tzinfo is not None:
            occurred_at = occurred_at.astimezone(timezone.utc).replace(tzinfo=None)
        return (
            event["event_id"],
            event["event_type"],
            int(event.get("event_version", 1)),
            occurred_at,
            event.get("actor_id"),
            event.get("organization_id"),
            event.get("department_id"),
            event["aggregate_type"],
            event["aggregate_id"],
            json.dumps(event.get("payload", {})),
        )
    except (ValueError, TypeError):
        return None


async def outbox_publisher_loop() -> None:
    """Continuously publish pending outbox events to Kafka."""
    settings = get_settings()
    factory = get_session_factory()
    while True:
        try:
            async with factory() as session:
                await publish_pending_events(session)
        except Exception:  # noqa: BLE001
            logger.exception("Outbox publisher iteration failed")
        await asyncio.sleep(settings.kafka_outbox_poll_interval)


async def email_worker_loop() -> None:
    """Continuously send pending emails with retry/backoff."""
    settings = get_settings()
    factory = get_session_factory()
    while True:
        try:
            async with factory() as session:
                sent = await process_pending_emails(session)
                if sent == 0:
                    await asyncio.sleep(settings.worker_poll_interval)
        except Exception:  # noqa: BLE001
            logger.exception("Email worker iteration failed")
            await asyncio.sleep(settings.worker_poll_interval)


async def csv_import_worker_loop() -> None:
    """Continuously process pending CSV import jobs."""
    from datetime import timedelta

    from sqlalchemy import and_, or_

    from app.users.models import CsvImportJob
    from app.users.service import process_csv_import_job

    settings = get_settings()
    factory = get_session_factory()
    while True:
        processed = 0
        try:
            async with factory() as session:
                from app.infrastructure.db.base import utcnow

                # A job stuck in "processing" (crashed worker) becomes
                # eligible again after a staleness window.
                stale_cutoff = utcnow() - timedelta(minutes=10)
                result = await session.execute(
                    select(CsvImportJob.id)
                    .where(
                        or_(
                            CsvImportJob.status == "pending",
                            and_(
                                CsvImportJob.status == "processing",
                                CsvImportJob.updated_at < stale_cutoff,
                            ),
                        )
                    )
                    .order_by(CsvImportJob.created_at)
                    .limit(10)
                )
                job_ids = [row[0] for row in result]
                for job_id in job_ids:
                    await process_csv_import_job(session, job_id=job_id, allow_stale_processing=True)
                    processed += 1
                await session.commit()
        except Exception:  # noqa: BLE001
            logger.exception("CSV import worker iteration failed")
        if processed == 0:
            await asyncio.sleep(settings.worker_poll_interval)


async def ai_index_worker_loop() -> None:
    """Keep the AI knowledge-base index in step with lessons and assignments."""
    from app.ai.rag.indexer import process_index_tasks
    from app.ai.rag.store import rag_enabled

    settings = get_settings()
    while True:
        handled = 0
        try:
            if rag_enabled():
                handled = await process_index_tasks()
        except Exception:  # noqa: BLE001
            logger.exception("AI index worker iteration failed")
        if handled == 0:
            await asyncio.sleep(settings.worker_poll_interval)


async def analytics_consumer_loop() -> None:
    """Consume domain events from Kafka and batch-insert into ClickHouse."""
    settings = get_settings()
    try:
        from app.analytics.service import ensure_clickhouse_schema

        ensure_clickhouse_schema()
    except Exception:  # noqa: BLE001
        logger.exception("ClickHouse schema init failed; will retry on first batch")
    consumer = aiokafka.AIOKafkaConsumer(
        settings.kafka_topic_domain_events,
        bootstrap_servers=settings.kafka_bootstrap_servers,
        group_id="edtech-analytics",
        value_deserializer=lambda v: json.loads(v.decode("utf-8")),
        enable_auto_commit=False,
    )
    await consumer.start()
    batch: list[tuple[Any, ...]] = []
    seen_event_ids: set[str] = set()  # in-process dedup; consumers must dedup by event_id
    try:
        while True:
            data = await consumer.getmany(timeout_ms=1000)
            for _tp, messages in data.items():
                for message in messages:
                    event = message.value
                    if not isinstance(event, dict):
                        continue  # tombstone (None) or non-dict payload
                    event_id = event.get("event_id")
                    if event_id is None or event_id in seen_event_ids:
                        continue
                    row = _parse_event_row(event)
                    if row is None:
                        logger.warning(
                            "Skipping malformed domain event (event_id=%s)", event_id
                        )
                        continue
                    seen_event_ids.add(event_id)
                    batch.append(row)
            if batch:
                try:
                    from app.analytics.service import insert_events_batch

                    insert_events_batch(batch)
                    batch.clear()
                    # Keep the dedup set bounded: it only needs to cover the
                    # current uncommitted batch (redelivery re-adds ids)
                    if len(seen_event_ids) > 10_000:
                        seen_event_ids.clear()
                    await consumer.commit()
                except Exception:  # noqa: BLE001
                    logger.exception("ClickHouse insert failed; will retry")
                    await asyncio.sleep(settings.clickhouse_batch_interval)
                    # Do not commit; messages will be redelivered (at-least-once)
                    batch.clear()
                    seen_event_ids.clear()
    finally:
        await consumer.stop()


async def _wait_for_schema() -> None:
    """Wait until migrations (applied by the api container) are ready."""
    import sqlalchemy as sa

    from app.infrastructure.db.engine import get_engine

    engine = get_engine()
    for _ in range(60):  # up to ~60s
        try:
            async with engine.connect() as conn:
                await conn.execute(sa.text("SELECT 1 FROM outbox_events LIMIT 1"))
            return
        except Exception:  # noqa: BLE001
            await asyncio.sleep(1.0)
    logger.warning("Schema wait timed out; continuing anyway")


async def run_workers() -> None:
    """Run all background workers concurrently."""
    await _wait_for_schema()
    from app.notifications.consumer import in_app_notifications_consumer_loop
    from app.notifications.cleanup import notification_cleanup_loop

    await asyncio.gather(
        outbox_publisher_loop(),
        email_worker_loop(),
        notifications_consumer_loop(),
        csv_import_worker_loop(),
        analytics_consumer_loop(),
        ai_index_worker_loop(),
        in_app_notifications_consumer_loop(),
        notification_cleanup_loop(),
    )
