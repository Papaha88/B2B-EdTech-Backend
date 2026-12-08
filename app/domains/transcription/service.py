"""Bounded pool of lazy, persistent Python 3.13 subprocesses."""

import asyncio
import contextlib
import json
import os
import shutil
import signal
import tempfile
from collections.abc import AsyncIterator
from pathlib import Path

from litestar.datastructures import UploadFile

from app.core.errors import AppError, PayloadTooLargeError, RateLimitedError, ValidationError
from app.domains.transcription.config import MIB, ML_ROOT, TranscriptionSettings
from app.domains.transcription.formatter import Transcript
from app.domains.transcription.queue import KafkaTranscriptionQueue

_ERRORS = {
    "INVALID_AUDIO": (422, "A supported audio or video recording is required"),
    "DURATION_LIMIT": (422, "Audio exceeds the configured duration limit"),
    "NO_SPEECH": (422, "No speech detected"),
    "ML_CONFIG": (503, "Invalid transcription model configuration"),
    "HF_TOKEN_REQUIRED": (503, "Set HF_TOKEN with access to the diarization model"),
    "CUDA_UNAVAILABLE": (503, "CUDA is unavailable in the transcription environment"),
    "MODEL_LOAD_FAILED": (503, "Could not load transcription models; check access and model cache"),
    "ML_MEMORY": (503, "Insufficient memory for transcription"),
    "TRANSCRIPTION_FAILED": (503, "Speech recognition or alignment failed"),
    "DIARIZATION_FAILED": (503, "Speaker diarization failed"),
}


class Worker:
    def __init__(self, settings: TranscriptionSettings) -> None:
        self.settings = settings
        self.process: asyncio.subprocess.Process | None = None

    async def stop(self, *, force: bool = False) -> None:
        process, self.process = self.process, None
        if process is None:
            return
        assert process.stdin and process.stdout
        process.stdin.close()
        try:
            if not force:
                # Drain any result in flight while the worker exits on EOF.
                await asyncio.wait_for(process.communicate(), timeout=3)
                return
        except TimeoutError, OSError:
            pass
        with contextlib.suppress(ProcessLookupError):
            os.killpg(process.pid, signal.SIGKILL)
        await process.communicate()

    async def _exchange(self, path: Path) -> dict:
        if self.process is None or self.process.returncode is not None:
            await self.stop(force=True)
            self.process = await asyncio.create_subprocess_exec(
                str(self.settings.python),
                "-u",
                str(ML_ROOT / "worker.py"),
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                limit=16 * MIB,
                env=self.settings.worker_environment(),
                start_new_session=True,
            )
        assert self.process.stdin and self.process.stdout
        self.process.stdin.write(json.dumps(str(path)).encode() + b"\n")
        await self.process.stdin.drain()
        return json.loads(await self.process.stdout.readline())

    async def run(self, path: Path) -> Transcript:
        try:
            reply = await asyncio.wait_for(self._exchange(path), timeout=self.settings.timeout_seconds)
        except TimeoutError:
            await self.stop(force=True)
            raise AppError("Transcription timed out", code="TRANSCRIPTION_TIMEOUT", status_code=504) from None
        except asyncio.CancelledError:
            await self.stop(force=True)
            raise
        except OSError, ValueError:
            await self.stop(force=True)
            raise AppError(
                "Transcription worker is unavailable; check the ML environment and available memory",
                code="ML_UNAVAILABLE",
                status_code=503,
            ) from None
        if error := reply.get("error"):
            status, detail = _ERRORS.get(error, _ERRORS["TRANSCRIPTION_FAILED"])
            error = error if error in _ERRORS else "TRANSCRIPTION_FAILED"
            if status >= 500:
                await self.stop(force=True)
            raise AppError(detail, code=error, status_code=status)
        return reply["result"]


class TranscriptionService:
    def __init__(self, settings: TranscriptionSettings, kafka_bootstrap: str = "") -> None:
        self.settings = settings
        self.queue = KafkaTranscriptionQueue(settings, kafka_bootstrap) if settings.queue_dir else None
        self.available = asyncio.LifoQueue[Worker]()
        self.workers = [Worker(settings) for _ in range(settings.max_concurrent_jobs)]
        for worker in self.workers:
            self.available.put_nowait(worker)

    async def close(self) -> None:
        await asyncio.gather(*(worker.stop() for worker in self.workers))

    @contextlib.asynccontextmanager
    async def slot(self, *, wait: bool = False) -> AsyncIterator[Worker]:
        try:
            worker = await self.available.get() if wait else self.available.get_nowait()
        except asyncio.QueueEmpty:
            raise RateLimitedError("All transcription slots are occupied") from None
        try:
            yield worker
        finally:
            self.available.put_nowait(worker)

    async def transcribe(self, upload: UploadFile, worker: Worker) -> Transcript:
        with tempfile.TemporaryDirectory(
            prefix="job-" if self.queue else "edtech-transcription-", dir=self.settings.queue_dir
        ) as directory:
            path = Path(directory) / "recording.mp3"
            await self.save_upload(upload, path)
            return await self._run(path, worker)

    async def save_upload(self, upload: UploadFile, path: Path) -> None:
        size = 0
        with path.open("xb") as target:
            while chunk := await upload.read(MIB):
                size += len(chunk)
                if size > self.settings.max_file_bytes:
                    raise PayloadTooLargeError("Recording exceeds the configured file size limit")
                write = asyncio.create_task(asyncio.to_thread(target.write, chunk))
                try:
                    await asyncio.shield(write)
                except asyncio.CancelledError:
                    await write
                    raise
        if not size:
            raise ValidationError.single("file", "EMPTY_FILE", "The file is empty")

    async def transcribe_recording(self, path: Path) -> Transcript:
        async with self.slot(wait=True) as worker:
            if not self.queue:
                return await worker.run(path)
            with tempfile.TemporaryDirectory(prefix="job-", dir=self.settings.queue_dir) as directory:
                spool = Path(directory) / "recording.mp3"
                copy = asyncio.create_task(asyncio.to_thread(shutil.copyfile, path, spool))
                try:
                    await asyncio.shield(copy)
                except asyncio.CancelledError:
                    await copy
                    raise
                return await self._run(spool, worker)

    async def _run(self, path: Path, worker: Worker) -> Transcript:
        return await self.queue.submit(path) if self.queue else await worker.run(path)
