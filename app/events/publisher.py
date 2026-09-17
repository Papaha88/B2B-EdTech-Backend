"""Outbox publisher: delivers pending events to Kafka with retry."""

from __future__ import annotations

import asyncio
import json
import logging
from datetime import datetime, timezone
from typing import Any

import aiokafka
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.events.models import OutboxEvent
from app.infrastructure.config import get_settings

logger = logging.getLogger(__name__)

MAX_PUBLISH_ATTEMPTS = 5


def event_to_kafka_message(event: OutboxEvent) -> dict[str, Any]:
    """Stable event envelope contract."""
    return {
        "event_id": str(event.event_id),
        "event_type": event.event_type,
        "event_version": event.event_version,
        "occurred_at": event.occurred_at.isoformat(),
        "actor_id": str(event.actor_id) if event.actor_id else None,
        "organization_id": str(event.organization_id) if event.organization_id else None,
        "workspace_id": str(event.workspace_id) if event.workspace_id else None,
        "department_id": str(event.department_id) if event.department_id else None,
        "aggregate_type": event.aggregate_type,
        "aggregate_id": str(event.aggregate_id),
        "payload": event.payload,
    }


async def publish_pending_events(session: AsyncSession) -> int:
    """Publish a batch of pending outbox events; mark published or failed."""
    settings = get_settings()
    result = await session.execute(
        select(OutboxEvent)
        .where(OutboxEvent.status == "pending")
        .order_by(OutboxEvent.created_at)
        .limit(settings.kafka_outbox_batch_size)
    )
    events = list(result.scalars())
    if not events:
        return 0

    producer = aiokafka.AIOKafkaProducer(
        bootstrap_servers=settings.kafka_bootstrap_servers,
        value_serializer=lambda v: json.dumps(v).encode("utf-8"),
        acks="all",
        enable_idempotence=True,
    )
    published = 0
    try:
        await producer.start()
    except Exception as exc:  # noqa: BLE001 - broker unavailable
        logger.error("Kafka producer failed to start: %s", exc)
        for event in events:
            event.attempts += 1
            event.last_error = str(exc)[:500]
            if event.attempts >= MAX_PUBLISH_ATTEMPTS:
                event.status = "failed"
        await session.commit()
        return 0
    try:
        for event in events:
            message = event_to_kafka_message(event)
            try:
                await producer.send_and_wait(
                    settings.kafka_topic_domain_events,
                    value=message,
                    key=str(event.organization_id or event.aggregate_id).encode("utf-8"),
                )
                event.status = "published"
                event.published_at = datetime.now(timezone.utc)
                published += 1
            except Exception as exc:  # noqa: BLE001
                event.attempts += 1
                event.last_error = str(exc)[:500]
                if event.attempts >= MAX_PUBLISH_ATTEMPTS:
                    event.status = "failed"
    finally:
        await producer.stop()
    await session.commit()
    return published
