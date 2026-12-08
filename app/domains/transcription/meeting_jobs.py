"""Durable queue for meeting recordings, with short, renewable processing leases."""

import asyncio
import logging
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, suppress
from datetime import timedelta
from pathlib import Path
from time import monotonic, time

from litestar import Litestar
from sqlalchemy import and_, or_, select, update

from app.core.errors import AppError
from app.db.base import utcnow
from app.db.models import MeetingTranscript
from app.db.session import get_sessionmaker
from app.domains.transcription.formatter import format_txt
from app.domains.transcription.service import TranscriptionService

logger = logging.getLogger(__name__)
ACTIVE = ("queued", "processing")
LEASE = timedelta(seconds=90)


def recording_path(root: Path, job_id: uuid.UUID) -> Path:
    return root / f"{job_id.hex}.media"


async def claim() -> tuple[uuid.UUID, uuid.UUID] | None:
    async with get_sessionmaker().begin() as session:
        job = await session.scalar(
            select(MeetingTranscript)
            .where(
                MeetingTranscript.status.in_(ACTIVE),
                or_(
                    MeetingTranscript.status == "queued",
                    and_(MeetingTranscript.status == "processing", MeetingTranscript.lease_until < utcnow()),
                ),
            )
            .order_by(MeetingTranscript.created_at, MeetingTranscript.id)
            .limit(1)
            .with_for_update(skip_locked=True)
        )
        if job is None:
            return None
        job.status = "processing"
        job.lease_token = token = uuid.uuid4()
        job.lease_until = utcnow() + LEASE
        return job.id, token


async def update_lease(job_id: uuid.UUID, token: uuid.UUID, **values: object) -> bool:
    async with get_sessionmaker().begin() as session:
        changed = await session.scalar(
            update(MeetingTranscript)
            .where(
                MeetingTranscript.id == job_id,
                MeetingTranscript.lease_token == token,
                MeetingTranscript.status == "processing",
            )
            .values(**values)
            .returning(MeetingTranscript.id)
        )
        return changed is not None


async def process(service: TranscriptionService, path: Path, job_id: uuid.UUID, token: uuid.UUID) -> None:
    async def recognize() -> str:
        if not await asyncio.to_thread(path.is_file):
            raise AppError(code="RECORDING_MISSING")
        return format_txt(await service.transcribe_recording(path))

    inference = asyncio.create_task(recognize())
    try:
        while not inference.done():
            done, _ = await asyncio.wait({inference}, timeout=20)
            if not done and not await update_lease(job_id, token, lease_until=utcnow() + LEASE):
                return
        try:
            transcript = inference.result()
            status, error_code = "ready", None
        except AppError as exc:
            transcript, status, error_code = None, "failed", exc.code
        except Exception as exc:
            logger.warning("Meeting recognition failed (%s)", type(exc).__name__)
            transcript, status, error_code = None, "failed", "TRANSCRIPTION_FAILED"
        if await update_lease(
            job_id,
            token,
            status=status,
            transcript=transcript,
            error_code=error_code,
            lease_until=None,
            lease_token=None,
        ):
            remove_recording(path)
    except asyncio.CancelledError:
        # Another process can resume this job immediately during a graceful shutdown.
        inference.cancel()
        await asyncio.gather(inference, return_exceptions=True)
        await update_lease(job_id, token, lease_until=utcnow())
        raise
    finally:
        if not inference.done():
            inference.cancel()
        await asyncio.gather(inference, return_exceptions=True)


def remove_recording(path: Path) -> None:
    try:
        path.unlink(missing_ok=True)
    except OSError:
        logger.warning("Could not remove a meeting recording; cleanup will retry")


async def reap(root: Path) -> None:
    cutoff = time() - 3600
    for path in await asyncio.to_thread(lambda: list(root.glob("*.media"))):
        with suppress(ValueError, FileNotFoundError):
            job_id = uuid.UUID(hex=path.stem)
            if (await asyncio.to_thread(path.stat)).st_mtime >= cutoff:
                continue
            async with get_sessionmaker()() as session:
                status = await session.scalar(
                    select(MeetingTranscript.status).where(MeetingTranscript.id == job_id)
                )
            if status not in ACTIVE:
                remove_recording(path)


async def run(service: TranscriptionService, root: Path) -> None:
    next_cleanup = 0.0
    while True:
        try:
            if monotonic() >= next_cleanup:
                await reap(root)
                next_cleanup = monotonic() + 300
            job = await claim()
            if job:
                job_id, token = job
                await process(service, recording_path(root, job_id), job_id, token)
                continue
        except Exception as exc:
            logger.warning("Meeting transcript worker failed (%s)", type(exc).__name__)
        await asyncio.sleep(2)


@asynccontextmanager
async def lifespan(service: TranscriptionService, _app: Litestar) -> AsyncIterator[None]:
    root = service.settings.meeting_spool_dir
    task = None
    if root is not None and (service.queue is not None or service.settings.python.is_file()):
        try:
            await asyncio.to_thread(root.mkdir, mode=0o700, parents=True, exist_ok=True)
            task = asyncio.create_task(run(service, root))
        except OSError:
            logger.error("Meeting transcription spool could not be created")
    try:
        yield
    finally:
        if task is not None:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        await service.close()
