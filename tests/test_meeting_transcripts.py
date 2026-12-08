import asyncio
import sys
from pathlib import Path

from litestar.testing import AsyncTestClient

from app.core.errors import AppError
from app.domains.transcription.service import Worker
from app.main import create_app
from tests.conftest import register
from tests.test_calendar_meetings import meeting


async def test_meeting_transcript_background_and_access(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setenv("TRANSCRIPTION_PYTHON", sys.executable)
    monkeypatch.setenv("TRANSCRIPTION_MEETING_SPOOL_DIR", str(tmp_path))
    uploaded: list[bytes] = []

    async def recognize(_worker, path: Path):
        uploaded.append(await asyncio.to_thread(path.read_bytes))
        if uploaded[-1] == b"bad":
            raise AppError(code="INVALID_AUDIO", status_code=422)
        return {
            "language": "ru",
            "diarized": False,
            "segments": [{"start": 0.0, "end": 1.0, "speaker": None, "text": "Итоги встречи."}],
        }

    monkeypatch.setattr(Worker, "run", recognize)
    async with AsyncTestClient(app=create_app()) as client:
        org = await register(client)
        guest, guest_headers = await org.employee("transcription-guest@example.com")
        _, colleague_headers = await org.employee("transcription-colleague@example.com")
        other = await register(client, name="Other")
        event = await client.post(
            "/api/v1/calendar/events", json=meeting(attendee_ids=[guest["id"]]), headers=org.h
        )
        assert event.status_code == 201, event.text
        path = f"/api/v1/calendar/events/{event.json()['id']}/transcript"

        assert (await client.get(path, headers=colleague_headers)).status_code == 404
        assert (await client.get(path, headers=other.h)).status_code == 404
        empty = await client.get(path, headers=guest_headers)
        assert empty.status_code == 200 and empty.json()["status"] == "none"
        assert not empty.json()["can_upload"]
        assert (
            await client.post(path, headers=guest_headers, files={"file": ("file.mp4", b"test")})
        ).status_code == 403

        async def submit(audio: bytes) -> None:
            response = await client.post(path, headers=org.h, files={"file": ("recording.mp4", audio)})
            assert response.status_code == 202, response.text
            assert response.json()["status"] == "queued"

        async def wait_for_status(status: str, headers: dict[str, str]):
            async with asyncio.timeout(12):
                while True:
                    response = await client.get(path, headers=headers)
                    assert response.status_code == 200, response.text
                    if response.json()["status"] == status:
                        assert response.headers["cache-control"] == "no-store"
                        return response.json()
                    await asyncio.sleep(0.1)

        await submit(b"bad")
        failed = await wait_for_status("failed", org.h)
        assert failed["error_code"] == "INVALID_AUDIO"
        await submit(b"meeting")
        ready = await wait_for_status("ready", guest_headers)
        assert ready["text"] == "[00:00:00 – 00:00:01]\nИтоги встречи.\n"
        assert not ready["can_delete"]
        assert (await client.delete(path, headers=guest_headers)).status_code == 403
        assert (
            await client.post(path, headers=org.h, files={"file": ("file.mp4", b"duplicate")})
        ).status_code == 409
        assert (await client.delete(path, headers=org.h)).status_code == 204
        assert (await client.get(path, headers=guest_headers)).json()["status"] == "none"
        assert uploaded == [b"bad", b"meeting"]
        assert not await asyncio.to_thread(lambda: list(tmp_path.glob("*.media")))
