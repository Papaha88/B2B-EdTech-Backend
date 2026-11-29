"""Knowledge base: index and search with access rules, assistant answers citing documents, AI edits."""

from typing import Any

from litestar.testing import AsyncTestClient

from app.db.session import get_sessionmaker
from app.domains.kb.indexer import drain
from app.domains.knowledge_base.content.schema import Node
from tests.conftest import events, register
from tests.test_ai_assistant import ask, j, use
from tests.test_knowledge_base import API, collab_secret, page, paragraph, space, store

__all__ = ["collab_secret"]


def heading(text: str, id: str) -> Node:
    return {"type": "heading", "attrs": {"id": id, "level": 2}, "content": [{"type": "text", "text": text}]}


async def _indexed() -> None:
    await drain(get_sessionmaker())


async def test_search_follows_access_and_archive(client: AsyncTestClient[Any]) -> None:
    org = await register(client)
    _, emp_h = await org.employee("emp@example.com")
    public = await space(org, "Компания")
    closed = await space(org, "Закрытая", "restricted")
    rules = await page(org, public["id"], "Охрана труда")
    secret = await page(org, closed["id"], "Премии")
    await store(
        client,
        rules["id"],
        [heading("Склад", "h1"), paragraph("На складе каска обязательна всегда.", id="b2")],
        checkpoint=True,
    )
    await store(client, secret["id"], [paragraph("Каска директора стоит дорого.", id="s1")], checkpoint=True)
    await _indexed()

    admin_hits = (await client.get(f"{API}/kb/search", params={"q": "каска"}, headers=org.h)).json()
    assert {h["title"] for h in admin_hits} == {"Охрана труда", "Премии"}
    hits = (await client.get(f"{API}/kb/search", params={"q": "каска склад"}, headers=emp_h)).json()
    assert [(h["document_id"], h["block_id"], h["space_name"]) for h in hits] == [
        (rules["id"], "h1", "Компания")
    ]
    assert "каска обязательна" in hits[0]["snippet"]

    await client.delete(f"{API}/kb/documents/{rules['id']}", headers=org.h)
    assert (await client.get(f"{API}/kb/search", params={"q": "каска"}, headers=emp_h)).json() == []


async def test_assistant_cites_knowledge_base_documents(client: AsyncTestClient[Any], app: Any) -> None:
    org = await register(client)
    _, emp_h = await org.employee("emp@example.com")
    public = await space(org, "Компания")
    doc = await page(org, public["id"], "Регламент склада")
    await store(client, doc["id"], [paragraph("Каска на складе обязательна.", id="b1")], checkpoint=True)
    await _indexed()

    llm = use(
        app,
        j(answer="Да, каска обязательна.", from_materials=True, lesson_ids=[f"kb:{doc['id']}", "kb:fake"]),
    )
    r = await ask(client, emp_h, message="Нужна ли каска на складе?")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["is_from_knowledge_base"] is True
    assert body["sources"] == [
        {
            "lesson_id": None,
            "title": "Регламент склада",
            "url": f"/kb/d/{doc['id']}#b-b1",
            "available": True,
            "kind": "kb_document",
            "document_id": doc["id"],
            "block_id": "b1",
        }
    ]
    assert f'<document id="kb:{doc["id"]}" title="Регламент склада">' in llm.last_prompt
    history = (await client.get(f"{API}/ai/chat/threads/{body['thread_id']}/messages", headers=emp_h)).json()
    assert history["items"][1]["sources"][0]["available"] is True


async def test_ai_proposes_block_edits_for_approval(client: AsyncTestClient[Any], app: Any) -> None:
    org = await register(client)
    _, emp_h = await org.employee("emp@example.com")
    public = await space(org, "Продукт")
    doc = await page(org, public["id"], "Целевая аудитория")
    await store(
        client,
        doc["id"],
        [paragraph("Категория A", id="b1"), paragraph("Ограничение: только Москва", id="b2")],
    )

    llm = use(
        app,
        j(
            answer="Предлагаю правки.",
            summary="Расширить ЦА",
            operations=[{"op": "replace", "block_id": "nope", "markdown": "x"}],
        ),
        j(
            answer="Добавил категории B и C и убрал ограничение.",
            summary="Расширить ЦА",
            operations=[
                {"op": "replace", "block_id": "b1", "markdown": "Категории **A**, B и C"},
                {"op": "delete", "block_id": "b2", "markdown": ""},
            ],
        ),
    )
    url = f"{API}/kb/documents/{doc['id']}/ai/messages"
    r = await client.post(
        url,
        json={"message": "Добавь категории B и C, убери ограничения", "client_message_id": "msg-00000001"},
        headers=emp_h,
    )
    assert r.status_code == 200, r.text
    body = r.json()
    user_msg, answer = body["messages"]
    assert user_msg["role"] == "user" and answer["role"] == "assistant"
    assert "отправлены ответственным" in answer["content"]
    proposal = answer["proposal"]
    assert proposal["author_type"] == "ai" and proposal["can_apply"] is False
    assert [o["op"] for o in proposal["operations"]] == ["replace", "delete"]
    assert (
        "<!-- block:b1 -->" in llm.calls[0][-1]["content"] and "Правки не прошли проверку" in llm.last_prompt
    )
    assert body["quota"] == {"remaining_today": 9, "limit_today": 10}

    # nothing changed in the page; the admin (manage level, fallback approver) is notified
    content = (await client.get(f"{API}/kb/documents/{doc['id']}", headers=org.h)).json()
    assert [b["content"][0]["text"] for b in content["content"]["content"]] == [
        "Категория A",
        "Ограничение: только Москва",
    ]
    created = await events("kb.proposal.created")
    assert len(created) == 1 and created[0].payload["notify_ids"]

    again = await client.post(
        url,
        json={"message": "Добавь категории B и C, убери ограничения", "client_message_id": "msg-00000001"},
        headers=emp_h,
    )
    assert again.status_code == 200 and len(llm.calls) == 2

    history = (await client.get(url, headers=emp_h)).json()
    assert [m["role"] for m in history] == ["user", "assistant"]
    assert history[1]["proposal"]["id"] == proposal["id"]
    assert (await client.get(url, headers=org.h)).json() == []

    use(app, j(answer="Это регламент про целевую аудиторию.", summary="", operations=[]))
    r = await client.post(url, json={"message": "О чём этот документ?"}, headers=org.h)
    assert r.json()["messages"][1]["proposal"] is None
