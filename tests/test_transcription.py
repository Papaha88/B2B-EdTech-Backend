"""Transcription API and process supervision without a database or model downloads."""

import asyncio
import importlib.util
import sys
import uuid
from pathlib import Path

import pytest
from httpx import ASGITransport, AsyncClient
from pydantic import ValidationError

from app.core import auth
from app.core.errors import AppError
from app.core.permissions import CurrentUser
from app.core.security import create_token_pair
from app.domains.transcription import service
from app.domains.transcription.config import MIB, ML_ROOT, TranscriptionSettings
from app.domains.transcription.formatter import format_txt, timestamp
from app.main import create_app

ENDPOINT = "/api/v1/transcription"


@pytest.fixture(scope="session")
def migrated_db():
    """No database schema is required for these checks."""


@pytest.fixture
def clean_db():
    """Override the suite's database fixture for this isolated module."""


@pytest.fixture
def worker_source():
    spec = importlib.util.spec_from_file_location("transcription_worker", ML_ROOT / "worker.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_formatter(worker_source):
    speaker_turns = worker_source.speaker_turns
    turns = speaker_turns(
        [
            {"start": 12, "end": 13, "text": "Да.", "words": []},
            {
                "start": 1,
                "end": 10,
                "words": [
                    {"word": "Привет,", "start": 1, "end": 2, "speaker": "C"},
                    {"word": "коллеги!", "start": 2.1, "end": 3, "speaker": "C"},
                    {"word": "Добрый", "start": 3, "end": 4, "speaker": "A"},
                    {"word": "день.", "start": 4, "end": 5, "speaker": "A"},
                    {"word": "Привет!", "start": 9, "end": 9.5, "speaker": "C"},
                ],
            },
        ]
    )
    assert format_txt({"language": "ru", "segments": turns}) == (
        "[00:00:01 – 00:00:03] Спикер 1:\nПривет, коллеги!\n\n"
        "[00:00:03 – 00:00:05] Спикер 2:\nДобрый день.\n\n"
        "[00:00:09 – 00:00:09] Спикер 1:\nПривет!\n\n"
        "[00:00:12 – 00:00:13] Спикер не определён:\nДа.\n"
    )
    assert timestamp(3661.8) == "01:01:01"


def test_settings_and_device(worker_source, monkeypatch):
    monkeypatch.setenv("AI_API_KEY", "backend-only")
    with pytest.raises(ValidationError):
        TranscriptionSettings(max_concurrent_jobs=0)
    settings = TranscriptionSettings(batch_size=4, cpu_threads=3)
    env = settings.worker_environment()
    assert env["TRANSCRIPTION_BATCH_SIZE"] == "4"
    assert env["TRANSCRIPTION_CPU_THREADS"] == env["OMP_NUM_THREADS"] == "3"
    assert "AI_API_KEY" not in env
    assert worker_source.device_for("auto", False) == "cpu"
    assert worker_source.device_for("auto", True) == "cuda"
    assert worker_source.device_for("cpu", True) == "cpu"
    with pytest.raises(worker_source.JobError, match="CUDA_UNAVAILABLE"):
        worker_source.device_for("cuda", False)


@pytest.fixture
def api_headers(monkeypatch):
    user = CurrentUser(uuid.uuid4(), uuid.uuid4(), "user@example.com", "Test", "User", "employee", None)

    async def load_current_user(_session, organization_id, user_id):
        assert (organization_id, user_id) == (user.organization_id, user.id)
        return user

    monkeypatch.setattr(auth, "load_current_user", load_current_user)
    token = create_token_pair(
        user_id=user.id, organization_id=user.organization_id, role_code=user.role_code, email=user.email
    )["access_token"]
    return {"Authorization": f"Bearer {token}"}


async def test_api_success_and_validation(api_headers, monkeypatch):
    paths = []

    async def fake_run(_worker, path):
        paths.append(path)
        assert path.name == "recording.mp3"
        assert path.read_bytes() == b"mock MP3"
        return {"language": "ru", "segments": [{"start": 1, "end": 2, "speaker": "A", "text": "Привет!"}]}

    monkeypatch.setattr(service.Worker, "run", fake_run)
    monkeypatch.setenv("TRANSCRIPTION_MAX_FILE_SIZE_MB", "1")
    async with AsyncClient(transport=ASGITransport(app=create_app()), base_url="http://testserver") as client:
        files = {"file": ("non-trusted.mp3", b"mock MP3", "audio/mpeg")}
        assert (await client.post(ENDPOINT, files=files)).status_code == 401
        response = await client.post(ENDPOINT, files=files, headers=api_headers)
        assert response.status_code == 200, response.text
        assert response.headers["Content-Type"] == "text/plain; charset=utf-8"
        assert response.headers["Content-Disposition"] == 'attachment; filename="transcription.txt"'
        assert response.content.decode("utf-8").endswith("Спикер 1:\nПривет!\n")
        assert paths and not paths[0].parent.exists()
        for bad in (
            {"wrong": ("test.mp3", b"bad")},
            {"file": ("test.mp3", b"")},
            [("file", ("a.mp3", b"a")), ("file", ("b.mp3", b"b"))],
        ):
            assert (await client.post(ENDPOINT, files=bad, headers=api_headers)).status_code == 422
        large = {"file": ("large.mp3", b"a" * (MIB + 1))}
        assert (await client.post(ENDPOINT, files=large, headers=api_headers)).status_code == 413


async def test_api_concurrency_and_error_cleanup(api_headers, monkeypatch):
    started, release = asyncio.Event(), asyncio.Event()
    paths = []

    async def fake_run(_worker, path):
        paths.append(path)
        started.set()
        await release.wait()
        raise AppError(code="INVALID_AUDIO", status_code=422)

    monkeypatch.setattr(service.Worker, "run", fake_run)
    monkeypatch.setenv("TRANSCRIPTION_MAX_CONCURRENT_JOBS", "1")
    async with AsyncClient(transport=ASGITransport(app=create_app()), base_url="http://testserver") as client:
        first = asyncio.create_task(client.post(ENDPOINT, files={"file": b"bad"}, headers=api_headers))
        try:
            await asyncio.wait_for(started.wait(), 2)
            response = await client.post(ENDPOINT, files={"file": b"bad"}, headers=api_headers)
            assert response.status_code == 429
        finally:
            release.set()
            assert (await first).status_code == 422
        assert paths and not paths[0].parent.exists()


async def test_process_reuse_timeout_restart_and_shutdown(tmp_path, monkeypatch):
    (tmp_path / "worker.py").write_text(
        """import json, os, sys, time
for line in sys.stdin:
    path = json.loads(line)
    if path == "crash":
        sys.exit(1)
    if path == "sleep":
        time.sleep(60)
    print(json.dumps({"result": {"language": str(os.getpid()), "segments": []}}), flush=True)
""",
        encoding="utf-8",
    )
    monkeypatch.setattr(service, "ML_ROOT", tmp_path)
    worker = service.Worker(TranscriptionSettings(python=Path(sys.executable), timeout_seconds=0.5))
    try:
        result = await worker.run(Path("first"))
        first_process = worker.process
        assert first_process is not None
        assert result == await worker.run(Path("second"))
        with pytest.raises(AppError, match="timed out"):
            await worker.run(Path("sleep"))
        assert first_process.returncode is not None
        assert worker.process is None
        assert (await worker.run(Path("restart"))) != result
        with pytest.raises(AppError, match="unavailable"):
            await worker.run(Path("crash"))
        await worker.run(Path("restart again"))
        last_process = worker.process
        assert last_process is not None
    finally:
        await worker.stop()
    assert last_process.returncode == 0


async def test_api_remains_available_without_ml_environment(api_headers, monkeypatch, tmp_path):
    monkeypatch.setenv("TRANSCRIPTION_PYTHON", str(tmp_path / "missing-python"))
    async with AsyncClient(transport=ASGITransport(app=create_app()), base_url="http://testserver") as client:
        response = await client.post(ENDPOINT, files={"file": b"mp3"}, headers=api_headers)
        assert response.status_code == 503
        assert response.json()["code"] == "ML_UNAVAILABLE"
        assert (await client.get("/api/v1/version")).status_code == 200


async def test_kafka_dispatch_uses_worker_and_cleans_spool(api_headers, monkeypatch, tmp_path):
    from app.domains.transcription.queue import KafkaTranscriptionQueue
    from app.workers.transcription import process_job

    monkeypatch.setenv("TRANSCRIPTION_QUEUE_DIR", str(tmp_path))
    events = []

    async def fake_ml(_worker, path):
        assert path.read_bytes() == b"mp3"
        events.append("worker")
        return {"language": "ru", "segments": [{"start": 1, "end": 2, "speaker": "A", "text": "Очередь"}]}

    async def publish(queue, job_id):
        events.append("publish")
        await process_job(service.Worker(queue.settings), tmp_path / job_id, asyncio.Event())

    monkeypatch.setattr(service.Worker, "run", fake_ml)
    monkeypatch.setattr(KafkaTranscriptionQueue, "publish", publish)
    async with AsyncClient(transport=ASGITransport(app=create_app()), base_url="http://testserver") as client:
        response = await client.post(ENDPOINT, files={"file": b"mp3"}, headers=api_headers)
    assert response.status_code == 200
    assert "Очередь" in response.text
    assert events == ["publish", "worker"]
    assert not list(tmp_path.iterdir())
