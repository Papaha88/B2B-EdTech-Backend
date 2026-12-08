import asyncio
import json
import sys
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
from litestar.testing import AsyncTestClient

from app.domains.assistant.scenarios import AIProviderError
from app.domains.transcription import meeting_notes
from app.domains.transcription.service import Worker
from app.main import create_app
from tests.conftest import register


@pytest.mark.parametrize("project_space", [True, False], ids=["project", "standalone"])
@pytest.mark.parametrize("summary_failed", [False, True], ids=["summary", "transcript-fallback"])
async def test_recording_creates_one_page_in_the_selected_space(
    monkeypatch, tmp_path: Path, project_space: bool, summary_failed: bool
) -> None:
    monkeypatch.setenv("TRANSCRIPTION_PYTHON", sys.executable)
    monkeypatch.setenv("TRANSCRIPTION_MEETING_SPOOL_DIR", str(tmp_path))
    uploaded: list[bytes] = []
    gate = asyncio.Event()

    async def recognize(_worker, path: Path):
        uploaded.append(await asyncio.to_thread(path.read_bytes))
        await gate.wait()
        return {
            "language": "ru",
            "diarized": False,
            "segments": [{"start": 0.0, "end": 1.0, "speaker": None, "text": "**Итоги записи**"}],
        }

    monkeypatch.setattr(Worker, "run", recognize)
    summary = AsyncMock(
        return_value="## Решения\n\nДобавить протокол.",
        side_effect=AIProviderError(status_code=504) if summary_failed else None,
    )
    monkeypatch.setattr(meeting_notes, "chat", summary)

    async with AsyncTestClient(app=create_app()) as client:
        org = await register(client)
        reader, reader_headers = await org.employee("project-recording-reader@example.com")
        project_id = None
        if project_space:
            project = await client.post("/api/v1/projects", headers=org.h, json={"name": "Проект записи"})
            assert project.status_code == 201, project.text
            project_id, space_id = project.json()["id"], project.json()["knowledge_space_id"]
            added = await client.put(
                f"/api/v1/projects/{project_id}/members/{reader['id']}", headers=org.h, json={}
            )
            assert added.status_code == 200, added.text
        else:
            created = await client.post("/api/v1/kb/spaces", headers=org.h, json={"name": "База компании"})
            assert created.status_code == 201, created.text
            space_id = created.json()["id"]
        base = f"/api/v1/kb/spaces/{space_id}"
        path = f"{base}/transcription"
        space = await client.get(base, headers=org.h)
        assert space.json()["project_id"] == project_id
        files = {"file": ("Sync.webm", b"speech")}
        assert (await client.post(path, headers=reader_headers, files=files)).status_code == 403
        queued = await client.post(path, headers=org.h, files=files)
        assert queued.status_code == 202, queued.text
        assert queued.json()["status"] == "queued"
        assert (await client.post(path, headers=org.h, files=files)).status_code == 409
        gate.set()

        async with asyncio.timeout(15):
            while True:
                response = await client.get(path, headers=org.h)
                assert response.status_code == 200, response.text
                status = response.json()
                assert status["status"] != "failed", status
                if status["status"] == "ready":
                    break
                await asyncio.sleep(0.1)

        tree = await client.get(f"{base}/tree", headers=org.h)
        if summary_failed:
            assert tree.json() == []
            personal = await client.get("/api/v1/kb/personal", headers=org.h)
            assert personal.status_code == 200, personal.text
            personal_tree = await client.get(f"/api/v1/kb/spaces/{personal.json()['id']}/tree", headers=org.h)
            assert [(d["id"], d["title"]) for d in personal_tree.json()] == [
                (status["document_id"], "Расшифровка: Sync")
            ]
        else:
            assert [(d["id"], d["title"]) for d in tree.json()] == [(status["document_id"], "Конспект: Sync")]
        assert status["error_code"] == ("SUMMARY_UNAVAILABLE" if summary_failed else None)
        document_path = f"/api/v1/kb/documents/{status['document_id']}"
        if summary_failed:
            assert (await client.get(document_path, headers=reader_headers)).status_code == 404
        doc = await client.get(document_path, headers=org.h if summary_failed else reader_headers)
        assert doc.status_code == 200, doc.text
        expected = "**Итоги записи**" if summary_failed else "Добавить протокол."
        assert expected in json.dumps(doc.json()["content"], ensure_ascii=False)
        assert uploaded == [b"speech"]
        summary.assert_awaited_once()
        assert "Итоги записи" in summary.call_args.args[2]
        assert not await asyncio.to_thread(lambda: list(tmp_path.rglob("*.media")))
