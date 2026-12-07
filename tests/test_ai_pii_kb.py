"""AI-01 for the knowledge base: AI edits, document context and embeddings never carry real personal data."""

import json
import re
from collections.abc import Iterator

import pytest
from litestar import Litestar
from litestar.testing import AsyncTestClient

from app.db.session import get_sessionmaker
from app.domains.kb import embeddings
from app.domains.kb.indexer import drain
from tests.ai_pii_support import IVAN, MARIA, PHONE, PHONE_DIGITS, Messages, first_label, leaked
from tests.conftest import register
from tests.test_ai_assistant import ask, assign, j, use
from tests.test_kb import FakeEmbedder
from tests.test_knowledge_base import API, collab_secret, page, paragraph, space, store

__all__ = ["collab_secret"]

NUMBERED_LABEL = re.compile(r"\[(PERSON|EMAIL|PHONE|SNILS|INN|PASSPORT|CARD)_\d+")


class RecordingEmbedder(FakeEmbedder):
    def __init__(self) -> None:
        super().__init__()
        self.texts: list[str] = []

    async def embed(self, texts: list[str]) -> list[list[float]]:
        self.texts.extend(texts)
        return await super().embed(texts)


@pytest.fixture
def recorder() -> Iterator[RecordingEmbedder]:
    fake = RecordingEmbedder()
    embeddings.set_embedder(fake)
    yield fake
    embeddings.set_embedder(None)


async def test_ai_edit_masks_the_document_and_unmasks_the_proposal(
    client: AsyncTestClient[Litestar], app: Litestar
) -> None:
    org = await register(client)
    _, emp_h = await org.employee("emp@example.com")
    public = await space(org, "Продукт")
    doc = await page(org, public["id"], "Контакты")
    await store(client, doc["id"], [paragraph(f"Куратор: {IVAN.full}, {IVAN.email}, {PHONE}", id="b1")])

    def propose(messages: Messages) -> str:
        email = first_label(messages, "EMAIL")
        return j(
            answer=f"Оставил только почту {email}.",
            summary="Сократить контакты",
            operations=[{"op": "replace", "block_id": "b1", "markdown": f"Куратор: {email}"}],
        )

    llm = use(app, propose)
    r = await client.post(
        f"{API}/kb/documents/{doc['id']}/ai/messages",
        json={"message": "Оставь в контактах только почту"},
        headers=emp_h,
    )
    assert r.status_code == 200, r.text

    assert leaked(llm.calls[0], IVAN.first, IVAN.last, IVAN.email, PHONE_DIGITS) == []
    answer = r.json()["messages"][1]
    proposal = json.dumps(answer["proposal"], ensure_ascii=False)
    assert IVAN.email in proposal and not NUMBERED_LABEL.search(proposal)
    assert f"Оставил только почту {IVAN.email}." in answer["content"]


async def test_kb_document_in_assistant_context_is_masked(
    client: AsyncTestClient[Litestar], app: Litestar
) -> None:
    org = await register(client)
    _, emp_h = await org.employee("emp@example.com")
    public = await space(org, "Компания")
    doc = await page(org, public["id"], "Склад")
    text = f"За склад отвечает {IVAN.full}, почта {IVAN.email}."
    await store(client, doc["id"], [paragraph(text, id="b1")], checkpoint=True)
    await drain(get_sessionmaker())

    llm = use(app, j(answer="Ответ.", from_materials=True, lesson_ids=[f"kb:{doc['id']}"]))
    r = await ask(client, emp_h, message="Кто отвечает за склад?")
    assert r.status_code == 200, r.text
    assert "Склад" in llm.last_prompt
    assert leaked(llm.calls[0], IVAN.first, IVAN.last, IVAN.email) == []


async def test_embeddings_get_generic_placeholders(
    client: AsyncTestClient[Litestar], app: Litestar, recorder: RecordingEmbedder
) -> None:
    org = await register(client)
    lesson = await org.published_lesson(
        [
            {
                "type": "text",
                "payload": {"content": f"<p>За склад отвечает {IVAN.full}, почта {IVAN.email}.</p>"},
            }
        ],
        title="Склад",
    )
    emp, eh = await org.employee("worker@example.com")
    await assign(client, org, lesson["id"], emp["id"])
    public = await space(org, "Компания")
    doc = await page(org, public["id"], "Контакты")
    await store(
        client, doc["id"], [paragraph(f"Пишите {MARIA.full}: {MARIA.email}", id="b1")], checkpoint=True
    )
    await drain(get_sessionmaker())

    indexed = "\n".join(recorder.texts)
    assert recorder.texts, "nothing was sent to the embeddings endpoint"
    assert leaked(indexed, IVAN.first, IVAN.last, IVAN.email, MARIA.last, MARIA.email) == []
    assert "[EMAIL]" in indexed and "[PERSON]" in indexed
    assert not NUMBERED_LABEL.search(indexed)

    recorder.texts.clear()
    use(app, j(answer="Ответ.", from_materials=False, lesson_ids=[]))
    r = await ask(client, eh, message=f"Как связаться с {MARIA.email}?")
    assert r.status_code == 200, r.text
    queries = "\n".join(recorder.texts)
    assert recorder.texts, "the search query was not embedded"
    assert leaked(queries, MARIA.email) == [] and not NUMBERED_LABEL.search(queries)
