"""Consume transcription jobs in the existing worker process."""

import asyncio
import fcntl
import json
import logging
import re
import shutil
from contextlib import suppress
from pathlib import Path
from time import monotonic, time

from aiokafka import AIOKafkaConsumer
from aiokafka.admin import AIOKafkaAdminClient, NewTopic
from aiokafka.errors import TopicAlreadyExistsError
from pydantic import ValidationError

from app.config import Settings
from app.core.errors import AppError
from app.domains.transcription.config import TranscriptionSettings
from app.domains.transcription.queue import RESULT_NAME
from app.domains.transcription.service import Worker

logger = logging.getLogger(__name__)
JOB_ID = re.compile(rb"job-[a-z0-9_]{8}")


async def process_job(worker: Worker, directory: Path, stop: asyncio.Event) -> None:
    path = directory / "recording.mp3"
    result = directory / RESULT_NAME
    try:
        lock = (directory / "running.lock").open("ab")
    except FileNotFoundError:
        return
    with lock:
        while path.exists() and not stop.is_set():
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                await asyncio.sleep(0.25)
        if stop.is_set() or not path.exists() or result.exists():
            return
        task = asyncio.create_task(worker.run(path))
        try:
            while path.exists() and not stop.is_set():
                done, _ = await asyncio.wait({task}, timeout=0.25)
                if done:
                    break
            if stop.is_set() or not path.exists():
                return
            try:
                reply = {"transcript": task.result()}
            except AppError as exc:
                reply = {"error": {"code": exc.code, "detail": exc.detail, "status": exc.status_code}}
            data = json.dumps(reply, ensure_ascii=False).encode()
            pending = result.with_suffix(".tmp")
            with suppress(FileNotFoundError):
                await asyncio.to_thread(pending.write_bytes, data)
                pending.replace(result)
        finally:
            if not task.done():
                task.cancel()
            await asyncio.gather(task, return_exceptions=True)


def reap_expired_jobs(root: Path, timeout: float) -> None:
    cutoff = time() - max(timeout, 60) - 60
    for path in root.iterdir():
        if path.is_symlink() or not path.is_dir() or not JOB_ID.fullmatch(path.name.encode("utf-8")):
            continue
        with suppress(FileNotFoundError):
            if path.stat().st_mtime < cutoff:
                shutil.rmtree(path)


async def ensure_topic(settings: Settings, topic: str) -> None:
    admin = AIOKafkaAdminClient(bootstrap_servers=settings.kafka_bootstrap_servers, request_timeout_ms=5000)
    try:
        await admin.start()
        if topic not in await admin.list_topics():
            with suppress(TopicAlreadyExistsError):
                await admin.create_topics([NewTopic(topic, 1, settings.kafka_topic_replication_factor)])
    finally:
        await admin.close()


async def transcription_worker_loop(settings: Settings, stop: asyncio.Event) -> None:
    try:
        config = TranscriptionSettings()
    except ValidationError:
        logger.error("Invalid transcription settings; Kafka transcription disabled")
        return
    if config.queue_dir is None:
        return
    worker = Worker(config)
    next_cleanup = 0.0
    try:
        while not stop.is_set():
            consumer = None
            try:
                await ensure_topic(settings, config.kafka_topic)
                consumer = AIOKafkaConsumer(
                    config.kafka_topic,
                    bootstrap_servers=settings.kafka_bootstrap_servers,
                    group_id=f"{config.kafka_topic}.worker",
                    auto_offset_reset="earliest",
                    enable_auto_commit=False,
                    max_poll_interval_ms=int(config.timeout_seconds * 1000) + 60000,
                )
                await consumer.start()
                while not stop.is_set():
                    if monotonic() >= next_cleanup:
                        await asyncio.to_thread(reap_expired_jobs, config.queue_dir, config.timeout_seconds)
                        next_cleanup = monotonic() + 60
                    batches = await consumer.getmany(timeout_ms=1000, max_records=1)
                    for partition, records in batches.items():
                        for record in records:
                            if isinstance(record.value, bytes) and JOB_ID.fullmatch(record.value):
                                await process_job(
                                    worker, config.queue_dir / record.value.decode("ascii"), stop
                                )
                            if not stop.is_set():
                                await consumer.commit({partition: record.offset + 1})
            except Exception as exc:
                logger.warning("Transcription Kafka consumer failed (%s)", type(exc).__name__)
                with suppress(TimeoutError):
                    await asyncio.wait_for(stop.wait(), timeout=2)
            finally:
                if consumer is not None:
                    with suppress(Exception):
                        await consumer.stop()
    finally:
        await worker.stop()
