"""Durable queues for recordings, with short, renewable processing leases."""

import asyncio
import logging
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager, suppress
from datetime import timedelta
from functools import partial
from pathlib import Path
from time import monotonic, time

from litestar import Litestar
from sqlalchemy import and_, or_, select, update

from app.core.errors import AppError
from app.db.base import utcnow
from app.db.models import MeetingTranscript, ProjectRecording
from app.db.session import get_sessionmaker
from app.domains.transcription.formatter import format_txt
from app.domains.transcription.service import TranscriptionService

logger = logging.getLogger(__name__)
ACTIVE = ("queued", "processing")
LEASE = timedelta(seconds=90)
type JobModel = type[MeetingTranscript] | type[ProjectRecording]
type Complete = Callable[[uuid.UUID, uuid.UUID, str], Awaitable[bool]]


def recording_path(root: Path, job_id: uuid.UUID) -> Path:
    return root / f"{job_id.hex}.media"


async def claim(model: JobModel) -> tuple[uuid.UUID, uuid.UUID] | None:
    async with get_sessionmaker().begin() as session:
        job = await session.scalar(
            select(model)
            .where(
                model.status.in_(ACTIVE),
                or_(
                    model.status == "queued",
                    and_(model.status == "processing", model.lease_until < utcnow()),
                ),
            )
            .order_by(model.created_at, model.id)
            .limit(1)
            .with_for_update(skip_locked=True)
        )
        if job is None:
            return None
        job.status = "processing"
        job.lease_token = token = uuid.uuid4()
        job.lease_until = utcnow() + LEASE
        return job.id, token


async def update_lease(model: JobModel, job_id: uuid.UUID, token: uuid.UUID, **values: object) -> bool:
    async with get_sessionmaker().begin() as session:
        changed = await session.scalar(
            update(model)
            .where(
                model.id == job_id,
                model.lease_token == token,
                model.status == "processing",
            )
            .values(**values)
            .returning(model.id)
        )
        return changed is not None


async def complete_meeting(job_id: uuid.UUID, token: uuid.UUID, transcript: str) -> bool:
    return await update_lease(
        MeetingTranscript,
        job_id,
        token,
        status="ready",
        transcript=transcript,
        lease_token=None,
        lease_until=None,
    )


async def process(
    service: TranscriptionService,
    path: Path,
    job_id: uuid.UUID,
    token: uuid.UUID,
    model: JobModel,
    complete: Complete,
) -> None:
    async def work() -> bool:
        if not await asyncio.to_thread(path.is_file):
            raise AppError(code="RECORDING_MISSING")
        return await complete(job_id, token, format_txt(await service.transcribe_recording(path)))

    task = asyncio.create_task(work())
    try:
        while not task.done():
            done, _ = await asyncio.wait({task}, timeout=20)
            if not done and not await update_lease(model, job_id, token, lease_until=utcnow() + LEASE):
                return
        try:
            completed = task.result()
        except AppError as exc:
            code = exc.code
        except Exception as exc:
            logger.warning("Recording processing failed (%s)", type(exc).__name__)
            code = "TRANSCRIPTION_FAILED"
        else:
            if completed:
                remove_recording(path)
            return
        if await update_lease(
            model, job_id, token, status="failed", error_code=code, lease_until=None, lease_token=None
        ):
            remove_recording(path)
    except asyncio.CancelledError:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        await update_lease(model, job_id, token, lease_until=utcnow())
        raise
    finally:
        if not task.done():
            task.cancel()
        await asyncio.gather(task, return_exceptions=True)


def remove_recording(path: Path) -> None:
    try:
        path.unlink(missing_ok=True)
    except OSError:
        logger.warning("Could not remove a meeting recording; cleanup will retry")


async def reap(root: Path, model: JobModel) -> None:
    cutoff = time() - 3600
    for path in await asyncio.to_thread(lambda: list(root.glob("*.media"))):
        with suppress(ValueError, FileNotFoundError):
            job_id = uuid.UUID(hex=path.stem)
            if (await asyncio.to_thread(path.stat)).st_mtime >= cutoff:
                continue
            async with get_sessionmaker()() as session:
                status = await session.scalar(select(model.status).where(model.id == job_id))
            if status not in ACTIVE:
                remove_recording(path)


async def run(service: TranscriptionService, root: Path, model: JobModel, complete: Complete) -> None:
    next_cleanup = 0.0
    while True:
        try:
            if monotonic() >= next_cleanup:
                await reap(root, model)
                next_cleanup = monotonic() + 300
            job = await claim(model)
            if job:
                job_id, token = job
                await process(service, recording_path(root, job_id), job_id, token, model, complete)
                continue
        except Exception as exc:
            logger.warning("Recording worker failed (%s)", type(exc).__name__)
        await asyncio.sleep(2)


@asynccontextmanager
async def lifespan(service: TranscriptionService, app: Litestar) -> AsyncIterator[None]:
    from app.domains.transcription.project_recordings import PROJECT_SPOOL, complete_project

    root = service.settings.meeting_spool_dir
    tasks: list[asyncio.Task[None]] = []
    if root is not None and (service.queue is not None or service.settings.python.is_file()):
        for directory, model, complete in (
            (root, MeetingTranscript, complete_meeting),
            (root / PROJECT_SPOOL, ProjectRecording, partial(complete_project, app)),
        ):
            try:
                await asyncio.to_thread(directory.mkdir, mode=0o700, parents=True, exist_ok=True)
                tasks.append(asyncio.create_task(run(service, directory, model, complete)))
            except OSError:
                logger.error("Transcription spool could not be created (%s)", model.__tablename__)
    try:
        yield
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        await service.close()
