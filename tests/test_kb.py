import hashlib
import math
import re
import uuid
from collections.abc import Iterator
from typing import Any

import pytest
from litestar.testing import AsyncTestClient
from sqlalchemy import func, select

from app.core.auth import load_current_user
from app.core.permissions import CurrentUser
from app.db.models import KBChunk, KBIndexJob, User
from app.db.session import get_sessionmaker
from app.domains.kb import embeddings
from app.domains.kb.chunking import build_chunks, estimate_tokens
from app.domains.kb.indexer import drain
from app.domains.kb.search import search
from tests.conftest import register
from tests.test_ai_agent import DOCX, PNG
from tests.test_ai_assistant import SAFETY_BLOCKS, ask, assign, j, use

VIDEO = {"type": "video_link", "payload": {"url": "https://www.youtube.com/watch?v=secret-video"}}


class FakeEmbedder:
    """Deterministic bag-of-stems embedding; "шлем" and "каска" are synonyms so only vectors can match them."""

    model = "fake-embed"
    SYNONYMS = {"шлем": "каска"}

    def __init__(self) -> None:
        self.fail = False
        self.calls = 0

    def _vector(self, text: str) -> list[float]:
        vector = [0.0] * 64
        vector[0] = 0.01
        for word in re.findall(r"[а-яёa-z0-9]{3,}", text.lower()):
            stem = self.SYNONYMS.get(word[:5], word[:5])
            vector[int(hashlib.md5(stem.encode()).hexdigest(), 16) % 63 + 1] += 1.0  # noqa: S324
        norm = math.sqrt(sum(v * v for v in vector))
        return [v / norm for v in vector]

    async def embed(self, texts: list[str]) -> list[list[float]]:
        self.calls += 1
        if self.fail:
            raise RuntimeError("embeddings API is down")
        return [self._vector(t) for t in texts]


@pytest.fixture
def embedder() -> Iterator[FakeEmbedder]:
    fake = FakeEmbedder()
    embeddings.set_embedder(fake)
    yield fake
    embeddings.set_embedder(None)


async def principal(email: str) -> CurrentUser:
    async with get_sessionmaker()() as session:
        user = await session.scalar(select(User).where(User.email == email))
        current = await load_current_user(session, user.organization_id, user.id)
        assert current is not None
        return current


async def find(email: str, query: str, **kw: Any) -> list[Any]:
    user = await principal(email)
    async with get_sessionmaker()() as session:
        return await search(session, user, query, **kw)


async def chunks(lesson_id: str) -> list[KBChunk]:
    async with get_sessionmaker()() as session:
        return list(
            await session.scalars(
                select(KBChunk)
                .where(KBChunk.lesson_id == uuid.UUID(lesson_id))
                .order_by(KBChunk.lesson_version_number, KBChunk.chunk_index)
            )
        )


def test_chunking_respects_size_and_overlap() -> None:
    sentence = "Погрузчик проверяют перед каждой сменой, а результат осмотра записывают в журнал. "
    units = [sentence * 12 for _ in range(10)]  # ~3300 tokens of text in 10 blocks
    result = build_chunks(units, target_tokens=650, max_tokens=800, overlap_tokens=100)
    assert len(result) >= 4
    sizes = [estimate_tokens(c) for c in result]
    assert max(sizes) <= 800 and all(size >= 500 for size in sizes[:-1])
    for previous, current in zip(result, result[1:], strict=False):
        assert current[:120] in previous  # every chunk starts with the tail of the previous one
    assert build_chunks(["Короткий урок."], target_tokens=650, max_tokens=800, overlap_tokens=100) == [
        "Короткий урок."
    ]
    huge = build_chunks(["слово " * 5000], target_tokens=650, max_tokens=800, overlap_tokens=100)
    assert max(estimate_tokens(c) for c in huge) <= 800  # a block without sentences is still split


async def test_index_follows_versions_assignments_and_deletion(client: AsyncTestClient[Any]) -> None:
    org = await register(client)
    lesson = await org.published_lesson(
        [*SAFETY_BLOCKS, VIDEO], title="Охрана труда", description="Про склад"
    )
    emp, _ = await org.employee("worker@example.com")
    assignment = await assign(client, org, lesson["id"], emp["id"])
    assert await drain(get_sessionmaker()) >= 1

    v1 = await chunks(lesson["id"])
    text = "\n".join(c.content for c in v1)
    assert "каска обязательна" in text and "Определение. СИЗ" in text and "Что надеть на складе?" in text
    assert "Варианты: a) Кепку; b) Каску" in text
    assert (
        "Правильный ответ" not in text and "correct_option_key" not in text
    )  # answer keys are never indexed
    assert "secret-video" not in text and "Про склад" in text  # a video adds nothing but title/description
    assert {c.lesson_version_number for c in v1} == {1} and v1[0].lesson_title == "Охрана труда"
    assert v1[0].organization_id == uuid.UUID(org.id) and v1[0].tags == ["safety"]

    # editing a published lesson creates a draft: both the pinned v1 and the draft v2 are indexed
    await client.patch(f"/api/v1/lessons/{lesson['id']}", json={"title": "Охрана труда 2.0"}, headers=org.h)
    await drain(get_sessionmaker())
    assert {c.lesson_version_number for c in await chunks(lesson["id"])} == {1, 2}

    # after publishing v2 the old version stays only because an assignment still points at it
    await client.post(f"/api/v1/lessons/{lesson['id']}/publish", headers=org.h)
    await drain(get_sessionmaker())
    assert {c.lesson_version_number for c in await chunks(lesson["id"])} == {1, 2}
    await client.post(f"/api/v1/assignments/{assignment['id']}/revoke", headers=org.h)
    await drain(get_sessionmaker())
    assert {c.lesson_version_number for c in await chunks(lesson["id"])} == {
        2
    }  # the outdated version is gone

    # unchanged content is not rewritten
    before = [c.id for c in await chunks(lesson["id"])]
    reindex = await client.post("/api/v1/ai/knowledge/reindex", headers=org.h)
    assert reindex.status_code == 202 and reindex.json() == {"enqueued": 1}
    await drain(get_sessionmaker())
    assert [c.id for c in await chunks(lesson["id"])] == before

    assert (await client.delete(f"/api/v1/lessons/{lesson['id']}", headers=org.h)).status_code == 204
    await drain(get_sessionmaker())
    assert await chunks(lesson["id"]) == []
    async with get_sessionmaker()() as session:
        left = await session.scalar(
            select(func.count()).select_from(KBIndexJob).where(KBIndexJob.status == "pending")
        )
        assert left == 0


async def test_search_is_isolated_by_company_assignment_and_version(client: AsyncTestClient[Any]) -> None:
    a = await register(client, "Alpha", email="admin-a@example.com")
    b = await register(client, "Beta", email="admin-b@example.com")
    assigned = await a.published_lesson(SAFETY_BLOCKS, title="Назначенный")
    unassigned = await a.published_lesson(SAFETY_BLOCKS, title="Неназначенный")
    draft = (await client.post("/api/v1/lessons", json={"title": "Черновик"}, headers=a.h)).json()
    await client.post(f"/api/v1/lessons/{draft['id']}/blocks", json=SAFETY_BLOCKS[0], headers=a.h)
    foreign = await b.published_lesson(SAFETY_BLOCKS, title="Чужой")
    emp, _ = await a.employee("worker@example.com")
    assignment = await assign(client, a, assigned["id"], emp["id"])
    await drain(get_sessionmaker())

    def titles(hits: list[Any]) -> set[str]:
        return {h.lesson_title for h in hits}

    assert titles(await find("worker@example.com", "Нужна ли каска на складе?")) == {"Назначенный"}
    assert titles(await find("admin-a@example.com", "каска", limit=20)) == {
        "Назначенный",
        "Неназначенный",
        "Черновик",
    }
    assert titles(await find("admin-b@example.com", "каска", limit=20)) == {"Чужой"}
    assert foreign["id"] not in {
        str(h.lesson_id) for h in await find("admin-a@example.com", "каска", limit=20)
    }
    assert unassigned["id"] not in {
        str(h.lesson_id) for h in await find("worker@example.com", "каска", limit=20)
    }

    # a new version: the employee keeps reading the version they were assigned, the author sees the new draft
    await client.post(
        f"/api/v1/lessons/{assigned['id']}/blocks",
        json={"type": "text", "payload": {"content": "<p>Новый раздел про респираторы.</p>"}},
        headers=a.h,
    )
    await drain(get_sessionmaker())
    assert await find("worker@example.com", "респираторы") == []
    assert titles(await find("admin-a@example.com", "респираторы")) == {"Назначенный"}

    # revoking the assignment hides the lesson at once, before the indexer cleans anything up
    await client.post(f"/api/v1/assignments/{assignment['id']}/revoke", headers=a.h)
    assert await find("worker@example.com", "каска") == []
    assert len(await chunks(assigned["id"])) >= 2  # stale chunks still exist, they are just unreachable


async def test_vector_search_and_fallback_to_full_text(
    client: AsyncTestClient[Any], embedder: FakeEmbedder
) -> None:
    org = await register(client, "Alpha", email="admin@example.com")
    lesson = await org.published_lesson(SAFETY_BLOCKS, title="Охрана труда")
    other = await org.published_lesson(
        [{"type": "text", "payload": {"content": "<p>Отпуск оформляют за две недели.</p>"}}], title="Отпуска"
    )
    emp, eh = await org.employee("worker@example.com")
    await assign(client, org, lesson["id"], emp["id"])
    await assign(client, org, other["id"], emp["id"])
    await drain(get_sessionmaker())
    indexed = await chunks(lesson["id"])
    assert all(c.embedding is not None and c.embedding_model == "fake-embed" for c in indexed)

    status = (await client.get("/api/v1/ai/knowledge/status", headers=org.h)).json()
    assert status["vector_search"] is True and status["embedding_model"] == "fake-embed"
    assert status["lessons_indexed"] == 2 and status["chunks_with_embeddings"] == status["chunks"] >= 2
    assert status["pending_jobs"] == 0

    # "шлем" is not in any lesson: only the semantic (vector) search can connect it to "каска"
    semantic = await find("worker@example.com", "шлем")
    assert semantic and semantic[0].lesson_title == "Охрана труда"

    # embeddings API is down: the search silently degrades to full-text and still answers lexical queries
    embedder.fail = True
    assert [h.lesson_title for h in await find("worker@example.com", "каска")] == ["Охрана труда"]
    assert await find("worker@example.com", "шлем") == []
    calls = embedder.calls
    await find("worker@example.com", "каска")
    assert embedder.calls == calls  # circuit breaker: no more calls to a failing provider for a while

    assert (await client.get("/api/v1/ai/knowledge/status", headers=eh)).status_code == 403


async def test_lesson_documents_are_indexed_with_lesson_access(
    client: AsyncTestClient[Any], app: Any
) -> None:
    org = await register(client, "Alpha", email="admin@example.com")
    lesson = await org.published_lesson(SAFETY_BLOCKS, title="Охрана труда")
    emp, eh = await org.employee("worker@example.com")
    _, outsider_h = await org.employee("outsider@example.com")
    other = await register(client, "Beta")
    url = f"/api/v1/lessons/{lesson['id']}/documents"

    denied = await client.post(
        url, files={"file": ("rules.docx", DOCX, "application/octet-stream")}, headers=eh
    )
    assert denied.status_code in (403, 404)
    image = await client.post(url, files={"file": ("pic.png", PNG, "image/png")}, headers=org.h)
    assert image.status_code == 422 and image.json()["errors"][0]["code"] == "UNSUPPORTED_FILE_FORMAT"
    uploaded = await client.post(
        url, files={"file": ("rules.docx", DOCX, "application/octet-stream")}, headers=org.h
    )
    assert uploaded.status_code == 201, uploaded.text
    document = uploaded.json()
    assert document["file_format"] == "docx" and document["filename"] == "rules.docx"

    # documents follow the lesson: unassigned employees and other companies cannot even list them
    assert (await client.get(url, headers=eh)).status_code == 404
    assert (await client.get(url, headers=other.h)).status_code == 404
    await assign(client, org, lesson["id"], emp["id"])
    assert [d["id"] for d in (await client.get(url, headers=eh)).json()] == [document["id"]]
    download = await client.get(document["url"], headers=eh)
    assert download.status_code == 200 and download.content == DOCX
    assert (await client.get(document["url"], headers=outsider_h)).status_code == 404

    await drain(get_sessionmaker())
    hits = await find("worker@example.com", "Регламент продаж")
    assert hits and hits[0].document_name == "rules.docx" and hits[0].lesson_title == "Охрана труда"
    assert await find("outsider@example.com", "Регламент продаж") == []

    # the assistant answers from the document and cites the lesson it belongs to
    llm = use(app, j(answer="По регламенту — звонок.", from_materials=True, lesson_ids=[lesson["id"]]))
    answer = (await ask(client, eh, message="Какой шаг в регламенте продаж?")).json()
    assert answer["is_from_knowledge_base"] is True
    assert answer["sources"] == [
        {
            "lesson_id": lesson["id"],
            "title": "Охрана труда",
            "url": f"/lessons/{lesson['id']}",
            "available": True,
            "kind": "lesson",
            "document_id": None,
            "block_id": None,
        }
    ]
    assert "[фрагмент (документ «rules.docx»)]" in llm.last_prompt and "Регламент продаж" in llm.last_prompt

    assert (await client.delete(f"{url}/{document['id']}", headers=org.h)).status_code == 204
    assert await find("worker@example.com", "Регламент продаж") == []  # chunks are removed with the document
    assert (await client.get(document["url"], headers=eh)).status_code == 404


async def test_qa_uses_index_and_history_rechecks_sources(client: AsyncTestClient[Any], app: Any) -> None:
    org = await register(client)
    safety = await org.published_lesson(SAFETY_BLOCKS, title="Охрана труда")
    vacation = await org.published_lesson(
        [{"type": "text", "payload": {"content": "<p>Отпуск оформляют за две недели.</p>"}}], title="Отпуска"
    )
    emp, eh = await org.employee("worker@example.com")
    assignment = await assign(client, org, safety["id"], emp["id"])
    await assign(client, org, vacation["id"], emp["id"])
    await drain(get_sessionmaker())

    llm = use(
        app,
        j(answer="Да, каска обязательна.", from_materials=True, lesson_ids=[safety["id"], vacation["id"]]),
    )
    first = (await ask(client, eh, message="Нужна ли каска на складе?")).json()
    prompt = llm.last_prompt
    assert "[фрагмент]" in prompt and "каска обязательна" in prompt
    assert "Отпуск оформляют" not in prompt  # only relevant chunks go to the model, not every assigned lesson
    assert "Правильный ответ" not in prompt
    # the model also cited a lesson that was not in the prompt: the server drops it
    assert [s["title"] for s in first["sources"]] == ["Охрана труда"]

    # with an open lesson its text comes first and the index adds fragments of other lessons
    llm.then(j(answer="За две недели.", from_materials=True, lesson_ids=[vacation["id"]]))
    second = (
        await ask(
            client,
            eh,
            message="Как оформить отпуск и нужна ли каска?",
            lesson_id=vacation["id"],
            thread_id=first["thread_id"],
        )
    ).json()
    prompt = llm.last_prompt
    assert prompt.index("Отпуск оформляют") < prompt.index("каска обязательна")
    assert second["sources"][0]["lesson_id"] == vacation["id"]

    # access changes are reflected in old history: the source is kept but marked unavailable
    await client.post(f"/api/v1/assignments/{assignment['id']}/revoke", headers=org.h)
    history = (await client.get(f"/api/v1/ai/chat/threads/{first['thread_id']}/messages", headers=eh)).json()
    sources = {s["title"]: s["available"] for m in history["items"] for s in m["sources"]}
    assert sources == {"Охрана труда": False, "Отпуска": True}
    llm.then(j(answer="В ваших материалах этого нет.", from_materials=False, lesson_ids=[]))
    await ask(client, eh, message="Нужна ли каска на складе?")
    assert "каска обязательна" not in llm.last_prompt
