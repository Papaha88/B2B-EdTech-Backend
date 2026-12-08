"""Kafka dispatch, with request-scoped audio and results on a shared local volume."""

import asyncio
import json
from contextlib import suppress
from pathlib import Path

from aiokafka import AIOKafkaProducer
from aiokafka.errors import KafkaError

from app.core.errors import AppError
from app.domains.transcription.config import TranscriptionSettings
from app.domains.transcription.formatter import Transcript

RESULT_NAME = "result.json"


class KafkaTranscriptionQueue:
    def __init__(self, settings: TranscriptionSettings, bootstrap: str) -> None:
        self.settings = settings
        self.bootstrap = bootstrap

    async def submit(self, recording: Path) -> Transcript:
        try:
            async with asyncio.timeout(self.settings.timeout_seconds):
                await self.publish(recording.parent.name)
                result = recording.with_name(RESULT_NAME)
                while True:
                    try:
                        reply = await asyncio.to_thread(result.read_bytes)
                        break
                    except FileNotFoundError:
                        await asyncio.sleep(0.25)
        except TimeoutError:
            raise AppError("Transcription timed out", code="TRANSCRIPTION_TIMEOUT", status_code=504) from None
        decoded = json.loads(reply)
        if error := decoded.get("error"):
            raise AppError(error["detail"], code=error["code"], status_code=error["status"])
        return decoded["transcript"]

    async def publish(self, job_id: str) -> None:
        if not self.bootstrap:
            raise AppError("Kafka is not configured", code="ML_QUEUE_UNAVAILABLE", status_code=503)
        producer = AIOKafkaProducer(bootstrap_servers=self.bootstrap, acks="all", enable_idempotence=True)
        try:
            async with asyncio.timeout(10):
                await producer.start()
                await producer.send_and_wait(self.settings.kafka_topic, job_id.encode("ascii"))
        except KafkaError, TimeoutError, OSError:
            raise AppError(
                "Could not enqueue transcription", code="ML_QUEUE_UNAVAILABLE", status_code=503
            ) from None
        finally:
            with suppress(KafkaError, TimeoutError):
                await asyncio.wait_for(producer.stop(), timeout=2)
