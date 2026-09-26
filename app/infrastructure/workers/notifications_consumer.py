"""Kafka-triggered SMTP notification delivery."""

from __future__ import annotations

import asyncio
import json
import logging
import uuid

import aiokafka

from app.infrastructure.config import get_settings
from app.infrastructure.db.engine import get_session_factory
from app.notifications.service import process_pending_emails

logger = logging.getLogger(__name__)


async def notifications_consumer_loop() -> None:
    settings = get_settings()
    consumer = aiokafka.AIOKafkaConsumer(
        settings.kafka_topic_domain_events,
        bootstrap_servers=settings.kafka_bootstrap_servers,
        group_id="edtech-notifications",
        value_deserializer=lambda value: json.loads(value.decode("utf-8")),
        enable_auto_commit=False,
    )
    await consumer.start()
    factory = get_session_factory()
    try:
        while True:
            records = await consumer.getmany(timeout_ms=1000)
            for topic_partition, messages in records.items():
                for message in messages:
                    event = message.value
                    if isinstance(event, dict) and event.get("event_type") == "notification.requested":
                        raw_task_id = event.get("payload", {}).get("email_task_id")
                        try:
                            task_id = uuid.UUID(raw_task_id)
                            async with factory() as session:
                                await process_pending_emails(session, limit=1, task_id=task_id)
                        except (ValueError, TypeError, AttributeError):
                            logger.warning("Skipping notification event without a valid task id")
                        except Exception:  # noqa: BLE001
                            logger.exception("Notification event processing failed")
                            await asyncio.sleep(settings.worker_poll_interval)
                            break
                    await consumer.commit({topic_partition: message.offset + 1})
    finally:
        await consumer.stop()
